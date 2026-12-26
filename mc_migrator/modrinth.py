import base64
import difflib
import json
import os
import re
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, unquote

import requests

from .cancellation import OperationCancelled, get_active_token
from .core import (ASK_CONF, USER_AGENT, LOADER_LABEL, PlatformRateLimiter,
                   effective_proxies, human_size, redact_secrets)
from .curseforge import resolve_via_curseforge
from .file_safety import (filename_from_url, install_file_atomic, is_same_dir,
                          resolve_safe_dest_path, validate_download_filename)
from .graph import version_satisfies
from .mod_parser import is_wrapper_meta, parse_mod_jar, sha1_of, wrapper_base_id
from .versions import mc_release_date

API_BASE = "https://api.modrinth.com/v2"
GH_API = "https://api.github.com"
_SESSION = requests.Session()

_RATE_LOCK = threading.Lock()
_RATE_UNTIL = 0.0
_API_LIMITER = PlatformRateLimiter("Modrinth")
_CDN_LIMITER = PlatformRateLimiter("Modrinth CDN")
_rate_logger = None


def configure_http(log=None):
    global _rate_logger
    _rate_logger = log


def parse_retry_after(value):
    if not value:
        return 0
    try:
        n = int(float(str(value).strip()))
        return max(1, min(n, 60))
    except ValueError:
        return 5


def _throttle_wait(response, cancel_token=None, *, limiter=None):
    global _RATE_UNTIL
    token = cancel_token if cancel_token is not None else get_active_token()
    lim = limiter if limiter is not None else _API_LIMITER
    retry_after = parse_retry_after(response.headers.get("Retry-After"))
    ext = _RATE_UNTIL if lim is _API_LIMITER else 0.0
    if lim is _API_LIMITER and _RATE_UNTIL <= 0.0:
        # Respect tests that reset `_RATE_UNTIL = 0.0` directly
        lim.reset()
    new_until = lim.on_rate_limited(
        retry_after, default_sec=1.0, logger=_rate_logger,
        cancel_token=token, external_until=ext,
    )
    if lim is _API_LIMITER:
        with _RATE_LOCK:
            if new_until > _RATE_UNTIL:
                _RATE_UNTIL = new_until


def _pre_request_cooldown(limiter, cancel_token=None):
    ext = _RATE_UNTIL if limiter is _API_LIMITER else 0.0
    if limiter is _API_LIMITER and _RATE_UNTIL <= 0.0:
        limiter.reset()
    limiter.wait_if_needed(cancel_token=cancel_token, external_until=ext)


def mr_get(path, params=None, retries=3, cancel_token=None):
    token = cancel_token if cancel_token is not None else get_active_token()
    last_429 = False
    for attempt in range(retries + 2):
        if token is not None:
            token.raise_if_cancelled()
        _pre_request_cooldown(_API_LIMITER, cancel_token=token)
        try:
            r = _SESSION.get(API_BASE + "/" + path, params=params,
                             headers={"User-Agent": USER_AGENT}, timeout=(8, 15),
                             proxies=effective_proxies())
            if r.status_code == 404:
                return None
            if r.status_code == 429:
                last_429 = True
                _throttle_wait(r, cancel_token=token, limiter=_API_LIMITER)
                continue
            r.raise_for_status()
            try:
                return r.json()
            except ValueError as je:
                raise requests.RequestException("Modrinth API 返回非法 JSON: %s" % je) from je
        except OperationCancelled:
            raise
        except requests.RequestException:
            if token is not None:
                token.raise_if_cancelled()
            if attempt >= retries:
                raise
            backoff = 1.5 * (attempt + 1)
            if token is not None:
                token.wait_or_raise(backoff)
            else:
                time.sleep(backoff)
    if last_429:
        raise requests.HTTPError("Modrinth API 持续触发限速 (HTTP 429)")
    return None


def mr_search(query, mc_version=None, loader=None, limit=10):
    facets = [["project_type:mod"]]
    if mc_version:
        facets.append(["versions:" + mc_version])
    if loader:
        facets.append(["categories:" + loader])
    data = mr_get("search", {"query": query, "facets": json.dumps(facets), "limit": limit})
    if data is None:
        return []
    if not isinstance(data, dict):
        raise ValueError("Modrinth 搜索返回了非字典结构: %s" % type(data).__name__)
    hits = data.get("hits")
    if hits is None:
        return []
    if not isinstance(hits, list):
        raise ValueError("Modrinth 搜索 hits 字段类型错误: %s" % type(hits).__name__)
    return [h for h in hits if isinstance(h, dict)]


def mr_versions(project_id, mc_version=None, loader=None):
    params = {}
    if mc_version:
        params["game_versions"] = json.dumps([mc_version])
    if loader:
        params["loaders"] = json.dumps([loader])
    raw = mr_get("project/%s/version" % project_id, params)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("Modrinth 版本列表返回了非列表结构: %s" % type(raw).__name__)
    data = [v for v in raw if isinstance(v, dict)]
    data.sort(key=lambda v: v.get("date_published") or "", reverse=True)
    return data


def mr_lookup_sha1(sha1):
    data = mr_get("version_file/%s" % sha1, {"algorithm": "sha1"})
    if data is not None and not isinstance(data, dict):
        raise ValueError("Modrinth SHA1 查询返回了非字典结构: %s" % type(data).__name__)
    return data


def primary_filename(file_info):
    if not isinstance(file_info, dict):
        return None
    files = [x for x in (file_info.get("files") or []) if isinstance(x, dict)]
    if not files:
        return None
    f = next((x for x in files if x.get("primary")), files[0])
    return f.get("filename") or os.path.basename(f.get("url") or "mod.jar")


def mr_download_file(file_info, dest_dir, ua=None, cancel_token=None):
    token = cancel_token if cancel_token is not None else get_active_token()
    if token is not None:
        token.raise_if_cancelled()
    if not isinstance(file_info, dict):
        return None, "下载元数据格式无效"
    files = [x for x in (file_info.get("files") or []) if isinstance(x, dict)]
    if not files:
        return None, "该版本没有可下载文件"
    f = next((x for x in files if x.get("primary")), files[0])
    url = f.get("url")
    if not url or not isinstance(url, str):
        return None, "文件缺少下载地址"
    raw_fname = f.get("filename")
    if raw_fname is not None and str(raw_fname) != "":
        fname = str(raw_fname)
    else:
        fname = filename_from_url(url) or ("mod-%s.jar" % file_info.get("version_number"))
    dest, err = resolve_safe_dest_path(dest_dir, fname)
    if err:
        return None, err

    last_429 = False
    with tempfile.TemporaryDirectory(prefix="mcmm_dl_") as tmp_dir:
        tmp_path = os.path.join(tmp_dir, "payload.part")
        for attempt in range(4):
            if token is not None:
                token.raise_if_cancelled()
            _pre_request_cooldown(_CDN_LIMITER, cancel_token=token)
            try:
                with _SESSION.get(url, stream=True, headers={"User-Agent": ua or USER_AGENT},
                                  timeout=(10, 15), proxies=effective_proxies()) as r:
                    if token is not None:
                        token.raise_if_cancelled()
                    if r.status_code == 429:
                        last_429 = True
                        _throttle_wait(r, cancel_token=token, limiter=_CDN_LIMITER)
                        continue
                    r.raise_for_status()
                    total = int(r.headers.get("content-length") or 0)
                    done = 0
                    with open(tmp_path, "wb") as fp:
                        for chunk in r.iter_content(chunk_size=1 << 16):
                            if token is not None and token.is_cancelled():
                                raise OperationCancelled(token.reason)
                            if not chunk:
                                continue
                            fp.write(chunk)
                            done += len(chunk)
                if token is not None:
                    token.raise_if_cancelled()
                if total and done < total:
                    return None, "下载不完整 (%s / %s)" % (human_size(done), human_size(total))
                final_dest, install_err = install_file_atomic(tmp_path, dest_dir, fname)
                if install_err:
                    return None, install_err
                return final_dest, None
            except OperationCancelled:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass
                raise
            except (requests.RequestException, OSError) as e:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass
                if token is not None:
                    token.raise_if_cancelled()
                if attempt == 3:
                    return None, "下载失败: %s" % redact_secrets(e)
    if last_429:
        return None, "下载持续触发限速 (HTTP 429)，重试耗尽"
    return None, "下载失败"


def ver_compatible(game, target):
    from .compat import ver_compatible_conservative
    return ver_compatible_conservative(game, target)


def pick_version(project_id, mc_version, loader):
    from .compat import combine_compat, loader_compat, mc_version_compat
    from .query_models import CompatStatus
    vs = mr_versions(project_id, mc_version, loader)
    if vs:
        for v in vs:
            l_st, _ = loader_compat(v.get("loaders", []), loader)
            m_st, _ = mc_version_compat(v.get("game_versions", []), mc_version)
            if combine_compat(m_st, l_st) == CompatStatus.COMPATIBLE_EXACT:
                return v, None
    allv = mr_versions(project_id)
    exact = []
    relaxed = []
    for v in allv:
        l_st, l_note = loader_compat(v.get("loaders", []), loader)
        m_st, m_note = mc_version_compat(v.get("game_versions", []), mc_version)
        st = combine_compat(m_st, l_st)
        if st == CompatStatus.COMPATIBLE_EXACT:
            exact.append(v)
        elif st == CompatStatus.COMPATIBLE_RELAXED:
            relaxed.append((v, "；".join(n for n in (l_note, m_note) if n)))
    if exact:
        return exact[0], None
    if relaxed:
        v0, note = relaxed[0]
        return v0, ("该项目没有明确支持 %s 的 %s 版本，将使用受限兼容版本 %s（%s，请确认）"
                    % (mc_version, LOADER_LABEL.get(loader, loader),
                       v0.get("version_number"), note))
    return None, None


def pick_version_in_range(project_id, mc_version, loader, ranges):
    from .compat import combine_compat, loader_compat, mc_version_compat
    from .query_models import CompatStatus
    if not ranges:
        return pick_version(project_id, mc_version, loader)[0]
    vs = mr_versions(project_id, mc_version, loader)
    if not vs:
        vs = mr_versions(project_id)
    exact = []
    relaxed = []
    for v in vs:
        l_st, _ = loader_compat(v.get("loaders", []), loader)
        m_st, _ = mc_version_compat(v.get("game_versions", []), mc_version)
        st = combine_compat(m_st, l_st)
        if st not in (CompatStatus.COMPATIBLE_EXACT, CompatStatus.COMPATIBLE_RELAXED):
            continue
        if not all(version_satisfies(v.get("version_number"), r) for r in ranges):
            continue
        if st == CompatStatus.COMPATIBLE_EXACT:
            exact.append(v)
        else:
            relaxed.append(v)
    if exact:
        return exact[0]
    if relaxed:
        return relaxed[0]
    return None


_members_cache = {}


def project_members(project_id):
    if project_id in _members_cache:
        return _members_cache[project_id]
    data = mr_get("project/%s/members" % project_id)
    names = [str(m.get("user", {}).get("username") or "") for m in (data or [])]
    names = [n for n in names if n]
    _members_cache[project_id] = names
    return names


def _norm_names(names):
    return {re.sub(r"[^a-z0-9]+", "", str(n).lower()) for n in names if str(n).strip()}


def authors_equal(jar_authors, member_names):
    a, b = _norm_names(jar_authors), _norm_names(member_names)
    return bool(a) and bool(b) and a == b


def collect_deps(version_obj, mc_version, loader, target_mods_dir, visited, log, downloader):
    for dep in version_obj.get("dependencies") or []:
        if dep.get("dependency_type") != "required":
            continue
        pid = dep.get("project_id")
        if not pid or pid in visited:
            continue
        visited.add(pid)
        ver, warn = pick_version(pid, mc_version, loader)
        if not ver:
            log.warn("依赖 %s 没有适配 %s %s 的版本，请手动安装"
                     % (pid, LOADER_LABEL.get(loader, loader), mc_version))
            continue
        fname = primary_filename(ver) or "mod.jar"
        log.info("提交依赖下载: %s" % fname)
        downloader.submit(ver.get("name") or pid, ver, target_mods_dir, kind="dep", extra=pid)
        if warn:
            log.warn(warn)
        collect_deps(ver, mc_version, loader, target_mods_dir, visited, log, downloader)


def lookup_project_links(meta):
    query = (meta.get("name") or meta.get("id") or "").strip()
    if not query:
        return None
    try:
        hits = mr_search(query, limit=3)
    except requests.RequestException:
        return None
    if not hits:
        return None
    best = max(hits, key=lambda h: score_hit(meta, h)[0])
    if not best or score_hit(meta, best)[0] <= 0:
        return None
    pid = best.get("project_id") or best.get("id")
    if not pid:
        return None
    slug = best.get("slug") or pid
    try:
        data = mr_get("project/%s" % pid)
    except requests.RequestException:
        data = None
    return {"modrinth": "https://modrinth.com/project/%s" % slug,
            "source": (data or {}).get("source_url") or ""}


def _words(s):
    return set(re.findall(r"[a-z0-9一-鿿]+", s.lower()))


def _norm(s):
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def score_hit(meta, hit):
    title = hit.get("title") or ""
    slug = hit.get("slug") or ""
    mid = _norm(meta.get("id") or "")
    mname = _norm(meta.get("name") or "")
    n_title, n_slug = _norm(title), _norm(slug)
    hit_id = _norm(str(hit.get("project_id") or hit.get("id") or ""))

    if mid and (mid == n_slug or mid == hit_id):
        return 1.0, "modid 与 Modrinth slug 精确匹配"
    if mid and n_title and mid == n_title:
        return 1.0, "modid 与项目标题完全一致"
    if mname and mname == n_slug:
        return 1.0, "模组名与项目 slug 完全一致"

    scores = []
    if mname and n_title:
        scores.append(difflib.SequenceMatcher(None, mname, n_title).ratio())
        a, b = _words(meta.get("name") or ""), _words(title)
        if a and b:
            scores.append(len(a & b) / len(a | b))
    if mid and n_title:
        scores.append(difflib.SequenceMatcher(None, mid, n_title).ratio())
    if mname and n_slug:
        scores.append(difflib.SequenceMatcher(None, mname, n_slug).ratio())
    best = max(scores) if scores else 0.0
    return best, "标题相似度 %.2f" % best


_versions_cache = {}


def _find_same_version(pid, jar_version, mc_version, loader):
    if not jar_version:
        return None
    try:
        if pid not in _versions_cache:
            _versions_cache[pid] = mr_versions(pid)
        allv = _versions_cache[pid]
    except requests.RequestException:
        return None
    for v in allv:
        if (_same_version_number(v.get("version_number"), jar_version)
                and (mc_version in v.get("game_versions", [])
                     or any(ver_compatible(g, mc_version) for g in v.get("game_versions", [])))
                and (not loader or loader in v.get("loaders", []))):
            return v
    return None


def _same_version_number(mr_number, jar_version):
    mr_number = (mr_number or "").lstrip("vV").strip()
    jar_version = (jar_version or "").strip()
    return (mr_number == jar_version
            or mr_number.startswith(jar_version + "+")
            or mr_number.startswith(jar_version + "-"))


def _mcmod_search(query, cancel_token=None):
    token = cancel_token if cancel_token is not None else get_active_token()
    if token is not None:
        token.raise_if_cancelled()
    url = "https://search.mcmod.cn/s?key=" + quote(query)
    r = _SESSION.get(url, headers={"User-Agent": USER_AGENT}, timeout=(8, 15),
                     proxies=effective_proxies())
    r.raise_for_status()
    r.encoding = "utf-8"
    m = re.search(r'href="(https?://www\.mcmod\.cn/class/\d+\.html)"', r.text)
    return m.group(1) if m else None


def _mcmod_modrinth_url(class_url, cancel_token=None):
    token = cancel_token if cancel_token is not None else get_active_token()
    if token is not None:
        token.raise_if_cancelled()
    r = _SESSION.get(class_url, headers={"User-Agent": USER_AGENT}, timeout=(8, 15),
                     proxies=effective_proxies())
    r.raise_for_status()
    r.encoding = "utf-8"
    for m in re.finditer(r'href="//link\.mcmod\.cn/target/([A-Za-z0-9+/=]+)"', r.text):
        try:
            decoded = base64.b64decode(m.group(1)).decode("utf-8", "replace")
        except Exception:
            continue
        if "modrinth.com" in decoded:
            return decoded
    return None


def _modrinth_id_from_url(url):
    m = re.search(r"modrinth\.com/(?:mod|project|plugin)/([^/?#]+)", url or "")
    return m.group(1) if m else None


def resolve_via_mcmod(meta):
    query = (meta.get("name") or meta.get("id") or "").strip()
    if not query:
        return None
    try:
        class_url = _mcmod_search(query)
        if not class_url:
            return None
        link = _mcmod_modrinth_url(class_url)
        if not link:
            return None
        slug = _modrinth_id_from_url(link)
        if not slug:
            return None
        data = mr_get("project/%s" % slug)
        if not data or not data.get("id"):
            return None
        return data["id"], slug
    except OperationCancelled:
        raise
    except Exception:
        return None


def _github_repo(meta, pid):
    contact = meta.get("contact") or {}
    for k in ("sources", "issues", "homepage"):
        m = re.search(r"github\.com/([^/?#]+)/([^/?#]+)", str(contact.get(k) or ""))
        if m:
            return _clean_gh_repo(m.group(1), m.group(2))
    if pid:
        try:
            data = mr_get("project/%s" % pid)
        except requests.RequestException:
            data = None
        if data and data.get("source_url"):
            m = re.search(r"github\.com/([^/?#]+)/([^/?#]+)", str(data["source_url"]))
            if m:
                return _clean_gh_repo(m.group(1), m.group(2))
    return None


def _clean_gh_repo(owner, name):
    if not owner or not name or owner in ("topics", "settings"):
        return None
    if name.endswith(".git"):
        name = name[:-4]
    return "%s/%s" % (owner, name)


def _gh_releases(repo, cancel_token=None):
    token = cancel_token if cancel_token is not None else get_active_token()
    for path in ("repos/%s/releases?per_page=10" % repo,
                 "repos/%s/releases/latest" % repo):
        if token is not None:
            token.raise_if_cancelled()
        try:
            r = _SESSION.get(GH_API + "/" + path, headers={"User-Agent": USER_AGENT},
                             timeout=(8, 15), proxies=effective_proxies())
            if r.status_code == 404:
                continue
            r.raise_for_status()
            data = r.json()
            return data if isinstance(data, list) else [data]
        except OperationCancelled:
            raise
        except requests.RequestException:
            if token is not None:
                token.raise_if_cancelled()
            continue
    return _gh_releases_html(repo, cancel_token=token)


def _gh_html_get(url, cancel_token=None):
    token = cancel_token if cancel_token is not None else get_active_token()
    for attempt in range(3):
        if token is not None:
            token.raise_if_cancelled()
        try:
            r = _SESSION.get(url, headers={"User-Agent": USER_AGENT}, timeout=(8, 15),
                             proxies=effective_proxies())
            r.raise_for_status()
            return r
        except OperationCancelled:
            raise
        except requests.RequestException:
            if token is not None:
                token.raise_if_cancelled()
            if attempt == 2:
                return None
            if token is not None:
                token.wait_or_raise(1.5)
            else:
                time.sleep(1.5)


def _gh_releases_html(repo, cancel_token=None):
    token = cancel_token if cancel_token is not None else get_active_token()
    out = []
    r = _gh_html_get("https://github.com/%s/releases.atom" % repo, cancel_token=token)
    if r is None:
        return out
    for e in re.findall(r"<entry>(.*?)</entry>", r.text, re.S)[:20]:
        if token is not None:
            token.raise_if_cancelled()
        tag = ""
        im = re.search(r"<id>.*?/([^/]+)</id>", e, re.S)
        tm = re.search(r"<title>(.*?)</title>", e, re.S)
        if im:
            tag = im.group(1).strip()
        elif tm:
            tag = tm.group(1).strip()
        dm = re.search(r"<updated>(.*?)</updated>", e)
        if not tag:
            continue
        assets = []
        ar = _gh_html_get("https://github.com/%s/releases/expanded_assets/%s"
                          % (repo, quote(tag, safe="")), cancel_token=token)
        if ar is not None:
            for href in re.findall(r'href="(/[^"]+/releases/download/[^"]+)"', ar.text):
                if href.lower().endswith(".jar"):
                    assets.append({"name": unquote(os.path.basename(href)),
                                   "browser_download_url": "https://github.com" + href})
        if assets:
            out.append({"tag_name": tag, "name": tag, "body": "",
                        "published_at": (dm.group(1) if dm else ""), "assets": assets})
            if len(out) >= 10:
                break
    return out


def _pick_gh_asset(release, mc_version):
    jars = [a for a in release.get("assets") or []
            if (a.get("name") or "").lower().endswith(".jar")]
    runnable = [a for a in jars
                if not re.search(r"[-_.](sources|src|javadoc)(?=[.-]|$)",
                                 (a.get("name") or "").lower())]
    if runnable:
        jars = runnable
    if len(jars) == 1:
        return jars[0], "release 仅含一个 jar 文件，直接下载"
    for a in jars:
        if mc_version and mc_version in (a.get("name") or ""):
            return a, "release 文件包含目标版本 %s" % mc_version
    blob = "%s %s %s" % (release.get("tag_name") or "", release.get("name") or "",
                         release.get("body") or "")
    if mc_version and mc_version in blob and jars:
        return jars[0], "release 标题/说明包含目标版本 %s" % mc_version
    return None, None


def resolve_via_github(meta, mc_version, pid, compare_dir, loader=None):
    if not compare_dir:
        return None
    repo = _github_repo(meta, pid)
    if not repo:
        return None
    releases = _gh_releases(repo)
    if not releases:
        return None
    from .compat import verify_jar_compatibility
    from .query_models import CompatStatus
    mc_date = mc_release_date(mc_version)
    for rel in releases:
        if rel.get("draft"):
            continue
        pub = rel.get("published_at") or ""
        if mc_date and pub and pub < mc_date:
            continue
        asset, why = _pick_gh_asset(rel, mc_version)
        if not asset:
            continue
        url = asset.get("browser_download_url")
        if not url:
            continue
        raw_name = asset.get("name")
        fname = str(raw_name) if raw_name is not None and str(raw_name) != "" else "mod.jar"
        safe_name, fname_err = validate_download_filename(fname)
        if fname_err:
            continue
        with tempfile.TemporaryDirectory(prefix="mcmm_gh_") as cand_dir:
            dest, err = mr_download_file({"files": [{"filename": safe_name,
                                                      "url": url}]}, cand_dir)
            if not dest:
                continue
            blob = "%s %s %s" % (rel.get("tag_name") or "", rel.get("name") or "",
                                 rel.get("body") or "")
            pat = r"(?:^|[^0-9])%s(?:$|[^0-9.])" % re.escape(mc_version)
            has_mc_clue = bool(mc_version and (re.search(pat, safe_name, re.I)
                                               or re.search(pat, blob, re.I)))
            declared_vers = [mc_version] if has_mc_clue else []
            st, _note, cm = verify_jar_compatibility(
                dest, mc_version, loader,
                declared_versions=declared_vers,
                parse_jar=parse_mod_jar,
            )
            if not cm or st not in (CompatStatus.COMPATIBLE_EXACT, CompatStatus.COMPATIBLE_RELAXED):
                continue
            if is_same_dir(os.path.dirname(dest), compare_dir):
                final = dest
            else:
                final, install_err = install_file_atomic(dest, compare_dir, safe_name)
                if not final:
                    continue
        return (repo, safe_name,
                "从 GitHub release 兜底下载（%s，发布于 %s，%s）" % (repo, (pub or "?")[:10], why),
                final)
    return None


def _is_valid_sha1(s):
    return isinstance(s, str) and len(s) == 40 and all(c in "0123456789abcdefABCDEF" for c in s)


def _same_version_compare(same, compare_dir, local_sha1):
    # BUG-02 fix: NEVER return a source-version verification JAR path as a target artifact.
    # Prefer zero-download API hashes.sha1 comparison; fall back to isolated temp download.
    files = same.get("files") or []
    f = next((x for x in files if x.get("primary")), files[0] if files else None)
    fsha = ((f or {}).get("hashes") or {}).get("sha1") or ""
    if _is_valid_sha1(fsha):
        return True if fsha.lower() == (local_sha1 or "").lower() else None
    if compare_dir:
        with tempfile.TemporaryDirectory(prefix="mcmm_cmp_") as cand_dir:
            dest, _err = mr_download_file(same, cand_dir)
            if dest and sha1_of(dest) == local_sha1:
                return True
    return None


def match_to_project(meta, mc_version, loader, jar_path, ignore_fork=False,
                     src_mc_version=None, compare_dir=None):
    filter_mc = src_mc_version or mc_version
    jar_sha1 = sha1_of(jar_path)

    try:
        ver = mr_lookup_sha1(jar_sha1)
        if ver and ver.get("project_id"):
            return ver["project_id"], 1.0, "源文件 sha1 与 Modrinth 完全一致", None
    except requests.RequestException:
        pass

    nested = meta.get("nested") or []
    if is_wrapper_meta(meta):
        base = wrapper_base_id(meta)
        ordered = [m for m in nested if (m.get("id") or "") == base] + \
                  [m for m in nested if (m.get("id") or "") != base]
        candidates = [(m, True) for m in ordered] + [(meta, False)]
    else:
        candidates = [(meta, False)] + [(m, True) for m in nested]

    best = None

    for m, from_nested in candidates:
        if not (m.get("name") or m.get("id") or "").strip():
            continue
        for mcv, ldr in ((mc_version, loader), (None, loader), (None, None)):
            try:
                hits = mr_search((m.get("name") or m.get("id") or "").strip(), mcv, ldr)
            except requests.RequestException:
                continue
            for h in hits:
                s, why = score_hit(m, h)
                if best is None or s > best[0]:
                    best = (s, why, h, from_nested, m)

    if best and best[0] > 0:
        pid = best[2].get("project_id") or best[2].get("id")
        if pid:
            m_used = best[4]
            jar_version = (m_used.get("version") or "").strip()
            jar_authors = m_used.get("authors") or []

            if is_wrapper_meta(meta):
                rep = (meta.get("nested") or [None])[0]
                rep_ver = (rep or {}).get("version") or ""
                rep_sha1 = (rep or {}).get("sha1") or ""
                if rep_ver and rep_sha1:
                    same = _find_same_version(pid, rep_ver, filter_mc, loader)
                    if same:
                        matched = _same_version_compare(same, compare_dir, rep_sha1)
                        if matched:
                            return pid, 1.0, ("wrapper 内嵌 jar 同版本号 %s 且文件 sha1 完全一致"
                                              % rep_ver), (matched if isinstance(matched, str) else None)

            if best[0] >= ASK_CONF and jar_authors and compare_dir:
                cand = pick_version(pid, filter_mc, loader)[0]
                if cand:
                    with tempfile.TemporaryDirectory(prefix="mcmm_auth_") as auth_dir:
                        dest, err = mr_download_file(cand, auth_dir)
                        cm = parse_mod_jar(dest) if dest else None
                    if dest:
                        if cm and cm.get("authors"):
                            if authors_equal(jar_authors, cm["authors"]):
                                why = best[1] + ("（来自内嵌模组 jar）" if best[3] else "")
                                return pid, best[0], why + "（作者校验通过）", None
                            if jar_version:
                                same = _find_same_version(pid, jar_version, filter_mc, loader)
                                if same:
                                    matched = _same_version_compare(same, compare_dir, jar_sha1)
                                    if matched:
                                        return pid, 1.0, ("作者不一致，但同版本号 %s 且文件 sha1 "
                                                          "完全一致（原版文件）" % jar_version), \
                                            (matched if isinstance(matched, str) else None)
                            if ignore_fork:
                                return pid, 1.0, "作者校验未通过，已按选项忽略（疑似 fork 版，请留意）", None
                            gh = resolve_via_github(m_used, mc_version, pid, compare_dir)
                            if gh:
                                return "github:" + gh[0], 1.0, gh[2], gh[3]
                            return None, 0.0, "作者不一致（疑似 fork 版模组）", None
                else:
                    gh = resolve_via_github(m_used, mc_version, pid, compare_dir)
                    if gh:
                        return "github:" + gh[0], 1.0, gh[2], gh[3]

            why = best[1] + ("（来自内嵌模组 jar）" if best[3] else "")
            return pid, best[0], why, None
    cf = resolve_via_curseforge(meta, mc_version, loader, compare_dir, jar_path)
    if cf:
        return cf[0], 1.0, cf[2], cf[3]
    resolved = resolve_via_mcmod(meta)
    if resolved:
        return resolved[0], 1.0, "通过 mcmod.cn 定位到 Modrinth 项目（%s）" % resolved[1], None
    gh = resolve_via_github(meta, mc_version, None, compare_dir)
    if gh:
        return "github:" + gh[0], 1.0, gh[2], gh[3]
    return None, 0.0, "无搜索结果", None


class Downloader:

    def __init__(self, max_workers=4, worker=None, log=None):
        self._worker = worker or mr_download_file
        self._pool = ThreadPoolExecutor(max_workers=max(1, int(max_workers)))
        self._tasks = []
        self._log = log

    def _log_done(self, fut, label, kind):
        if fut.cancelled():
            return
        try:
            dest, err = fut.result()
        except OperationCancelled:
            return
        except Exception as e:
            dest, err = None, str(e)
        if dest:
            size = human_size(os.path.getsize(dest)) if os.path.exists(dest) else "?"
            if kind == "mod":
                self._log.info("已下载: %s (%s)" % (os.path.basename(dest), size))
            else:
                self._log.info("依赖 %s -> %s (%s)" % (label, os.path.basename(dest), size))
        else:
            if kind == "mod":
                self._log.error("下载失败: %s" % err)
            else:
                self._log.error("依赖 %s 下载失败: %s" % (label, err))

    def submit(self, label, file_info, dest_dir, kind="mod", extra=None):
        fut = self._pool.submit(self._worker, file_info, dest_dir)
        self._tasks.append((label, kind, extra, fut))
        if self._log is not None:
            fut.add_done_callback(lambda f, lb=label, kd=kind: self._log_done(f, lb, kd))
        return fut

    @property
    def pending(self):
        return len(self._tasks)

    def gather(self, stop_event=None, log=None):
        results = []
        total = len(self._tasks)
        completed = [0]

        def _count(_f):
            completed[0] += 1

        for _label, _kind, _extra, fut in self._tasks:
            fut.add_done_callback(_count)
        cancelled = False
        for label, kind, extra, fut in self._tasks:
            if stop_event is not None and stop_event.is_set():
                cancelled = True
                break
            elapsed_poll = 0.0
            while True:
                if stop_event is not None and stop_event.is_set():
                    cancelled = True
                    break
                try:
                    dest, err = fut.result(timeout=0.1)
                    break
                except TimeoutError:
                    elapsed_poll += 0.1
                    if log is not None and elapsed_poll >= 5.0:
                        elapsed_poll = 0.0
                        log.info("下载进行中... 已完成 %d/%d" % (completed[0], total))
                except OperationCancelled:
                    cancelled = True
                    break
            if cancelled:
                break
            if stop_event is not None and stop_event.is_set():
                cancelled = True
                break
            results.append((label, kind, extra, dest, err))
        if cancelled:
            for _label, _kind, _extra, fut in self._tasks:
                fut.cancel()
        return results

    def shutdown(self, wait=True, cancel_futures=False):
        self._pool.shutdown(wait=wait, cancel_futures=cancel_futures)
