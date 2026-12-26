from dataclasses import dataclass, field
from enum import Enum
import json
import os
import re
from typing import Any, Optional
import zipfile

from .core import LOADERS, LOADER_LABEL
from .mod_parser import parse_mod_jar


class FieldStatus(str, Enum):
    CONFIRMED = "confirmed"
    UNKNOWN = "unknown"
    CONFLICT = "conflict"
    VANILLA = "vanilla"


class TargetMode(str, Enum):
    CLIENT_INSTANCE = "client_instance"
    EMPTY_DIR = "empty_dir"
    SHARED_ROOT = "shared_root"
    SERVER_DIR = "server_dir"


class TargetConfigError(ValueError):
    """Raised when target environment configuration is conflicting, vanilla, or invalid."""


@dataclass
class EvidenceItem:
    field: str      # "mc_version" | "loader" | "loader_version"
    value: str
    source: str     # e.g. "inheritsFrom", "json.clientVersion", "jar.version.json", "json.libraries"
    strength: str   # "strong" | "weak"
    detail: str = ""


@dataclass
class ClientProfile:
    display_name: str
    mc_root: str
    version_dir: str
    game_dir: str
    isolated: bool
    mc_version: Optional[str] = None
    mc_status: FieldStatus = FieldStatus.UNKNOWN
    mc_source: str = ""
    mc_hint: str = ""
    loader: Optional[str] = None
    loader_version: Optional[str] = None
    loader_status: FieldStatus = FieldStatus.UNKNOWN
    loader_source: str = ""
    evidences: list[EvidenceItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    json_valid: bool = False
    json_missing: bool = True
    inherit_chain: list[str] = field(default_factory=list)

    @property
    def is_vanilla(self) -> bool:
        return self.loader_status == FieldStatus.VANILLA

    @property
    def has_conflict(self) -> bool:
        return (self.mc_status == FieldStatus.CONFLICT
                or self.loader_status == FieldStatus.CONFLICT)

    @property
    def mc_confirmed(self) -> bool:
        return self.mc_status == FieldStatus.CONFIRMED and bool(self.mc_version)

    @property
    def loader_confirmed(self) -> bool:
        return self.loader_status == FieldStatus.CONFIRMED and bool(self.loader)

    def loader_display(self) -> str:
        if self.loader_status == FieldStatus.CONFIRMED and self.loader:
            lbl = LOADER_LABEL.get(self.loader, self.loader)
            return ("%s %s" % (lbl, self.loader_version)) if self.loader_version else lbl
        if self.loader_status == FieldStatus.VANILLA:
            return "纯原版（无模组加载器）"
        if self.loader_status == FieldStatus.CONFLICT:
            return "加载器冲突"
        return "未知加载器"

    def combo_label(self) -> str:
        if self.loader_status == FieldStatus.CONFIRMED and self.loader:
            lbl = LOADER_LABEL.get(self.loader, self.loader)
            ver = (" " + self.loader_version) if self.loader_version else ""
            return "%s  [%s%s]" % (self.display_name, lbl, ver)
        if self.loader_status == FieldStatus.VANILLA:
            return "%s  [纯原版]" % self.display_name
        if self.loader_status == FieldStatus.CONFLICT:
            return "%s  [元数据冲突]" % self.display_name
        return self.display_name


@dataclass
class TargetEnvironment:
    mode: TargetMode
    target_root: str
    target_version: Optional[str]
    game_dir: str
    mods_dir: str
    isolated: bool
    mc_version: str
    mc_origin: str              # "auto" | "user"
    mc_source: str
    loader: str
    loader_version: Optional[str]
    loader_origin: str          # "auto" | "user"
    loader_source: str
    profile: Optional[ClientProfile] = None
    warnings: list[str] = field(default_factory=list)

    def to_report_dict(self) -> dict[str, Any]:
        mode_labels = {
            TargetMode.CLIENT_INSTANCE: "已有客户端实例",
            TargetMode.EMPTY_DIR: "空白目录下载模式",
            TargetMode.SHARED_ROOT: "非版本隔离目录（共享 mods/）",
            TargetMode.SERVER_DIR: "服务端目录",
        }
        return {
            "mode": self.mode.value,
            "mode_label": mode_labels.get(self.mode, self.mode.value),
            "target_root": self.target_root,
            "target_version": self.target_version,
            "game_dir": self.game_dir,
            "mods_dir": self.mods_dir,
            "isolated": self.isolated,
            "mc_version": self.mc_version,
            "mc_origin": self.mc_origin,
            "mc_origin_label": "自动识别" if self.mc_origin == "auto" else "用户手动指定",
            "mc_source": self.mc_source,
            "loader": self.loader,
            "loader_label": LOADER_LABEL.get(self.loader, self.loader),
            "loader_version": self.loader_version or "",
            "loader_origin": self.loader_origin,
            "loader_origin_label": "自动识别" if self.loader_origin == "auto" else "用户手动指定",
            "loader_source": self.loader_source,
            "warnings": list(self.warnings),
        }


_VANILLA_MAIN_CLASSES = {
    "net.minecraft.client.main.Main",
    "net.minecraft.client.Minecraft",
}
_SHARED_FORGE_MAIN_CLASSES = {
    "cpw.mods.bootstraplauncher.BootstrapLauncher",
    "cpw.mods.modlauncher.Launcher",
    "net.minecraft.launchwrapper.Launch",
}
_CLEAN_MC_RE = re.compile(
    r"^(?:\d+\.\d+(?:\.\d+)*(?:-(?:pre|rc)\d+)?|\d{2}w\d{2}[a-z])$",
    re.IGNORECASE,
)
_EMBEDDED_MC_RE = re.compile(
    r"(?:^|[^0-9A-Za-z])((?:1\.\d+(?:\.\d+)?|2[5-9]\.\d+(?:\.\d+)?)(?:-(?:pre|rc)\d+)?|\d{2}w\d{2}[a-z])(?=$|[^0-9A-Za-z.])",
    re.IGNORECASE,
)
_UNKNOWN_LOADER_KEYWORDS = (
    "liteloader", "ornithe", "babric", "cleanroom", "legacy-fabric",
    "legacyfabric", "rift", "optifine", "nilloader", "modloader",
)
_LOADER_NAME_HINT_PATTERNS = [
    ("neoforge", re.compile(r"(?:^|[^a-z])neoforge(?:$|[^a-z])", re.IGNORECASE)),
    ("quilt", re.compile(r"(?:^|[^a-z])quilt(?:$|[^a-z])", re.IGNORECASE)),
    ("fabric", re.compile(r"(?:^|[^a-z])fabric(?:$|[^a-z])", re.IGNORECASE)),
    ("forge", re.compile(r"(?:^|[^a-z])forge(?:$|[^a-z])", re.IGNORECASE)),
]


def _is_clean_mc_version(s: Optional[str], known_mc_ids=None) -> bool:
    s = (s or "").strip()
    if not s:
        return False
    if known_mc_ids and s in known_mc_ids:
        return True
    return bool(_CLEAN_MC_RE.match(s))


def _extract_mc_hint(text: Optional[str], known_mc_ids=None) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    if known_mc_ids:
        # Longest first so 1.20.10 beats 1.20.1 and 26.4.1 beats 26.4
        for vid in sorted(set(known_mc_ids), key=len, reverse=True):
            if not vid:
                continue
            pat = r"(?:^|[^0-9A-Za-z])%s(?=$|[^0-9A-Za-z.])" % re.escape(vid)
            if re.search(pat, text):
                return vid
    m = _EMBEDDED_MC_RE.search(text)
    return m.group(1) if m else ""


def _extract_loader_name_hint(text: Optional[str]) -> Optional[str]:
    text = (text or "").strip()
    if not text:
        return None
    for ldr, rx in _LOADER_NAME_HINT_PATTERNS:
        if rx.search(text):
            return ldr
    return None


def _read_json_file(path: str) -> tuple[Optional[dict], str]:
    """Return (data, status) where status is 'ok' | 'missing' | 'corrupt'."""
    if not os.path.isfile(path):
        return None, "missing"
    try:
        with open(path, "r", encoding="utf-8", errors="strict") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None, "corrupt"
        return data, "ok"
    except Exception:
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data, "ok"
        except Exception:
            pass
        return None, "corrupt"


def _read_jar_version_json(jar_path: str) -> Optional[str]:
    if not jar_path or not os.path.isfile(jar_path):
        return None
    try:
        with zipfile.ZipFile(jar_path, "r") as z:
            if "version.json" not in z.namelist():
                return None
            data = json.loads(z.read("version.json").decode("utf-8", "replace"))
            if not isinstance(data, dict):
                return None
            vid = str(data.get("id") or data.get("name") or "").strip()
            return vid or None
    except Exception:
        return None


def _read_pcl_setup_ini(vdir: str) -> dict[str, str]:
    ini_path = os.path.join(vdir, "PCL", "Setup.ini")
    if not os.path.isfile(ini_path):
        return {}
    out: dict[str, str] = {}
    try:
        with open(ini_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or ":" not in line:
                    continue
                k, v = line.split(":", 1)
                k = k.strip()
                v = v.strip()
                if k:
                    out[k] = v
    except OSError:
        return {}
    return out


def _read_mmc_pack(vdir: str) -> Optional[dict]:
    for cand in (os.path.join(vdir, "mmc-pack.json"),
                 os.path.join(os.path.dirname(vdir), "mmc-pack.json")):
        data, st = _read_json_file(cand)
        if st == "ok" and isinstance(data.get("components"), list):
            return data
    return None


def _read_hmcl_cfg(vdir: str) -> Optional[dict]:
    data, st = _read_json_file(os.path.join(vdir, "hmclversion.cfg"))
    return data if st == "ok" else None


def _parse_arg_value(args_list: list, flag: str) -> Optional[str]:
    for i, item in enumerate(args_list):
        if isinstance(item, str):
            if item == flag and i + 1 < len(args_list) and isinstance(args_list[i + 1], str):
                return args_list[i + 1].strip()
            if item.startswith(flag + "="):
                return item.split("=", 1)[1].strip()
    return None


def _inspect_doc_libraries(doc: dict) -> tuple[list[tuple[str, str, str]], bool]:
    """
    Parse structured Maven coordinates from `doc["libraries"]`.
    Returns `(loader_hits, has_unknown_loader)` where each hit is `(loader, version, detail)`.
    Explicitly distinguishes actual mod loaders from compatibility bridges & dependency libs.
    """
    hits: list[tuple[str, str, str]] = []
    unknown_loader = False
    libs = doc.get("libraries")
    if not isinstance(libs, list):
        return hits, unknown_loader

    for lib in libs:
        if not isinstance(lib, dict):
            continue
        raw_name = str(lib.get("name") or "").strip()
        if not raw_name or ":" not in raw_name:
            continue
        parts = raw_name.split(":")
        if len(parts) < 2:
            continue
        group = parts[0].strip().lower()
        artifact = parts[1].strip().lower()
        ver = parts[2].strip() if len(parts) >= 3 else ""

        # 1. Quilt loader (explicitly ignores quilted-fabric-api / fabric-loader-compat)
        if group == "org.quiltmc" and artifact == "quilt-loader":
            hits.append(("quilt", ver, raw_name))
            continue

        # 2. Fabric loader (strict exact group+artifact; ignores intermediary / sponge-mixin / compat shims)
        if group == "net.fabricmc" and artifact == "fabric-loader":
            hits.append(("fabric", ver, raw_name))
            continue

        # 3. NeoForge loader
        if group == "net.neoforged" and artifact == "neoforge":
            hits.append(("neoforge", ver, raw_name))
            continue
        if group == "net.neoforged.fancymodloader" and artifact in ("loader", "earlydisplay", "spi"):
            hits.append(("neoforge", "", raw_name))
            continue

        # 4. Forge loader (strictly forge/fmlloader; ignores shared eventbus/modlauncher libs)
        if group == "net.minecraftforge" and artifact in ("forge", "fmlloader"):
            hits.append(("forge", ver, raw_name))
            continue

        # 5. Detect third-party / unsupported loaders so we never misclassify them as Vanilla
        if (group in ("com.mumfrey", "org.dimdev", "net.ornithemc", "babric",
                      "com.cleanroommc", "optifine", "net.legacyfabric")
                or any(k in artifact for k in ("liteloader", "cleanroom", "nilloader", "ornithe"))):
            unknown_loader = True

    return hits, unknown_loader


def _inspect_doc_arguments(doc: dict) -> list[tuple[str, str, str]]:
    hits: list[tuple[str, str, str]] = []
    game_args: list = []
    args = doc.get("arguments")
    if isinstance(args, dict) and isinstance(args.get("game"), list):
        game_args = args["game"]
    elif isinstance(doc.get("minecraftArguments"), str):
        game_args = doc["minecraftArguments"].split()

    nf_ver = _parse_arg_value(game_args, "--fml.neoForgeVersion")
    if nf_ver:
        hits.append(("neoforge", nf_ver, "--fml.neoForgeVersion " + nf_ver))
    fg_ver = _parse_arg_value(game_args, "--fml.forgeVersion")
    if fg_ver:
        hits.append(("forge", fg_ver, "--fml.forgeVersion " + fg_ver))
    return hits


def _inspect_doc_patches(doc: dict) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]], bool]:
    """Parse HMCL/Prism/PCL merged `patches` list -> (mc_hits, loader_hits, unknown_loader)."""
    mc_hits: list[tuple[str, str]] = []
    loader_hits: list[tuple[str, str, str]] = []
    unknown_loader = False
    patches = doc.get("patches")
    if not isinstance(patches, list):
        return mc_hits, loader_hits, unknown_loader

    for p in patches:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "").strip().lower()
        pver = str(p.get("version") or "").strip()
        if pid in ("game", "net.minecraft", "minecraft") and pver:
            mc_hits.append((pver, "patches[%s]=%s" % (pid, pver)))
        elif pid in ("quilt", "org.quiltmc.quilt-loader"):
            loader_hits.append(("quilt", pver, "patches[%s]=%s" % (pid, pver)))
        elif pid in ("fabric", "net.fabricmc.fabric-loader"):
            loader_hits.append(("fabric", pver, "patches[%s]=%s" % (pid, pver)))
        elif pid in ("neoforge", "net.neoforged"):
            loader_hits.append(("neoforge", pver, "patches[%s]=%s" % (pid, pver)))
        elif pid in ("forge", "net.minecraftforge"):
            loader_hits.append(("forge", pver, "patches[%s]=%s" % (pid, pver)))
        elif pid and any(k in pid for k in _UNKNOWN_LOADER_KEYWORDS):
            unknown_loader = True
    return mc_hits, loader_hits, unknown_loader


def _inspect_main_class(main_class: str) -> tuple[Optional[str], bool, bool]:
    """Return `(loader_or_None, is_vanilla_main, is_unknown_loader_main)`."""
    mc = (main_class or "").strip()
    if not mc:
        return None, False, False
    if mc.startswith("org.quiltmc.loader."):
        return "quilt", False, False
    if mc.startswith("net.fabricmc.loader."):
        return "fabric", False, False
    if mc == "net.minecraftforge.bootstrap.ForgeBootstrap":
        return "forge", False, False
    if mc in _VANILLA_MAIN_CLASSES:
        return None, True, False
    if mc in _SHARED_FORGE_MAIN_CLASSES:
        # Shared by Forge / NeoForge / Tweaker; NOT vanilla
        return None, False, True
    # Any other custom mainClass is NOT vanilla
    return None, False, True


def inspect_client_instance(mc_root: str, version: str, *,
                            force_isolated: bool = False,
                            known_mc_ids=None) -> ClientProfile:
    """
    Unified multi-source structured client instance inspector.
    Combines version JSON, multi-level inheritsFrom chain (with cycle protection),
    clientVersion/patches/jar fields, associated game JAR `version.json`, supported
    launcher configs (PCL2 / MultiMC-Prism / HMCL), and low-trust name/id hints.
    """
    vdir = os.path.join(mc_root, "versions", version)
    game_dir, isolated = client_paths(mc_root, version, force_isolated=force_isolated)
    profile = ClientProfile(
        display_name=version,
        mc_root=mc_root,
        version_dir=vdir,
        game_dir=game_dir,
        isolated=isolated,
    )

    root_json_path = os.path.join(vdir, version + ".json")
    root_doc, root_st = _read_json_file(root_json_path)
    profile.json_missing = (root_st == "missing")
    profile.json_valid = (root_st == "ok")
    if root_st == "missing":
        profile.warnings.append("实例版本 JSON 缺失: %s" % root_json_path)
    elif root_st == "corrupt":
        profile.warnings.append("实例版本 JSON 损坏或格式非法: %s" % root_json_path)

    # 1. Follow multi-level inheritsFrom chain with cycle & depth protection
    chain_docs: list[tuple[str, dict]] = []
    has_broken_chain = False
    if root_doc is not None:
        chain_docs.append((version, root_doc))
        profile.inherit_chain.append(version)
        visited = {os.path.normcase(version)}
        cur_doc = root_doc
        for _depth in range(16):
            parent = cur_doc.get("inheritsFrom")
            if not isinstance(parent, str) or not parent.strip():
                break
            parent = parent.strip()
            p_key = os.path.normcase(parent)
            if p_key in visited:
                has_broken_chain = True
                profile.warnings.append("检测到版本 JSON 循环继承（%s -> %s），已中止追踪" % (profile.inherit_chain[-1], parent))
                break
            visited.add(p_key)
            profile.inherit_chain.append(parent)
            p_path = os.path.join(mc_root, "versions", parent, parent + ".json")
            p_doc, p_st = _read_json_file(p_path)
            if p_st != "ok" or p_doc is None:
                has_broken_chain = True
                profile.warnings.append("继承的父版本配置%s: %s" % (
                    "缺失" if p_st == "missing" else "损坏", parent))
                # If inheritsFrom directly names a clean standard MC version (e.g. "1.21.4"),
                # it is still a structural inheritsFrom declaration for MC version.
                if _is_clean_mc_version(parent, known_mc_ids):
                    profile.evidences.append(EvidenceItem(
                        field="mc_version", value=parent, source="inheritsFrom",
                        strength="strong", detail="inheritsFrom=%s（父 JSON 不在本地）" % parent,
                    ))
                break
            chain_docs.append((parent, p_doc))
            cur_doc = p_doc
        else:
            has_broken_chain = True
            profile.warnings.append("版本 JSON 继承层级过深（超过 16 层），已中止追踪")

    # 2. Collect strong & weak MC version evidences + loader evidences across chain & external files
    strong_mc: list[EvidenceItem] = []
    weak_mc: list[EvidenceItem] = []
    strong_loaders: list[EvidenceItem] = []  # field="loader", value=loader_id
    loader_versions: dict[str, list[tuple[int, str, str]]] = {}  # loader -> [(priority, ver, source)]
    unknown_loader_found = False

    def _add_strong_mc(val: str, source: str, detail: str = ""):
        val = (val or "").strip()
        if _is_clean_mc_version(val, known_mc_ids):
            ev = EvidenceItem("mc_version", val, source, "strong", detail)
            strong_mc.append(ev)
            profile.evidences.append(ev)

    def _add_strong_loader(ldr: str, ver: str, source: str, priority: int, detail: str = ""):
        ev = EvidenceItem("loader", ldr, source, "strong", detail)
        strong_loaders.append(ev)
        profile.evidences.append(ev)
        ver = (ver or "").strip()
        if ver:
            loader_versions.setdefault(ldr, []).append((priority, ver, source))
            profile.evidences.append(EvidenceItem("loader_version", ver, source, "strong", detail))

    # Any inheritsFrom evidence already appended above (when parent JSON missing)
    for ev in list(profile.evidences):
        if ev.field == "mc_version" and ev.strength == "strong":
            strong_mc.append(ev)

    effective_main_class = ""
    jar_candidates: list[str] = []

    for idx_doc, (doc_name, doc) in enumerate(chain_docs):
        if not effective_main_class and isinstance(doc.get("mainClass"), str) and doc["mainClass"].strip():
            effective_main_class = doc["mainClass"].strip()

        # Structured clientVersion (e.g., PCL2)
        cv = doc.get("clientVersion")
        if isinstance(cv, str) and cv.strip():
            _add_strong_mc(cv, "json.clientVersion", "%s.json clientVersion=%s" % (doc_name, cv))

        # Structured jar field
        jf = doc.get("jar")
        if isinstance(jf, str) and jf.strip():
            jf_clean = jf.strip()
            if _is_clean_mc_version(jf_clean, known_mc_ids):
                _add_strong_mc(jf_clean, "json.jar", "%s.json jar=%s" % (doc_name, jf_clean))
            jar_candidates.append(os.path.join(mc_root, "versions", jf_clean, jf_clean + ".jar"))
            jar_candidates.append(os.path.join(vdir, jf_clean + ".jar"))

        # Structured patches (HMCL / Prism / MultiMC merged JSON)
        p_mc, p_ldrs, p_unk = _inspect_doc_patches(doc)
        for mval, mdet in p_mc:
            _add_strong_mc(mval, "json.patches", mdet)
        for pldr, pver, pdet in p_ldrs:
            _add_strong_loader(pldr, pver, "json.patches", 20, pdet)
        if p_unk:
            unknown_loader_found = True

        # Structured libraries
        l_hits, l_unk = _inspect_doc_libraries(doc)
        for ldr, lver, ldet in l_hits:
            _add_strong_loader(ldr, lver, "json.libraries", 10, ldet)
        if l_unk:
            unknown_loader_found = True

        # Structured arguments (--fml.neoForgeVersion / --fml.forgeVersion)
        for ldr, aver, adet in _inspect_doc_arguments(doc):
            _add_strong_loader(ldr, aver, "json.arguments", 15, adet)

        # Parent root JSON in inheritsFrom chain -> its `id` is the inherited base MC version
        is_last = (idx_doc == len(chain_docs) - 1)
        if is_last and len(chain_docs) > 1 and not doc.get("inheritsFrom"):
            root_id = str(doc.get("id") or doc_name).strip()
            _add_strong_mc(root_id, "inheritsFrom", "继承链根版本 %s" % root_id)
        elif is_last and len(chain_docs) == 1 and not doc.get("inheritsFrom"):
            # Official standalone Mojang vanilla manifest has vanilla mainClass + release/snapshot type + clean id
            mc_cls = str(doc.get("mainClass") or "").strip()
            jtype = str(doc.get("type") or "").strip().lower()
            jid = str(doc.get("id") or "").strip()
            if (mc_cls in _VANILLA_MAIN_CLASSES
                    and jtype in ("release", "snapshot", "old_beta", "old_alpha")
                    and _is_clean_mc_version(jid, known_mc_ids)):
                _add_strong_mc(jid, "json.vanilla_manifest", "原版清单 id=%s (type=%s)" % (jid, jtype))

        jar_candidates.append(os.path.join(mc_root, "versions", doc_name, doc_name + ".jar"))

    # Effective mainClass check (child overrides parent)
    mc_ldr, is_vanilla_main, is_unknown_main = _inspect_main_class(effective_main_class)
    if mc_ldr:
        _add_strong_loader(mc_ldr, "", "json.mainClass", 30, "mainClass=%s" % effective_main_class)
    elif is_unknown_main:
        unknown_loader_found = True

    # 3. Associated game JAR internal `version.json`
    jar_candidates.insert(0, os.path.join(vdir, version + ".jar"))
    seen_jars: set[str] = set()
    for jp in jar_candidates:
        njp = os.path.normcase(os.path.abspath(jp))
        if njp in seen_jars:
            continue
        seen_jars.add(njp)
        jar_ver = _read_jar_version_json(jp)
        if jar_ver:
            _add_strong_mc(jar_ver, "jar.version.json", "%s!version.json id=%s" % (os.path.basename(jp), jar_ver))
            break

    # 4. Supported launcher instance configs (PCL2, MultiMC/Prism, HMCL)
    pcl_cfg = _read_pcl_setup_ini(vdir)
    if pcl_cfg:
        # PCL2 writes canonical Mojang ID in VersionVanillaName (e.g. "26.4") and .NET-padded
        # 3-part version in VersionVanilla (e.g. "26.4.0"); prefer VersionVanillaName when present.
        pcl_mc = (pcl_cfg.get("VersionVanillaName") or pcl_cfg.get("VersionVanilla") or "").strip()
        if pcl_mc:
            _add_strong_mc(pcl_mc, "pcl.setup_ini", "PCL/Setup.ini mc=%s" % pcl_mc)
        for key, ldr in (("VersionQuilt", "quilt"), ("VersionFabric", "fabric"),
                         ("VersionNeoForge", "neoforge"), ("VersionForge", "forge")):
            val = pcl_cfg.get(key, "").strip()
            if val and val.lower() not in ("false", "none", "0"):
                _add_strong_loader(ldr, val, "pcl.setup_ini", 40, "PCL/Setup.ini %s=%s" % (key, val))
        if (pcl_cfg.get("VersionLiteLoader", "").lower() == "true"
                or (pcl_cfg.get("VersionOptiFine", "").strip()
                    and pcl_cfg.get("VersionOptiFine", "").strip().lower() != "false")):
            unknown_loader_found = True

    mmc_pack = _read_mmc_pack(vdir)
    if mmc_pack:
        for comp in mmc_pack.get("components") or []:
            if not isinstance(comp, dict):
                continue
            uid = str(comp.get("uid") or "").strip().lower()
            cver = str(comp.get("version") or "").strip()
            if uid == "net.minecraft" and cver:
                _add_strong_mc(cver, "mmc_pack", "mmc-pack.json net.minecraft=%s" % cver)
            elif uid == "org.quiltmc.quilt-loader":
                _add_strong_loader("quilt", cver, "mmc_pack", 35, "mmc-pack.json %s=%s" % (uid, cver))
            elif uid == "net.fabricmc.fabric-loader":
                _add_strong_loader("fabric", cver, "mmc_pack", 35, "mmc-pack.json %s=%s" % (uid, cver))
            elif uid == "net.neoforged":
                _add_strong_loader("neoforge", cver, "mmc_pack", 35, "mmc-pack.json %s=%s" % (uid, cver))
            elif uid == "net.minecraftforge":
                _add_strong_loader("forge", cver, "mmc_pack", 35, "mmc-pack.json %s=%s" % (uid, cver))

    hmcl_cfg = _read_hmcl_cfg(vdir)
    if hmcl_cfg:
        gv = str(hmcl_cfg.get("gameVersion") or "").strip()
        if gv:
            _add_strong_mc(gv, "hmclversion_cfg", "hmclversion.cfg gameVersion=%s" % gv)

    # 5. Low-trust auxiliary hints: JSON `id` & directory name (NEVER alone sufficient for CONFIRMED!)
    if root_doc and isinstance(root_doc.get("id"), str) and root_doc["id"].strip():
        id_hint = _extract_mc_hint(root_doc["id"], known_mc_ids)
        if id_hint:
            ev = EvidenceItem("mc_version", id_hint, "json.id", "weak", "JSON id=%s" % root_doc["id"])
            weak_mc.append(ev)
            profile.evidences.append(ev)
    dir_hint = _extract_mc_hint(version, known_mc_ids)
    if dir_hint:
        ev = EvidenceItem("mc_version", dir_hint, "dir_name", "weak", "目录名=%s" % version)
        weak_mc.append(ev)
        profile.evidences.append(ev)
    if weak_mc:
        profile.mc_hint = weak_mc[0].value

    # 6. Resolve MC version status (CONFIRMED vs CONFLICT vs UNKNOWN)
    # Normalize trailing ".0" on 3-part numeric releases (e.g. "26.4.0" == "26.4", "1.20.0" == "1.20")
    # so .NET-padded launcher configs never cause false conflicts with Mojang IDs.
    def _mc_canon_key(v: str) -> str:
        m0 = re.match(r"^(\d+\.\d+)\.0$", v.strip())
        return m0.group(1) if m0 else v.strip().lower()

    distinct_strong_mc: dict[str, list[EvidenceItem]] = {}
    for ev in strong_mc:
        distinct_strong_mc.setdefault(_mc_canon_key(ev.value), []).append(ev)

    if len(distinct_strong_mc) >= 2:
        profile.mc_status = FieldStatus.CONFLICT
        profile.mc_version = None
        detail_str = " vs ".join(
            "%s (%s)" % (evs[0].value, ",".join(sorted({e.source for e in evs})))
            for _k, evs in sorted(distinct_strong_mc.items())
        )
        msg = "Minecraft 版本可靠证据冲突：%s" % detail_str
        profile.conflicts.append(msg)
        profile.warnings.append(msg)
        profile.mc_source = "冲突: " + detail_str
    elif len(distinct_strong_mc) == 1:
        _k, evs = next(iter(distinct_strong_mc.items()))
        # Prefer Mojang canonical form (prefer jar.version.json / json.clientVersion / shorter X.Y over X.Y.0)
        _src_prio = {"jar.version.json": 0, "json.clientVersion": 1, "inheritsFrom": 2,
                     "json.vanilla_manifest": 3, "json.patches": 4, "json.jar": 5,
                     "mmc_pack": 6, "hmclversion_cfg": 7, "pcl.setup_ini": 8}
        best_ev = min(evs, key=lambda e: (_src_prio.get(e.source, 9), len(e.value)))
        val = best_ev.value
        srcs = [e.source for e in evs]
        profile.mc_status = FieldStatus.CONFIRMED
        profile.mc_version = val
        profile.mc_source = "、".join(sorted(set(srcs)))
        # Warn if weak hints (directory name / JSON id) disagree with confirmed MC version
        weak_disagrees = sorted({ev.value for ev in weak_mc if _mc_canon_key(ev.value) != _mc_canon_key(val)})
        if weak_disagrees:
            profile.warnings.append(
                "实例名称/JSON id 包含版本号 %s，与可靠元数据识别的 %s（来源：%s）不一致，已采用可靠元数据"
                % ("、".join(weak_disagrees), val, profile.mc_source)
            )
    else:
        profile.mc_status = FieldStatus.UNKNOWN
        profile.mc_version = None
        if weak_mc:
            profile.mc_source = "仅弱线索（%s=%s），未能可靠确认" % (weak_mc[0].source, weak_mc[0].value)
            profile.warnings.append(
                "缺少可靠 Minecraft 版本元数据（仅从 %s 推测可能为 %s），需人工确认目标版本"
                % (weak_mc[0].source, weak_mc[0].value)
            )
        else:
            profile.mc_source = "未找到版本元数据"
            profile.warnings.append("未能从实例配置中识别 Minecraft 版本，需人工指定")

    # 7. Resolve Loader status (CONFIRMED vs CONFLICT vs VANILLA vs UNKNOWN)
    distinct_strong_loaders: dict[str, list[str]] = {}
    for ev in strong_loaders:
        distinct_strong_loaders.setdefault(ev.value, []).append(ev.source)

    if len(distinct_strong_loaders) >= 2:
        profile.loader_status = FieldStatus.CONFLICT
        profile.loader = None
        detail_str = " vs ".join("%s (%s)" % (LOADER_LABEL.get(k, k), ",".join(sorted(set(srcs))))
                                 for k, srcs in sorted(distinct_strong_loaders.items()))
        msg = "模组加载器可靠证据冲突：%s" % detail_str
        profile.conflicts.append(msg)
        profile.warnings.append(msg)
        profile.loader_source = "冲突: " + detail_str
    elif len(distinct_strong_loaders) == 1:
        ldr, srcs = next(iter(distinct_strong_loaders.items()))
        profile.loader_status = FieldStatus.CONFIRMED
        profile.loader = ldr
        profile.loader_source = "、".join(sorted(set(srcs)))
        ver_cands = sorted(loader_versions.get(ldr) or [], key=lambda x: x[0])
        if ver_cands:
            profile.loader_version = ver_cands[0][1]
        # Warn if directory name hints a different loader
        name_ldr = _extract_loader_name_hint(version)
        if name_ldr and name_ldr != ldr:
            profile.warnings.append(
                "实例名称包含加载器字样 %s，与可靠元数据识别的 %s（来源：%s）不一致，已采用可靠元数据"
                % (LOADER_LABEL.get(name_ldr, name_ldr), LOADER_LABEL.get(ldr, ldr), profile.loader_source)
            )
    else:
        # Distinguish confirmed pure Vanilla vs unknown / unsupported loader!
        if (profile.json_valid
                and not has_broken_chain
                and not unknown_loader_found
                and is_vanilla_main
                and profile.mc_status == FieldStatus.CONFIRMED):
            profile.loader_status = FieldStatus.VANILLA
            profile.loader = None
            profile.loader_source = "json.mainClass (%s) + 无加载器库" % effective_main_class
        else:
            profile.loader_status = FieldStatus.UNKNOWN
            profile.loader = None
            if unknown_loader_found:
                profile.loader_source = "检测到未支持/未知加载器或自定义启动类 (%s)" % (effective_main_class or "libraries")
                profile.warnings.append(
                    "检测到未知或暂不支持的模组加载器/启动入口（%s），未将其判定为纯原版，请人工核实"
                    % (effective_main_class or "libraries")
                )
            elif has_broken_chain:
                profile.loader_source = "继承链不完整，无法可靠确认加载器"
            elif profile.json_missing or not profile.json_valid:
                profile.loader_source = "实例 JSON 缺失或损坏，无法识别加载器"
            else:
                profile.loader_source = "缺少足够加载器元数据"
                profile.warnings.append("未能可靠识别模组加载器（不判定为纯原版），需人工指定")

    return profile


def _normalize_mc_input(s: Optional[str], known_mc_ids=None) -> str:
    s = (s or "").strip()
    if not s:
        return ""
    if _is_clean_mc_version(s, known_mc_ids):
        return s
    head = s.split("-")[0].strip()
    return head if _is_clean_mc_version(head, known_mc_ids) else s


def resolve_target_environment(
    target_root: str,
    target_version: Optional[str],
    *,
    user_mc: Optional[str] = None,
    user_loader: Optional[str] = None,
    is_server: bool = False,
    force_isolated: bool = False,
    known_mc_ids=None,
) -> TargetEnvironment:
    """
    Unified target configuration resolver & consistency validator shared by GUI, CLI, and core migrator.
    - Existing client instance: confirmed fields are binding (mismatch raises TargetConfigError);
      pure vanilla or conflicting reliable evidence blocks migration; unknown fields accept user input.
    - Blank directory / shared non-isolated root / server: accepts user MC version & loader with
      explicit mode semantics and consistency warnings.
    """
    norm_user_mc = _normalize_mc_input(user_mc, known_mc_ids)
    norm_user_loader = (user_loader or "").strip().lower() if user_loader else ""
    if norm_user_loader and norm_user_loader not in LOADERS:
        raise TargetConfigError("不支持的目标加载器: %s" % user_loader)

    # Mode 1: Server directory
    if is_server or (not target_version and is_server_root(target_root)):
        if not norm_user_mc or not re.match(r"^\d+\.\d+|^\d{2}w\d{2}[a-z]$", norm_user_mc, re.I):
            raise TargetConfigError("服务端迁移必须提供有效的目标 MC 版本（当前：%s）" % (user_mc or "空"))
        if not norm_user_loader:
            raise TargetConfigError("服务端迁移必须指定目标加载器")
        warnings: list[str] = []
        sniffed = sniff_server_loader(target_root)
        if sniffed and sniffed != norm_user_loader:
            warnings.append(
                "目标服务端现有 mods 嗅探到的加载器为 %s，与指定的 %s 不一致，请确认是否正在更换服务端核心"
                % (LOADER_LABEL.get(sniffed, sniffed), LOADER_LABEL.get(norm_user_loader, norm_user_loader))
            )
        return TargetEnvironment(
            mode=TargetMode.SERVER_DIR,
            target_root=target_root,
            target_version=None,
            game_dir=target_root,
            mods_dir=os.path.join(target_root, "mods"),
            isolated=False,
            mc_version=norm_user_mc,
            mc_origin="user",
            mc_source="用户指定（服务端无客户端版本清单）",
            loader=norm_user_loader,
            loader_version=None,
            loader_origin="user",
            loader_source="用户指定" + (("（现有 mods 嗅探为 %s）" % LOADER_LABEL[sniffed]) if sniffed else ""),
            profile=None,
            warnings=warnings,
        )

    # Mode 2: Existing client instance (`target_version` selected)
    if target_version:
        profile = inspect_client_instance(
            target_root, target_version,
            force_isolated=force_isolated,
            known_mc_ids=known_mc_ids,
        )
        if profile.has_conflict:
            raise TargetConfigError(
                "目标客户端实例「%s」的可靠元数据存在冲突，已阻止迁移：%s"
                % (target_version, "；".join(profile.conflicts))
            )
        if profile.is_vanilla:
            raise TargetConfigError(
                "目标客户端实例「%s」已确认为纯原版 Minecraft %s（未安装任何模组加载器），禁止直接迁移模组。"
                "请先在启动器中为该实例安装 Fabric/NeoForge/Forge/Quilt 加载器，或改用空白目录下载模式。"
                % (target_version, profile.mc_version or "")
            )

        # Validate / bind MC version
        if profile.mc_confirmed:
            if norm_user_mc and norm_user_mc != profile.mc_version:
                raise TargetConfigError(
                    "目标配置冲突：实例「%s」已可靠识别为 Minecraft %s（来源：%s），与指定的目标版本 %s 不一致。"
                    "MCModMigrator 不修改游戏本体，禁止将不匹配版本的模组写入该实例。"
                    % (target_version, profile.mc_version, profile.mc_source, norm_user_mc)
                )
            eff_mc = profile.mc_version
            mc_origin = "auto"
            mc_source = profile.mc_source
        else:
            if not norm_user_mc or not re.match(r"^\d+\.\d+|^\d{2}w\d{2}[a-z]$", norm_user_mc, re.I):
                raise TargetConfigError(
                    "目标实例「%s」未能可靠识别 Minecraft 版本，请手动补充有效的目标 MC 版本" % target_version
                )
            eff_mc = norm_user_mc
            mc_origin = "user"
            mc_source = "用户手动补充（%s）" % (profile.mc_source or "实例版本未知")

        # Validate / bind Loader
        if profile.loader_confirmed:
            if norm_user_loader and norm_user_loader != profile.loader:
                raise TargetConfigError(
                    "目标配置冲突：实例「%s」已可靠识别为 %s（来源：%s），与指定的加载器 %s 不一致。"
                    "MCModMigrator 不安装或更换加载器，禁止将不匹配加载器的模组写入该实例。"
                    % (target_version, profile.loader_display(), profile.loader_source,
                       LOADER_LABEL.get(norm_user_loader, norm_user_loader))
                )
            eff_loader = profile.loader
            eff_loader_ver = profile.loader_version
            loader_origin = "auto"
            loader_source = profile.loader_source
        else:
            if not norm_user_loader:
                raise TargetConfigError(
                    "目标实例「%s」未能可靠识别模组加载器，请手动补充目标加载器" % target_version
                )
            eff_loader = norm_user_loader
            eff_loader_ver = None
            loader_origin = "user"
            loader_source = "用户手动补充（%s）" % (profile.loader_source or "实例加载器未知")

        warnings = list(profile.warnings)
        if not profile.isolated:
            warnings.append(
                "注意：实例「%s」未启用版本隔离，模组将写入根目录共享的 mods/（%s），可能影响同根目录下其他非隔离实例"
                % (target_version, os.path.join(profile.game_dir, "mods"))
            )
        return TargetEnvironment(
            mode=TargetMode.CLIENT_INSTANCE,
            target_root=target_root,
            target_version=target_version,
            game_dir=profile.game_dir,
            mods_dir=os.path.join(profile.game_dir, "mods"),
            isolated=profile.isolated,
            mc_version=eff_mc,
            mc_origin=mc_origin,
            mc_source=mc_source,
            loader=eff_loader,
            loader_version=eff_loader_ver,
            loader_origin=loader_origin,
            loader_source=loader_source,
            profile=profile,
            warnings=warnings,
        )

    # Mode 3: Blank/custom download dir OR shared non-isolated .minecraft root (`target_version` is None)
    if not norm_user_mc or not re.match(r"^\d+\.\d+|^\d{2}w\d{2}[a-z]$", norm_user_mc, re.I):
        raise TargetConfigError("空白目录/非版本隔离模式必须手动指定有效的目标 MC 版本（当前：%s）" % (user_mc or "空"))
    if not norm_user_loader:
        raise TargetConfigError("空白目录/非版本隔离模式必须手动指定目标加载器")

    existing_clients = list_clients(target_root) if os.path.isdir(target_root) else []
    warnings = []
    if existing_clients:
        mode = TargetMode.SHARED_ROOT
        warnings.append(
            "注意：当前为非版本隔离模式，模组将写入共享目录 %s；该根目录包含 %d 个客户端版本，本配置不代表所有实例的唯一运行环境"
            % (os.path.join(target_root, "mods"), len(existing_clients))
        )
    else:
        mode = TargetMode.EMPTY_DIR

    return TargetEnvironment(
        mode=mode,
        target_root=target_root,
        target_version=None,
        game_dir=target_root,
        mods_dir=os.path.join(target_root, "mods"),
        isolated=False,
        mc_version=norm_user_mc,
        mc_origin="user",
        mc_source="用户手动指定（%s）" % ("空白目录下载模式" if mode == TargetMode.EMPTY_DIR else "非版本隔离共享目录"),
        loader=norm_user_loader,
        loader_version=None,
        loader_origin="user",
        loader_source="用户手动指定（%s）" % ("空白目录下载模式" if mode == TargetMode.EMPTY_DIR else "非版本隔离共享目录"),
        profile=None,
        warnings=warnings,
    )


def list_client_profiles(mc_root: str, *, known_mc_ids=None) -> list[ClientProfile]:
    """Return structured ClientProfile objects for all instances under `<mc_root>/versions`."""
    out: list[ClientProfile] = []
    vdir = os.path.join(mc_root, "versions")
    if os.path.isdir(vdir):
        for name in sorted(os.listdir(vdir)):
            if os.path.isdir(os.path.join(vdir, name)):
                out.append(inspect_client_instance(mc_root, name, known_mc_ids=known_mc_ids))
    return out


def list_clients(mc_root):
    """Backward-compatible wrapper returning `(version_name, loader_or_None)` pairs."""
    return [(p.display_name, p.loader if p.loader_confirmed else None)
            for p in list_client_profiles(mc_root)]


def detect_loader(mc_root, version):
    """Backward-compatible wrapper using structured `inspect_client_instance()`."""
    p = inspect_client_instance(mc_root, version)
    return p.loader if p.loader_confirmed else None


def client_paths(mc_root, version, force_isolated=False):
    vroot = os.path.join(mc_root, "versions", version)
    isolated = force_isolated or any(
        os.path.exists(os.path.join(vroot, x))
        for x in ("mods", "config", "saves", "options.txt")
    )
    return (vroot if isolated else mc_root), isolated


def resolve_version_dir(path):
    if not os.path.isdir(path):
        return None
    path = path.rstrip("\\/")
    name = os.path.basename(path)
    parent = os.path.dirname(path)
    if os.path.basename(parent).lower() != "versions":
        return None
    if not (os.path.exists(os.path.join(path, name + ".json"))
            or any(os.path.exists(os.path.join(path, x))
                   for x in ("mods", "config", "saves", "options.txt"))):
        return None
    return os.path.dirname(parent), name


def is_server_root(path):
    if not os.path.isdir(path):
        return False
    return (os.path.exists(os.path.join(path, "server.properties"))
            or os.path.exists(os.path.join(path, "eula.txt"))
            or (os.path.isdir(os.path.join(path, "world"))
                and os.path.isdir(os.path.join(path, "mods"))))


_SNIFF_CACHE = {}


def sniff_server_loader(root):
    key = os.path.normcase(os.path.realpath(root)) if root else ""
    if key in _SNIFF_CACHE:
        return _SNIFF_CACHE[key]
    result = None
    mdir = os.path.join(root, "mods")
    if os.path.isdir(mdir):
        kind_to_loader = {"fabric": "fabric", "quilt": "quilt",
                          "forge": "forge", "neoforge": "neoforge"}
        try:
            jars = [f for f in sorted(os.listdir(mdir)) if f.lower().endswith(".jar")][:50]
        except OSError:
            jars = []
        for f in jars:
            meta = parse_mod_jar(os.path.join(mdir, f))
            if meta and meta.get("kind") in kind_to_loader:
                result = kind_to_loader[meta["kind"]]
                break
    _SNIFF_CACHE[key] = result
    return result
