import base64
import difflib
import os
import re
import tempfile
import threading
from typing import Any, Callable, Optional
from urllib.parse import quote

import requests

from . import curseforge as _curseforge
from . import modrinth as _modrinth
from .cancellation import (
    CancellationToken,
    OperationCancelled,
    bind_cancel_token,
    ensure_cancel_token,
    get_active_token,
)
from .compat import (
    combine_compat,
    extract_loaders_from_filename,
    loader_compat,
    mc_version_compat,
    normalize_loader,
    verify_jar_compatibility,
)
from .core import ASK_CONF, USER_AGENT, effective_proxies
from .file_safety import (
    file_sha1,
    filename_from_url,
    install_file_atomic,
    is_same_dir,
    validate_download_filename,
)
from .mod_parser import is_wrapper_meta, parse_mod_jar, sha1_of, wrapper_base_id
from .query_models import (
    ArtifactDependency,
    CompatStatus,
    IdentityLevel,
    LocalMod,
    ProjectHint,
    ProjectIdentity,
    ProviderAttempt,
    ProviderStatus,
    ProviderUnavailableError,
    RejectedCandidate,
    ReleaseArtifact,
)
from .versions import mc_release_date

_TEMPLATE_GH_REPOS = {
    "fabricmc/fabric-example-mod",
    "architectury/architectury-templates",
    "neoforged/mdk",
    "minecraftforge/minecraftforge",
    "quiltmc/quilt-template-mod",
    "example/example",
    "user/repo",
}

_ORIG_MR_DOWNLOAD_FILE = _modrinth.mr_download_file
_SOURCE_JAR_RE = re.compile(r"[-_.](?:sources|src|javadoc|dev|dev-shadow)(?=[.-]|$)", re.IGNORECASE)
_MC_TOKEN_FMT = r"(?:^|[^0-9])%s(?:$|[^0-9.])"


def _has_exact_mc_token(text: str, target_mc: str) -> bool:
    if not text or not target_mc:
        return False
    pat = _MC_TOKEN_FMT % re.escape(target_mc)
    return bool(re.search(pat, text, re.IGNORECASE))


def _norm_names(names) -> set[str]:
    return {re.sub(r"[^a-z0-9]+", "", str(n).lower()) for n in (names or []) if str(n).strip()}


def authors_relation(local_authors, remote_authors) -> str:
    """Compare author lists: 'empty' | 'exact' | 'overlap' | 'disjoint'."""
    a, b = _norm_names(local_authors), _norm_names(remote_authors)
    if not a or not b:
        return "empty"
    if a == b:
        return "exact"
    if a & b:
        return "overlap"
    return "disjoint"


def is_template_github_repo(repo: str) -> bool:
    return (repo or "").strip().lower() in _TEMPLATE_GH_REPOS


def build_local_mod(jar_path: str, meta: dict[str, Any]) -> LocalMod:
    is_wrap = is_wrapper_meta(meta)
    nested = meta.get("nested") or []
    nested_rep = None
    if is_wrap and nested:
        base = wrapper_base_id(meta)
        nested_rep = next((m for m in nested if (m.get("id") or "") == base), nested[0])
    return LocalMod(
        jar_path=jar_path,
        filename=os.path.basename(jar_path),
        meta=meta,
        sha1=sha1_of(jar_path),
        is_wrapper=is_wrap,
        nested_rep=nested_rep,
    )


class QueryContext:
    """Per-migration thread-safe context holding caches, circuit-breakers, and budgets."""

    def __init__(self, *, github_probe_limit: int = 3, ignore_fork: bool = False,
                 log=None, stage_root: Optional[str] = None, stop_event=None,
                 cancel_token: Optional[CancellationToken] = None):
        self.github_probe_limit = max(1, min(int(github_probe_limit or 3), 20))
        self.ignore_fork = bool(ignore_fork)
        self.log = log
        self.stage_root = stage_root
        if cancel_token is not None:
            self.cancel_token = ensure_cancel_token(cancel_token)
            self.stop_event = self.cancel_token.event
        elif stop_event is not None:
            self.cancel_token = ensure_cancel_token(stop_event)
            self.stop_event = self.cancel_token.event
        else:
            self.cancel_token = CancellationToken()
            self.stop_event = self.cancel_token.event
        self._lock = threading.Lock()
        self.versions_cache: dict[tuple[str, str], list] = {}
        self.project_cache: dict[tuple[str, str], Optional[dict]] = {}
        self.sha1_cache: dict[str, Optional[dict]] = {}
        self.gh_releases_cache: dict[str, list] = {}
        self.circuit_broken: dict[str, str] = {}
        self.cf_available_override: Optional[bool] = None

    def is_cancelled(self) -> bool:
        return self.cancel_token.is_cancelled()

    def raise_if_cancelled(self) -> None:
        self.cancel_token.raise_if_cancelled()

    def is_circuit_broken(self, platform: str) -> bool:
        with self._lock:
            return platform in self.circuit_broken

    def circuit_reason(self, platform: str) -> str:
        with self._lock:
            return self.circuit_broken.get(platform, "")

    def trip_circuit(self, platform: str, reason: str) -> None:
        with self._lock:
            self.circuit_broken[platform] = reason

    def cached_call(self, cache: dict, key: Any, fn: Callable[[], Any]) -> Any:
        with self._lock:
            if key in cache:
                return cache[key]
        val = fn()
        with self._lock:
            cache[key] = val
        return val


def _release_type_rank(rtype: str) -> int:
    return {"release": 0, "beta": 1, "alpha": 2}.get((rtype or "release").lower(), 3)


def _compat_rank(status: CompatStatus) -> int:
    return {
        CompatStatus.COMPATIBLE_EXACT: 0,
        CompatStatus.COMPATIBLE_RELAXED: 1,
        CompatStatus.COMPATIBILITY_UNKNOWN: 2,
        CompatStatus.INCOMPATIBLE: 3,
    }.get(status, 4)


def _artifact_sort_key(art: ReleaseArtifact):
    return (_compat_rank(art.compat_status), _release_type_rank(art.release_type), art.published_at or "")


def sort_artifacts(artifacts: list[ReleaseArtifact]) -> list[ReleaseArtifact]:
    """Sort best compatibility first, then release > beta > alpha, then newest published_at first."""
    return sorted(
        artifacts,
        key=lambda a: (
            _compat_rank(a.compat_status),
            _release_type_rank(a.release_type),
            "" if not a.published_at else a.published_at,
        ),
        reverse=False,
    )


def sort_artifacts_best_first(artifacts: list[ReleaseArtifact]) -> list[ReleaseArtifact]:
    # Sort by published_at desc first (stable), then release_type asc, then compat_status asc
    out = sorted(artifacts, key=lambda a: a.published_at or "", reverse=True)
    out.sort(key=lambda a: (_compat_rank(a.compat_status), _release_type_rank(a.release_type)))
    return out


class ModrinthProvider:
    name = "modrinth"

    def is_available(self, ctx: QueryContext) -> bool:
        return not ctx.is_circuit_broken(self.name)

    def lookup_by_hash(self, local_mod: LocalMod, ctx: QueryContext) -> Optional[ProjectIdentity]:
        hashes_to_try = [(local_mod.sha1, False)]
        if local_mod.is_wrapper and local_mod.nested_rep and local_mod.nested_rep.get("sha1"):
            rep_sha = local_mod.nested_rep["sha1"]
            if rep_sha != local_mod.sha1:
                hashes_to_try.append((rep_sha, True))

        for h, from_nested in hashes_to_try:
            if not h:
                continue
            try:
                ver = ctx.cached_call(ctx.sha1_cache, h, lambda sha=h: _modrinth.mr_lookup_sha1(sha))
            except OperationCancelled:
                raise
            except (requests.RequestException, ValueError, TypeError) as e:
                raise ProviderUnavailableError(self.name, "Modrinth SHA1 查询失败: %s" % e) from e
            if isinstance(ver, dict) and ver.get("project_id"):
                pid = str(ver["project_id"])
                return ProjectIdentity(
                    platform=self.name,
                    project_id=pid,
                    slug=str(ver.get("project_slug") or ""),
                    title=str(local_mod.meta.get("name") or local_mod.meta.get("id") or pid),
                    project_url="https://modrinth.com/project/%s" % pid,
                    level=IdentityLevel.VERIFIED,
                    confidence=1.0,
                    corroborated=True,
                    evidences=["modrinth_sha1_exact" + ("_nested" if from_nested else "")],
                    from_nested=from_nested,
                    raw={"version_lookup": ver},
                )
        return None

    def lookup_by_id(self, slug_or_id: str, ctx: QueryContext,
                     *, source_evidence: str = "direct_lookup",
                     confidence_hint: float = 0.90) -> Optional[ProjectIdentity]:
        key = (self.name, str(slug_or_id))
        try:
            data = ctx.cached_call(
                ctx.project_cache, key,
                lambda s=slug_or_id: _modrinth.mr_get("project/%s" % s),
            )
        except OperationCancelled:
            raise
        except (requests.RequestException, ValueError, TypeError) as e:
            raise ProviderUnavailableError(self.name, "Modrinth 项目查询失败: %s" % e) from e
        if not isinstance(data, dict) or not data.get("id"):
            return None
        pid = str(data["id"])
        slug = str(data.get("slug") or pid)
        return ProjectIdentity(
            platform=self.name,
            project_id=pid,
            slug=slug,
            title=str(data.get("title") or slug),
            project_url="https://modrinth.com/project/%s" % slug,
            source_url=str(data.get("source_url") or ""),
            level=IdentityLevel.VERIFIED if source_evidence.startswith("jar contact.") else (
                IdentityLevel.PROBABLE if confidence_hint >= ASK_CONF else IdentityLevel.UNCERTAIN
            ),
            confidence=confidence_hint,
            corroborated=source_evidence.startswith("jar contact."),
            evidences=[source_evidence],
            raw=data,
        )

    def search_candidates(self, local_mod: LocalMod, target_mc: str, target_loader: str,
                          ctx: QueryContext) -> list[ProjectIdentity]:
        meta = local_mod.meta
        nested = meta.get("nested") or []
        if local_mod.is_wrapper:
            base = wrapper_base_id(meta)
            ordered = [m for m in nested if (m.get("id") or "") == base] + \
                      [m for m in nested if (m.get("id") or "") != base]
            search_metas = [(m, True) for m in ordered] + [(meta, False)]
        else:
            search_metas = [(meta, False)] + [(m, True) for m in nested]

        by_pid: dict[str, tuple[float, str, dict, bool, dict]] = {}
        any_succeeded = False
        last_err: Optional[Exception] = None

        for m, from_nested in search_metas:
            query = (m.get("name") or m.get("id") or "").strip()
            if not query:
                continue
            found_exact_for_m = False
            for mcv, ldr in ((target_mc, target_loader), (None, target_loader), (None, None)):
                if found_exact_for_m:
                    break
                try:
                    hits = _modrinth.mr_search(query, mcv, ldr)
                    if hits is not None and not isinstance(hits, list):
                        raise ValueError("Modrinth 搜索结果格式错误: %s" % type(hits).__name__)
                    any_succeeded = True
                except OperationCancelled:
                    raise
                except (requests.RequestException, ValueError, TypeError, AttributeError) as e:
                    last_err = e
                    continue
                for h in hits or []:
                    if not isinstance(h, dict):
                        continue
                    pid = str(h.get("project_id") or h.get("id") or "")
                    if not pid:
                        continue
                    score, why = _modrinth.score_hit(m, h)
                    if score <= 0:
                        continue
                    prev = by_pid.get(pid)
                    if prev is None or score > prev[0]:
                        by_pid[pid] = (score, why, h, from_nested, m)
                    if score >= 0.99 and mcv == target_mc and ldr == target_loader:
                        found_exact_for_m = True

        if not any_succeeded and last_err is not None:
            raise ProviderUnavailableError(self.name, "Modrinth 搜索失败: %s" % last_err) from last_err

        out: list[ProjectIdentity] = []
        for pid, (score, why, h, from_nested, m_used) in sorted(
            by_pid.items(), key=lambda kv: kv[1][0], reverse=True
        )[:6]:
            slug = str(h.get("slug") or pid)
            author = str(h.get("author") or "").strip()
            ev = [why + ("（来自内嵌模组 jar）" if from_nested else "")]
            level = IdentityLevel.PROBABLE if score >= ASK_CONF else IdentityLevel.UNCERTAIN
            out.append(ProjectIdentity(
                platform=self.name,
                project_id=pid,
                slug=slug,
                title=str(h.get("title") or slug),
                project_url="https://modrinth.com/project/%s" % slug,
                authors=[author] if author else [],
                level=level,
                confidence=score,
                evidences=ev,
                from_nested=from_nested,
                raw={"hit": h, "matched_meta": m_used},
            ))
        return out

    def artifact_from_raw(self, project_id: str, v: dict, target_mc: str, target_loader: str) -> Optional[ReleaseArtifact]:
        return self._to_artifact(project_id, v, target_mc, target_loader)

    def _to_artifact(self, project_id: str, v: dict, target_mc: str, target_loader: str) -> Optional[ReleaseArtifact]:
        if not isinstance(v, dict):
            return None
        files = [x for x in (v.get("files") or []) if isinstance(x, dict)]
        if not files:
            return None
        f = next((x for x in files if x.get("primary")), files[0])
        url = str(f.get("url") or "")
        raw_fname = f.get("filename")
        fname = str(raw_fname) if raw_fname not in (None, "") else (
            filename_from_url(url) or ("mod-%s.jar" % v.get("version_number"))
        )
        gvers = [str(x) for x in (v.get("game_versions") or []) if x]
        ldrs = [normalize_loader(x) for x in (v.get("loaders") or []) if normalize_loader(x)]
        m_st, m_note = mc_version_compat(gvers, target_mc)
        l_st, l_note = loader_compat(ldrs, target_loader)
        c_st = combine_compat(m_st, l_st)
        note = "；".join(n for n in (l_note, m_note) if n)

        deps = []
        for dep in v.get("dependencies") or []:
            if not isinstance(dep, dict):
                continue
            if dep.get("dependency_type") == "required" and dep.get("project_id"):
                deps.append(ArtifactDependency(
                    platform=self.name,
                    project_id=str(dep["project_id"]),
                    version_id=str(dep["version_id"]) if dep.get("version_id") else None,
                    required=True,
                ))

        raw_hashes = f.get("hashes")
        hashes = ({str(k).lower(): str(val).lower()
                   for k, val in raw_hashes.items() if val}
                  if isinstance(raw_hashes, dict) else {})
        try:
            fsize = int(f.get("size") or 0)
        except (ValueError, TypeError):
            fsize = 0
        return ReleaseArtifact(
            platform=self.name,
            project_id=project_id,
            release_id=str(v.get("id") or ""),
            version_number=str(v.get("version_number") or ""),
            filename=fname,
            download_url=url,
            game_versions=gvers,
            loaders=ldrs,
            hashes=hashes,
            file_size=fsize,
            published_at=str(v.get("date_published") or ""),
            release_type=str(v.get("version_type") or "release").lower(),
            dependencies=deps,
            compat_status=c_st,
            compat_note=note,
            raw=v,
        )

    def fetch_all_raw_versions(self, project_id: str, ctx: QueryContext) -> list[dict]:
        key = (self.name, f"{project_id}:all")
        try:
            res = ctx.cached_call(key_cache := ctx.versions_cache, key,
                                  lambda pid=project_id: _modrinth.mr_versions(pid))
            return [v for v in (res or []) if isinstance(v, dict)]
        except OperationCancelled:
            raise
        except (requests.RequestException, ValueError, TypeError) as e:
            raise ProviderUnavailableError(self.name, "Modrinth 版本列表获取失败: %s" % e) from e

    def list_releases(self, identity: ProjectIdentity, target_mc: str, target_loader: str,
                      ctx: QueryContext) -> list[ReleaseArtifact]:
        pid = identity.project_id
        # Fast path: filtered query if full list is not already cached
        all_key = (self.name, f"{pid}:all")
        filt_key = (self.name, f"{pid}:{target_mc}:{target_loader}")
        raw_versions: list[dict] = []
        with ctx._lock:
            have_all = all_key in ctx.versions_cache
            if have_all:
                raw_versions = ctx.versions_cache[all_key]
        if not have_all:
            try:
                filt = ctx.cached_call(
                    ctx.versions_cache, filt_key,
                    lambda: _modrinth.mr_versions(pid, target_mc, target_loader),
                )
            except OperationCancelled:
                raise
            except (requests.RequestException, ValueError, TypeError) as e:
                raise ProviderUnavailableError(self.name, "Modrinth 版本列表获取失败: %s" % e) from e
            if filt:
                raw_versions = [v for v in filt if isinstance(v, dict)]
            else:
                raw_versions = self.fetch_all_raw_versions(pid, ctx)

        arts = []
        for v in raw_versions or []:
            art = self._to_artifact(pid, v, target_mc, target_loader)
            if art is not None:
                arts.append(art)
        return sort_artifacts_best_first(arts)

    def get_project_links(self, identity: ProjectIdentity, ctx: QueryContext) -> dict[str, str]:
        if identity.source_url and identity.project_url:
            return {"modrinth": identity.project_url, "source": identity.source_url}
        key = (self.name, identity.project_id)
        try:
            data = ctx.cached_call(
                ctx.project_cache, key,
                lambda pid=identity.project_id: _modrinth.mr_get("project/%s" % pid),
            )
        except OperationCancelled:
            raise
        except (requests.RequestException, ValueError, TypeError):
            data = None
        if not isinstance(data, dict):
            data = {}
        slug = data.get("slug") or identity.slug or identity.project_id
        src = str(data.get("source_url") or identity.source_url or "")
        url = "https://modrinth.com/project/%s" % slug
        identity.source_url = src
        identity.project_url = url
        return {"modrinth": url, "source": src}


class CurseForgeProvider:
    name = "curseforge"

    def is_available(self, ctx: QueryContext) -> bool:
        if ctx.is_circuit_broken(self.name):
            return False
        if ctx.cf_available_override is not None:
            return ctx.cf_available_override
        return bool(_curseforge.CF_API_KEY)

    def _call_post(self, path: str, payload: dict) -> Any:
        if _curseforge.cf_post is not _curseforge._ORIG_CF_POST:
            return _curseforge.cf_post(path, payload)
        return _curseforge._cf_request("POST", path, payload=payload, raise_unavailable=True)

    def _call_search(self, query: str, mc_version=None, loader=None, limit=10) -> list[dict]:
        try:
            if _curseforge.cf_search is not _curseforge._ORIG_CF_SEARCH:
                res = _curseforge.cf_search(query, mc_version, loader, limit)
            elif _curseforge.cf_get is not _curseforge._ORIG_CF_GET:
                res = _curseforge.cf_search(query, mc_version, loader, limit)
            else:
                params = {"gameId": _curseforge.CF_GAME_ID, "classId": _curseforge.CF_MOD_CLASS,
                          "searchFilter": query, "pageSize": min(limit, 50),
                          "sortField": 6, "sortOrder": "desc"}
                if mc_version:
                    params["gameVersion"] = mc_version
                if loader and loader in _curseforge.CF_LOADER_IDS:
                    params["modLoaderType"] = _curseforge.CF_LOADER_IDS[loader]
                data = _curseforge._cf_request("GET", "mods/search", params=params, raise_unavailable=True)
                if data is not None and not isinstance(data, dict):
                    raise ProviderUnavailableError(self.name, "CurseForge 搜索响应格式异常")
                res = (data or {}).get("data")
        except (OperationCancelled, ProviderUnavailableError):
            raise
        except (requests.RequestException, ValueError, TypeError) as e:
            raise ProviderUnavailableError(self.name, "CurseForge 搜索失败: %s" % e) from e
        if res is None:
            return []
        if not isinstance(res, list):
            raise ProviderUnavailableError(self.name, "CurseForge 搜索结果列表格式异常")
        return [x for x in res if isinstance(x, dict)]

    def _call_files(self, mod_id: str, mc_version=None, loader=None, limit=50) -> list[dict]:
        try:
            if _curseforge.cf_files is not _curseforge._ORIG_CF_FILES:
                res = _curseforge.cf_files(mod_id, mc_version, loader, limit)
            elif _curseforge.cf_get is not _curseforge._ORIG_CF_GET:
                res = _curseforge.cf_files(mod_id, mc_version, loader, limit)
            else:
                params = {"pageSize": min(limit, 50)}
                if mc_version:
                    params["gameVersion"] = mc_version
                if loader and loader in _curseforge.CF_LOADER_IDS:
                    params["modLoaderType"] = _curseforge.CF_LOADER_IDS[loader]
                data = _curseforge._cf_request("GET", "mods/%s/files" % mod_id, params=params, raise_unavailable=True)
                if data is not None and not isinstance(data, dict):
                    raise ProviderUnavailableError(self.name, "CurseForge 文件列表响应格式异常")
                res = (data or {}).get("data")
        except (OperationCancelled, ProviderUnavailableError):
            raise
        except (requests.RequestException, ValueError, TypeError) as e:
            raise ProviderUnavailableError(self.name, "CurseForge 文件列表查询失败: %s" % e) from e
        if res is None:
            return []
        if not isinstance(res, list):
            raise ProviderUnavailableError(self.name, "CurseForge 文件列表格式异常")
        return [x for x in res if isinstance(x, dict)]

    def _call_project(self, mod_id: str, ctx: QueryContext) -> Optional[dict]:
        key = (self.name, str(mod_id))
        def _fetch():
            try:
                if _curseforge.cf_project is not _curseforge._ORIG_CF_PROJECT:
                    res = _curseforge.cf_project(mod_id)
                elif _curseforge.cf_get is not _curseforge._ORIG_CF_GET:
                    res = _curseforge.cf_project(mod_id)
                else:
                    data = _curseforge._cf_request("GET", "mods/%s" % mod_id, raise_unavailable=True)
                    if data is not None and not isinstance(data, dict):
                        raise ProviderUnavailableError(self.name, "CurseForge 项目响应格式异常")
                    res = (data or {}).get("data")
            except (OperationCancelled, ProviderUnavailableError):
                raise
            except (requests.RequestException, ValueError, TypeError) as e:
                raise ProviderUnavailableError(self.name, "CurseForge 项目查询失败: %s" % e) from e
            return res if isinstance(res, dict) else None
        return ctx.cached_call(ctx.project_cache, key, _fetch)

    def _cross_validate_fingerprint(self, local_mod: LocalMod, mod_id: str,
                                    file_obj: dict, proj: Optional[dict]) -> tuple[IdentityLevel, float, list[str]]:
        """Decision 3.3: cross-validate MurmurHash2 hit against local metadata."""
        meta = local_mod.meta
        evidences = ["curseforge_fingerprint"]
        if proj:
            score = _curseforge._cf_score(meta, proj)
            if score >= ASK_CONF:
                evidences.append("metadata_cross_checked (score=%.2f)" % score)
                return IdentityLevel.VERIFIED, 1.0, evidences
            # Check filename/slug overlap as secondary clue
            fname = str(file_obj.get("fileName") or "").lower()
            mid_norm = _curseforge._norm(meta.get("id") or "")
            if mid_norm and len(mid_norm) >= 3 and mid_norm in _curseforge._norm(fname):
                evidences.append("filename_cross_checked")
                return IdentityLevel.VERIFIED, 0.95, evidences
            evidences.append("metadata_mismatch_needs_confirm (score=%.2f)" % score)
            return IdentityLevel.UNCERTAIN, 0.65, evidences

        # Project info unavailable: inspect matched file name if present
        fname = str(file_obj.get("fileName") or "")
        if fname:
            f_norm = _curseforge._norm(os.path.splitext(fname)[0])
            l_norm = _curseforge._norm(os.path.splitext(local_mod.filename)[0])
            mid_norm = _curseforge._norm(meta.get("id") or "")
            name_norm = _curseforge._norm(meta.get("name") or "")
            if (mid_norm and len(mid_norm) >= 3 and mid_norm in f_norm) or \
                    (name_norm and len(name_norm) >= 3 and name_norm in f_norm) or \
                    (l_norm and f_norm and difflib.SequenceMatcher(None, l_norm, f_norm).ratio() >= 0.60):
                evidences.append("filename_cross_checked")
                return IdentityLevel.VERIFIED, 0.95, evidences
            evidences.append("fingerprint_filename_mismatch")
            return IdentityLevel.UNCERTAIN, 0.65, evidences

        # Minimal fingerprint payload without project or filename
        evidences.append("fingerprint_no_metadata_for_crosscheck")
        return IdentityLevel.PROBABLE, 0.85, evidences

    def lookup_by_hash(self, local_mod: LocalMod, ctx: QueryContext) -> Optional[ProjectIdentity]:
        if not self.is_available(ctx):
            return None
        if local_mod.cf_fingerprint is None:
            local_mod.cf_fingerprint = _curseforge.cf_fingerprint(local_mod.jar_path)
        try:
            data = self._call_post("fingerprints/%d" % _curseforge.CF_GAME_ID,
                                   {"fingerprints": [local_mod.cf_fingerprint]})
        except OperationCancelled:
            raise
        except ProviderUnavailableError:
            raise
        except (requests.RequestException, ValueError, TypeError) as e:
            raise ProviderUnavailableError(self.name, "CurseForge 指纹查询失败: %s" % e) from e
        if not isinstance(data, dict):
            if data is None:
                return None
            raise ProviderUnavailableError(self.name, "CurseForge 指纹响应格式异常")
        payload_data = data.get("data")
        if not isinstance(payload_data, dict):
            return None
        matches = payload_data.get("exactMatches") or []
        if not isinstance(matches, list):
            return None
        for m in matches:
            if not isinstance(m, dict):
                continue
            f = m.get("file")
            if not isinstance(f, dict) or not f.get("modId"):
                continue
            mid = str(f["modId"])
            proj = None
            try:
                proj = self._call_project(mid, ctx)
            except ProviderUnavailableError:
                proj = None
            except Exception:
                proj = None
            level, conf, ev = self._cross_validate_fingerprint(local_mod, mid, f, proj)
            slug = str((proj or {}).get("slug") or mid)
            title = str((proj or {}).get("name") or local_mod.meta.get("name") or mid)
            authors = [str(a.get("name") or "") for a in ((proj or {}).get("authors") or []) if a.get("name")]
            links = (proj or {}).get("links") or {}
            return ProjectIdentity(
                platform=self.name,
                project_id=mid,
                slug=slug,
                title=title,
                project_url=str(links.get("websiteUrl") or ("https://www.curseforge.com/minecraft/mc-mods/%s" % slug)),
                source_url=str(links.get("sourceUrl") or ""),
                authors=authors,
                level=level,
                confidence=conf,
                corroborated=(level == IdentityLevel.VERIFIED),
                evidences=ev,
                raw={"file": f, "project": proj},
            )
        return None

    def lookup_by_slug(self, slug: str, target_mc: str, target_loader: str,
                       ctx: QueryContext, *, source_evidence: str = "hint_slug",
                       confidence_hint: float = 0.75) -> Optional[ProjectIdentity]:
        if not self.is_available(ctx):
            return None
        hits = self._call_search(slug, None, None, limit=10)
        norm_slug = _curseforge._norm(slug)
        for h in hits:
            if _curseforge._norm(h.get("slug") or "") == norm_slug:
                mid = str(h.get("id") or "")
                if not mid:
                    continue
                links = h.get("links") or {}
                authors = [str(a.get("name") or "") for a in (h.get("authors") or []) if a.get("name")]
                return ProjectIdentity(
                    platform=self.name,
                    project_id=mid,
                    slug=str(h.get("slug") or slug),
                    title=str(h.get("name") or slug),
                    project_url=str(links.get("websiteUrl") or ("https://www.curseforge.com/minecraft/mc-mods/%s" % slug)),
                    source_url=str(links.get("sourceUrl") or ""),
                    authors=authors,
                    level=IdentityLevel.VERIFIED if source_evidence.startswith("jar contact.") else (
                        IdentityLevel.PROBABLE if confidence_hint >= ASK_CONF else IdentityLevel.UNCERTAIN
                    ),
                    confidence=confidence_hint,
                    corroborated=source_evidence.startswith("jar contact."),
                    evidences=[source_evidence],
                    raw=h,
                )
        return None

    def search_candidates(self, local_mod: LocalMod, target_mc: str, target_loader: str,
                          ctx: QueryContext) -> list[ProjectIdentity]:
        if not self.is_available(ctx):
            return []
        meta = local_mod.meta
        query = (meta.get("name") or meta.get("id") or "").strip()
        if not query:
            return []
        hits = self._call_search(query, target_mc, target_loader)
        if not hits:
            hits = self._call_search(query, None, target_loader)
        if not hits:
            hits = self._call_search(query)
        by_id: dict[str, tuple[float, dict]] = {}
        for h in hits or []:
            mid = str(h.get("id") or "")
            if not mid:
                continue
            s = _curseforge._cf_score(meta, h)
            if s <= 0:
                continue
            if mid not in by_id or s > by_id[mid][0]:
                by_id[mid] = (s, h)

        out: list[ProjectIdentity] = []
        for mid, (s, h) in sorted(by_id.items(), key=lambda kv: kv[1][0], reverse=True)[:5]:
            slug = str(h.get("slug") or mid)
            links = h.get("links") or {}
            authors = [str(a.get("name") or "") for a in (h.get("authors") or []) if a.get("name")]
            level = IdentityLevel.PROBABLE if s >= ASK_CONF else IdentityLevel.UNCERTAIN
            out.append(ProjectIdentity(
                platform=self.name,
                project_id=mid,
                slug=slug,
                title=str(h.get("name") or slug),
                project_url=str(links.get("websiteUrl") or ("https://www.curseforge.com/minecraft/mc-mods/%s" % slug)),
                source_url=str(links.get("sourceUrl") or ""),
                authors=authors,
                level=level,
                confidence=s,
                evidences=["curseforge_search (score=%.2f)" % s],
                raw=h,
            ))
        return out

    def _to_artifact(self, project_id: str, f: dict, target_mc: str, target_loader: str,
                     *, queried_with_loader: bool) -> Optional[ReleaseArtifact]:
        if not isinstance(f, dict) or not f.get("isAvailable", True):
            return None
        raw_fname = f.get("fileName")
        fname = str(raw_fname) if raw_fname not in (None, "") else "mod.jar"
        try:
            fid = int(f.get("id") or 0)
        except (ValueError, TypeError):
            fid = 0
        url = str(f.get("downloadUrl") or "")
        if not url and fid > 0:
            safe_name, err = validate_download_filename(fname)
            if not err:
                url = "https://edge.forgecdn.net/files/%d/%d/%s" % (
                    fid // 1000, fid % 1000, quote(safe_name, safe=""))
        raw_gv = f.get("gameVersions")
        mc_vers, ldrs = _curseforge.parse_cf_game_versions(raw_gv if isinstance(raw_gv, list) else [])
        if not ldrs and queried_with_loader and target_loader:
            ldrs = [normalize_loader(target_loader)]
        m_st, m_note = mc_version_compat(mc_vers, target_mc)
        l_st, l_note = loader_compat(ldrs, target_loader)
        c_st = combine_compat(m_st, l_st)
        note = "；".join(n for n in (l_note, m_note) if n)

        rtype = {1: "release", 2: "beta", 3: "alpha"}.get(f.get("releaseType"), "release")
        deps = []
        raw_deps = f.get("dependencies")
        for dep in (raw_deps if isinstance(raw_deps, list) else []):
            if isinstance(dep, dict) and dep.get("relationType") == 3 and dep.get("modId"):
                deps.append(ArtifactDependency(
                    platform=self.name,
                    project_id=str(dep["modId"]),
                    required=True,
                ))
        hashes = {}
        raw_hashes = f.get("hashes")
        for h in (raw_hashes if isinstance(raw_hashes, list) else []):
            if isinstance(h, dict) and h.get("algo") == 1 and h.get("value"):
                hashes["sha1"] = str(h["value"]).lower()
        try:
            file_len = int(f.get("fileLength") or 0)
        except (ValueError, TypeError):
            file_len = 0
        return ReleaseArtifact(
            platform=self.name,
            project_id=project_id,
            release_id=str(fid),
            version_number=str(f.get("displayName") or fname),
            filename=fname,
            download_url=url,
            game_versions=mc_vers,
            loaders=ldrs,
            hashes=hashes,
            file_size=file_len,
            published_at=str(f.get("fileDate") or ""),
            release_type=rtype,
            dependencies=deps,
            download_headers={"User-Agent": _curseforge.CF_BROWSER_UA},
            compat_status=c_st,
            compat_note=note,
            raw=f,
        )

    def list_releases(self, identity: ProjectIdentity, target_mc: str, target_loader: str,
                      ctx: QueryContext) -> list[ReleaseArtifact]:
        if not self.is_available(ctx):
            return []
        pid = identity.project_id
        filt_key = (self.name, f"{pid}:{target_mc}:{target_loader}")
        raw_files = ctx.cached_call(
            ctx.versions_cache, filt_key,
            lambda: self._call_files(pid, target_mc, target_loader),
        )
        queried_with_loader = True
        if not raw_files:
            all_key = (self.name, f"{pid}:all")
            raw_files = ctx.cached_call(
                ctx.versions_cache, all_key,
                lambda: self._call_files(pid),
            )
            queried_with_loader = False

        arts = []
        for f in raw_files or []:
            art = self._to_artifact(pid, f, target_mc, target_loader,
                                    queried_with_loader=queried_with_loader)
            if art is not None:
                arts.append(art)
        return sort_artifacts_best_first(arts)

    def get_project_links(self, identity: ProjectIdentity, ctx: QueryContext) -> dict[str, str]:
        out = {}
        if identity.project_url:
            out["curseforge"] = identity.project_url
        if identity.source_url:
            out["source"] = identity.source_url
        return out


class GitHubProvider:
    name = "github"

    def is_available(self, ctx: QueryContext) -> bool:
        return not ctx.is_circuit_broken(self.name)

    def _fetch_releases(self, repo: str, ctx: QueryContext) -> list[dict]:
        return ctx.cached_call(ctx.gh_releases_cache, repo.lower(),
                               lambda r=repo: _modrinth._gh_releases(r))

    def _rank_release_assets(self, rel: dict, target_mc: str, target_loader: str) -> tuple[list[tuple[dict, str, set[str]]], list[RejectedCandidate]]:
        t_loader = normalize_loader(target_loader)
        blob = "%s %s %s" % (rel.get("tag_name") or "", rel.get("name") or "", rel.get("body") or "")
        blob_has_mc = _has_exact_mc_token(blob, target_mc)
        rejected: list[RejectedCandidate] = []

        all_jars = [a for a in (rel.get("assets") or [])
                    if (a.get("name") or "").lower().endswith(".jar")]
        runnable = [a for a in all_jars if not _SOURCE_JAR_RE.search((a.get("name") or "").lower())]
        if not runnable:
            for a in all_jars:
                rejected.append(RejectedCandidate(
                    platform=self.name,
                    release_id=str(rel.get("tag_name") or ""),
                    filename=str(a.get("name") or ""),
                    reason="跳过源码/文档/开发 JAR",
                    status=ProviderStatus.VERSION_NOT_FOUND,
                ))
            return [], rejected

        scored: list[tuple[int, int, dict, str, set[str]]] = []
        for idx, asset in enumerate(runnable):
            raw_name = asset.get("name")
            fname = str(raw_name) if raw_name not in (None, "") else "mod.jar"
            safe_name, fname_err = validate_download_filename(fname)
            if fname_err:
                rejected.append(RejectedCandidate(
                    platform=self.name,
                    release_id=str(rel.get("tag_name") or ""),
                    filename=fname,
                    reason=fname_err,
                    status=ProviderStatus.VERSION_NOT_FOUND,
                ))
                continue
            fn_loaders = extract_loaders_from_filename(safe_name)
            if fn_loaders and t_loader:
                l_st, l_note = loader_compat(fn_loaders, t_loader)
                if l_st == CompatStatus.INCOMPATIBLE:
                    rejected.append(RejectedCandidate(
                        platform=self.name,
                        release_id=str(rel.get("tag_name") or ""),
                        filename=safe_name,
                        reason="文件名标明加载器 %s，与目标 %s 不兼容" % (",".join(sorted(fn_loaders)), t_loader),
                        status=ProviderStatus.LOADER_INCOMPATIBLE,
                    ))
                    continue

            fn_has_mc = _has_exact_mc_token(safe_name, target_mc)
            fn_has_exact_ldr = bool(t_loader and t_loader in fn_loaders)
            fn_has_relaxed_ldr = bool(t_loader == "quilt" and "fabric" in fn_loaders)

            priority = 50
            why = "候选 JAR 探测"
            if fn_has_exact_ldr and fn_has_mc:
                priority = 0
                why = "文件名同时匹配目标加载器与版本 %s" % target_mc
            elif fn_has_mc:
                priority = 10
                why = "文件名包含目标版本 %s" % target_mc
            elif fn_has_exact_ldr and blob_has_mc:
                priority = 15
                why = "文件名匹配加载器且 Release 说明包含 %s" % target_mc
            elif fn_has_exact_ldr:
                priority = 20
                why = "文件名匹配目标加载器 %s" % t_loader
            elif fn_has_relaxed_ldr and fn_has_mc:
                priority = 22
                why = "文件名匹配 Fabric 与 %s（Quilt 受限兼容）" % target_mc
            elif len(runnable) == 1:
                priority = 25
                why = "release 仅含一个可执行 jar 文件"
            elif blob_has_mc:
                priority = 30
                why = "release 标题/说明包含目标版本 %s" % target_mc
            scored.append((priority, idx, asset, why, fn_loaders))

        scored.sort(key=lambda t: (t[0], t[1]))
        return [(a, why, ldrs) for _p, _i, a, why, ldrs in scored], rejected

    def probe_releases(self, identity: ProjectIdentity, target_mc: str, target_loader: str,
                       ctx: QueryContext, stage_dir: Optional[str]) -> ProviderAttempt:
        repo = identity.project_id
        if not self.is_available(ctx):
            return ProviderAttempt(
                platform=self.name,
                status=ProviderStatus.SOURCE_UNAVAILABLE,
                identity=identity,
                error_detail=ctx.circuit_reason(self.name) or "GitHub 当前不可用",
            )
        if not stage_dir:
            return ProviderAttempt(
                platform=self.name,
                status=ProviderStatus.SOURCE_UNAVAILABLE,
                identity=identity,
                error_detail="缺少临时探测目录",
            )
        try:
            releases = self._fetch_releases(repo, ctx)
            if releases is not None and not isinstance(releases, list):
                raise ValueError("GitHub Release 响应格式异常: %s" % type(releases).__name__)
            releases = [r for r in (releases or []) if isinstance(r, dict)]
        except OperationCancelled:
            raise
        except (requests.RequestException, ValueError, TypeError) as e:
            return ProviderAttempt(
                platform=self.name,
                status=ProviderStatus.SOURCE_UNAVAILABLE,
                identity=identity,
                error_detail="GitHub Release 获取失败: %s" % e,
            )
        if not releases:
            return ProviderAttempt(
                platform=self.name,
                status=ProviderStatus.PROJECT_NOT_FOUND,
                identity=identity,
                reason="GitHub 仓库 %s 没有可用的 Release" % repo,
            )

        mc_date = _modrinth.mc_release_date(target_mc)
        limit = ctx.github_probe_limit
        probed_total = 0
        remaining_total = 0
        budget_exhausted = False
        rejected_all: list[RejectedCandidate] = []
        discovered_all: list[ReleaseArtifact] = []
        best_artifact: Optional[ReleaseArtifact] = None

        for rel in releases:
            ctx.raise_if_cancelled()
            if rel.get("draft"):
                continue
            pub = str(rel.get("published_at") or "")
            if mc_date and pub and pub < mc_date:
                continue

            ranked, pre_rejected = self._rank_release_assets(rel, target_mc, target_loader)
            rejected_all.extend(pre_rejected)
            if not ranked:
                continue

            tag = str(rel.get("tag_name") or rel.get("name") or "")
            blob = "%s %s %s" % (tag, rel.get("name") or "", rel.get("body") or "")
            blob_has_mc = _has_exact_mc_token(blob, target_mc)

            probed_in_release = 0
            found_exact_in_release = False
            for asset, why, fn_loaders in ranked:
                ctx.raise_if_cancelled()
                if probed_in_release >= limit:
                    rem = len(ranked) - probed_in_release
                    if rem > 0:
                        remaining_total += rem
                        budget_exhausted = True
                        if ctx.log:
                            ctx.log.warn(
                                "GitHub 仓库 %s (Release %s) 已达到探测上限 %d，仍有 %d 个候选文件未验证"
                                % (repo, tag or "?", limit, rem)
                            )
                    break

                url = str(asset.get("browser_download_url") or "")
                fname = str(asset.get("name") or "mod.jar")
                if not url:
                    continue
                probed_in_release += 1
                probed_total += 1

                with tempfile.TemporaryDirectory(prefix="mcmm_gh_probe_") as probe_dir:
                    ctx.raise_if_cancelled()
                    dest, dl_err = _modrinth.mr_download_file(
                        {"files": [{"filename": fname, "url": url}]}, probe_dir)
                    if not dest:
                        rejected_all.append(RejectedCandidate(
                            platform=self.name,
                            project_id=repo,
                            release_id=tag,
                            filename=fname,
                            reason="候选探测下载失败: %s" % (dl_err or "未知错误"),
                            status=ProviderStatus.VERSION_NOT_FOUND,
                        ))
                        continue

                    fn_has_mc = _has_exact_mc_token(fname, target_mc)
                    # Determine explicit version clues ONLY if filename or release tag/title explicitly names target_mc
                    declared_vers = [target_mc] if (fn_has_mc or blob_has_mc) else []
                    c_status, c_note, jar_meta = verify_jar_compatibility(
                        dest, target_mc, target_loader,
                        declared_versions=declared_vers,
                        declared_loaders=fn_loaders,
                        parse_jar=_modrinth.parse_mod_jar,
                    )
                    if c_status == CompatStatus.INCOMPATIBLE or not jar_meta:
                        rej_st = (ProviderStatus.LOADER_INCOMPATIBLE
                                  if "加载器" in (c_note or "")
                                  else ProviderStatus.VERSION_NOT_FOUND)
                        rejected_all.append(RejectedCandidate(
                            platform=self.name,
                            project_id=repo,
                            release_id=tag,
                            filename=fname,
                            reason=c_note or "JAR 内部不兼容目标环境",
                            status=rej_st,
                        ))
                        continue

                    # Keep validated artifact in isolated per-task stage_dir so Layer 3 doesn't re-download
                    staged_sub = tempfile.mkdtemp(prefix="gh_ok_", dir=stage_dir)
                    staged_file, stage_err = install_file_atomic(dest, staged_sub, fname)
                    if not staged_file:
                        rejected_all.append(RejectedCandidate(
                            platform=self.name,
                            project_id=repo,
                            release_id=tag,
                            filename=fname,
                            reason="暂存候选文件失败: %s" % stage_err,
                            status=ProviderStatus.VERSION_NOT_FOUND,
                        ))
                        continue

                    jar_kinds = jar_meta.get("kinds") or ([jar_meta["kind"]] if jar_meta.get("kind") else [])
                    art = ReleaseArtifact(
                        platform=self.name,
                        project_id=repo,
                        release_id=tag,
                        version_number=str(jar_meta.get("version") or tag or fname),
                        filename=fname,
                        download_url=url,
                        game_versions=declared_vers,
                        loaders=list(jar_kinds),
                        hashes={"sha1": file_sha1(staged_file)},
                        file_size=os.path.getsize(staged_file),
                        published_at=pub,
                        release_type="beta" if rel.get("prerelease") else "release",
                        compat_status=c_status,
                        compat_note=("从 GitHub release 获取（%s，发布于 %s，%s%s）"
                                     % (repo, (pub or "?")[:10], why,
                                        ("；" + c_note) if c_note else "")),
                        staged_path=staged_file,
                        probe_meta=jar_meta,
                        raw=rel,
                    )
                    discovered_all.append(art)
                    if best_artifact is None or _compat_rank(art.compat_status) < _compat_rank(best_artifact.compat_status):
                        best_artifact = art
                    if art.compat_status == CompatStatus.COMPATIBLE_EXACT:
                        found_exact_in_release = True
                        break

            if found_exact_in_release:
                break

        discovered_sorted = sort_artifacts_best_first(discovered_all)
        if best_artifact is not None and best_artifact.compat_status in (
            CompatStatus.COMPATIBLE_EXACT, CompatStatus.COMPATIBLE_RELAXED
        ):
            return ProviderAttempt(
                platform=self.name,
                status=ProviderStatus.MATCHED,
                identity=identity,
                artifact=best_artifact,
                discovered_projects=[identity],
                discovered_releases=discovered_sorted,
                rejected_candidates=rejected_all,
                reason=best_artifact.compat_note,
                probed_count=probed_total,
                remaining_candidates=remaining_total,
                budget_exhausted=budget_exhausted,
            )

        if budget_exhausted:
            return ProviderAttempt(
                platform=self.name,
                status=ProviderStatus.BUDGET_EXHAUSTED,
                identity=identity,
                artifact=best_artifact,
                discovered_projects=[identity],
                discovered_releases=discovered_sorted,
                rejected_candidates=rejected_all,
                reason=("GitHub 仓库 %s 已达到探测上限（每 Release 最多 %d 个，已探测 %d 个，剩余 %d 个未验证）"
                        % (repo, limit, probed_total, remaining_total)),
                probed_count=probed_total,
                remaining_candidates=remaining_total,
                budget_exhausted=True,
            )

        if best_artifact is not None and best_artifact.compat_status == CompatStatus.COMPATIBILITY_UNKNOWN:
            return ProviderAttempt(
                platform=self.name,
                status=ProviderStatus.COMPATIBILITY_UNKNOWN,
                identity=identity,
                artifact=best_artifact,
                discovered_projects=[identity],
                discovered_releases=discovered_sorted,
                rejected_candidates=rejected_all,
                reason="GitHub 候选文件缺少明确的 Minecraft 版本兼容声明，无法自动确认适配",
                probed_count=probed_total,
                remaining_candidates=0,
                budget_exhausted=False,
            )

        if rejected_all and all(r.status == ProviderStatus.LOADER_INCOMPATIBLE for r in rejected_all):
            return ProviderAttempt(
                platform=self.name,
                status=ProviderStatus.LOADER_INCOMPATIBLE,
                identity=identity,
                discovered_projects=[identity],
                rejected_candidates=rejected_all,
                reason="GitHub Release 中的候选文件均不兼容目标加载器 %s" % target_loader,
                probed_count=probed_total,
            )

        return ProviderAttempt(
            platform=self.name,
            status=ProviderStatus.VERSION_NOT_FOUND,
            identity=identity,
            discovered_projects=[identity],
            rejected_candidates=rejected_all,
            reason="GitHub 仓库 %s 未找到适配 %s (%s) 的发行文件" % (repo, target_mc, target_loader),
            probed_count=probed_total,
        )

    def list_releases(self, identity: ProjectIdentity, target_mc: str, target_loader: str,
                      ctx: QueryContext) -> list[ReleaseArtifact]:
        return []

    def lookup_by_hash(self, local_mod: LocalMod, ctx: QueryContext) -> Optional[ProjectIdentity]:
        return None

    def search_candidates(self, local_mod: LocalMod, target_mc: str, target_loader: str,
                          ctx: QueryContext) -> list[ProjectIdentity]:
        return []

    def get_project_links(self, identity: ProjectIdentity, ctx: QueryContext) -> dict[str, str]:
        return {"github": "https://github.com/%s" % identity.project_id,
                "source": "https://github.com/%s" % identity.project_id}


class JarContactLocator:
    name = "jar_contact"

    def locate(self, local_mod: LocalMod, ctx: QueryContext) -> list[ProjectHint]:
        hints: list[ProjectHint] = []
        seen: set[tuple[str, str]] = set()
        metas = [local_mod.meta]
        if local_mod.nested_rep:
            metas.append(local_mod.nested_rep)
        for m in metas:
            contact = m.get("contact")
            if not isinstance(contact, dict):
                continue
            for field_name in ("homepage", "sources", "issues"):
                val = str(contact.get(field_name) or "").strip()
                if not val:
                    continue
                mm = re.search(r"modrinth\.com/(?:mod|project|plugin)/([^/?#]+)", val)
                if mm:
                    slug = mm.group(1).strip()
                    key = ("modrinth", slug.lower())
                    if slug and key not in seen:
                        seen.add(key)
                        hints.append(ProjectHint(
                            platform="modrinth", identifier=slug, source=self.name,
                            evidence="jar contact.%s 指向 Modrinth (%s)" % (field_name, slug),
                            confidence_hint=0.95,
                        ))
                cm = re.search(r"curseforge\.com/minecraft/mc-mods/([^/?#]+)", val)
                if cm:
                    slug = cm.group(1).strip()
                    key = ("curseforge", slug.lower())
                    if slug and key not in seen:
                        seen.add(key)
                        hints.append(ProjectHint(
                            platform="curseforge", identifier=slug, source=self.name,
                            evidence="jar contact.%s 指向 CurseForge (%s)" % (field_name, slug),
                            confidence_hint=0.90,
                        ))
                gm = re.search(r"github\.com/([^/?#]+)/([^/?#]+)", val)
                if gm:
                    repo = _modrinth._clean_gh_repo(gm.group(1), gm.group(2))
                    if repo and not is_template_github_repo(repo):
                        key = ("github", repo.lower())
                        if key not in seen:
                            seen.add(key)
                            hints.append(ProjectHint(
                                platform="github", identifier=repo, source=self.name,
                                evidence="jar contact.%s 指向 GitHub (%s)" % (field_name, repo),
                                confidence_hint=0.90,
                            ))
        return hints


_MCMOD_LOCK = threading.Lock()
_MCMOD_LAST_TS = 0.0
_MCMOD_MIN_INTERVAL = 0.6


class McmodLocator:
    """Decision 3.6: mcmod.cn provides candidate hints ONLY, never final 1.0 confidence."""
    name = "mcmod"

    def locate(self, local_mod: LocalMod, ctx: QueryContext) -> list[ProjectHint]:
        global _MCMOD_LAST_TS
        import time as _time
        ctx.raise_if_cancelled()
        meta = local_mod.nested_rep if (local_mod.is_wrapper and local_mod.nested_rep) else local_mod.meta
        query = (meta.get("name") or meta.get("id") or "").strip()
        if not query:
            return []
        html_text = None
        for attempt in range(3):
            ctx.raise_if_cancelled()
            try:
                # Reserve throttle slot under lock, then sleep OUTSIDE lock with interruptible wait
                with _MCMOD_LOCK:
                    now = _time.monotonic()
                    target_ts = max(now, _MCMOD_LAST_TS + _MCMOD_MIN_INTERVAL)
                    wait = target_ts - now
                    _MCMOD_LAST_TS = target_ts
                if wait > 0:
                    ctx.cancel_token.wait_or_raise(wait)
                ctx.raise_if_cancelled()
                with bind_cancel_token(ctx.cancel_token):
                    class_url = _modrinth._mcmod_search(query)
                if not class_url:
                    # Retry once on transient anti-burst / empty response for non-ASCII or first attempt
                    if attempt == 0 and any(ord(ch) > 127 for ch in query):
                        raise RuntimeError("mcmod search returned empty, retrying")
                    return []
                ctx.raise_if_cancelled()
                r = _modrinth._SESSION.get(
                    class_url, headers={"User-Agent": USER_AGENT}, timeout=(8, 15),
                    proxies=effective_proxies(),
                )
                r.raise_for_status()
                r.encoding = "utf-8"
                html_text = r.text
                break
            except OperationCancelled:
                raise
            except Exception:
                ctx.raise_if_cancelled()
                if attempt == 2:
                    return []
                ctx.cancel_token.wait_or_raise(1.5 * (attempt + 1))
        if not html_text:
            return []

        # Compute rough title similarity (supports both CJK and ASCII titles)
        title_m = re.search(r"<h3[^>]*>(.*?)</h3>", html_text, re.S | re.I)
        sub_m = re.search(r"<h4[^>]*>(.*?)</h4>", html_text, re.S | re.I)
        page_titles = []
        for tm in (title_m, sub_m):
            if tm:
                clean = re.sub(r"<[^>]+>", "", tm.group(1)).strip()
                if clean:
                    page_titles.append(clean)
        best_sim = 0.65
        if page_titles:
            q_low = query.lower()
            q_norm = _modrinth._norm(query)
            id_norm = _modrinth._norm(meta.get("id") or "")
            sims = []
            for pt in page_titles:
                pt_low = pt.lower()
                if q_low and (q_low == pt_low or q_low in pt_low or pt_low in q_low):
                    sims.append(0.75)
                p_norm = _modrinth._norm(pt)
                if q_norm and p_norm:
                    sims.append(difflib.SequenceMatcher(None, q_norm, p_norm).ratio())
                    if q_norm in p_norm or p_norm in q_norm:
                        sims.append(0.75)
                if id_norm and p_norm:
                    sims.append(difflib.SequenceMatcher(None, id_norm, p_norm).ratio())
            if sims:
                best_sim = min(0.75, max(sims))

        hints: list[ProjectHint] = []
        seen: set[tuple[str, str]] = set()
        for m in re.finditer(r'href="//link\.mcmod\.cn/target/([A-Za-z0-9+/=]+)"', html_text):
            try:
                decoded = base64.b64decode(m.group(1)).decode("utf-8", "replace")
            except Exception:
                continue
            mm = re.search(r"modrinth\.com/(?:mod|project|plugin)/([^/?#]+)", decoded)
            if mm:
                slug = mm.group(1).strip()
                if ("modrinth", slug.lower()) not in seen:
                    seen.add(("modrinth", slug.lower()))
                    hints.append(ProjectHint(
                        platform="modrinth", identifier=slug, source=self.name,
                        evidence="通过 mcmod.cn 获取到 Modrinth 线索 (%s)" % slug,
                        confidence_hint=best_sim,
                    ))
            cm = re.search(r"curseforge\.com/minecraft/mc-mods/([^/?#]+)", decoded)
            if cm:
                slug = cm.group(1).strip()
                if ("curseforge", slug.lower()) not in seen:
                    seen.add(("curseforge", slug.lower()))
                    hints.append(ProjectHint(
                        platform="curseforge", identifier=slug, source=self.name,
                        evidence="通过 mcmod.cn 获取到 CurseForge 线索 (%s)" % slug,
                        confidence_hint=best_sim,
                    ))
            gm = re.search(r"github\.com/([^/?#]+)/([^/?#]+)", decoded)
            if gm:
                repo = _modrinth._clean_gh_repo(gm.group(1), gm.group(2))
                if repo and not is_template_github_repo(repo) and ("github", repo.lower()) not in seen:
                    seen.add(("github", repo.lower()))
                    hints.append(ProjectHint(
                        platform="github", identifier=repo, source=self.name,
                        evidence="通过 mcmod.cn 获取到 GitHub 线索 (%s)" % repo,
                        confidence_hint=best_sim,
                    ))
        return hints


def download_artifact_to_dir(artifact: ReleaseArtifact, dest_dir: str,
                             download_fn=None, cancel_token=None) -> tuple[Optional[str], Optional[str]]:
    """
    Download a ReleaseArtifact into `dest_dir` (isolated temp dir) and verify declared hash.
    If `artifact.staged_path` already exists on disk (already downloaded & verified during probe),
    reuses it without performing a duplicate network request.
    """
    token = cancel_token if cancel_token is not None else get_active_token()
    if token is not None:
        token.raise_if_cancelled()
    if artifact.staged_path and os.path.isfile(artifact.staged_path):
        return artifact.staged_path, None

    safe_name, fname_err = validate_download_filename(artifact.filename)
    if fname_err:
        return None, fname_err

    if not artifact.download_url:
        return None, "候选发行版本缺少下载地址"

    file_info = {
        "id": artifact.release_id,
        "version_number": artifact.version_number,
        "files": [{
            "primary": True,
            "filename": safe_name,
            "url": artifact.download_url,
            "hashes": dict(artifact.hashes),
        }],
    }
    ua = (artifact.download_headers or {}).get("User-Agent")
    dl = download_fn or _modrinth.mr_download_file
    if dl is _ORIG_MR_DOWNLOAD_FILE:
        dest, err = dl(file_info, dest_dir, ua=ua, cancel_token=token)
    else:
        dest, err = dl(file_info, dest_dir)
    if token is not None and token.is_cancelled():
        if dest and os.path.isfile(dest) and is_same_dir(os.path.dirname(dest), dest_dir):
            try:
                os.remove(dest)
            except OSError:
                pass
        raise OperationCancelled(token.reason)
    if not dest:
        return None, err or "下载失败"

    # Verify SHA1 if provided by platform metadata (only when valid 40-char hex)
    expected_sha1 = (artifact.hashes or {}).get("sha1")
    if expected_sha1 and _modrinth._is_valid_sha1(expected_sha1):
        actual_sha1 = file_sha1(dest)
        if actual_sha1.lower() != expected_sha1.lower():
            try:
                os.remove(dest)
            except OSError:
                pass
            return None, "文件 SHA1 校验失败（预期 %s，实际 %s）" % (expected_sha1[:12], actual_sha1[:12])
    return dest, None


def fetch_and_verify_artifact(
    artifact: ReleaseArtifact,
    target_mc: str,
    target_loader: str,
    dest_dir: str,
    *,
    download_fn=None,
    allow_relaxed: bool = True,
    allow_unknown: bool = False,
    approved_compat_override: bool = False,
    cancel_token=None,
) -> tuple[Optional[str], Optional[dict], Optional[CompatStatus], Optional[str]]:
    """
    Unified file acquisition & verification entry point (VER-05 / VER-06):
      1. Filename & path safety + download + content-length + SHA1 hash verification
      2. Valid ZIP / non-source JAR check + loader-specific metadata parse
      3. JAR internal loader & MC version compatibility verification
         (even when `approved_compat_override=True` after explicit user approval,
          steps 1 & 2 security/integrity checks are NEVER bypassed!).
    Returns: (verified_path, jar_meta, compat_status, error_message)
    """
    import shutil as _shutil
    import zipfile as _zipfile

    token = cancel_token if cancel_token is not None else get_active_token()
    if token is not None:
        token.raise_if_cancelled()

    dest, dl_err = download_artifact_to_dir(
        artifact, dest_dir, download_fn=download_fn, cancel_token=token)
    if token is not None:
        token.raise_if_cancelled()
    if not dest:
        return None, None, None, dl_err or "下载失败"

    # If reusing an already-staged file outside dest_dir, copy into dest_dir so caller owns lifecycle
    if artifact.staged_path and dest == artifact.staged_path and not is_same_dir(os.path.dirname(dest), dest_dir):
        local_copy = os.path.join(dest_dir, os.path.basename(dest))
        _shutil.copy2(dest, local_copy)
        dest = local_copy
        # Still verify SHA1 on staged copy if declared
        expected_sha1 = (artifact.hashes or {}).get("sha1")
        if expected_sha1 and _modrinth._is_valid_sha1(expected_sha1):
            if file_sha1(dest).lower() != expected_sha1.lower():
                try:
                    os.remove(dest)
                except OSError:
                    pass
                return None, None, None, "暂存文件 SHA1 校验失败"

    # Always verify valid ZIP / non-source JAR & parseable mod metadata (never bypassed)
    c_st, c_note, jar_meta = verify_jar_compatibility(
        dest, target_mc, target_loader,
        declared_versions=artifact.game_versions,
        declared_loaders=artifact.loaders,
        parse_jar=_modrinth.parse_mod_jar,
    )
    if not jar_meta:
        try:
            os.remove(dest)
        except OSError:
            pass
        return None, None, CompatStatus.INCOMPATIBLE, c_note or "候选文件无效或无法解析模组元数据"

    if approved_compat_override:
        # User explicitly approved version/identity risk for this specific artifact;
        # still reject hard loader mismatch (e.g. Forge-only JAR on Fabric).
        jar_kinds = jar_meta.get("kinds") or ([jar_meta["kind"]] if jar_meta.get("kind") else [])
        l_st, l_note = loader_compat(jar_kinds, target_loader)
        if l_st == CompatStatus.INCOMPATIBLE:
            try:
                os.remove(dest)
            except OSError:
                pass
            return None, None, CompatStatus.INCOMPATIBLE, l_note
        artifact.probe_meta = jar_meta
        return dest, jar_meta, c_st, None

    if c_st == CompatStatus.INCOMPATIBLE:
        try:
            os.remove(dest)
        except OSError:
            pass
        return None, None, c_st, c_note or "候选 JAR 不兼容目标环境"

    if c_st == CompatStatus.COMPATIBILITY_UNKNOWN and not allow_unknown:
        try:
            os.remove(dest)
        except OSError:
            pass
        return None, None, c_st, c_note or "候选 JAR 兼容性未知，禁止自动安装"

    if c_st == CompatStatus.COMPATIBLE_RELAXED and not allow_relaxed:
        try:
            os.remove(dest)
        except OSError:
            pass
        return None, None, c_st, c_note or "候选 JAR 仅为受限兼容，需人工确认"

    artifact.probe_meta = jar_meta
    return dest, jar_meta, c_st, None
