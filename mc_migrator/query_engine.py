import os
import re
import shutil
import tempfile
from typing import Any, Optional

from . import modrinth as _modrinth
from .cancellation import OperationCancelled
from .compat import combine_compat, loader_compat, mc_version_compat
from .core import ASK_CONF, HIGH_CONF
from .providers import (
    CurseForgeProvider,
    GitHubProvider,
    JarContactLocator,
    McmodLocator,
    ModrinthProvider,
    QueryContext,
    authors_relation,
    fetch_and_verify_artifact,
    is_template_github_repo,
)
from .query_models import (
    CompatStatus,
    DecisionAction,
    IdentityLevel,
    LocalMod,
    MatchResult,
    MigrationItemStatus,
    ProjectHint,
    ProjectIdentity,
    ProviderAttempt,
    ProviderStatus,
    ProviderUnavailableError,
    QueryCompletionState,
    RejectedCandidate,
    ReleaseArtifact,
)

_MAX_DOWNLOAD_FALLBACKS = 6


def _extract_github_repo_from_url(url: str) -> Optional[str]:
    if not url:
        return None
    m = re.search(r"github\.com/([^/?#]+)/([^/?#]+)", str(url))
    if not m:
        return None
    repo = _modrinth._clean_gh_repo(m.group(1), m.group(2))
    if not repo or is_template_github_repo(repo):
        return None
    return repo


def _local_github_repo(local_mod: LocalMod) -> Optional[str]:
    metas = [local_mod.meta]
    if local_mod.nested_rep:
        metas.append(local_mod.nested_rep)
    for m in metas:
        contact = (m or {}).get("contact")
        if not isinstance(contact, dict):
            continue
        for field in ("sources", "homepage", "issues"):
            repo = _extract_github_repo_from_url(str(contact.get(field) or ""))
            if repo:
                return repo
    return None


def _compare_repos(local_repo: Optional[str], remote_repo: Optional[str]) -> str:
    """Compare normalized owner/repo pairs: 'none' | 'same' | 'same_owner_diff_repo' | 'conflict'."""
    if not local_repo or not remote_repo:
        return "none"
    a = local_repo.strip().lower()
    b = remote_repo.strip().lower()
    if a == b:
        return "same"
    owner_a = a.split("/", 1)[0]
    owner_b = b.split("/", 1)[0]
    if owner_a and owner_a == owner_b:
        return "same_owner_diff_repo"
    return "conflict"


def _find_same_version_raw(raw_versions: list[dict], jar_version: str,
                           filter_mc: str, loader: str) -> Optional[dict]:
    if not jar_version:
        return None
    for v in raw_versions or []:
        if not _modrinth._same_version_number(v.get("version_number"), jar_version):
            continue
        l_st, _ = loader_compat(v.get("loaders", []), loader)
        if l_st == CompatStatus.INCOMPATIBLE:
            continue
        m_st, _ = mc_version_compat(v.get("game_versions", []), filter_mc)
        if m_st in (CompatStatus.COMPATIBLE_EXACT, CompatStatus.COMPATIBLE_RELAXED):
            return v
    return None


def _pick_source_version_raw(raw_versions: list[dict], filter_mc: str, loader: str) -> Optional[dict]:
    exact = None
    relaxed = None
    for v in raw_versions or []:
        l_st, _ = loader_compat(v.get("loaders", []), loader)
        m_st, _ = mc_version_compat(v.get("game_versions", []), filter_mc)
        st = combine_compat(m_st, l_st)
        if st == CompatStatus.COMPATIBLE_EXACT and exact is None:
            exact = v
            break
        if st == CompatStatus.COMPATIBLE_RELAXED and relaxed is None:
            relaxed = v
    return exact or relaxed


def _verify_same_version_sha1(same_raw: dict, local_sha1: str, stage_dir: Optional[str]) -> bool:
    """
    BUG-02 fix: Verify source-version SHA1 strictly for identity confirmation.
    Uses Modrinth API `hashes.sha1` (zero download) when valid; falls back to isolated
    temp download ONLY if API lacks a valid 40-hex SHA1. NEVER returns the source JAR path.
    """
    if not same_raw or not local_sha1:
        return False
    files = same_raw.get("files") or []
    f = next((x for x in files if x.get("primary")), files[0] if files else None)
    fsha = ((f or {}).get("hashes") or {}).get("sha1") or ""
    if _modrinth._is_valid_sha1(fsha):
        return fsha.lower() == local_sha1.lower()
    if stage_dir:
        with tempfile.TemporaryDirectory(prefix="mcmm_samever_") as tmp_dir:
            dest, _err = _modrinth.mr_download_file(same_raw, tmp_dir)
            if dest and _modrinth.sha1_of(dest).lower() == local_sha1.lower():
                return True
    return False


def classify_approval_category(identity: ProjectIdentity, artifact: ReleaseArtifact) -> str:
    """Categorize why a concrete candidate requires centralized user approval."""
    if identity.level == IdentityLevel.REJECTED or identity.repo_conflict:
        return "fork"
    if artifact.compat_status == CompatStatus.COMPATIBILITY_UNKNOWN:
        return "compatibility_unknown"
    if artifact.compat_status == CompatStatus.COMPATIBLE_RELAXED:
        return "version_mismatch"
    return "identity_uncertain"


def compute_completion_state(
    *,
    action: DecisionAction,
    budget_exhausted: bool,
    unavailable_platforms: dict[str, str],
    unattempted_platforms: dict[str, str],
    has_candidate: bool = False,
) -> QueryCompletionState:
    """
    Accurately classify query completion into the 5 distinct states (VER-08):
      - COMPLETED_MATCHED: reliable candidate found (or confirmed candidate with full search)
      - BUDGET_LIMITED: hit probe budget limit with unverified candidates remaining
      - PARTIAL_SOURCE_FAILED: one or more query channels failed / unavailable
      - UNATTEMPTED_CHANNELS: applicable channels remain unattempted (not early-stopped on match)
      - EXHAUSTED_NOT_FOUND: all applicable channels completed, no result found
    """
    if action == DecisionAction.AUTO_ACCEPT:
        return QueryCompletionState.COMPLETED_MATCHED
    if budget_exhausted:
        return QueryCompletionState.BUDGET_LIMITED
    if unavailable_platforms:
        return QueryCompletionState.PARTIAL_SOURCE_FAILED
    # Check whether any channel was genuinely unattempted (excluding "no github hint" / early-stop)
    real_unattempted = {
        k: v for k, v in (unattempted_platforms or {}).items()
        if "未发现 GitHub 仓库线索" not in str(v) and "提前终止" not in str(v)
    }
    if real_unattempted:
        return QueryCompletionState.UNATTEMPTED_CHANNELS
    if has_candidate:
        return QueryCompletionState.COMPLETED_MATCHED
    return QueryCompletionState.EXHAUSTED_NOT_FOUND


class IdentityEvaluator:
    """Layer 1: Evaluate and verify candidate project identity against LocalMod (VER-03 / VER-04)."""

    def evaluate_modrinth(self, identity: ProjectIdentity, local_mod: LocalMod,
                          modrinth: ModrinthProvider, filter_mc: str, loader: str,
                          ctx: QueryContext, stage_dir: Optional[str]) -> ProjectIdentity:
        if identity.level == IdentityLevel.VERIFIED:
            identity.corroborated = True
            return identity

        meta_used = (identity.raw.get("matched_meta")
                     if isinstance(identity.raw, dict) else None) or local_mod.meta
        jar_version = str(meta_used.get("version") or "").strip()
        jar_authors = meta_used.get("authors") or []
        local_repo = _local_github_repo(local_mod)

        raw_versions: Optional[list[dict]] = None

        def _get_all_raw() -> list[dict]:
            nonlocal raw_versions
            if raw_versions is None:
                raw_versions = modrinth.fetch_all_raw_versions(identity.project_id, ctx)
            return raw_versions

        # 1. Wrapper nested representative JAR same-version SHA1 check (zero-download via API hash)
        if local_mod.is_wrapper and local_mod.nested_rep:
            rep_ver = str(local_mod.nested_rep.get("version") or "").strip()
            rep_sha1 = str(local_mod.nested_rep.get("sha1") or "").strip()
            if rep_ver and rep_sha1:
                try:
                    same = _find_same_version_raw(_get_all_raw(), rep_ver, filter_mc, loader)
                except ProviderUnavailableError:
                    same = None
                if same and _verify_same_version_sha1(same, rep_sha1, stage_dir):
                    identity.level = IdentityLevel.VERIFIED
                    identity.confidence = 1.0
                    identity.corroborated = True
                    identity.evidences.append(
                        "wrapper 内嵌 jar 同版本号 %s 且文件 sha1 完全一致" % rep_ver
                    )
                    return identity

        # 2. Repository URL comparison (VER-03): detect Fork and unverified same-owner repo mismatch!
        repo_rel = "none"
        repo_unverified_diff = False
        if local_repo and identity.confidence >= ASK_CONF:
            links = modrinth.get_project_links(identity, ctx)
            remote_repo = _extract_github_repo_from_url(links.get("source", ""))
            repo_rel = _compare_repos(local_repo, remote_repo)
            if repo_rel == "same":
                identity.corroborated = True
                identity.evidences.append("源码仓库地址一致 (%s)" % local_repo)
            elif repo_rel == "same_owner_diff_repo":
                # Same GitHub owner with DIFFERENT repo name is NOT automatically a rename!
                # Verify via same-version binary SHA1 before trusting it as a migration/rename.
                if jar_version:
                    try:
                        same = _find_same_version_raw(_get_all_raw(), jar_version, filter_mc, loader)
                    except ProviderUnavailableError:
                        same = None
                    if same and _verify_same_version_sha1(same, local_mod.sha1, stage_dir):
                        identity.level = IdentityLevel.VERIFIED
                        identity.confidence = 1.0
                        identity.corroborated = True
                        identity.evidences.append(
                            "同所有者不同仓库但同版本号 %s 且文件 sha1 完全一致（已验证仓库重命名/迁移）"
                            % jar_version
                        )
                        return identity
                repo_unverified_diff = True
                identity.corroborated = False
                identity.evidences.append(
                    "同一所有者下不同仓库（本地 %s vs 平台 %s），缺少迁移佐证，不可仅凭所有者一致自动认定为同一项目"
                    % (local_repo, remote_repo)
                )
            elif repo_rel == "conflict":
                # Check if same-version SHA1 proves exact mirror/re-upload of identical binary
                if jar_version:
                    try:
                        same = _find_same_version_raw(_get_all_raw(), jar_version, filter_mc, loader)
                    except ProviderUnavailableError:
                        same = None
                    if same and _verify_same_version_sha1(same, local_mod.sha1, stage_dir):
                        identity.level = IdentityLevel.VERIFIED
                        identity.confidence = 1.0
                        identity.corroborated = True
                        identity.evidences.append(
                            "仓库地址不同但同版本号 %s 且文件 sha1 完全一致（镜像/迁移）" % jar_version
                        )
                        return identity
                if ctx.ignore_fork:
                    identity.level = IdentityLevel.PROBABLE
                    identity.corroborated = True
                    identity.repo_conflict = False
                    identity.confidence = max(identity.confidence, HIGH_CONF)
                    identity.evidences.append(
                        "源码仓库冲突（%s vs %s），已按选项忽略（疑似 fork 版，请留意）"
                        % (local_repo, remote_repo)
                    )
                    return identity
                identity.repo_conflict = True
                identity.level = IdentityLevel.REJECTED
                identity.corroborated = False
                identity.confidence = 0.0
                identity.evidences.append(
                    "源码仓库地址冲突（本地 %s vs 平台 %s，疑似 fork 版模组）"
                    % (local_repo, remote_repo)
                )
                return identity

        # 3. Author verification & fork guard for candidates >= ASK_CONF
        if identity.confidence >= ASK_CONF and jar_authors and stage_dir:
            rel_hit = authors_relation(jar_authors, identity.authors)
            if rel_hit == "exact":
                identity.evidences.append("作者校验通过")
                identity.level = IdentityLevel.PROBABLE
                if identity.confidence >= HIGH_CONF and not repo_unverified_diff:
                    identity.corroborated = True
                return identity

            try:
                all_raw = _get_all_raw()
            except ProviderUnavailableError:
                all_raw = []

            src_cand = _pick_source_version_raw(all_raw, filter_mc, loader)
            if src_cand:
                with tempfile.TemporaryDirectory(prefix="mcmm_auth_") as auth_dir:
                    dest, _err = _modrinth.mr_download_file(src_cand, auth_dir)
                    cm = _modrinth.parse_mod_jar(dest) if dest else None
                if cm and cm.get("authors"):
                    rel = authors_relation(jar_authors, cm["authors"])
                    if rel == "exact":
                        identity.evidences.append("作者校验通过")
                        identity.level = IdentityLevel.PROBABLE
                        if identity.confidence >= HIGH_CONF and not repo_unverified_diff:
                            identity.corroborated = True
                        return identity
                    if rel == "overlap":
                        # Author overlap avoids false Fork rejection, but is NOT sufficient
                        # standalone corroboration for AUTO_ACCEPT (a fork often retains upstream authors).
                        identity.evidences.append(
                            "作者列表存在交集（未完全一致，不作为独立充分身份佐证）"
                        )
                        identity.level = IdentityLevel.PROBABLE
                        return identity
                    # Disjoint authors: check same-version SHA1 before declaring fork
                    if jar_version:
                        same = _find_same_version_raw(all_raw, jar_version, filter_mc, loader)
                        if same and _verify_same_version_sha1(same, local_mod.sha1, stage_dir):
                            identity.level = IdentityLevel.VERIFIED
                            identity.confidence = 1.0
                            identity.corroborated = True
                            identity.evidences.append(
                                "作者不一致，但同版本号 %s 且文件 sha1 完全一致（原版文件）" % jar_version
                            )
                            return identity
                    if ctx.ignore_fork:
                        identity.level = IdentityLevel.PROBABLE
                        identity.corroborated = True
                        identity.confidence = max(identity.confidence, HIGH_CONF)
                        identity.evidences.append("作者校验未通过，已按选项忽略（疑似 fork 版，请留意）")
                        return identity
                    identity.level = IdentityLevel.REJECTED
                    identity.corroborated = False
                    identity.confidence = 0.0
                    identity.evidences.append("作者不一致（疑似 fork 版模组）")
                    return identity

        # 4. Unverified same-owner different repo: keep PROBABLE but NEVER corroborated
        if repo_unverified_diff:
            identity.corroborated = False
            identity.level = IdentityLevel.PROBABLE if identity.confidence >= ASK_CONF else IdentityLevel.UNCERTAIN
            return identity

        # VER-04: Pure name/Mod ID similarity WITHOUT corroboration NEVER sets corroborated=True!
        if identity.confidence >= ASK_CONF and identity.level != IdentityLevel.REJECTED:
            identity.level = IdentityLevel.PROBABLE
        elif identity.confidence < ASK_CONF:
            identity.level = IdentityLevel.UNCERTAIN
        return identity

    def evaluate_curseforge(self, identity: ProjectIdentity, local_mod: LocalMod,
                            ctx: QueryContext) -> ProjectIdentity:
        if identity.level == IdentityLevel.VERIFIED:
            identity.corroborated = True
            return identity
        if identity.confidence < ASK_CONF:
            identity.level = IdentityLevel.UNCERTAIN
            identity.corroborated = False
            return identity

        local_repo = _local_github_repo(local_mod)
        remote_repo = _extract_github_repo_from_url(identity.source_url)
        repo_rel = _compare_repos(local_repo, remote_repo)
        repo_unverified_diff = False
        if repo_rel == "same":
            identity.corroborated = True
            identity.evidences.append("CurseForge 源码仓库一致 (%s)" % local_repo)
        elif repo_rel == "same_owner_diff_repo":
            repo_unverified_diff = True
            identity.corroborated = False
            identity.evidences.append(
                "CurseForge 同一所有者下不同仓库（本地 %s vs 平台 %s），缺少迁移佐证"
                % (local_repo, remote_repo)
            )
        elif repo_rel == "conflict":
            if ctx.ignore_fork:
                identity.corroborated = True
                identity.repo_conflict = False
                identity.evidences.append(
                    "CurseForge 源码仓库冲突（%s vs %s），已按选项忽略" % (local_repo, remote_repo)
                )
            else:
                identity.repo_conflict = True
                identity.level = IdentityLevel.REJECTED
                identity.corroborated = False
                identity.confidence = 0.0
                identity.evidences.append(
                    "CurseForge 源码仓库冲突（本地 %s vs 平台 %s，疑似 fork 版模组）"
                    % (local_repo, remote_repo)
                )
                return identity

        jar_authors = local_mod.meta.get("authors") or []
        if jar_authors and identity.authors:
            rel = authors_relation(jar_authors, identity.authors)
            if rel == "exact":
                identity.evidences.append("CurseForge 作者校验通过")
                if identity.confidence >= HIGH_CONF and not repo_unverified_diff:
                    identity.corroborated = True
            elif rel == "overlap":
                identity.evidences.append("CurseForge 作者存在交集（不作为独立充分身份佐证）")
            elif rel == "disjoint":
                if ctx.ignore_fork:
                    identity.corroborated = True
                    identity.evidences.append("CurseForge 作者校验未通过，已按选项忽略（疑似 fork 版）")
                else:
                    identity.level = IdentityLevel.REJECTED
                    identity.corroborated = False
                    identity.confidence = 0.0
                    identity.evidences.append("CurseForge 作者不一致（疑似 fork 版模组）")
                    return identity
        if repo_unverified_diff:
            identity.corroborated = False
        if identity.level != IdentityLevel.UNCERTAIN:
            identity.level = IdentityLevel.PROBABLE
        return identity


def evaluate_decision(identity: ProjectIdentity, artifact: ReleaseArtifact) -> tuple[DecisionAction, str]:
    """
    Combine Layer 1 (identity) + Layer 2 (compatibility) into a clear decision (VER-03 / VER-04).
    Pure name/Mod ID similarity without independent corroboration NEVER yields AUTO_ACCEPT.
    """
    if identity.level == IdentityLevel.REJECTED or identity.repo_conflict:
        return DecisionAction.UNRESOLVED, "；".join(identity.evidences) or "项目身份被拒绝（疑似 fork）"
    if artifact.compat_status == CompatStatus.INCOMPATIBLE:
        return DecisionAction.UNRESOLVED, artifact.compat_note or "候选版本不兼容"
    if identity.confidence < ASK_CONF and identity.level != IdentityLevel.VERIFIED:
        return DecisionAction.UNRESOLVED, "身份置信度不足 (%.2f)" % identity.confidence

    if artifact.compat_status == CompatStatus.COMPATIBILITY_UNKNOWN:
        return (DecisionAction.NEED_CONFIRM,
                artifact.compat_note or "候选文件缺少明确的兼容声明，无法自动确认适配")

    if artifact.compat_status == CompatStatus.COMPATIBLE_RELAXED:
        return (DecisionAction.NEED_CONFIRM,
                artifact.compat_note or "候选版本为小版本/受限兼容，需集中审批确认")

    # CompatStatus.COMPATIBLE_EXACT
    if identity.level == IdentityLevel.VERIFIED:
        return DecisionAction.AUTO_ACCEPT, "；".join(identity.evidences) or "精确身份与版本匹配"
    if identity.level == IdentityLevel.PROBABLE and identity.corroborated and identity.confidence >= HIGH_CONF:
        return DecisionAction.AUTO_ACCEPT, "；".join(identity.evidences) or "已验证身份且精确适配"

    ev_str = "；".join(identity.evidences)
    if not identity.corroborated:
        return (DecisionAction.NEED_CONFIRM,
                "仅有启发式名称/Mod ID 匹配（%s），缺少哈希/作者/仓库等身份佐证，需人工审批" % ev_str)
    return (DecisionAction.NEED_CONFIRM,
            "身份待确认（%s），需人工审批" % ev_str)


def _confirm_priority(identity: ProjectIdentity, artifact: ReleaseArtifact) -> tuple[int, int, int, float]:
    """Lower tuple = better NEED_CONFIRM candidate."""
    compat_order = {
        CompatStatus.COMPATIBLE_EXACT: 0,
        CompatStatus.COMPATIBLE_RELAXED: 1,
        CompatStatus.COMPATIBILITY_UNKNOWN: 2,
    }.get(artifact.compat_status, 3)
    corr_order = 0 if identity.corroborated else 1
    id_order = {
        IdentityLevel.VERIFIED: 0,
        IdentityLevel.PROBABLE: 1,
        IdentityLevel.UNCERTAIN: 2,
        IdentityLevel.REJECTED: 3,
    }.get(identity.level, 4)
    return (compat_order, corr_order, id_order, -identity.confidence)


class QueryOrchestrator:
    """Multi-platform mod query orchestrator with strict three-layer separation."""

    def __init__(self, *, modrinth: Optional[ModrinthProvider] = None,
                 curseforge: Optional[CurseForgeProvider] = None,
                 github: Optional[GitHubProvider] = None,
                 locators: Optional[list] = None,
                 evaluator: Optional[IdentityEvaluator] = None):
        self.modrinth = modrinth or ModrinthProvider()
        self.curseforge = curseforge or CurseForgeProvider()
        self.github = github or GitHubProvider()
        self.jar_locator = JarContactLocator()
        self.mcmod_locator = McmodLocator()
        self.extra_locators = list(locators) if locators is not None else []
        self.evaluator = evaluator or IdentityEvaluator()

    def _add_github_hint(self, hints: list[ProjectHint], seen: set[str],
                         repo: Optional[str], source: str, evidence: str, conf: float):
        if not repo or is_template_github_repo(repo):
            return
        key = repo.lower()
        if key in seen:
            return
        seen.add(key)
        hints.append(ProjectHint(
            platform="github", identifier=repo, source=source,
            evidence=evidence, confidence_hint=conf,
        ))

    def _evaluate_release_list(
        self,
        identity: ProjectIdentity,
        releases: list[ReleaseArtifact],
        rejected_out: list[RejectedCandidate],
        fallback_out: list[tuple[ProjectIdentity, ReleaseArtifact]],
        best_confirm: Optional[tuple[tuple, ProjectIdentity, ReleaseArtifact, str]],
    ) -> tuple[Optional[ReleaseArtifact], ProviderStatus, str,
               Optional[tuple[tuple, ProjectIdentity, ReleaseArtifact, str]]]:
        """Screen a project's releases and update fallback_out & best_confirm."""
        saw_loader_incompat = False
        saw_ver_incompat = False
        saw_unknown = False
        auto_art: Optional[ReleaseArtifact] = None

        for art in releases:
            if art.compat_status == CompatStatus.INCOMPATIBLE:
                if "加载器" in (art.compat_note or ""):
                    saw_loader_incompat = True
                    rej_st = ProviderStatus.LOADER_INCOMPATIBLE
                else:
                    saw_ver_incompat = True
                    rej_st = ProviderStatus.VERSION_NOT_FOUND
                rejected_out.append(RejectedCandidate(
                    platform=identity.platform,
                    project_id=identity.project_id,
                    release_id=art.release_id,
                    filename=art.filename,
                    reason=art.compat_note or "不兼容目标环境",
                    status=rej_st,
                ))
                continue

            action, why = evaluate_decision(identity, art)
            if action == DecisionAction.AUTO_ACCEPT:
                if auto_art is None:
                    auto_art = art
                else:
                    fallback_out.append((identity, art))
            elif action == DecisionAction.NEED_CONFIRM:
                if art.compat_status == CompatStatus.COMPATIBILITY_UNKNOWN:
                    saw_unknown = True
                fallback_out.append((identity, art))
                prio = _confirm_priority(identity, art)
                if best_confirm is None or prio < best_confirm[0]:
                    best_confirm = (prio, identity, art, why)
            else:
                rejected_out.append(RejectedCandidate(
                    platform=identity.platform,
                    project_id=identity.project_id,
                    release_id=art.release_id,
                    filename=art.filename,
                    reason=why,
                    status=ProviderStatus.IDENTITY_UNCERTAIN,
                ))

        if auto_art is not None:
            return auto_art, ProviderStatus.MATCHED, "；".join(identity.evidences) or "精确匹配", best_confirm
        if best_confirm is not None and best_confirm[1].canonical_key == identity.canonical_key:
            st = ProviderStatus.COMPATIBILITY_UNKNOWN if saw_unknown else ProviderStatus.MATCHED
            return None, st, best_confirm[3], best_confirm
        if saw_loader_incompat and not saw_ver_incompat:
            return None, ProviderStatus.LOADER_INCOMPATIBLE, "项目存在发行文件但无匹配目标加载器的版本", best_confirm
        return None, ProviderStatus.VERSION_NOT_FOUND, "已识别项目，但无适配目标版本的发行文件", best_confirm

    def _dedup_fallbacks(self, primary: Optional[tuple[ProjectIdentity, ReleaseArtifact]],
                         fallbacks: list[tuple[ProjectIdentity, ReleaseArtifact]]) -> list[tuple[ProjectIdentity, ReleaseArtifact]]:
        seen: set[tuple[str, str, str]] = set()
        if primary is not None:
            seen.add((primary[0].canonical_key, primary[1].release_id, primary[1].filename))
        out = []
        for ident, art in fallbacks:
            k = (ident.canonical_key, art.release_id, art.filename)
            if k in seen:
                continue
            seen.add(k)
            out.append((ident, art))
        return out

    def query_mod(self, local_mod: LocalMod, target_mc: str, target_loader: str,
                  ctx: QueryContext, *, src_mc_version: Optional[str] = None,
                  stage_dir: Optional[str] = None,
                  skip_platforms: Optional[set[str]] = None) -> MatchResult:
        filter_mc = src_mc_version or target_mc
        skip_platforms = set(skip_platforms or set())

        attempts: list[ProviderAttempt] = []
        attempted_platforms: list[str] = []
        unattempted_platforms: dict[str, str] = {}
        discovered_projects: list[ProjectIdentity] = []
        discovered_releases: list[ReleaseArtifact] = []
        rejected_candidates: list[RejectedCandidate] = []
        unavailable_platforms: dict[str, str] = {}
        fallback_candidates: list[tuple[ProjectIdentity, ReleaseArtifact]] = []
        best_confirm: Optional[tuple[tuple, ProjectIdentity, ReleaseArtifact, str]] = None
        fork_candidates: list[tuple[ProjectIdentity, ReleaseArtifact, str]] = []
        budget_exhausted = False
        probe_summary: dict[str, Any] = {}

        checked_mr_ids: set[str] = set()
        checked_cf_ids: set[str] = set()
        gh_hints: list[ProjectHint] = []
        seen_gh_repos: set[str] = set()
        rejected_gh_repos: set[str] = set()
        mr_hints: list[ProjectHint] = []
        cf_hints: list[ProjectHint] = []

        # Collect local JAR contact hints (zero network)
        for h in self.jar_locator.locate(local_mod, ctx):
            if h.platform == "github":
                self._add_github_hint(gh_hints, seen_gh_repos, h.identifier, h.source, h.evidence, h.confidence_hint)
            elif h.platform == "modrinth":
                mr_hints.append(h)
            elif h.platform == "curseforge":
                cf_hints.append(h)

        def _mark_attempted(plat: str):
            if plat not in attempted_platforms:
                attempted_platforms.append(plat)

        def _finish_auto(ident: ProjectIdentity, art: ReleaseArtifact, reason: str) -> MatchResult:
            for p in ("modrinth", "curseforge", "mcmod", "github"):
                if p not in attempted_platforms and p not in unattempted_platforms:
                    unattempted_platforms[p] = "已由 %s 精确命中提前终止" % ident.platform
            fb = self._dedup_fallbacks((ident, art), fallback_candidates)
            auto_warnings = [ev for ev in (ident.evidences or []) if "已按选项忽略" in ev]
            return MatchResult(
                action=DecisionAction.AUTO_ACCEPT,
                final_status=MigrationItemStatus.SUCCESS,
                identity=ident,
                artifact=art,
                reason=reason,
                warnings=auto_warnings,
                attempts=attempts,
                attempted_platforms=attempted_platforms,
                unattempted_platforms=unattempted_platforms,
                discovered_projects=discovered_projects,
                discovered_releases=discovered_releases,
                rejected_candidates=rejected_candidates,
                unavailable_platforms=unavailable_platforms,
                budget_exhausted=budget_exhausted,
                exhausted=True,
                completion_state=QueryCompletionState.COMPLETED_MATCHED,
                probe_summary=probe_summary,
                fallback_candidates=fb,
            )

        def _record_fork_approval_candidate(ident: ProjectIdentity, provider_releases: list[ReleaseArtifact]):
            for art in provider_releases:
                if art.compat_status in (CompatStatus.COMPATIBLE_EXACT, CompatStatus.COMPATIBLE_RELAXED):
                    fork_candidates.append((ident, art, "；".join(ident.evidences) or "疑似 fork 版模组"))
                    break

        def _try_modrinth_identity(ident: ProjectIdentity) -> Optional[MatchResult]:
            nonlocal best_confirm
            ctx.raise_if_cancelled()
            if ident.project_id in checked_mr_ids:
                return None
            checked_mr_ids.add(ident.project_id)
            discovered_projects.append(ident)

            ident = self.evaluator.evaluate_modrinth(
                ident, local_mod, self.modrinth, filter_mc, target_loader, ctx, stage_dir)
            if ident.level == IdentityLevel.REJECTED:
                reason_fork = "；".join(ident.evidences) or "作者不一致（疑似 fork 版模组）"
                rejected_candidates.append(RejectedCandidate(
                    platform="modrinth", project_id=ident.project_id,
                    reason=reason_fork,
                    status=ProviderStatus.IDENTITY_REJECTED_FORK,
                ))
                attempts.append(ProviderAttempt(
                    platform="modrinth", status=ProviderStatus.IDENTITY_REJECTED_FORK,
                    identity=ident, discovered_projects=[ident],
                    reason=reason_fork,
                ))
                # Record concrete upstream release for batch fork approval (if Fork repo has no release)
                try:
                    up_rels = self.modrinth.list_releases(ident, target_mc, target_loader, ctx)
                    _record_fork_approval_candidate(ident, up_rels)
                except ProviderUnavailableError:
                    pass
                # Never promote a REJECTED upstream project's source_url into a corroborated GitHub hint!
                links = self.modrinth.get_project_links(ident, ctx)
                gh_r = _extract_github_repo_from_url(links.get("source", ""))
                if gh_r:
                    rejected_gh_repos.add(gh_r.lower())
                return None

            if ident.confidence < ASK_CONF and ident.level != IdentityLevel.VERIFIED:
                rejected_candidates.append(RejectedCandidate(
                    platform="modrinth", project_id=ident.project_id,
                    reason="置信度不足 (%.2f)" % ident.confidence,
                    status=ProviderStatus.IDENTITY_UNCERTAIN,
                ))
                attempts.append(ProviderAttempt(
                    platform="modrinth", status=ProviderStatus.IDENTITY_UNCERTAIN,
                    identity=ident, discovered_projects=[ident],
                    reason="置信度不足 (%.2f)" % ident.confidence,
                ))
                return None

            releases = self.modrinth.list_releases(ident, target_mc, target_loader, ctx)
            discovered_releases.extend(releases)
            auto_art, st, why, best_confirm = self._evaluate_release_list(
                ident, releases, rejected_candidates, fallback_candidates, best_confirm)
            attempts.append(ProviderAttempt(
                platform="modrinth", status=st, identity=ident,
                artifact=auto_art, discovered_projects=[ident],
                discovered_releases=releases, reason=why,
            ))
            if auto_art is not None:
                return _finish_auto(ident, auto_art, why)

            # Harvest source_url for GitHub fallback ONLY when Modrinth lacks an exact-compat release
            has_exact_here = any(r.compat_status == CompatStatus.COMPATIBLE_EXACT for r in releases)
            if not has_exact_here:
                links = self.modrinth.get_project_links(ident, ctx)
                gh_r = _extract_github_repo_from_url(links.get("source", ""))
                if gh_r:
                    self._add_github_hint(
                        gh_hints, seen_gh_repos, gh_r, "modrinth_source_url",
                        "来自 Modrinth 项目 %s 的 source_url" % ident.project_id,
                        min(0.90, ident.confidence) if ident.corroborated else min(0.75, ident.confidence),
                    )
            return None

        def _try_curseforge_identity(ident: ProjectIdentity) -> Optional[MatchResult]:
            nonlocal best_confirm
            if ident.project_id in checked_cf_ids:
                return None
            checked_cf_ids.add(ident.project_id)
            discovered_projects.append(ident)

            ident = self.evaluator.evaluate_curseforge(ident, local_mod, ctx)
            if ident.level == IdentityLevel.REJECTED:
                reason_fork = "；".join(ident.evidences) or "CurseForge 作者不一致（疑似 fork 版模组）"
                rejected_candidates.append(RejectedCandidate(
                    platform="curseforge", project_id=ident.project_id,
                    reason=reason_fork,
                    status=ProviderStatus.IDENTITY_REJECTED_FORK,
                ))
                attempts.append(ProviderAttempt(
                    platform="curseforge", status=ProviderStatus.IDENTITY_REJECTED_FORK,
                    identity=ident, discovered_projects=[ident],
                    reason=reason_fork,
                ))
                try:
                    up_rels = self.curseforge.list_releases(ident, target_mc, target_loader, ctx)
                    _record_fork_approval_candidate(ident, up_rels)
                except ProviderUnavailableError:
                    pass
                return None

            if ident.confidence < ASK_CONF and ident.level != IdentityLevel.VERIFIED:
                rejected_candidates.append(RejectedCandidate(
                    platform="curseforge", project_id=ident.project_id,
                    reason="CurseForge 匹配度不足 (%.2f)" % ident.confidence,
                    status=ProviderStatus.IDENTITY_UNCERTAIN,
                ))
                attempts.append(ProviderAttempt(
                    platform="curseforge", status=ProviderStatus.IDENTITY_UNCERTAIN,
                    identity=ident, discovered_projects=[ident],
                    reason="CurseForge 匹配度不足 (%.2f)" % ident.confidence,
                ))
                return None

            releases = self.curseforge.list_releases(ident, target_mc, target_loader, ctx)
            discovered_releases.extend(releases)
            auto_art, st, why, best_confirm = self._evaluate_release_list(
                ident, releases, rejected_candidates, fallback_candidates, best_confirm)
            attempts.append(ProviderAttempt(
                platform="curseforge", status=st, identity=ident,
                artifact=auto_art, discovered_projects=[ident],
                discovered_releases=releases, reason=why,
            ))
            if auto_art is not None:
                return _finish_auto(ident, auto_art, why)

            has_exact_here = any(r.compat_status == CompatStatus.COMPATIBLE_EXACT for r in releases)
            if not has_exact_here:
                gh_r = _extract_github_repo_from_url(ident.source_url)
                if gh_r:
                    self._add_github_hint(
                        gh_hints, seen_gh_repos, gh_r, "curseforge_source_url",
                        "来自 CurseForge 项目 %s 的 sourceUrl" % ident.project_id,
                        min(0.85, ident.confidence) if ident.corroborated else min(0.75, ident.confidence),
                    )
            return None

        # === Stage 1: Modrinth ===
        ctx.raise_if_cancelled()
        if "modrinth" in skip_platforms:
            unattempted_platforms["modrinth"] = "调用方跳过 Modrinth"
        elif not self.modrinth.is_available(ctx):
            reason_u = ctx.circuit_reason("modrinth") or "Modrinth 不可用"
            unavailable_platforms["modrinth"] = reason_u
            unattempted_platforms["modrinth"] = reason_u
            attempts.append(ProviderAttempt(
                platform="modrinth", status=ProviderStatus.SOURCE_UNAVAILABLE, error_detail=reason_u))
        else:
            _mark_attempted("modrinth")
            try:
                sha_ident = self.modrinth.lookup_by_hash(local_mod, ctx)
                if sha_ident is not None:
                    res = _try_modrinth_identity(sha_ident)
                    if res is not None:
                        return res
                else:
                    for h in mr_hints:
                        hint_ident = self.modrinth.lookup_by_id(
                            h.identifier, ctx, source_evidence=h.evidence,
                            confidence_hint=h.confidence_hint)
                        if hint_ident is not None:
                            res = _try_modrinth_identity(hint_ident)
                            if res is not None:
                                return res
                    cands = self.modrinth.search_candidates(local_mod, target_mc, target_loader, ctx)
                    if not cands and not checked_mr_ids:
                        attempts.append(ProviderAttempt(
                            platform="modrinth", status=ProviderStatus.PROJECT_NOT_FOUND,
                            reason="Modrinth 无搜索结果"))
                    else:
                        for cand in cands[:3]:
                            was_high_exact = cand.confidence >= HIGH_CONF
                            res = _try_modrinth_identity(cand)
                            if res is not None:
                                return res
                            if was_high_exact and cand.level == IdentityLevel.REJECTED:
                                break
            except ProviderUnavailableError as e:
                if e.circuit_break:
                    ctx.trip_circuit("modrinth", e.detail)
                unavailable_platforms["modrinth"] = e.detail
                attempts.append(ProviderAttempt(
                    platform="modrinth", status=ProviderStatus.SOURCE_UNAVAILABLE,
                    error_detail=e.detail, reason=e.detail))

        # === Stage 2: CurseForge ===
        ctx.raise_if_cancelled()
        if "curseforge" in skip_platforms:
            unattempted_platforms["curseforge"] = "调用方跳过 CurseForge"
        elif not self.curseforge.is_available(ctx):
            reason_u = ctx.circuit_reason("curseforge") or "CurseForge 不可用或未配置 API Key"
            unavailable_platforms["curseforge"] = reason_u
            unattempted_platforms["curseforge"] = reason_u
            attempts.append(ProviderAttempt(
                platform="curseforge", status=ProviderStatus.SOURCE_UNAVAILABLE, error_detail=reason_u))
        else:
            _mark_attempted("curseforge")
            try:
                fp_ident = self.curseforge.lookup_by_hash(local_mod, ctx)
                if fp_ident is not None:
                    res = _try_curseforge_identity(fp_ident)
                    if res is not None:
                        return res
                for h in cf_hints:
                    hint_ident = self.curseforge.lookup_by_slug(
                        h.identifier, target_mc, target_loader, ctx,
                        source_evidence=h.evidence, confidence_hint=h.confidence_hint)
                    if hint_ident is not None:
                        res = _try_curseforge_identity(hint_ident)
                        if res is not None:
                            return res
                cf_cands = self.curseforge.search_candidates(local_mod, target_mc, target_loader, ctx)
                if not cf_cands and not checked_cf_ids:
                    attempts.append(ProviderAttempt(
                        platform="curseforge", status=ProviderStatus.PROJECT_NOT_FOUND,
                        reason="CurseForge 无搜索结果"))
                else:
                    for cand in cf_cands[:3]:
                        res = _try_curseforge_identity(cand)
                        if res is not None:
                            return res
            except ProviderUnavailableError as e:
                if e.circuit_break:
                    ctx.trip_circuit("curseforge", e.detail)
                unavailable_platforms["curseforge"] = e.detail
                attempts.append(ProviderAttempt(
                    platform="curseforge", status=ProviderStatus.SOURCE_UNAVAILABLE,
                    error_detail=e.detail, reason=e.detail))

        # === Stage 3: McmodLocator (candidate hints ONLY, never final 1.0 confidence) ===
        ctx.raise_if_cancelled()
        if "mcmod" not in skip_platforms:
            _mark_attempted("mcmod")
            mcmod_hints = self.mcmod_locator.locate(local_mod, ctx)
            for loc in self.extra_locators:
                ctx.raise_if_cancelled()
                try:
                    mcmod_hints.extend(loc.locate(local_mod, ctx))
                except OperationCancelled:
                    raise
                except Exception:
                    pass
            for h in mcmod_hints:
                if h.platform == "github":
                    if h.identifier.lower() not in rejected_gh_repos:
                        self._add_github_hint(
                            gh_hints, seen_gh_repos, h.identifier, h.source, h.evidence,
                            min(h.confidence_hint, 0.75))
                elif h.platform == "modrinth" and "modrinth" not in skip_platforms and self.modrinth.is_available(ctx):
                    try:
                        ident = self.modrinth.lookup_by_id(
                            h.identifier, ctx, source_evidence=h.evidence,
                            confidence_hint=min(h.confidence_hint, 0.75))
                        if ident is not None:
                            res = _try_modrinth_identity(ident)
                            if res is not None:
                                return res
                    except ProviderUnavailableError as e:
                        unavailable_platforms["modrinth"] = e.detail
                elif (h.platform == "curseforge"
                      and "curseforge" not in skip_platforms
                      and "curseforge" not in unavailable_platforms
                      and self.curseforge.is_available(ctx)):
                    try:
                        ident = self.curseforge.lookup_by_slug(
                            h.identifier, target_mc, target_loader, ctx,
                            source_evidence=h.evidence,
                            confidence_hint=min(h.confidence_hint, 0.75))
                        if ident is not None:
                            res = _try_curseforge_identity(ident)
                            if res is not None:
                                return res
                    except ProviderUnavailableError as e:
                        if e.circuit_break:
                            ctx.trip_circuit("curseforge", e.detail)
                        unavailable_platforms["curseforge"] = e.detail
        else:
            unattempted_platforms["mcmod"] = "调用方跳过 mcmod"

        # === Stage 4: GitHub Release probing ===
        ctx.raise_if_cancelled()
        if "github" in skip_platforms:
            unattempted_platforms["github"] = "调用方跳过 GitHub"
        elif not gh_hints:
            unattempted_platforms["github"] = "未发现 GitHub 仓库线索"
        else:
            _mark_attempted("github")
            total_gh_probed = 0
            total_gh_remaining = 0
            gh_stop_reasons: list[str] = []

            for h in gh_hints:
                ctx.raise_if_cancelled()
                repo = h.identifier
                is_jar_contact = (h.source == "jar_contact")
                level = (IdentityLevel.VERIFIED
                         if is_jar_contact
                         else (IdentityLevel.PROBABLE if h.confidence_hint >= ASK_CONF else IdentityLevel.UNCERTAIN))
                gh_ident = ProjectIdentity(
                    platform="github",
                    project_id=repo,
                    slug=repo,
                    title=str(local_mod.meta.get("name") or repo),
                    project_url="https://github.com/%s" % repo,
                    source_url="https://github.com/%s" % repo,
                    level=level,
                    confidence=h.confidence_hint,
                    corroborated=(is_jar_contact or h.confidence_hint >= HIGH_CONF),
                    evidences=[h.evidence],
                )
                discovered_projects.append(gh_ident)
                att = self.github.probe_releases(gh_ident, target_mc, target_loader, ctx, stage_dir)
                attempts.append(att)
                discovered_releases.extend(att.discovered_releases)
                rejected_candidates.extend(att.rejected_candidates)
                total_gh_probed += att.probed_count
                total_gh_remaining += att.remaining_candidates
                if att.budget_exhausted:
                    budget_exhausted = True
                    gh_stop_reasons.append(att.reason)
                if att.status == ProviderStatus.SOURCE_UNAVAILABLE:
                    unavailable_platforms["github"] = att.error_detail or "GitHub 不可用"
                    continue
                for art in att.discovered_releases:
                    action, why = evaluate_decision(gh_ident, art)
                    if action == DecisionAction.AUTO_ACCEPT:
                        probe_summary["github"] = {
                            "probe_limit": ctx.github_probe_limit,
                            "probed_count": total_gh_probed,
                            "remaining_candidates": total_gh_remaining,
                            "budget_exhausted": budget_exhausted,
                            "stop_reasons": gh_stop_reasons,
                        }
                        return _finish_auto(gh_ident, art, art.compat_note or why)
                    elif action == DecisionAction.NEED_CONFIRM:
                        fallback_candidates.append((gh_ident, art))
                        prio = _confirm_priority(gh_ident, art)
                        if best_confirm is None or prio < best_confirm[0]:
                            best_confirm = (prio, gh_ident, art, why)

            probe_summary["github"] = {
                "probe_limit": ctx.github_probe_limit,
                "probed_count": total_gh_probed,
                "remaining_candidates": total_gh_remaining,
                "budget_exhausted": budget_exhausted,
                "stop_reasons": gh_stop_reasons,
            }

        # === Final Aggregation (preserve ALL incomplete-query telemetry!) ===
        real_unattempted = {
            k: v for k, v in unattempted_platforms.items()
            if "未发现 GitHub 仓库线索" not in str(v) and "提前终止" not in str(v)
        }
        exhausted = (not budget_exhausted) and (not unavailable_platforms) and (not real_unattempted)
        warnings: list[str] = []
        if unavailable_platforms:
            warnings.append("部分平台不可用: %s" % "；".join(
                "%s (%s)" % (k, v) for k, v in unavailable_platforms.items()))
        if budget_exhausted:
            warnings.append("GitHub 探测已达到上限，仍有未验证候选文件")

        if best_confirm is not None:
            _prio, ident, art, why = best_confirm
            for ev in (ident.evidences or []):
                if "已按选项忽略" in ev and ev not in warnings:
                    warnings.append(ev)
            cat = classify_approval_category(ident, art)
            if art.compat_status == CompatStatus.COMPATIBILITY_UNKNOWN:
                f_status = MigrationItemStatus.COMPATIBILITY_UNKNOWN
            elif cat == "identity_uncertain":
                f_status = MigrationItemStatus.IDENTITY_UNCERTAIN
            else:
                f_status = MigrationItemStatus.PENDING_APPROVAL
            fb = self._dedup_fallbacks((ident, art), fallback_candidates)
            c_state = compute_completion_state(
                action=DecisionAction.NEED_CONFIRM,
                budget_exhausted=budget_exhausted,
                unavailable_platforms=unavailable_platforms,
                unattempted_platforms=unattempted_platforms,
                has_candidate=True,
            )
            return MatchResult(
                action=DecisionAction.NEED_CONFIRM,
                final_status=f_status,
                identity=ident,
                artifact=art,
                reason=why,
                warnings=warnings,
                attempts=attempts,
                attempted_platforms=attempted_platforms,
                unattempted_platforms=unattempted_platforms,
                discovered_projects=discovered_projects,
                discovered_releases=discovered_releases,
                rejected_candidates=rejected_candidates,
                unavailable_platforms=unavailable_platforms,
                budget_exhausted=budget_exhausted,
                exhausted=exhausted,
                completion_state=c_state,
                approval_category=cat,
                probe_summary=probe_summary,
                fallback_candidates=fb,
            )

        # If a Fork was detected and has a concrete upstream candidate, surface it for centralized approval!
        if fork_candidates:
            fk_ident, fk_art, fk_why = fork_candidates[0]
            if unavailable_platforms:
                unavail_str = "、".join(unavailable_platforms.keys())
                fk_why = "%s（注：%s 不可用，查询未完整穷尽）" % (fk_why, unavail_str)
            c_state = compute_completion_state(
                action=DecisionAction.NEED_CONFIRM,
                budget_exhausted=budget_exhausted,
                unavailable_platforms=unavailable_platforms,
                unattempted_platforms=unattempted_platforms,
                has_candidate=True,
            )
            return MatchResult(
                action=DecisionAction.NEED_CONFIRM,
                final_status=MigrationItemStatus.IDENTITY_REJECTED_FORK,
                identity=fk_ident,
                artifact=fk_art,
                reason=fk_why,
                warnings=warnings,
                attempts=attempts,
                attempted_platforms=attempted_platforms,
                unattempted_platforms=unattempted_platforms,
                discovered_projects=discovered_projects,
                discovered_releases=discovered_releases,
                rejected_candidates=rejected_candidates,
                unavailable_platforms=unavailable_platforms,
                budget_exhausted=budget_exhausted,
                exhausted=exhausted,
                completion_state=c_state,
                approval_category="fork",
                probe_summary=probe_summary,
                fallback_candidates=[],
            )

        # No usable candidate found -> aggregate exact unresolved status WITHOUT losing telemetry
        statuses = {a.status for a in attempts}
        if budget_exhausted:
            final_st = MigrationItemStatus.BUDGET_EXHAUSTED
            base_reason = (probe_summary.get("github", {}).get("stop_reasons") or
                           ["达到 GitHub 探测上限，仍有未验证候选"])[0]
        elif ProviderStatus.COMPATIBILITY_UNKNOWN in statuses:
            final_st = MigrationItemStatus.COMPATIBILITY_UNKNOWN
            base_reason = "发现候选文件但缺少兼容声明，无法自动确认适配"
        elif (ProviderStatus.LOADER_INCOMPATIBLE in statuses
              and ProviderStatus.VERSION_NOT_FOUND not in statuses):
            final_st = MigrationItemStatus.LOADER_INCOMPATIBLE
            base_reason = "已找到项目但无适配目标加载器 (%s) 的版本" % target_loader
        elif ProviderStatus.VERSION_NOT_FOUND in statuses:
            final_st = MigrationItemStatus.VERSION_NOT_FOUND
            base_reason = "无适配目标加载器/版本的版本"
        elif ProviderStatus.IDENTITY_REJECTED_FORK in statuses:
            final_st = MigrationItemStatus.IDENTITY_REJECTED_FORK
            base_reason = "作者不一致（疑似 fork 版模组）"
        elif ProviderStatus.IDENTITY_UNCERTAIN in statuses:
            final_st = MigrationItemStatus.IDENTITY_UNCERTAIN
            base_reason = "仅发现低置信度候选，未能可靠确认项目身份"
        elif unavailable_platforms:
            final_st = MigrationItemStatus.SOURCE_UNAVAILABLE
            base_reason = "平台暂不可用: %s" % "；".join(
                "%s (%s)" % (k, v) for k, v in unavailable_platforms.items())
        else:
            final_st = MigrationItemStatus.PROJECT_NOT_FOUND
            base_reason = "无搜索结果"

        if unavailable_platforms and final_st != MigrationItemStatus.SOURCE_UNAVAILABLE:
            unavail_str = "、".join(unavailable_platforms.keys())
            base_reason = "%s（注：%s 不可用，查询未完整穷尽）" % (base_reason, unavail_str)

        c_state = compute_completion_state(
            action=DecisionAction.UNRESOLVED,
            budget_exhausted=budget_exhausted,
            unavailable_platforms=unavailable_platforms,
            unattempted_platforms=unattempted_platforms,
            has_candidate=False,
        )
        return MatchResult(
            action=DecisionAction.UNRESOLVED,
            final_status=final_st,
            identity=None,
            artifact=None,
            reason=base_reason,
            warnings=warnings,
            attempts=attempts,
            attempted_platforms=attempted_platforms,
            unattempted_platforms=unattempted_platforms,
            discovered_projects=discovered_projects,
            discovered_releases=discovered_releases,
            rejected_candidates=rejected_candidates,
            unavailable_platforms=unavailable_platforms,
            budget_exhausted=budget_exhausted,
            exhausted=exhausted,
            completion_state=c_state,
            probe_summary=probe_summary,
            fallback_candidates=[],
        )


def download_and_verify_with_fallback(
    local_mod: LocalMod,
    match_result: MatchResult,
    target_mc: str,
    target_loader: str,
    dl_stage_root: str,
    ctx: QueryContext,
    *,
    orchestrator: Optional[QueryOrchestrator] = None,
    src_mc_version: Optional[str] = None,
    download_fn=None,
    allow_relaxed_fallback: bool = False,
    approved_only: bool = False,
    max_attempts: int = _MAX_DOWNLOAD_FALLBACKS,
) -> tuple[Optional[str], Optional[ProjectIdentity], Optional[ReleaseArtifact], Optional[str],
           Optional[tuple[ProjectIdentity, ReleaseArtifact, str, str]]]:
    """
    Layer 3 unified acquisition, verification & approval-safe fallback (VER-01, VER-05, VER-08):
      - When `approved_only=True`: downloads & verifies ONLY the exact user-approved
        `(match_result.identity, match_result.artifact)` with ZERO fallback to other candidates,
        while STILL enforcing filename safety, SHA1 hash, valid JAR & hard loader checks.
      - When `approved_only=False` (default Pass 1): re-evaluates `evaluate_decision(ident, art)`
        on EVERY fallback candidate. Only `AUTO_ACCEPT` candidates are tried automatically!
        Any `NEED_CONFIRM` fallback candidate is NEVER auto-installed; it is returned in
        the 5th tuple element `deferred_approval = (ident, art, category, reason)` so Pass 2
        centralized batch approval can request explicit user approval.
    Returns: (verified_path, used_identity, used_artifact, error_message, deferred_approval)
    """
    if match_result.identity is None or match_result.artifact is None:
        return None, None, None, "缺少候选发行文件", None

    token = ctx.cancel_token
    token.raise_if_cancelled()

    if approved_only:
        ident, art = match_result.identity, match_result.artifact
        dl_dir = tempfile.mkdtemp(prefix="dl_app_", dir=dl_stage_root)
        try:
            dest, jar_meta, _c_st, err = fetch_and_verify_artifact(
                art, target_mc, target_loader, dl_dir,
                download_fn=download_fn,
                approved_compat_override=True,
                cancel_token=token,
            )
        except OperationCancelled:
            shutil.rmtree(dl_dir, ignore_errors=True)
            raise
        if not dest:
            shutil.rmtree(dl_dir, ignore_errors=True)
            reason = "已批准候选下载/校验失败 (%s/%s): %s" % (ident.platform, art.filename, err)
            match_result.rejected_candidates.append(RejectedCandidate(
                platform=ident.platform, project_id=ident.project_id,
                release_id=art.release_id, filename=art.filename,
                reason=reason, status=ProviderStatus.VERSION_NOT_FOUND,
            ))
            match_result.final_status = MigrationItemStatus.DOWNLOAD_FAILED
            return None, None, None, reason, None
        return dest, ident, art, None, None

    queue: list[tuple[ProjectIdentity, ReleaseArtifact]] = [
        (match_result.identity, match_result.artifact)
    ]
    queue.extend(match_result.fallback_candidates)

    tried_keys: set[tuple[str, str, str]] = set()
    errors: list[str] = []
    attempts_made = 0
    expanded_other_platforms = False
    best_deferred: Optional[tuple[tuple, ProjectIdentity, ReleaseArtifact, str, str]] = None

    def _note_deferred(ident: ProjectIdentity, art: ReleaseArtifact, why: str):
        nonlocal best_deferred
        cat = classify_approval_category(ident, art)
        prio = _confirm_priority(ident, art)
        if best_deferred is None or prio < best_deferred[0]:
            best_deferred = (prio, ident, art, cat, why)

    while attempts_made < max_attempts:
        token.raise_if_cancelled()
        if not queue:
            if (not expanded_other_platforms and orchestrator is not None
                    and match_result.unattempted_platforms):
                token.raise_if_cancelled()
                expanded_other_platforms = True
                already = set(match_result.attempted_platforms)
                extra_stage = tempfile.mkdtemp(prefix="fb_probe_", dir=dl_stage_root)
                keep_extra_stage = False
                try:
                    cont = orchestrator.query_mod(
                        local_mod, target_mc, target_loader, ctx,
                        src_mc_version=src_mc_version,
                        stage_dir=extra_stage,
                        skip_platforms=already,
                    )
                    for p in cont.attempted_platforms:
                        if p not in match_result.attempted_platforms:
                            match_result.attempted_platforms.append(p)
                        match_result.unattempted_platforms.pop(p, None)
                    if cont.unavailable_platforms:
                        match_result.unavailable_platforms.update(cont.unavailable_platforms)
                        # VER-08 fix: never leave exhausted=True when a channel failed!
                        match_result.exhausted = False
                    match_result.attempts.extend(cont.attempts)
                    match_result.discovered_projects.extend(cont.discovered_projects)
                    match_result.discovered_releases.extend(cont.discovered_releases)
                    match_result.rejected_candidates.extend(cont.rejected_candidates)
                    if cont.budget_exhausted:
                        match_result.budget_exhausted = True
                        match_result.exhausted = False
                    if cont.probe_summary:
                        match_result.probe_summary.update(cont.probe_summary)
                    if cont.identity and cont.artifact:
                        if cont.artifact.staged_path:
                            keep_extra_stage = True
                        if cont.action == DecisionAction.AUTO_ACCEPT:
                            queue.append((cont.identity, cont.artifact))
                            queue.extend(cont.fallback_candidates)
                        elif cont.action == DecisionAction.NEED_CONFIRM:
                            _note_deferred(cont.identity, cont.artifact, cont.reason)
                except OperationCancelled:
                    raise
                except Exception as e:
                    errors.append("扩展查询其他平台失败: %s" % e)
                finally:
                    if not keep_extra_stage:
                        shutil.rmtree(extra_stage, ignore_errors=True)
            if not queue:
                break

        token.raise_if_cancelled()
        ident, art = queue.pop(0)
        key = (ident.canonical_key, art.release_id, art.filename)
        if key in tried_keys:
            continue
        tried_keys.add(key)

        # VER-01 fix: re-evaluate identity & compatibility decision for EVERY candidate!
        dec_action, dec_why = evaluate_decision(ident, art)
        if dec_action == DecisionAction.UNRESOLVED:
            match_result.rejected_candidates.append(RejectedCandidate(
                platform=ident.platform, project_id=ident.project_id,
                release_id=art.release_id, filename=art.filename,
                reason=dec_why, status=ProviderStatus.IDENTITY_UNCERTAIN,
            ))
            continue
        if dec_action == DecisionAction.NEED_CONFIRM:
            if not allow_relaxed_fallback or art.compat_status == CompatStatus.COMPATIBILITY_UNKNOWN:
                _note_deferred(ident, art, dec_why)
                continue

        attempts_made += 1
        dl_dir = tempfile.mkdtemp(prefix="dl_", dir=dl_stage_root)
        try:
            dest, jar_meta, c_st, err = fetch_and_verify_artifact(
                art, target_mc, target_loader, dl_dir,
                download_fn=download_fn,
                allow_relaxed=allow_relaxed_fallback,
                allow_unknown=False,
                cancel_token=token,
            )
        except OperationCancelled:
            shutil.rmtree(dl_dir, ignore_errors=True)
            raise
        if not dest:
            shutil.rmtree(dl_dir, ignore_errors=True)
            is_verify_fail = c_st is not None
            prefix = "二次校验失败" if is_verify_fail else "下载失败"
            reason = "%s (%s/%s): %s" % (prefix, ident.platform, art.filename, err)
            errors.append(reason)
            rej_st = (ProviderStatus.LOADER_INCOMPATIBLE
                      if is_verify_fail and "加载器" in str(err or "")
                      else ProviderStatus.VERSION_NOT_FOUND)
            match_result.rejected_candidates.append(RejectedCandidate(
                platform=ident.platform, project_id=ident.project_id,
                release_id=art.release_id, filename=art.filename,
                reason=reason, status=rej_st,
            ))
            if ctx.log:
                ctx.log.warn("%s，尝试回退到下一个候选" % reason)
            continue

        # VER-08 fix: always keep match_result synchronized with final chosen artifact & completion state
        match_result.identity = ident
        match_result.artifact = art
        match_result.completion_state = QueryCompletionState.COMPLETED_MATCHED
        return dest, ident, art, None, None

    # No AUTO_ACCEPT candidate succeeded
    deferred_tuple = None
    if best_deferred is not None:
        _p, d_ident, d_art, d_cat, d_why = best_deferred
        deferred_tuple = (d_ident, d_art, d_cat, d_why)
        match_result.action = DecisionAction.NEED_CONFIRM
        match_result.identity = d_ident
        match_result.artifact = d_art
        match_result.approval_category = d_cat
        match_result.final_status = MigrationItemStatus.PENDING_APPROVAL
    else:
        match_result.final_status = MigrationItemStatus.DOWNLOAD_FAILED

    match_result.completion_state = compute_completion_state(
        action=match_result.action if deferred_tuple else DecisionAction.UNRESOLVED,
        budget_exhausted=match_result.budget_exhausted,
        unavailable_platforms=match_result.unavailable_platforms,
        unattempted_platforms=match_result.unattempted_platforms,
        has_candidate=deferred_tuple is not None,
    )
    if match_result.unavailable_platforms or match_result.budget_exhausted:
        match_result.exhausted = False
    return None, None, None, ("；".join(errors) if errors else "所有自动候选下载或校验均失败"), deferred_tuple
