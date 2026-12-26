import difflib
import os
import re
import tempfile
import time

import requests

from .cancellation import OperationCancelled, get_active_token
from .core import PlatformRateLimiter, USER_AGENT, effective_proxies, redact_secrets
from .file_safety import install_file_atomic, is_same_dir, validate_download_filename
from .mod_parser import parse_mod_jar

CF_API = "https://api.curseforge.com/v1"
CF_GAME_ID = 432
CF_MOD_CLASS = 6
CF_LOADER_IDS = {"forge": 1, "fabric": 4, "quilt": 5, "neoforge": 6}
CF_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                 "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36")

_SESSION = requests.Session()
_logger = None


CF_API_KEY = os.environ.get("CURSEFORGE_API_KEY") or \
    "$2a$10$TK3CR9laZ1oUb51B1rXZJ.UQ.bLHZGEZ8Y86nbMacMf1rorvdkBWG"


_CF_LIMITER = PlatformRateLimiter("CurseForge")


def configure_cf(log=None):
    global _logger
    _logger = log


def _parse_cf_retry_after(response):
    raw = (getattr(response, "headers", None) or {}).get("Retry-After")
    if not raw:
        return 5
    try:
        return max(1, min(int(float(str(raw).strip())), 60))
    except ValueError:
        return 5


def _cf_request(method, path, params=None, payload=None, raise_unavailable=False, cancel_token=None):
    from .query_models import ProviderUnavailableError
    token = cancel_token if cancel_token is not None else get_active_token()
    if token is not None:
        token.raise_if_cancelled()
    if not CF_API_KEY:
        if raise_unavailable:
            raise ProviderUnavailableError(
                "curseforge", "未配置 CurseForge API Key", circuit_break=True)
        return None
    last_429 = False
    last_err = None
    for attempt in range(3):
        if token is not None:
            token.raise_if_cancelled()
        _CF_LIMITER.wait_if_needed(cancel_token=token)
        try:
            if method == "POST":
                r = _SESSION.post(CF_API + "/" + path, json=payload,
                                  headers={"x-api-key": CF_API_KEY, "User-Agent": USER_AGENT},
                                  timeout=(8, 15), proxies=effective_proxies())
            else:
                r = _SESSION.get(CF_API + "/" + path, params=params,
                                 headers={"x-api-key": CF_API_KEY, "User-Agent": USER_AGENT},
                                 timeout=(8, 15), proxies=effective_proxies())
            if r.status_code == 404:
                return None
            if r.status_code == 403:
                if _logger:
                    _logger.warn("CurseForge API Key 无效或已被禁用，请检查设置或环境变量 CURSEFORGE_API_KEY")
                if raise_unavailable:
                    raise ProviderUnavailableError(
                        "curseforge", "CurseForge API Key 无效或被拒绝 (HTTP 403)", circuit_break=True)
                return None
            if r.status_code == 429:
                last_429 = True
                _CF_LIMITER.on_rate_limited(
                    _parse_cf_retry_after(r), default_sec=5.0,
                    logger=_logger, cancel_token=token,
                )
                continue
            r.raise_for_status()
            try:
                data = r.json()
            except ValueError as je:
                if raise_unavailable:
                    raise ProviderUnavailableError(
                        "curseforge", "CurseForge API 返回非法 JSON: %s" % je) from je
                return None
            if data is not None and not isinstance(data, dict):
                if raise_unavailable:
                    raise ProviderUnavailableError(
                        "curseforge", "CurseForge API 返回非字典 JSON: %s" % type(data).__name__)
                return None
            return data
        except OperationCancelled:
            raise
        except requests.RequestException as e:
            if token is not None:
                token.raise_if_cancelled()
            last_err = redact_secrets(e, [CF_API_KEY])
            if attempt == 2:
                if raise_unavailable:
                    raise ProviderUnavailableError(
                        "curseforge", "CurseForge 网络请求失败: %s" % last_err)
                return None
            backoff = 1.5 * (attempt + 1)
            if token is not None:
                token.wait_or_raise(backoff)
            else:
                time.sleep(backoff)
    if raise_unavailable:
        if last_429:
            raise ProviderUnavailableError("curseforge", "CurseForge API 持续触发限速 (HTTP 429)")
        if last_err is not None:
            raise ProviderUnavailableError("curseforge", "CurseForge 网络请求失败: %s" % last_err)
    return None


def cf_get(path, params=None):
    return _cf_request("GET", path, params=params, raise_unavailable=False)


def cf_post(path, payload):
    return _cf_request("POST", path, payload=payload, raise_unavailable=False)


def cf_search(query, mc_version=None, loader=None, limit=10):
    params = {"gameId": CF_GAME_ID, "classId": CF_MOD_CLASS,
              "searchFilter": query, "pageSize": min(limit, 50),
              "sortField": 6, "sortOrder": "desc"}
    if mc_version:
        params["gameVersion"] = mc_version
    if loader and loader in CF_LOADER_IDS:
        params["modLoaderType"] = CF_LOADER_IDS[loader]
    data = cf_get("mods/search", params)
    return (data or {}).get("data") or []


def cf_files(mod_id, mc_version=None, loader=None, limit=50):
    params = {"pageSize": min(limit, 50)}
    if mc_version:
        params["gameVersion"] = mc_version
    if loader and loader in CF_LOADER_IDS:
        params["modLoaderType"] = CF_LOADER_IDS[loader]
    data = cf_get("mods/%s/files" % mod_id, params)
    return (data or {}).get("data") or []


def cf_project(mod_id):
    data = cf_get("mods/%s" % mod_id)
    return (data or {}).get("data") or None


def _cf_download_file(cf_file, dest_dir):
    from urllib.parse import quote
    from .modrinth import mr_download_file
    raw_fname = cf_file.get("fileName")
    fname = str(raw_fname) if raw_fname is not None and str(raw_fname) != "" else "mod.jar"
    safe_name, err = validate_download_filename(fname)
    if err:
        return None, err
    fid = int(cf_file.get("id") or 0)
    url = cf_file.get("downloadUrl") or ("https://edge.forgecdn.net/files/%d/%d/%s"
                                         % (fid // 1000, fid % 1000,
                                            quote(safe_name, safe="")))
    return mr_download_file({"files": [{"filename": safe_name, "url": url}]}, dest_dir,
                            ua=CF_BROWSER_UA)


def _murmur2_32(data, seed=1):
    m = 0x5BD1E995
    r = 24
    h = (seed ^ len(data)) & 0xFFFFFFFF
    i, n = 0, len(data)
    while n >= 4:
        k = data[i] | (data[i + 1] << 8) | (data[i + 2] << 16) | (data[i + 3] << 24)
        k = (k * m) & 0xFFFFFFFF
        k ^= k >> r
        k = (k * m) & 0xFFFFFFFF
        h = (h * m) & 0xFFFFFFFF
        h ^= k
        i += 4
        n -= 4
    if n == 3:
        h ^= data[i + 2] << 16
    if n >= 2:
        h ^= data[i + 1] << 8
    if n >= 1:
        h ^= data[i]
        h = (h * m) & 0xFFFFFFFF
    h ^= h >> 13
    h = (h * m) & 0xFFFFFFFF
    h ^= h >> 15
    return h & 0xFFFFFFFF


_CF_WS_STRIP = b"\x09\x0a\x0d\x20"


def cf_fingerprint(jpath):
    buf = bytearray()
    with open(jpath, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            buf.extend(chunk.translate(None, _CF_WS_STRIP))
    return _murmur2_32(bytes(buf), 1)


def cf_fingerprint_match(jpath):
    try:
        fp = cf_fingerprint(jpath)
        data = cf_post("fingerprints/%d" % CF_GAME_ID, {"fingerprints": [fp]})
        if not data:
            return None
        for m in ((data.get("data") or {}).get("exactMatches") or []):
            f = m.get("file") or {}
            if f.get("modId"):
                return f["modId"], f.get("id"), f
    except Exception:
        pass
    return None


def _norm(s):
    return re.sub(r"[^a-z0-9]+", "", str(s).lower())


def _cf_score(meta, hit):
    mid = _norm(meta.get("id") or "")
    mname = _norm(meta.get("name") or "")
    slug = _norm(hit.get("slug") or "")
    title = _norm(hit.get("name") or "")
    if mid and (mid == slug or mid == title):
        return 1.0
    if mname and (mname == slug or mname == title):
        return 0.95
    scores = []
    if mname and title:
        scores.append(difflib.SequenceMatcher(None, mname, title).ratio())
    if mid and title:
        scores.append(difflib.SequenceMatcher(None, mid, title).ratio())
    return max(scores) if scores else 0.0


_CF_LOADER_TAG_MAP = {
    "fabric": "fabric",
    "forge": "forge",
    "quilt": "quilt",
    "neoforge": "neoforge",
}
_CF_MC_VER_RE = re.compile(r"^(?:\d+\.\d+(?:\.\d+)?(?:-(?:pre|rc|snapshot-)\d*)?|\d{2}w\d{2}[a-z]+)$", re.IGNORECASE)


def parse_cf_game_versions(game_versions):
    """Split CurseForge gameVersions tags into (mc_versions, loaders)."""
    mc_vers = []
    loaders = []
    for raw in game_versions or []:
        s = str(raw or "").strip()
        if not s:
            continue
        low = s.lower()
        if low in _CF_LOADER_TAG_MAP:
            ldr = _CF_LOADER_TAG_MAP[low]
            if ldr not in loaders:
                loaders.append(ldr)
        elif _CF_MC_VER_RE.match(s):
            if s not in mc_vers:
                mc_vers.append(s)
    return mc_vers, loaders


def _cf_file_ok(g, mc):
    from .modrinth import ver_compatible
    return g == mc or ver_compatible(g, mc)


def _pick_cf_file(files, mc_version, loader=None):
    from .compat import combine_compat, loader_compat, mc_version_compat
    from .query_models import CompatStatus
    exact = []
    relaxed = []
    for f in files or []:
        if not f.get("isAvailable", True):
            continue
        mc_vers, ldrs = parse_cf_game_versions(f.get("gameVersions") or [])
        m_st, _ = mc_version_compat(mc_vers, mc_version)
        if m_st not in (CompatStatus.COMPATIBLE_EXACT, CompatStatus.COMPATIBLE_RELAXED):
            continue
        if loader:
            if ldrs:
                l_st, _ = loader_compat(ldrs, loader)
                if l_st == CompatStatus.INCOMPATIBLE:
                    continue
                st = combine_compat(m_st, l_st)
            else:
                # Loader tag absent in mock/legacy gameVersions: allow only if loader wasn't contradicted
                st = m_st
        else:
            st = m_st
        if st == CompatStatus.COMPATIBLE_EXACT:
            exact.append(f)
        elif st == CompatStatus.COMPATIBLE_RELAXED:
            relaxed.append(f)
    cands = exact or relaxed
    if not cands:
        return None
    rel = [f for f in cands if f.get("releaseType") == 1]
    pool = rel or cands
    return max(pool, key=lambda f: f.get("fileDate") or "")


def _cf_accept(mid, cf_file, mc_version, compare_dir, note, loader=None):
    from .compat import verify_jar_compatibility
    from .query_models import CompatStatus
    raw_fname = cf_file.get("fileName")
    fname = str(raw_fname) if raw_fname is not None and str(raw_fname) != "" else "mod.jar"
    safe_name, err = validate_download_filename(fname)
    if err:
        return None
    mc_vers, ldrs = parse_cf_game_versions(cf_file.get("gameVersions") or [])
    with tempfile.TemporaryDirectory(prefix="mcmm_cf_") as cand_dir:
        dest, dl_err = _cf_download_file(cf_file, cand_dir)
        if not dest:
            return None
        st, _c_note, cm = verify_jar_compatibility(
            dest, mc_version, loader,
            declared_versions=mc_vers,
            declared_loaders=ldrs,
            parse_jar=parse_mod_jar,
        )
        if not cm or st == CompatStatus.INCOMPATIBLE:
            return None
        if is_same_dir(os.path.dirname(dest), compare_dir):
            final = dest
        else:
            final, install_err = install_file_atomic(dest, compare_dir, safe_name)
            if not final:
                return None
    return ("cf:%s" % mid, safe_name, note, final)


def resolve_via_curseforge(meta, mc_version, loader, compare_dir, jar_path=None):
    from .core import ASK_CONF
    if not compare_dir:
        return None
    if jar_path:
        fm = cf_fingerprint_match(jar_path)
        if fm:
            mid, _fid, _f = fm
            files = cf_files(mid, mc_version, loader)
            unfiltered = False
            if not files:
                files = cf_files(mid)
                unfiltered = True
            f = _pick_cf_file(files, mc_version, loader=loader if (unfiltered or loader) else None)
            if f:
                res = _cf_accept(mid, f, mc_version, compare_dir,
                                 "通过 CurseForge 指纹精确匹配（项目 %s，文件 %s）"
                                 % (mid, f.get("fileName")),
                                 loader=loader)
                if res:
                    return res
    query = (meta.get("name") or meta.get("id") or "").strip()
    if not query:
        return None
    try:
        hits = cf_search(query, mc_version, loader)
        if not hits:
            hits = cf_search(query)
    except Exception:
        return None
    if not hits:
        return None
    best, best_s = None, 0.0
    for h in hits:
        s = _cf_score(meta, h)
        if s > best_s:
            best_s, best = s, h
    if best is None or best_s < ASK_CONF:
        return None
    mid = best.get("id")
    if not mid:
        return None
    files = cf_files(mid, mc_version, loader)
    if not files:
        files = cf_files(mid)
    f = _pick_cf_file(files, mc_version, loader=loader)
    if not f:
        return None
    return _cf_accept(mid, f, mc_version, compare_dir,
                      "通过 CurseForge 搜索定位（项目 %s，文件 %s）"
                      % (best.get("name"), f.get("fileName")),
                      loader=loader)


_ORIG_CF_GET = cf_get
_ORIG_CF_POST = cf_post
_ORIG_CF_SEARCH = cf_search
_ORIG_CF_FILES = cf_files
_ORIG_CF_PROJECT = cf_project
