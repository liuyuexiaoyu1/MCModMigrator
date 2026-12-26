import os
import re
import threading
import time
import urllib.request

USER_AGENT = "mc-mod-migrator/1.0 (local personal tool)"

LOADERS = ["fabric", "quilt", "forge", "neoforge"]
LOADER_LABEL = {"fabric": "Fabric", "quilt": "Quilt", "forge": "Forge", "neoforge": "NeoForge"}
LOADER_MARKERS = [
    ("fabric", "fabric-loader"),
    ("quilt", "quilt-loader"),
    ("neoforge", "net.neoforged"),
    ("forge", "net.minecraftforge"),
]

KNOWN_DIRS = {
    "assets", "libraries", "versions", "mods", "config", "saves", "world",
    "resourcepacks", "shaderpacks", "screenshots", "logs", "crash-reports",
    "server-resource-packs", "stats", "achievements", "texturepacks",
    "webcache", "temp", "dumps", "downloads",
}
KNOWN_FILES = {
    "options.txt", "optionsof.txt", "usercache.json", "usernamecache.json",
    "launcher_profiles.json", "launcher_accounts.json", "servers.dat",
    "realms_persistence.json", "global_resource_packs.json",
    "commandhistory.txt", "splashes.txt", "hotbar.nbt",
    "allowed_schematics.txt", "banned-ips.json", "banned-players.json",
    "server.properties", "eula.txt", "whitelist.json", "ops.json",
    "server-icon.png", "version_history.json",
}
OPTIONAL_DIRS = ["resourcepacks", "shaderpacks", "texturepacks"]
OPTIONAL_FILES = ["servers.dat", "servers.dat_old", "optionsof.txt"]

SERVER_FILES = [
    "server.properties", "eula.txt", "whitelist.json", "ops.json",
    "banned-players.json", "banned-ips.json", "server-icon.png",
    "version_history.json",
]

CHOICE_KEYS = ["config", "options", "saves", "stray", "optional", "server"]
CHOICE_LABELS = {
    "config": "config 目录",
    "options": "游戏设置",
    "saves": "存档",
    "stray": "模组生成的杂项目录",
    "optional": "资源包 / 光影",
    "server": "服务端配置文件",
}

HIGH_CONF = 0.85
ASK_CONF = 0.60


def human_size(n):
    if n < 1024:
        return "%d B" % n
    for unit in ("KB", "MB", "GB"):
        n /= 1024.0
        if n < 1024 or unit == "GB":
            return "%.1f %s" % (n, unit)
    return "%.1f GB" % n


def default_mc_root():
    cands = [
        os.path.expandvars(r"%APPDATA%\.minecraft"),
        os.path.expanduser("~/Library/Application Support/minecraft"),
        os.path.expanduser("~/.minecraft"),
    ]
    return next((c for c in cands if os.path.isdir(c)), cands[0])

class Logger:

    def __init__(self, sink):
        self._sink = sink

    def info(self, msg):
        self._sink(str(msg), "info")

    def warn(self, msg):
        self._sink(str(msg), "warn")

    def error(self, msg):
        self._sink(str(msg), "error")


def plain_log_sink(msg, level="info"):
    print(msg)


_SECRET_PATTERNS = (
    re.compile(r"\$2[aby]\$\d{2}\$[./A-Za-z0-9]{20,}"),
    re.compile(r"(?i)(x-api-key|authorization|api[_-]?key|token)\s*[:=]\s*['\"]?([^\s'\",;}{]+)"),
    re.compile(r"(?i)\b(Bearer)\s+([A-Za-z0-9._~+/=-]{6,})"),
)


def redact_secrets(text, extra_secrets=None):
    """Mask API keys or auth tokens in error messages/logs before surfacing them."""
    s = str(text or "")
    if not s:
        return s
    for sec in (extra_secrets or ()):
        if sec and isinstance(sec, str) and len(sec) >= 6:
            s = s.replace(sec, "***")
    s = _SECRET_PATTERNS[0].sub("***", s)
    s = _SECRET_PATTERNS[1].sub(lambda m: "%s=***" % m.group(1), s)
    s = _SECRET_PATTERNS[2].sub(lambda m: "%s ***" % m.group(1), s)
    return s


class PlatformRateLimiter:
    """Thread-safe per-platform shared cooldown window with lock-free interruptible waiting.

    - Never sleeps while holding its internal lock.
    - Supports pre-request cooldown checks so sibling threads avoid firing redundant
      requests while a platform is already rate-limited.
    - Respects `CancellationToken` for prompt cooperative cancellation.
    """

    def __init__(self, name: str):
        self.name = name
        self._lock = threading.Lock()
        self._until = 0.0

    def reset(self):
        with self._lock:
            self._until = 0.0

    def set_until(self, epoch_ts: float):
        with self._lock:
            if epoch_ts > self._until:
                self._until = float(epoch_ts)

    def remaining(self, external_until: float = 0.0) -> float:
        now = time.time()
        with self._lock:
            target = max(self._until, float(external_until or 0.0))
        return max(0.0, target - now)

    def wait_if_needed(self, cancel_token=None, external_until: float = 0.0):
        wait_sec = self.remaining(external_until=external_until)
        if wait_sec > 0:
            if cancel_token is not None:
                cancel_token.wait_or_raise(wait_sec)
            else:
                time.sleep(wait_sec)

    def on_rate_limited(self, retry_after_sec: float, *, default_sec: float = 1.0,
                        logger=None, cancel_token=None, external_until: float = 0.0) -> float:
        delay = float(retry_after_sec) if (retry_after_sec and retry_after_sec > 0) else float(default_sec)
        warn_sec = 0.0
        with self._lock:
            now = time.time()
            cur = max(self._until, float(external_until or 0.0))
            if now < cur:
                wait_sec = cur - now
                new_until = cur
            else:
                new_until = now + delay
                self._until = new_until
                wait_sec = delay
                if retry_after_sec and retry_after_sec > 0:
                    warn_sec = delay
        if warn_sec > 0 and logger is not None:
            logger.warn("%s 触发限速，暂停 %d 秒后自动重试" % (self.name, int(round(warn_sec))))
        if wait_sec > 0:
            if cancel_token is not None:
                cancel_token.wait_or_raise(wait_sec)
            else:
                time.sleep(wait_sec)
        return new_until

PROXY_SETTINGS = {"use_system": True, "manual": ""}

def effective_proxies():
    if PROXY_SETTINGS["manual"]:
        m = PROXY_SETTINGS["manual"].strip()
        return {"http": m, "https": m} if m else None
    if PROXY_SETTINGS["use_system"]:
        p = urllib.request.getproxies() or {}
        return p or None
    return {}
