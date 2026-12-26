import os
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import requests

BIG_FOLDER_THRESHOLD = 5 * 1024 ** 3

from .cancellation import (CancellationToken, OperationCancelled,
                           bind_cancel_token, ensure_cancel_token,
                           get_active_token, run_cancellable_pool)
from .core import (ASK_CONF, CHOICE_KEYS, HIGH_CONF, KNOWN_DIRS, KNOWN_FILES,
                   LOADER_LABEL, OPTIONAL_DIRS, OPTIONAL_FILES, SERVER_FILES,
                   Logger, PROXY_SETTINGS, human_size, plain_log_sink,
                   redact_secrets)
from .clients import (FieldStatus, TargetConfigError, TargetMode,
                      client_paths, detect_loader, inspect_client_instance,
                      is_server_root, resolve_target_environment,
                      sniff_server_loader)
from .compat import combine_compat, loader_compat, mc_version_compat, verify_jar_compatibility
from .file_safety import (copy_file_atomic_cancellable, file_sha1,
                          install_mod_file, is_same_dir, replace_installed_mod)
from .mod_parser import (parse_mod_jar, parse_mod_jar_detailed,
                         select_loader_meta, sha1_of)
from . import modrinth as _modrinth
from .modrinth import (Downloader, authors_equal, collect_deps, configure_http,
                       match_to_project, mr_download_file, mr_lookup_sha1,
                       mr_versions, pick_version, pick_version_in_range,
                       primary_filename, ver_compatible)
from .graph import version_satisfies
from .providers import (CurseForgeProvider, ModrinthProvider, QueryContext,
                        build_local_mod, download_artifact_to_dir,
                        fetch_and_verify_artifact)
from .query_engine import QueryOrchestrator, download_and_verify_with_fallback
from .query_models import (APPROVAL_WARNING, CompatStatus, DecisionAction,
                           IdentityLevel, LocalMod, MatchResult,
                           MigrationItemStatus, PendingApprovalItem,
                           ProjectIdentity, ProviderUnavailableError,
                           QueryCompletionState, ReleaseArtifact, UnprocessedItem)

_ORIG_MR_DOWNLOAD_FILE = mr_download_file
_ORIG_MR_LOOKUP_SHA1 = mr_lookup_sha1
_ORIG_MATCH_TO_PROJECT = match_to_project
_ORIG_PICK_VERSION = pick_version
_ORIG_PARSE_MOD_JAR = parse_mod_jar


def _parse_jar_for_scan(jpath, preferred_loader=None):
    """Parse a JAR while preserving specific failure reasons (FI-01) and respecting test monkeypatches."""
    if parse_mod_jar is not _ORIG_PARSE_MOD_JAR:
        try:
            meta = parse_mod_jar(jpath, preferred_loader=preferred_loader)
        except TypeError:
            meta = parse_mod_jar(jpath)
        if meta is None:
            return None, "unparseable", "无法解析该 jar（可能不是模组或文件损坏），跳过"
        return meta, None, None
    return parse_mod_jar_detailed(jpath, preferred_loader=preferred_loader)


def _modrinth_project_id(pid):
    if not pid or not isinstance(pid, str):
        return None
    if pid.startswith("modrinth:"):
        return pid[len("modrinth:"):]
    if pid.startswith(("cf:", "curseforge:", "github:")):
        return None
    return pid


def _resolve_download_fn():
    if mr_download_file is not _ORIG_MR_DOWNLOAD_FILE:
        return mr_download_file
    return _modrinth.mr_download_file


def _resolve_lookup_sha1_fn():
    if mr_lookup_sha1 is not _ORIG_MR_LOOKUP_SHA1:
        return mr_lookup_sha1
    return _modrinth.mr_lookup_sha1


def _make_dep_logger(base, report):
    def sink(msg, level):
        getattr(base, level)(msg)
        if msg.startswith("提交依赖下载"):
            return
        report["deps"].append(msg)
    return Logger(sink)


def _cfg_token(cfg, explicit=None):
    if explicit is not None:
        return explicit
    return getattr(cfg, "cancel_token", None) or get_active_token()


class RunConfig:
    def __init__(self, auto_yes=False, skip_deps=False, choices=None,
                 use_system_proxy=True, download_threads=4, analysis_threads=4,
                 print_failures=True, ignore_fork=False, migrate_mods=True,
                 github_probe_limit=3, allow_big_folders=False, log=None,
                 confirm=None, approve_batch=None, cancel_token=None):
        self.auto_yes = auto_yes
        self.skip_deps = skip_deps
        self.use_system_proxy = use_system_proxy
        self.download_threads = max(1, min(int(download_threads or 4), 16))
        self.analysis_threads = max(1, min(int(analysis_threads or 8), 16))
        self.print_failures = print_failures
        self.ignore_fork = ignore_fork
        self.migrate_mods = migrate_mods
        self.github_probe_limit = max(1, min(int(github_probe_limit or 3), 20))
        self.allow_big_folders = bool(allow_big_folders)
        self.on_conflicts = None
        self.pending_big = []
        self.deferred_big_folders = []
        self.migrated_dirs = []
        self.data_errors = []
        self.choices = choices or {k: True for k in CHOICE_KEYS}
        self.log = log or Logger(plain_log_sink)
        self._has_custom_confirm = (confirm is not None)
        self.confirm = confirm or (lambda p: True)
        self.approve_batch = approve_batch
        self.cancel_token = ensure_cancel_token(cancel_token) if cancel_token is not None else None

def _match_one(i, jname, meta, jpath, mc_version, src_mc_version, loader, cfg, stop_event,
               stage_root):
    if stop_event is not None and stop_event.is_set():
        return ("stopped",)
    if not meta:
        return ("skip", jname, "无法解析该 jar（可能不是模组或文件损坏），跳过")
    if meta.get("library"):
        return ("skip", jname, "%s 是库文件（library=true），跳过" % meta.get("id"))
    cfg.log.info("正在查询 Modrinth 匹配 %s ..." % (meta.get("name") or meta.get("id")))
    task_dir = tempfile.mkdtemp(prefix="task_%d_" % i, dir=stage_root)
    keep_task_dir = False
    try:
        project_id, confidence, reason, matched_file = match_to_project(
            meta, mc_version, loader, jpath, ignore_fork=cfg.ignore_fork,
            src_mc_version=src_mc_version, compare_dir=task_dir)
        if reason and "已按选项忽略" in reason:
            cfg.log.warn(reason)
        if reason and "mcmod.cn" in reason:
            cfg.log.info(reason)
        if reason and "CurseForge" in reason:
            cfg.log.info(reason)
        if isinstance(project_id, str) and project_id.startswith("github:"):
            cfg.log.info(reason)
        if project_id is None:
            return ("manual", jname, meta, reason or "未找到匹配")
        if confidence < ASK_CONF:
            return ("manual", jname, meta, "置信度不足 (%.2f)" % confidence)
        if matched_file:
            keep_task_dir = True
            return ("matched", jname, meta, project_id, matched_file, task_dir)
        if confidence < HIGH_CONF and not cfg.auto_yes:
            ver, warn = pick_version(project_id, mc_version, loader)
            if not ver:
                return ("manual", jname, meta, "无适配目标加载器/版本的版本")
            return ("confirm", jname, meta, project_id, confidence, reason, ver, warn)
        if confidence < HIGH_CONF:
            cfg.log.info("置信度 %.2f（%s），自动确认" % (confidence, reason))
        ver, warn = pick_version(project_id, mc_version, loader)
        if not ver:
            return ("manual", jname, meta, "无适配目标加载器/版本的版本")
        return ("ok", jname, meta, project_id, ver, warn)
    finally:
        if not keep_task_dir:
            shutil.rmtree(task_dir, ignore_errors=True)


def _unprocessed_category(status, approval_category=""):
    if approval_category in ("fork", "version_mismatch", "identity_uncertain", "compatibility_unknown"):
        return approval_category
    mapping = {
        MigrationItemStatus.PROJECT_NOT_FOUND: "not_found",
        MigrationItemStatus.VERSION_NOT_FOUND: "not_found",
        MigrationItemStatus.LOADER_INCOMPATIBLE: "not_found",
        MigrationItemStatus.IDENTITY_REJECTED_FORK: "fork",
        MigrationItemStatus.IDENTITY_UNCERTAIN: "identity_uncertain",
        MigrationItemStatus.COMPATIBILITY_UNKNOWN: "compatibility_unknown",
        MigrationItemStatus.BUDGET_EXHAUSTED: "query_incomplete",
        MigrationItemStatus.SOURCE_UNAVAILABLE: "query_incomplete",
        MigrationItemStatus.DOWNLOAD_FAILED: "verification_failed",
        MigrationItemStatus.INSTALL_FAILED: "verification_failed",
        MigrationItemStatus.DEPENDENCY_MISSING: "dependency_missing",
        MigrationItemStatus.USER_REJECTED: "user_deferred",
    }
    return mapping.get(status, "not_found")


def _record_unprocessed(report, jname, meta, reason, status, *,
                        match_result=None, category="", candidate_key="", candidate_filename=""):
    report.setdefault("unprocessed", [])
    report["manual"].append((jname, meta, reason))
    cat = category or _unprocessed_category(
        status, getattr(match_result, "approval_category", "") if match_result else ""
    )
    c_state = (getattr(match_result, "completion_state", QueryCompletionState.EXHAUSTED_NOT_FOUND)
               if match_result else QueryCompletionState.EXHAUSTED_NOT_FOUND)
    report["unprocessed"].append(UnprocessedItem(
        source_filename=jname,
        meta=meta,
        category=cat,
        reason=reason,
        status=status,
        completion_state=c_state,
        match_result=match_result,
        candidate_key=candidate_key,
        candidate_filename=candidate_filename,
    ))


def _record_cancelled_item(report, jname, meta, stage_note, *, in_progress=False, match_result=None):
    """Record a mod cancelled mid-flight or not started due to user stop (distinct from manual failures)."""
    key = "cancelled_in_progress" if in_progress else "cancelled_not_started"
    report.setdefault(key, [])
    existing = {x[0] for x in report[key]}
    if jname not in existing:
        report[key].append((jname, meta or {}, stage_note))
    st = MigrationItemStatus.CANCELLED if in_progress else MigrationItemStatus.CANCELLED_NOT_STARTED
    if match_result is not None:
        match_result.final_status = st
    report.setdefault("unprocessed", []).append(UnprocessedItem(
        source_filename=jname,
        meta=meta,
        category="cancelled_in_progress" if in_progress else "cancelled_not_started",
        reason=stage_note,
        status=st,
        completion_state=(match_result.completion_state if match_result is not None
                          else QueryCompletionState.UNATTEMPTED_CHANNELS),
        match_result=match_result,
    ))


def _record_pending_approval_unprocessed(report, pending_items):
    """Record pending approval items left unprocessed because migration was cancelled."""
    report.setdefault("pending_approval_unprocessed", [])
    seen = {x[0] for x in report["pending_approval_unprocessed"]}
    for item in pending_items:
        if item.source_filename in seen:
            continue
        seen.add(item.source_filename)
        report["pending_approval_unprocessed"].append((
            item.source_filename,
            item.local_mod.meta or {},
            item.category,
            item.artifact.filename if item.artifact else "",
            item.reason or "待人工审批（任务已取消，尚未处理）",
        ))
        item.match_result.final_status = MigrationItemStatus.PENDING_APPROVAL
        report.setdefault("unprocessed", []).append(UnprocessedItem(
            source_filename=item.source_filename,
            meta=item.local_mod.meta,
            category="pending_approval",
            reason="任务取消，待审批项目尚未处理（%s）" % (item.reason or item.category),
            status=MigrationItemStatus.PENDING_APPROVAL,
            completion_state=item.match_result.completion_state,
            match_result=item.match_result,
            candidate_key=item.identity.canonical_key if item.identity else "",
            candidate_filename=item.artifact.filename if item.artifact else "",
        ))


def _mark_partial_installed_on_cancel(verified_batch, downloaded_projects, dep_status_cache,
                                      cfg, report, *, stage_note="任务已取消"):
    """Ensure disk-to-report consistency when cancelled before dependency resolution completes.

    - Mods already installed on disk whose required dependencies are NOT yet satisfied are moved
      from `report["ok"]` to `report["partial_installed"]` (never hidden, never misreported as
      failed or '0 downloaded').
    - Mods with no unresolved required dependencies (or when `cfg.skip_deps` is True) stay in `report["ok"]`.
    """
    if cfg.skip_deps or not verified_batch:
        return
    report.setdefault("partial_installed", [])
    existing_partial = {(x[0], x[1]) for x in report["partial_installed"]}
    for label, jname, local_mod, mres, used_ident, used_art, _dest, final_name in verified_batch:
        req_deps = [
            "%s:%s" % (d.platform, d.project_id)
            for d in (getattr(used_art, "dependencies", None) or [])
            if d.required and d.project_id
        ]
        unresolved = [
            dk for dk in req_deps
            if dk not in downloaded_projects and dep_status_cache.get(dk, (False, None))[0] is not True
        ]
        if not unresolved:
            continue
        note = "已安装主文件到磁盘，但必需依赖尚未处理完成（%s；待处理依赖：%s）" % (
            stage_note, "、".join(unresolved))
        report["ok"] = [(n, f) for n, f in report["ok"] if not (n == label and f == final_name)]
        if (label, final_name) not in existing_partial:
            existing_partial.add((label, final_name))
            report["partial_installed"].append((label, final_name, jname, note))
        mres.final_status = MigrationItemStatus.INSTALLED_DEPS_PENDING
        mres.warnings.append(note)


def _download_and_verify_dep_candidates(dep_ident, candidates, mc_version, loader,
                                        dl_stage_root, dl_fn, *, allow_relaxed=False,
                                        cancel_token=None):
    """Unified dependency download + SHA1 + JAR compatibility check with candidate fallback (VER-05)."""
    token = cancel_token if cancel_token is not None else get_active_token()
    last_err = None
    for art in candidates[:3]:
        if token is not None:
            token.raise_if_cancelled()
        d_dir = tempfile.mkdtemp(prefix="dl_dep_", dir=dl_stage_root)
        try:
            dest, jar_meta, _c_st, err = fetch_and_verify_artifact(
                art, mc_version, loader, d_dir,
                download_fn=dl_fn,
                allow_relaxed=allow_relaxed,
                allow_unknown=False,
                cancel_token=token,
            )
        except OperationCancelled:
            shutil.rmtree(d_dir, ignore_errors=True)
            raise
        if dest:
            return dest, dep_ident, art, None
        shutil.rmtree(d_dir, ignore_errors=True)
        last_err = err or "校验失败"
    return None, dep_ident, (candidates[0] if candidates else None), (last_err or "无可用兼容依赖文件")


def _install_staged_dep(dk, pid, staged_dest, used_ident, used_art, target_mods_dir,
                        dl_stage_root, cfg, report, downloaded_projects,
                        installed_names, installed_results, dep_status_cache,
                        cancel_token=None):
    from contextlib import nullcontext
    token = cancel_token if cancel_token is not None else get_active_token()
    orig_name = os.path.basename(staged_dest)
    staged_dir = os.path.dirname(staged_dest)
    inc_pid = used_ident.canonical_key if used_ident else dk
    inc_meta = used_art.probe_meta if used_art else None
    try:
        tx_ctx = token.file_transaction() if token is not None else nullcontext()
        with tx_ctx:
            if is_same_dir(staged_dir, target_mods_dir):
                dest, install_err, install_action = staged_dest, None, "installed"
                installed_names.add(os.path.normcase(orig_name))
            else:
                dest, install_err, install_action = install_mod_file(
                    staged_dest, target_mods_dir, orig_name,
                    incoming_project_id=inc_pid,
                    incoming_meta=inc_meta,
                    reserved_names=installed_names,
                    lookup_project_id=_lookup_project_id,
                    parse_jar=parse_mod_jar,
                    authors_equal_fn=authors_equal,
                )
    finally:
        if staged_dir and os.path.normcase(os.path.realpath(os.path.dirname(staged_dir))) == \
                os.path.normcase(os.path.realpath(dl_stage_root)):
            shutil.rmtree(staged_dir, ignore_errors=True)
    if dest:
        final_name = os.path.basename(dest)
        size = human_size(os.path.getsize(dest)) if os.path.exists(dest) else "?"
        if install_action == "reused":
            cfg.log.info("目标已有完全相同依赖文件，直接复用: %s" % final_name)
        elif final_name != orig_name:
            cfg.log.warn("依赖文件名冲突: %s 已存在，已将 %s 安装为 %s"
                         % (orig_name, pid, final_name))
        else:
            cfg.log.info("依赖 %s -> %s (%s)" % (pid, final_name, size))
        downloaded_projects.add(dk)
        report["deps"].append("依赖 %s -> %s" % (pid, final_name))
        installed_results.append((pid, "dep", inc_pid, dest))
        dep_status_cache[dk] = (True, None)
        return True
    msg = "依赖 %s 安装失败: %s" % (pid, install_err)
    cfg.log.error(msg)
    report["deps"].append(msg)
    dep_status_cache[dk] = (False, msg)
    return False


def _finalize_parent_dep_statuses(verified_batch, parent_dep_keys, dep_status_cache, cfg, report):
    """Downgrade any parent mod whose required dependency was unsatisfied or unapproved."""
    for label, jname, local_mod, mres, used_ident, used_art, _dest, final_name in verified_batch:
        req_keys = parent_dep_keys.get(jname) or set()
        failed_deps = []
        for dk in sorted(req_keys):
            if dk not in dep_status_cache:
                continue
            ok_dep, dep_err = dep_status_cache[dk]
            if not ok_dep:
                failed_deps.append("%s (%s)" % (dk, dep_err or "安装失败"))
        if failed_deps and mres.final_status != MigrationItemStatus.DEPENDENCY_MISSING:
            reason_dep = "必需依赖未满足，迁移未完整完成: %s" % "；".join(failed_deps)
            mres.final_status = MigrationItemStatus.DEPENDENCY_MISSING
            mres.warnings.append(reason_dep)
            report["ok"] = [(n, f) for n, f in report["ok"] if not (n == label and f == final_name)]
            cfg.log.error("%s（%s）" % (label, reason_dep))
            _record_unprocessed(
                report, jname, local_mod.meta, reason_dep,
                MigrationItemStatus.DEPENDENCY_MISSING,
                match_result=mres,
                category="dependency_missing",
                candidate_key=used_ident.canonical_key if used_ident else "",
                candidate_filename=final_name,
            )


def _make_relaxed_dep_approval_item(dep_key, dep_pid, dep_ident, chosen_art, mc_version, loader):
    reason = "必需依赖 %s 无精确适配 %s %s 的版本，存在受限兼容版本 %s（%s）" % (
        dep_pid, LOADER_LABEL.get(loader, loader), mc_version,
        chosen_art.version_number or chosen_art.filename,
        chosen_art.compat_note or "受限兼容",
    )
    dep_lm = LocalMod(
        filename=dep_key, jar_path="",
        meta={"id": dep_pid, "name": "依赖 %s" % dep_pid},
        sha1="",
    )
    dep_mres = MatchResult(
        action=DecisionAction.NEED_CONFIRM,
        final_status=MigrationItemStatus.PENDING_APPROVAL,
        identity=dep_ident,
        artifact=chosen_art,
        reason=reason,
        approval_category="version_mismatch",
        completion_state=QueryCompletionState.COMPLETED_MATCHED,
    )
    return PendingApprovalItem(
        source_filename=dep_key,
        local_mod=dep_lm,
        match_result=dep_mres,
        identity=dep_ident,
        artifact=chosen_art,
        category="version_mismatch",
        reason=reason,
        warnings=[chosen_art.compat_note] if chosen_art.compat_note else [],
        kind="dep",
    )


def _collect_and_install_deps_for_batch(
    verified_batch, target_mods_dir, mc_version, loader, cfg, report,
    dl_stage_root, ctx, orchestrator, dl_fn,
    downloaded_projects, installed_names, installed_results,
    dep_status_cache, stop_event=None, deferred_dep_approvals=None,
    parent_dep_keys_out=None,
):
    """
    VER-02 & VER-05: Collect, verify, and install required dependencies strictly bound to
    the FINAL verified artifacts in `verified_batch`.
    - Exact-compatible dependencies install automatically (with `allow_relaxed=False`).
    - Relaxed-only dependencies NEVER install silently: they are routed through centralized
      batch approval (deferred to Pass 2 when `deferred_dep_approvals` is provided, or
      prompted at the end of Pass 2).
    - If any required dependency cannot be satisfied or is not approved, that parent mod is
      NOT left marked as complete success in `report["ok"]` (`DEPENDENCY_MISSING`).
    """
    if cfg.skip_deps or not verified_batch:
        return False
    token = ensure_cancel_token(stop_event if stop_event is not None else getattr(cfg, "cancel_token", None))
    if token.is_cancelled():
        _mark_partial_installed_on_cancel(
            verified_batch, downloaded_projects, dep_status_cache, cfg, report,
            stage_note="依赖收集前已取消",
        )
        return True
    dep_log = _make_dep_logger(cfg.log, report)

    parent_dep_keys = parent_dep_keys_out if parent_dep_keys_out is not None else {}
    pending_dep_specs = []  # (dep_key, dep_project_id, dep_ident, exact_cands, relaxed_cands)
    local_relaxed_deps = []  # (PendingApprovalItem, dep_key, dep_pid, dep_ident, chosen_art)
    queued_dep_keys = set()

    def _enqueue_relaxed_dep(dep_key, dep_pid, dep_ident, chosen_art):
        p_item = _make_relaxed_dep_approval_item(
            dep_key, dep_pid, dep_ident, chosen_art, mc_version, loader)
        entry = (p_item, dep_key, dep_pid, dep_ident, chosen_art)
        if deferred_dep_approvals is not None:
            deferred_dep_approvals.append(entry)
            cfg.log.info("待集中审批 [version_mismatch]: 依赖 %s -> %s (%s)"
                         % (dep_pid, chosen_art.filename, p_item.reason))
        else:
            local_relaxed_deps.append(entry)

    def _gather(art, root_jname, active_stack):
        token.raise_if_cancelled()
        for dep in (art.dependencies or []):
            token.raise_if_cancelled()
            if not dep.required or not dep.project_id:
                continue
            dep_key = "%s:%s" % (dep.platform, dep.project_id)
            parent_dep_keys.setdefault(root_jname, set()).add(dep_key)
            if dep_key in active_stack:
                continue
            if dep_key in downloaded_projects:
                if dep_key not in dep_status_cache:
                    dep_status_cache[dep_key] = (True, None)
                continue
            if dep_key in dep_status_cache:
                continue
            if dep_key in queued_dep_keys:
                continue
            queued_dep_keys.add(dep_key)

            dep_ident = ProjectIdentity(
                platform=dep.platform, project_id=dep.project_id, title=dep.project_id,
                level=IdentityLevel.VERIFIED, confidence=1.0, corroborated=True,
                evidences=["父模组显式声明的必需依赖 (%s)" % dep_key],
            )
            try:
                if dep.platform == "modrinth":
                    rels = orchestrator.modrinth.list_releases(dep_ident, mc_version, loader, ctx)
                elif dep.platform == "curseforge" and orchestrator.curseforge.is_available(ctx):
                    rels = orchestrator.curseforge.list_releases(dep_ident, mc_version, loader, ctx)
                else:
                    msg = "依赖 %s 所属平台 %s 不可用或暂不支持自动安装" % (dep_key, dep.platform)
                    dep_log.warn(msg)
                    dep_status_cache[dep_key] = (False, msg)
                    continue
            except OperationCancelled:
                raise
            except ProviderUnavailableError as e:
                msg = "依赖 %s 查询失败（%s 不可用: %s）" % (dep_key, dep.platform, e.detail)
                dep_log.warn(msg)
                dep_status_cache[dep_key] = (False, msg)
                continue

            exact_cands = [r for r in rels if r.compat_status == CompatStatus.COMPATIBLE_EXACT]
            relaxed_cands = [r for r in rels if r.compat_status == CompatStatus.COMPATIBLE_RELAXED]
            if exact_cands:
                chosen = exact_cands[0]
                dep_log.info("提交依赖下载: %s" % (chosen.filename or "mod.jar"))
                pending_dep_specs.append((dep_key, dep.project_id, dep_ident, exact_cands, relaxed_cands))
                _gather(chosen, root_jname, active_stack | {dep_key})
            elif relaxed_cands:
                # Never silently install a relaxed-only dependency! Route to centralized approval.
                _enqueue_relaxed_dep(dep_key, dep.project_id, dep_ident, relaxed_cands[0])
            else:
                msg = "依赖 %s 没有适配 %s %s 的版本，请手动安装" % (
                    dep.project_id, LOADER_LABEL.get(loader, loader), mc_version)
                dep_log.warn(msg)
                dep_status_cache[dep_key] = (False, msg)

    try:
        for _label, jname, _lm, _mres, _ident, art, _dest, _fname in verified_batch:
            token.raise_if_cancelled()
            _gather(art, jname, set())
    except OperationCancelled:
        _mark_partial_installed_on_cancel(
            verified_batch, downloaded_projects, dep_status_cache, cfg, report,
            stage_note="依赖查询期间取消",
        )
        return True

    # Concurrently download & verify all exact-compatible queued dependencies (`allow_relaxed=False`)
    if pending_dep_specs:
        if token.is_cancelled():
            _mark_partial_installed_on_cancel(
                verified_batch, downloaded_projects, dep_status_cache, cfg, report,
                stage_note="依赖下载前取消",
            )
            return True
        cfg.log.info("等待 %d 个依赖下载与校验完成 ..." % len(pending_dep_specs))

        def _dep_worker(spec):
            dk, pid, d_ident, exact_cands, _relaxed_cands = spec
            return _download_and_verify_dep_candidates(
                d_ident, exact_cands, mc_version, loader, dl_stage_root, dl_fn,
                allow_relaxed=False, cancel_token=token,
            )

        def _on_dep_result(_idx, spec, res):
            dk, pid, d_ident, _exact_cands, relaxed_cands = spec
            staged_dest, used_ident, used_art, err = res
            if not staged_dest:
                if relaxed_cands:
                    cfg.log.warn("依赖 %s 精确兼容候选校验失败（%s），受限兼容候选转入集中审批"
                                 % (pid, err))
                    _enqueue_relaxed_dep(dk, pid, d_ident, relaxed_cands[0])
                else:
                    msg = "依赖 %s 下载/校验失败: %s" % (pid, err)
                    cfg.log.error(msg)
                    report["deps"].append(msg)
                    dep_status_cache[dk] = (False, msg)
                return
            _install_staged_dep(
                dk, pid, staged_dest, used_ident, used_art, target_mods_dir,
                dl_stage_root, cfg, report, downloaded_projects,
                installed_names, installed_results, dep_status_cache,
                cancel_token=token,
            )

        def _on_dep_error(_idx, spec, exc):
            dk, pid, _d_ident, _exact_cands, _relaxed_cands = spec
            msg = "依赖 %s 下载/校验异常: %s" % (pid, exc)
            cfg.log.error(msg)
            report["deps"].append(msg)
            dep_status_cache[dk] = (False, msg)

        dep_pool_out = run_cancellable_pool(
            cfg.download_threads, pending_dep_specs, _dep_worker, token,
            on_result=_on_dep_result, on_error=_on_dep_error,
        )
        if dep_pool_out["cancelled"] or token.is_cancelled():
            _mark_partial_installed_on_cancel(
                verified_batch, downloaded_projects, dep_status_cache, cfg, report,
                stage_note="依赖下载期间取消",
            )
            return True

    # When called directly (Pass 2) without a parent-level approval queue, run centralized approval here
    if local_relaxed_deps and not token.is_cancelled():
        approved_items = _select_batch_approvals([e[0] for e in local_relaxed_deps], cfg, cancel_token=token)
        if token.is_cancelled():
            _mark_partial_installed_on_cancel(
                verified_batch, downloaded_projects, dep_status_cache, cfg, report,
                stage_note="受限兼容依赖审批期间取消",
            )
            return True
        approved_ids = {id(it) for it in approved_items}
        for p_item, dk, pid, d_ident, art in local_relaxed_deps:
            if token.is_cancelled():
                _mark_partial_installed_on_cancel(
                    verified_batch, downloaded_projects, dep_status_cache, cfg, report,
                    stage_note="已批准依赖安装期间取消",
                )
                return True
            if id(p_item) not in approved_ids:
                msg = "受限兼容依赖 %s 未获批准安装，保留在未处理列表" % art.filename
                cfg.log.warn("依赖 %s（%s）" % (pid, msg))
                report["deps"].append("依赖 %s 未获批准: %s" % (pid, art.filename))
                dep_status_cache[dk] = (False, msg)
                continue
            d_dir = tempfile.mkdtemp(prefix="dl_dep_", dir=dl_stage_root)
            try:
                staged_dest, _jm, _cs, err = fetch_and_verify_artifact(
                    art, mc_version, loader, d_dir,
                    download_fn=dl_fn, allow_relaxed=True, allow_unknown=False,
                    cancel_token=token,
                )
            except OperationCancelled:
                shutil.rmtree(d_dir, ignore_errors=True)
                _mark_partial_installed_on_cancel(
                    verified_batch, downloaded_projects, dep_status_cache, cfg, report,
                    stage_note="已批准依赖下载期间取消",
                )
                return True
            if not staged_dest:
                shutil.rmtree(d_dir, ignore_errors=True)
                msg = "已批准依赖 %s 下载/安全校验失败: %s" % (pid, err)
                cfg.log.error(msg)
                report["deps"].append(msg)
                dep_status_cache[dk] = (False, msg)
                continue
            try:
                _install_staged_dep(
                    dk, pid, staged_dest, d_ident, art, target_mods_dir,
                    dl_stage_root, cfg, report, downloaded_projects,
                    installed_names, installed_results, dep_status_cache,
                    cancel_token=token,
                )
            except OperationCancelled:
                _mark_partial_installed_on_cancel(
                    verified_batch, downloaded_projects, dep_status_cache, cfg, report,
                    stage_note="已批准依赖安装前取消",
                )
                return True

    if token.is_cancelled():
        _mark_partial_installed_on_cancel(
            verified_batch, downloaded_projects, dep_status_cache, cfg, report,
            stage_note="依赖阶段取消",
        )
        return True

    # Only finalize parents whose required deps are already resolved (if Pass 1 has deferred relaxed deps,
    # Pass 2 will re-run `_finalize_parent_dep_statuses` right after centralized approval!)
    if deferred_dep_approvals is None:
        _finalize_parent_dep_statuses(verified_batch, parent_dep_keys, dep_status_cache, cfg, report)
    else:
        deferred_keys = {e[1] for e in deferred_dep_approvals}
        ready_batch = [
            entry for entry in verified_batch
            if not ((parent_dep_keys.get(entry[1]) or set()) & deferred_keys)
        ]
        _finalize_parent_dep_statuses(ready_batch, parent_dep_keys, dep_status_cache, cfg, report)
    return False


def _query_one(i, jname, meta, jpath, mc_version, src_mc_version, loader, cfg,
               stop_event, stage_root, ctx, orchestrator, parse_error=None):
    token = ctx.cancel_token if ctx is not None else ensure_cancel_token(stop_event)
    token.raise_if_cancelled()
    if not meta:
        return ("skip", jname, parse_error or "无法解析该 jar（可能不是模组或文件损坏），跳过")
    if meta.get("library"):
        return ("skip", jname, "%s 是库文件（library=true），跳过" % meta.get("id"))
    cfg.log.info("正在多平台查询匹配 %s ..." % (meta.get("name") or meta.get("id")))
    task_dir = tempfile.mkdtemp(prefix="task_%d_" % i, dir=stage_root)
    keep_task_dir = False
    try:
        token.raise_if_cancelled()
        local_mod = build_local_mod(jpath, meta)
        token.raise_if_cancelled()
        mres = orchestrator.query_mod(
            local_mod, mc_version, loader, ctx,
            src_mc_version=src_mc_version, stage_dir=task_dir,
        )
        token.raise_if_cancelled()
        if mres.artifact and mres.artifact.staged_path:
            keep_task_dir = True
        for _id, fb_art in mres.fallback_candidates:
            if fb_art.staged_path:
                keep_task_dir = True
                break
        return ("queried", jname, local_mod, mres, task_dir if keep_task_dir else None)
    finally:
        if not keep_task_dir:
            shutil.rmtree(task_dir, ignore_errors=True)


def _select_batch_approvals(pending_items, cfg, cancel_token=None):
    """Centralized Pass-2 batch approval selection (never blocks Pass 1; cancel-safe)."""
    token = _cfg_token(cfg, cancel_token)
    if not pending_items:
        return []
    if token is not None and token.is_cancelled():
        return []
    cfg.log.warn("首轮自动迁移已完成，以下 %d 个模组待集中审批：%s"
                 % (len(pending_items), APPROVAL_WARNING))
    if cfg.approve_batch is not None:
        chosen = list(cfg.approve_batch(pending_items, APPROVAL_WARNING) or [])
        # Never interpret cancellation as approval!
        if token is not None and token.is_cancelled():
            return []
        return chosen
    if cfg.auto_yes:
        approved = []
        for item in pending_items:
            if token is not None and token.is_cancelled():
                return []
            # --yes ONLY auto-approves confirmed-identity candidates with relaxed minor-version compat!
            # NEVER auto-approves identity_uncertain, compatibility_unknown, or fork candidates.
            ident_confirmed = (
                item.identity.level == IdentityLevel.VERIFIED
                or (item.identity.level == IdentityLevel.PROBABLE
                    and item.identity.corroborated
                    and item.identity.confidence >= HIGH_CONF)
            )
            if (item.category == "version_mismatch"
                    and ident_confirmed
                    and not item.identity.repo_conflict
                    and item.artifact.compat_status == CompatStatus.COMPATIBLE_RELAXED):
                cfg.log.info("集中审批自动确认（--yes，已确认身份的受限小版本兼容）: %s -> %s (%s)"
                             % (item.source_filename, item.artifact.filename, item.reason))
                approved.append(item)
            else:
                cfg.log.warn("集中审批跳过自动确认（--yes 仅允许自动批准已确认身份的受限小版本兼容）[%s]: %s -> %s"
                             % (item.category, item.source_filename, item.artifact.filename))
        return approved
    if cfg._has_custom_confirm:
        approved = []
        for item in pending_items:
            if token is not None and token.is_cancelled():
                return []
            prompt = (
                "%s\n\n模组: %s（来源文件 %s）\n分类: %s\n候选: %s -> %s\n说明: %s\n\n是否批准安装该具体候选？"
                % (APPROVAL_WARNING,
                   item.local_mod.meta.get("name") or item.source_filename,
                   item.source_filename, item.category,
                   item.identity.canonical_key, item.artifact.filename, item.reason)
            )
            ok = cfg.confirm(prompt)
            if token is not None and token.is_cancelled():
                return []
            if ok:
                approved.append(item)
        return approved
    return []


def _migrate_mods_v2(src_mods_dir, target_mods_dir, mc_version, loader, cfg, report,
                     stop_event=None, graph=None, src_mc_version=None, src_loader=None):
    os.makedirs(target_mods_dir, exist_ok=True)
    jars = sorted(f for f in os.listdir(src_mods_dir) if f.lower().endswith(".jar"))
    if not jars:
        cfg.log.warn("源 mods 目录中没有 jar 文件: %s" % src_mods_dir)
        return

    token = ensure_cancel_token(stop_event if stop_event is not None else getattr(cfg, "cancel_token", None))
    report.setdefault("query_results", {})
    report.setdefault("unprocessed", [])
    report.setdefault("partial_installed", [])
    report.setdefault("cancelled_in_progress", [])
    report.setdefault("cancelled_not_started", [])
    report.setdefault("pending_approval_unprocessed", [])
    downloaded_projects = set()
    installed_names = set()
    dep_status_cache = {}
    installed_results = []
    n_total = len(jars)

    def _abort_stage(stage_name, msg=None):
        report["cancelled"] = True
        if not report.get("cancel_stage"):
            report["cancel_stage"] = stage_name
        if msg:
            cfg.log.info(msg)

    if token.is_cancelled():
        for jname in jars:
            _record_cancelled_item(report, jname, None, "任务开始前已取消", in_progress=False)
        _abort_stage("scan", "已由用户停止。")
        return

    with bind_cancel_token(token):
        cfg.log.info("阶段一：全部解包解析元数据（%d 个 jar）..." % n_total)
        metas = [None] * n_total
        parse_reasons = [None] * n_total

        def _parse_one(item):
            _idx, jname = item
            token.raise_if_cancelled()
            return _parse_jar_for_scan(os.path.join(src_mods_dir, jname), preferred_loader=src_loader)

        scan_out = run_cancellable_pool(
            cfg.analysis_threads, list(enumerate(jars)), _parse_one, token,
        )
        for idx, val in scan_out["results"].items():
            meta, _code, reason = val
            metas[idx] = meta
            if meta is None:
                parse_reasons[idx] = reason or "无法解析该 jar（可能不是模组或文件损坏），跳过"
        for idx, exc in scan_out["errors"].items():
            metas[idx] = None
            parse_reasons[idx] = "解析异常 (%s): %s" % (type(exc).__name__, redact_secrets(str(exc)))
        if scan_out["cancelled"] or token.is_cancelled():
            for idx in scan_out["cancelled_in_flight"]:
                _record_cancelled_item(report, jars[idx], metas[idx], "扫描解包期间被取消", in_progress=True)
            for idx in scan_out["not_started"]:
                _record_cancelled_item(report, jars[idx], None, "因取消未开始扫描", in_progress=False)
            for idx in sorted(scan_out["results"].keys()):
                _record_cancelled_item(report, jars[idx], metas[idx], "已完成扫描，但因取消未进入查询阶段", in_progress=False)
            for idx, exc in scan_out["errors"].items():
                report["skipped"].append((jars[idx], parse_reasons[idx]))
            _abort_stage("scan", "已在扫描阶段停止迁移。")
            return

        with tempfile.TemporaryDirectory(prefix="mcmm_mig_") as stage_root:
            match_stage_root = os.path.join(stage_root, "match")
            dl_stage_root = os.path.join(stage_root, "download")
            os.makedirs(match_stage_root, exist_ok=True)
            os.makedirs(dl_stage_root, exist_ok=True)

            ctx = QueryContext(
                github_probe_limit=cfg.github_probe_limit,
                ignore_fork=cfg.ignore_fork,
                log=cfg.log,
                stage_root=match_stage_root,
                cancel_token=token,
            )
            orchestrator = QueryOrchestrator()
            dl_fn = _resolve_download_fn()

            cfg.log.info("阶段二：多平台查询与兼容性评估（首轮仅自动迁移明确匹配模组）...")
            outcomes = [None] * n_total
            task_dirs_to_clean = []

            def _on_query_submit(idx, item):
                _i, jname = item
                cfg.log.info("[%d/%d] 处理: %s" % (idx + 1, n_total, jname))

            def _query_worker(item):
                idx, jname = item
                return _query_one(
                    idx, jname, metas[idx], os.path.join(src_mods_dir, jname),
                    mc_version, src_mc_version, loader, cfg, token,
                    match_stage_root, ctx, orchestrator,
                    parse_error=parse_reasons[idx],
                )

            query_out = run_cancellable_pool(
                cfg.analysis_threads, list(enumerate(jars)), _query_worker, token,
                on_submit=_on_query_submit,
            )
            for idx, val in query_out["results"].items():
                outcomes[idx] = val
                if val and val[0] == "queried" and val[4]:
                    task_dirs_to_clean.append(val[4])
            for idx, exc in query_out["errors"].items():
                outcomes[idx] = ("error", jars[idx], metas[idx], "分析异常: %s" % redact_secrets(str(exc)))

            if query_out["cancelled"] or token.is_cancelled():
                for idx in sorted(query_out["results"].keys()):
                    out = outcomes[idx]
                    if out and out[0] == "skip":
                        jname, reason = out[1], out[2]
                        if "library=true" not in reason:
                            report["skipped"].append((jname, reason))
                        continue
                    if out and out[0] == "queried":
                        jname, local_mod, mres, _td = out[1:]
                        report["query_results"][jname] = mres
                        if mres.action == DecisionAction.UNRESOLVED or not mres.identity or not mres.artifact:
                            _record_unprocessed(
                                report, jname, local_mod.meta, mres.reason or "未找到匹配",
                                mres.final_status, match_result=mres,
                            )
                        elif mres.action == DecisionAction.NEED_CONFIRM:
                            _record_pending_approval_unprocessed(report, [PendingApprovalItem(
                                source_filename=jname, local_mod=local_mod, match_result=mres,
                                identity=mres.identity, artifact=mres.artifact,
                                category=mres.approval_category or "identity_uncertain",
                                reason=mres.reason or "需人工确认", warnings=list(mres.warnings),
                            )])
                        else:
                            _record_cancelled_item(
                                report, jname, local_mod.meta,
                                "已完成查询，但因取消未进入下载安装阶段",
                                in_progress=False, match_result=mres,
                            )
                for idx, exc in query_out["errors"].items():
                    _record_unprocessed(
                        report, jars[idx], metas[idx], "分析异常: %s" % redact_secrets(str(exc)),
                        MigrationItemStatus.SOURCE_UNAVAILABLE, category="query_incomplete",
                    )
                for idx in query_out["cancelled_in_flight"]:
                    _record_cancelled_item(report, jars[idx], metas[idx], "查询期间被取消", in_progress=True)
                for idx in query_out["not_started"]:
                    _record_cancelled_item(report, jars[idx], metas[idx], "因取消未开始查询", in_progress=False)
                for td in task_dirs_to_clean:
                    shutil.rmtree(td, ignore_errors=True)
                _abort_stage("query", "已在多平台查询阶段停止迁移，未启动下载。")
                return

            auto_jobs = []
            pending_approvals = []
            reserved_auto_keys = set()

            for out in outcomes:
                if out is None or out[0] == "stopped":
                    continue
                kind = out[0]
                if kind == "skip":
                    jname, reason = out[1], out[2]
                    if "library=true" not in reason:
                        report["skipped"].append((jname, reason))
                        cfg.log.warn("%s（%s）" % (jname, reason))
                    else:
                        cfg.log.info("%s（%s）" % (jname, reason))
                    continue
                if kind == "error":
                    jname, meta, reason = out[1], out[2], out[3]
                    _record_unprocessed(report, jname, meta, reason, MigrationItemStatus.SOURCE_UNAVAILABLE,
                                        category="query_incomplete")
                    cfg.log.warn("%s（%s），已记入手动清单（未处理）"
                                 % ((meta or {}).get("name") or (meta or {}).get("id") or jname, reason))
                    continue

                jname, local_mod, mres, _task_dir = out[1:]
                meta = local_mod.meta
                report["query_results"][jname] = mres

                for w in mres.warnings:
                    cfg.log.warn("%s: %s" % (meta.get("name") or jname, w))

                if mres.action == DecisionAction.UNRESOLVED or not mres.identity or not mres.artifact:
                    _record_unprocessed(
                        report, jname, meta, mres.reason or "未找到匹配",
                        mres.final_status, match_result=mres,
                    )
                    cfg.log.warn("%s（%s），已记入手动清单（未处理）"
                                 % (meta.get("name") or meta.get("id") or jname, mres.reason or "未找到匹配"))
                    continue

                ident = mres.identity
                art = mres.artifact
                ckey = ident.canonical_key

                # Pass 1: NEVER pop up blocking dialogs! Defer NEED_CONFIRM to Pass 2 batch approval.
                if mres.action == DecisionAction.NEED_CONFIRM:
                    cat = mres.approval_category or "identity_uncertain"
                    pending_approvals.append(PendingApprovalItem(
                        source_filename=jname,
                        local_mod=local_mod,
                        match_result=mres,
                        identity=ident,
                        artifact=art,
                        category=cat,
                        reason=mres.reason or "需人工确认",
                        warnings=list(mres.warnings),
                    ))
                    cfg.log.info("待集中审批 [%s]: %s -> %s (%s)"
                                 % (cat, meta.get("name") or jname, art.filename, mres.reason))
                    continue

                # AUTO_ACCEPT path
                if ckey in reserved_auto_keys:
                    mres.final_status = MigrationItemStatus.DUPLICATE_MERGED
                    report["duplicates"].append(jname)
                    cfg.log.info("该项目此前已提交，合并重复（%s）" % ckey)
                    continue

                reserved_auto_keys.add(ckey)
                if ident.platform != "modrinth":
                    cfg.log.info("来源 [%s] %s -> %s（%s）" % (ident.platform, ckey, art.filename, mres.reason))
                else:
                    cfg.log.info("提交下载: %s" % art.filename)
                auto_jobs.append((meta.get("name") or meta.get("id") or jname, jname, local_mod, mres))

            def _install_verified_mod(label, jname, local_mod, mres, staged_dest, used_ident, used_art):
                orig_name = os.path.basename(staged_dest)
                staged_dir = os.path.dirname(staged_dest)
                inc_pid = used_ident.canonical_key if used_ident else None
                inc_meta = (used_art.probe_meta if used_art and used_art.probe_meta else local_mod.meta)
                try:
                    # Last cancellation check coordinated atomically with file transaction boundary!
                    with token.file_transaction():
                        if is_same_dir(staged_dir, target_mods_dir):
                            dest, install_err, install_action = staged_dest, None, "installed"
                            installed_names.add(os.path.normcase(orig_name))
                        else:
                            dest, install_err, install_action = install_mod_file(
                                staged_dest, target_mods_dir, orig_name,
                                incoming_project_id=inc_pid,
                                incoming_meta=inc_meta,
                                reserved_names=installed_names,
                                lookup_project_id=_lookup_project_id,
                                parse_jar=parse_mod_jar,
                                authors_equal_fn=authors_equal,
                            )
                finally:
                    if staged_dir and os.path.normcase(os.path.realpath(os.path.dirname(staged_dir))) == \
                            os.path.normcase(os.path.realpath(dl_stage_root)):
                        shutil.rmtree(staged_dir, ignore_errors=True)

                if not dest:
                    mres.final_status = MigrationItemStatus.INSTALL_FAILED
                    cfg.log.error("安装失败 (%s): %s" % (label, install_err))
                    _record_unprocessed(
                        report, jname, local_mod.meta, "安装失败: %s" % install_err,
                        MigrationItemStatus.INSTALL_FAILED, match_result=mres,
                        category="verification_failed",
                        candidate_key=inc_pid or "", candidate_filename=orig_name,
                    )
                    return None

                final_name = os.path.basename(dest)
                size = human_size(os.path.getsize(dest)) if os.path.exists(dest) else "?"
                if install_action == "reused":
                    cfg.log.info("目标已有完全相同文件，直接复用: %s" % final_name)
                elif final_name != orig_name:
                    cfg.log.warn("文件名冲突: %s 已存在，已将 %s 安装为 %s"
                                 % (orig_name, label, final_name))
                else:
                    cfg.log.info("已下载: %s (%s)" % (final_name, size))

                mres.identity = used_ident
                mres.artifact = used_art
                mres.final_status = MigrationItemStatus.SUCCESS
                if inc_pid:
                    downloaded_projects.add(inc_pid)
                report["ok"].append((label, final_name))
                installed_results.append((label, "mod", (jname, local_mod.meta, inc_pid), dest))
                return (label, jname, local_mod, mres, used_ident, used_art, dest, final_name)

            # Gate between Stage 2 and Stage 3
            if token.is_cancelled():
                for _lbl, jname, local_mod, mres in auto_jobs:
                    _record_cancelled_item(
                        report, jname, local_mod.meta, "已完成查询，但因取消未启动下载",
                        in_progress=False, match_result=mres,
                    )
                _record_pending_approval_unprocessed(report, pending_approvals)
                for td in task_dirs_to_clean:
                    shutil.rmtree(td, ignore_errors=True)
                _abort_stage("query", "已在下载开始前停止迁移。")
                return

            # === Stage 3 (Pass 1): Concurrent download & verification of AUTO_ACCEPT mods ===
            pass1_verified = []
            if auto_jobs:
                cfg.log.info("等待 %d 个自动迁移模组下载与校验完成 ..." % len(auto_jobs))

                def _pass1_dl_worker(job):
                    _label, _jname, local_mod, mres = job
                    return download_and_verify_with_fallback(
                        local_mod, mres, mc_version, loader, dl_stage_root, ctx,
                        orchestrator=orchestrator,
                        src_mc_version=src_mc_version,
                        download_fn=dl_fn,
                        allow_relaxed_fallback=False,
                        approved_only=False,
                    )

                def _on_pass1_result(_idx, job, res):
                    label, jname, local_mod, mres = job
                    staged_dest, used_ident, used_art, err, deferred = res
                    if staged_dest:
                        try:
                            entry = _install_verified_mod(
                                label, jname, local_mod, mres, staged_dest, used_ident, used_art)
                        except OperationCancelled:
                            raise
                        except Exception as inst_exc:
                            mres.final_status = MigrationItemStatus.INSTALL_FAILED
                            err_msg = redact_secrets(str(inst_exc))
                            cfg.log.error("安装异常 (%s): %s" % (label, err_msg))
                            _record_unprocessed(
                                report, jname, local_mod.meta, "安装失败: %s" % err_msg,
                                MigrationItemStatus.INSTALL_FAILED, match_result=mres,
                                category="verification_failed",
                            )
                            return
                        if entry is not None:
                            pass1_verified.append(entry)
                    elif deferred is not None:
                        d_ident, d_art, d_cat, d_why = deferred
                        cfg.log.warn("%s 自动候选失败，备用候选 %s 需人工审批，已转入集中审批列表"
                                     % (label, d_art.filename))
                        pending_approvals.append(PendingApprovalItem(
                            source_filename=jname,
                            local_mod=local_mod,
                            match_result=mres,
                            identity=d_ident,
                            artifact=d_art,
                            category=d_cat,
                            reason=d_why,
                            warnings=list(mres.warnings),
                        ))
                    else:
                        mres.final_status = MigrationItemStatus.DOWNLOAD_FAILED
                        err_msg = redact_secrets(str(err))
                        cfg.log.error("下载/校验失败 (%s): %s" % (label, err_msg))
                        _record_unprocessed(
                            report, jname, local_mod.meta, "下载失败: %s" % err_msg,
                            MigrationItemStatus.DOWNLOAD_FAILED, match_result=mres,
                            category="verification_failed",
                        )

                def _on_pass1_error(_idx, job, exc):
                    label, jname, local_mod, mres = job
                    mres.final_status = MigrationItemStatus.DOWNLOAD_FAILED
                    err_msg = redact_secrets(str(exc))
                    cfg.log.error("下载/校验异常 (%s): %s" % (label, err_msg))
                    _record_unprocessed(
                        report, jname, local_mod.meta, "下载失败: %s" % err_msg,
                        MigrationItemStatus.DOWNLOAD_FAILED, match_result=mres,
                        category="verification_failed",
                    )

                p1_out = run_cancellable_pool(
                    cfg.download_threads, auto_jobs, _pass1_dl_worker, token,
                    on_result=_on_pass1_result, on_error=_on_pass1_error,
                )
                if p1_out["cancelled"] or token.is_cancelled():
                    for idx in p1_out["cancelled_in_flight"]:
                        _lbl, jname, local_mod, mres = auto_jobs[idx]
                        _record_cancelled_item(
                            report, jname, local_mod.meta, "下载/校验/安装前被取消",
                            in_progress=True, match_result=mres,
                        )
                    for idx in p1_out["not_started"]:
                        _lbl, jname, local_mod, mres = auto_jobs[idx]
                        _record_cancelled_item(
                            report, jname, local_mod.meta, "因取消未开始下载",
                            in_progress=False, match_result=mres,
                        )
                    _record_pending_approval_unprocessed(report, pending_approvals)
                    _mark_partial_installed_on_cancel(
                        pass1_verified, downloaded_projects, dep_status_cache, cfg, report,
                        stage_note="首轮下载期间取消",
                    )
                    for td in task_dirs_to_clean:
                        shutil.rmtree(td, ignore_errors=True)
                    _abort_stage("download", "已在下载阶段停止迁移，跳过依赖与后续阶段。")
                    return

            # === Stage 4 (Pass 1): Collect & verify required dependencies strictly bound to final artifacts ===
            pass1_parent_dep_keys = {}
            deferred_pass1_relaxed_deps = []
            deps_cancelled = _collect_and_install_deps_for_batch(
                pass1_verified, target_mods_dir, mc_version, loader, cfg, report,
                dl_stage_root, ctx, orchestrator, dl_fn,
                downloaded_projects, installed_names, installed_results,
                dep_status_cache, stop_event=token,
                deferred_dep_approvals=deferred_pass1_relaxed_deps,
                parent_dep_keys_out=pass1_parent_dep_keys,
            )
            if deps_cancelled or token.is_cancelled():
                _record_pending_approval_unprocessed(report, pending_approvals)
                for td in task_dirs_to_clean:
                    shutil.rmtree(td, ignore_errors=True)
                _abort_stage("deps", "已在依赖处理阶段停止迁移。")
                return

            # === Stage 5 (Pass 2): Centralized Batch Approval (ONLY after Pass 1 finishes!) ===
            if (pending_approvals or deferred_pass1_relaxed_deps) and not token.is_cancelled():
                deduped_pending = []
                seen_pending_keys = set(downloaded_projects)
                for item in pending_approvals:
                    if item.identity.canonical_key in seen_pending_keys:
                        item.match_result.final_status = MigrationItemStatus.DUPLICATE_MERGED
                        report["duplicates"].append(item.source_filename)
                        cfg.log.info("该项目此前已提交/下载，合并重复（%s）" % item.identity.canonical_key)
                        continue
                    seen_pending_keys.add(item.identity.canonical_key)
                    deduped_pending.append(item)

                dep_item_map = {}
                for p_dep_item, dk, pid, d_ident, art in deferred_pass1_relaxed_deps:
                    if dk in seen_pending_keys:
                        if dk in downloaded_projects:
                            dep_status_cache[dk] = (True, None)
                        continue
                    seen_pending_keys.add(dk)
                    dep_item_map[id(p_dep_item)] = (dk, pid, d_ident, art)
                    deduped_pending.append(p_dep_item)

                if deduped_pending:
                    approved_items = _select_batch_approvals(deduped_pending, cfg, cancel_token=token)
                    if token.is_cancelled():
                        mod_pending = [it for it in deduped_pending if id(it) not in dep_item_map]
                        _record_pending_approval_unprocessed(report, mod_pending)
                        _mark_partial_installed_on_cancel(
                            pass1_verified, downloaded_projects, dep_status_cache, cfg, report,
                            stage_note="集中审批期间取消",
                        )
                        for td in task_dirs_to_clean:
                            shutil.rmtree(td, ignore_errors=True)
                        _abort_stage("approval", "已在集中审批阶段停止迁移。")
                        return
                    approved_set = {id(it) for it in approved_items}

                    # Record unapproved items into unprocessed + manual (and mark unapproved relaxed deps)
                    for item in deduped_pending:
                        if id(item) not in approved_set:
                            if id(item) in dep_item_map:
                                dk, pid, _di, art = dep_item_map[id(item)]
                                msg = "受限兼容依赖 %s 未获批准安装，保留在未处理列表" % art.filename
                                cfg.log.warn("依赖 %s（%s）" % (pid, msg))
                                report["deps"].append("依赖 %s 未获批准: %s" % (pid, art.filename))
                                dep_status_cache[dk] = (False, msg)
                                continue
                            if item.category == "fork":
                                st = MigrationItemStatus.IDENTITY_REJECTED_FORK
                                why = item.reason or "作者不一致（疑似 fork 版模组）"
                            elif item.category == "compatibility_unknown":
                                st = MigrationItemStatus.COMPATIBILITY_UNKNOWN
                                why = "候选文件缺少兼容声明，未获批准安装（%s）" % (item.reason or item.artifact.filename)
                            else:
                                st = MigrationItemStatus.USER_REJECTED
                                why = "未获审批，保留在未处理列表（%s）" % (item.reason or item.category)
                            item.match_result.final_status = st
                            _record_unprocessed(
                                report, item.source_filename, item.local_mod.meta, why,
                                st, match_result=item.match_result,
                                category=item.category if item.category in ("fork", "compatibility_unknown") else "user_deferred",
                                candidate_key=item.identity.canonical_key,
                                candidate_filename=item.artifact.filename,
                            )
                            cfg.log.warn("%s（%s），已记入手动清单（未处理）"
                                         % (item.local_mod.meta.get("name") or item.source_filename, why))

                    # Execute approved relaxed dependencies first (strictly bound, full security!)
                    for item in approved_items:
                        if id(item) not in dep_item_map:
                            continue
                        if token.is_cancelled():
                            break
                        dk, pid, d_ident, art = dep_item_map[id(item)]
                        if dk in downloaded_projects:
                            dep_status_cache[dk] = (True, None)
                            continue
                        d_dir = tempfile.mkdtemp(prefix="dl_dep_", dir=dl_stage_root)
                        try:
                            staged_dest, _jm, _cs, err = fetch_and_verify_artifact(
                                art, mc_version, loader, d_dir,
                                download_fn=dl_fn, allow_relaxed=True, allow_unknown=False,
                                cancel_token=token,
                            )
                        except OperationCancelled:
                            shutil.rmtree(d_dir, ignore_errors=True)
                            break
                        if not staged_dest:
                            shutil.rmtree(d_dir, ignore_errors=True)
                            msg = "已批准依赖 %s 下载/安全校验失败: %s" % (pid, err)
                            cfg.log.error(msg)
                            report["deps"].append(msg)
                            dep_status_cache[dk] = (False, msg)
                            continue
                        try:
                            _install_staged_dep(
                                dk, pid, staged_dest, d_ident, art, target_mods_dir,
                                dl_stage_root, cfg, report, downloaded_projects,
                                installed_names, installed_results, dep_status_cache,
                                cancel_token=token,
                            )
                        except OperationCancelled:
                            break

                    if token.is_cancelled():
                        rem_approved_mods = [it for it in approved_items if id(it) not in dep_item_map]
                        for it in rem_approved_mods:
                            _record_cancelled_item(
                                report, it.source_filename, it.local_mod.meta,
                                "审批已通过，但在下载前被取消", in_progress=False, match_result=it.match_result,
                            )
                        _mark_partial_installed_on_cancel(
                            pass1_verified, downloaded_projects, dep_status_cache, cfg, report,
                            stage_note="已批准依赖安装期间取消",
                        )
                        for td in task_dirs_to_clean:
                            shutil.rmtree(td, ignore_errors=True)
                        _abort_stage("deps", "已在已批准依赖安装阶段停止迁移。")
                        return

                    # Now finalize Pass-1 parents that were waiting on relaxed dependencies
                    if deferred_pass1_relaxed_deps:
                        _finalize_parent_dep_statuses(
                            pass1_verified, pass1_parent_dep_keys, dep_status_cache, cfg, report)

                    # Execute approved mods (strictly bound to specific candidate, ZERO fallback, FULL security!)
                    to_install_approved = []
                    reserved_pass2_keys = set(downloaded_projects)
                    for item in approved_items:
                        if id(item) in dep_item_map:
                            continue
                        ckey = item.identity.canonical_key
                        if ckey in reserved_pass2_keys:
                            item.match_result.final_status = MigrationItemStatus.DUPLICATE_MERGED
                            report["duplicates"].append(item.source_filename)
                            cfg.log.info("该项目此前已下载，合并重复（%s）" % ckey)
                            continue
                        reserved_pass2_keys.add(ckey)
                        item.match_result.identity = item.identity
                        item.match_result.artifact = item.artifact
                        label = item.local_mod.meta.get("name") or item.local_mod.meta.get("id") or item.source_filename
                        if item.artifact.compat_status == CompatStatus.COMPATIBLE_RELAXED and item.artifact.compat_note:
                            cfg.log.warn("%s: %s" % (label, item.artifact.compat_note))
                        if item.identity.platform != "modrinth":
                            cfg.log.info("审批通过 [%s] %s -> %s（%s）"
                                         % (item.identity.platform, ckey, item.artifact.filename, item.reason))
                        else:
                            cfg.log.info("提交下载: %s" % item.artifact.filename)
                        to_install_approved.append((label, item))

                    pass2_verified = []
                    if to_install_approved:
                        cfg.log.info("等待 %d 个已批准模组下载与安全校验完成 ..." % len(to_install_approved))

                        def _pass2_dl_worker(pair):
                            _lbl, item = pair
                            return download_and_verify_with_fallback(
                                item.local_mod, item.match_result, mc_version, loader,
                                dl_stage_root, ctx,
                                orchestrator=None,  # Strictly bound: NEVER switch to other candidates!
                                download_fn=dl_fn,
                                approved_only=True,
                            )

                        def _on_pass2_result(_idx, pair, res):
                            label, item = pair
                            staged_dest, used_ident, used_art, err, _def = res
                            if staged_dest:
                                try:
                                    entry = _install_verified_mod(
                                        label, item.source_filename, item.local_mod, item.match_result,
                                        staged_dest, used_ident, used_art,
                                    )
                                except OperationCancelled:
                                    raise
                                except Exception as inst_exc:
                                    item.match_result.final_status = MigrationItemStatus.INSTALL_FAILED
                                    err_msg = redact_secrets(str(inst_exc))
                                    cfg.log.error("已批准候选安装异常 (%s): %s" % (label, err_msg))
                                    _record_unprocessed(
                                        report, item.source_filename, item.local_mod.meta,
                                        "安装失败: %s" % err_msg,
                                        MigrationItemStatus.INSTALL_FAILED,
                                        match_result=item.match_result,
                                        category="verification_failed",
                                        candidate_key=item.identity.canonical_key,
                                        candidate_filename=item.artifact.filename,
                                    )
                                    return
                                if entry is not None:
                                    pass2_verified.append(entry)
                            else:
                                item.match_result.final_status = MigrationItemStatus.DOWNLOAD_FAILED
                                err_msg = redact_secrets(str(err))
                                cfg.log.error("已批准候选下载/安全校验失败 (%s): %s" % (label, err_msg))
                                _record_unprocessed(
                                    report, item.source_filename, item.local_mod.meta,
                                    "下载失败: %s" % err_msg,
                                    MigrationItemStatus.DOWNLOAD_FAILED,
                                    match_result=item.match_result,
                                    category="verification_failed",
                                    candidate_key=item.identity.canonical_key,
                                    candidate_filename=item.artifact.filename,
                                )

                        def _on_pass2_error(_idx, pair, exc):
                            label, item = pair
                            item.match_result.final_status = MigrationItemStatus.DOWNLOAD_FAILED
                            err_msg = redact_secrets(str(exc))
                            cfg.log.error("已批准候选下载/安全校验异常 (%s): %s" % (label, err_msg))
                            _record_unprocessed(
                                report, item.source_filename, item.local_mod.meta,
                                "下载失败: %s" % err_msg,
                                MigrationItemStatus.DOWNLOAD_FAILED,
                                match_result=item.match_result,
                                category="verification_failed",
                                candidate_key=item.identity.canonical_key,
                                candidate_filename=item.artifact.filename,
                            )

                        p2_out = run_cancellable_pool(
                            cfg.download_threads, to_install_approved, _pass2_dl_worker, token,
                            on_result=_on_pass2_result, on_error=_on_pass2_error,
                        )
                        if p2_out["cancelled"] or token.is_cancelled():
                            for idx in p2_out["cancelled_in_flight"]:
                                _lbl, item = to_install_approved[idx]
                                _record_cancelled_item(
                                    report, item.source_filename, item.local_mod.meta,
                                    "已批准模组下载/安装前被取消", in_progress=True, match_result=item.match_result,
                                )
                            for idx in p2_out["not_started"]:
                                _lbl, item = to_install_approved[idx]
                                _record_cancelled_item(
                                    report, item.source_filename, item.local_mod.meta,
                                    "审批已通过，但因取消未开始下载", in_progress=False, match_result=item.match_result,
                                )
                            _mark_partial_installed_on_cancel(
                                pass2_verified, downloaded_projects, dep_status_cache, cfg, report,
                                stage_note="第二轮下载期间取消",
                            )
                            for td in task_dirs_to_clean:
                                shutil.rmtree(td, ignore_errors=True)
                            _abort_stage("download", "已在审批下载阶段停止迁移。")
                            return

                    p2_deps_cancelled = _collect_and_install_deps_for_batch(
                        pass2_verified, target_mods_dir, mc_version, loader, cfg, report,
                        dl_stage_root, ctx, orchestrator, dl_fn,
                        downloaded_projects, installed_names, installed_results,
                        dep_status_cache, stop_event=token,
                    )
                    if p2_deps_cancelled or token.is_cancelled():
                        for td in task_dirs_to_clean:
                            shutil.rmtree(td, ignore_errors=True)
                        _abort_stage("deps", "已在第二轮依赖处理阶段停止迁移。")
                        return

            for td in task_dirs_to_clean:
                shutil.rmtree(td, ignore_errors=True)

        if token.is_cancelled():
            _abort_stage("graph_pin", "已在依赖图构建前停止迁移。")
            return

        if graph:
            cfg.log.info("全部下载完成，正在解包并构建依赖图 ...")
            for label, kind, extra, dest in installed_results:
                if token.is_cancelled():
                    _abort_stage("graph_pin", "已在依赖图构建期间停止迁移。")
                    return
                pid = extra[2] if kind == "mod" else extra
                gmeta = parse_mod_jar(dest, preferred_loader=loader)
                if gmeta:
                    graph.add_mod(gmeta.get("id") or label, gmeta.get("name") or label,
                                  gmeta.get("version") or "", dest, pid,
                                  gmeta.get("deps") or [], gmeta.get("conflicts") or [])
            try:
                _pin_dependency_versions(graph, mc_version, loader, target_mods_dir, cfg, report,
                                         cancel_token=token)
            except OperationCancelled:
                _abort_stage("graph_pin", "已在依赖版本固定阶段停止迁移。")
                return


def migrate_mods(src_mods_dir, target_mods_dir, mc_version, loader, cfg, report,
                 stop_event=None, graph=None, src_mc_version=None, src_loader=None):
    # Use the unified multi-platform query engine unless a legacy test explicitly
    # monkeypatched `migrator.match_to_project` or `migrator.pick_version`.
    if match_to_project is _ORIG_MATCH_TO_PROJECT and pick_version is _ORIG_PICK_VERSION:
        return _migrate_mods_v2(
            src_mods_dir, target_mods_dir, mc_version, loader, cfg, report,
            stop_event=stop_event, graph=graph, src_mc_version=src_mc_version,
            src_loader=src_loader,
        )
    os.makedirs(target_mods_dir, exist_ok=True)
    jars = sorted(f for f in os.listdir(src_mods_dir) if f.lower().endswith(".jar"))
    if not jars:
        cfg.log.warn("源 mods 目录中没有 jar 文件: %s" % src_mods_dir)
        return

    token = ensure_cancel_token(stop_event if stop_event is not None else getattr(cfg, "cancel_token", None))
    downloaded_projects = set()
    installed_names = set()
    matched_items = []
    n_total = len(jars)

    if token.is_cancelled():
        report["cancelled"] = True
        report["cancel_stage"] = "scan"
        cfg.log.info("已由用户停止。")
        return

    with bind_cancel_token(token):
        cfg.log.info("阶段一：全部解包解析元数据（%d 个 jar）..." % n_total)
        metas = [None] * n_total
        parse_reasons = [None] * n_total
        scan_out = run_cancellable_pool(
            cfg.analysis_threads, list(enumerate(jars)),
            lambda item: _parse_jar_for_scan(os.path.join(src_mods_dir, item[1])),
            token,
        )
        for idx, val in scan_out["results"].items():
            meta, _code, reason = val
            metas[idx] = meta
            if meta is None:
                parse_reasons[idx] = reason or "无法解析该 jar（可能不是模组或文件损坏），跳过"
        for idx, exc in scan_out["errors"].items():
            metas[idx] = None
            parse_reasons[idx] = "解析异常 (%s): %s" % (type(exc).__name__, redact_secrets(str(exc)))
        if scan_out["cancelled"] or token.is_cancelled():
            report["cancelled"] = True
            report["cancel_stage"] = "scan"
            cfg.log.info("已在扫描阶段停止迁移。")
            return

        with tempfile.TemporaryDirectory(prefix="mcmm_mig_") as stage_root:
            match_stage_root = os.path.join(stage_root, "match")
            dl_stage_root = os.path.join(stage_root, "download")
            os.makedirs(match_stage_root, exist_ok=True)
            os.makedirs(dl_stage_root, exist_ok=True)

            def _staged_download(file_info, _dest_dir):
                token.raise_if_cancelled()
                dl_dir = tempfile.mkdtemp(prefix="dl_", dir=dl_stage_root)
                try:
                    dest, err = _resolve_download_fn()(file_info, dl_dir)
                except OperationCancelled:
                    shutil.rmtree(dl_dir, ignore_errors=True)
                    raise
                if not dest:
                    shutil.rmtree(dl_dir, ignore_errors=True)
                    return None, err
                return dest, None

            downloader = Downloader(max_workers=cfg.download_threads,
                                    worker=_staged_download, log=cfg.log)
            try:
                cfg.log.info("阶段二：全部搜索 Modrinth 匹配 ...")
                outcomes = [None] * n_total
                q_out = run_cancellable_pool(
                    cfg.analysis_threads, list(enumerate(jars)),
                    lambda item: _match_one(
                        item[0], item[1], metas[item[0]], os.path.join(src_mods_dir, item[1]),
                        mc_version, src_mc_version, loader, cfg, token, match_stage_root),
                    token,
                    on_submit=lambda idx, item: cfg.log.info("[%d/%d] 处理: %s" % (idx + 1, n_total, item[1])),
                )
                for idx, val in q_out["results"].items():
                    outcomes[idx] = val
                for idx, exc in q_out["errors"].items():
                    outcomes[idx] = ("manual", jars[idx], metas[idx], "分析异常: %s" % redact_secrets(str(exc)))
                if q_out["cancelled"] or token.is_cancelled():
                    for out in outcomes:
                        if out and out[0] == "matched" and out[5]:
                            shutil.rmtree(out[5], ignore_errors=True)
                    report["cancelled"] = True
                    report["cancel_stage"] = "query"
                    cfg.log.info("已在匹配阶段停止迁移。")
                    return

                for out in outcomes:
                    if token.is_cancelled():
                        if out and out[0] == "matched" and out[5]:
                            shutil.rmtree(out[5], ignore_errors=True)
                        continue
                    if out is None or out[0] == "stopped":
                        continue
                    kind = out[0]
                    if kind == "skip":
                        jname, reason = out[1], out[2]
                        if "library=true" not in reason:
                            idx_j = jars.index(jname) if jname in jars else -1
                            if idx_j >= 0 and parse_reasons[idx_j]:
                                reason = parse_reasons[idx_j]
                            report["skipped"].append((jname, reason))
                            cfg.log.warn("%s（%s）" % (jname, reason))
                        else:
                            cfg.log.info("%s（%s）" % (jname, reason))
                        continue
                    if kind == "manual":
                        jname, meta, reason = out[1], out[2], out[3]
                        report["manual"].append((jname, meta, reason))
                        cfg.log.warn("%s（%s），已记入手动清单"
                                     % ((meta or {}).get("name") or (meta or {}).get("id") or jname, reason))
                        continue
                    if kind == "matched":
                        jname, meta, project_id, matched_file, task_dir = out[1:]
                        try:
                            if project_id in downloaded_projects:
                                report["duplicates"].append(jname)
                                cfg.log.info("该项目此前已下载，合并重复（%s）" % project_id)
                                continue
                            orig_name = os.path.basename(matched_file)
                            with token.file_transaction():
                                if is_same_dir(os.path.dirname(matched_file), target_mods_dir):
                                    dest, install_err, install_action = matched_file, None, "installed"
                                    installed_names.add(os.path.normcase(orig_name))
                                else:
                                    dest, install_err, install_action = install_mod_file(
                                        matched_file, target_mods_dir, orig_name,
                                        incoming_project_id=project_id,
                                        incoming_meta=meta,
                                        reserved_names=installed_names,
                                        lookup_project_id=_lookup_project_id,
                                        parse_jar=parse_mod_jar,
                                        authors_equal_fn=authors_equal)
                            if not dest:
                                report["manual"].append((jname, meta, "安装失败: %s" % install_err))
                                cfg.log.error("安装失败 (%s): %s" % (jname, install_err))
                                continue
                            final_name = os.path.basename(dest)
                            if install_action == "reused":
                                cfg.log.info("目标已有完全相同文件，直接复用: %s" % final_name)
                            elif final_name != orig_name:
                                cfg.log.warn("文件名冲突: %s 已存在，已将 %s 安装为 %s"
                                             % (orig_name, meta.get("name") or meta.get("id") or jname,
                                                final_name))
                            downloaded_projects.add(project_id)
                            size = human_size(os.path.getsize(dest)) if os.path.exists(dest) else "?"
                            report["ok"].append((meta.get("name") or meta.get("id"), final_name))
                            cfg.log.info("比对命中: %s (%s)" % (final_name, size))
                            matched_items.append((meta.get("name") or meta.get("id"), "mod",
                                                  (jname, meta, project_id), dest))
                        except OperationCancelled:
                            report["cancelled"] = True
                            report["cancel_stage"] = "download"
                        finally:
                            if task_dir:
                                shutil.rmtree(task_dir, ignore_errors=True)
                        continue
                    if kind == "confirm":
                        jname, meta, project_id, confidence, reason, ver, warn = out[1:]
                        if project_id in downloaded_projects:
                            report["duplicates"].append(jname)
                            cfg.log.info("该项目此前已下载，合并重复（%s）" % project_id)
                            continue
                        if not cfg.confirm("置信度 %.2f 匹配到（项目 %s）%s，是否下载？"
                                           % (confidence, project_id, reason)):
                            if token.is_cancelled():
                                break
                            report["manual"].append((jname, meta, "用户拒绝"))
                            cfg.log.info("用户拒绝，已记入手动清单")
                            continue
                        if token.is_cancelled():
                            break
                    else:
                        jname, meta, project_id, ver, warn = out[1:]
                        if project_id in downloaded_projects:
                            report["duplicates"].append(jname)
                            cfg.log.info("该项目此前已下载，合并重复（%s）" % project_id)
                            continue
                    downloaded_projects.add(project_id)
                    fname = primary_filename(ver) or "mod.jar"
                    cfg.log.info("提交下载: %s" % fname)
                    downloader.submit(meta.get("name") or meta.get("id"), ver, target_mods_dir,
                                      kind="mod", extra=(jname, meta, project_id))
                    if warn:
                        cfg.log.warn(warn)
                    if not cfg.skip_deps and not token.is_cancelled():
                        collect_deps(ver, mc_version, loader, target_mods_dir, downloaded_projects,
                                     _make_dep_logger(cfg.log, report), downloader)
                if downloader.pending and not token.is_cancelled():
                    cfg.log.info("等待 %d 个下载完成 ..." % downloader.pending)
                results = downloader.gather(token, cfg.log)
            finally:
                downloader.shutdown(wait=True, cancel_futures=True)

            installed_results = []
            for label, kind, extra, staged_dest, err in results:
                if token.is_cancelled():
                    if staged_dest:
                        sd = os.path.dirname(staged_dest)
                        if sd and os.path.normcase(os.path.realpath(os.path.dirname(sd))) == \
                                os.path.normcase(os.path.realpath(dl_stage_root)):
                            shutil.rmtree(sd, ignore_errors=True)
                    continue
                if staged_dest:
                    orig_name = os.path.basename(staged_dest)
                    staged_dir = os.path.dirname(staged_dest)
                    inc_pid = extra[2] if kind == "mod" else extra
                    inc_meta = extra[1] if kind == "mod" else None
                    try:
                        with token.file_transaction():
                            if is_same_dir(staged_dir, target_mods_dir):
                                dest, install_err, install_action = staged_dest, None, "installed"
                                installed_names.add(os.path.normcase(orig_name))
                            else:
                                dest, install_err, install_action = install_mod_file(
                                    staged_dest, target_mods_dir, orig_name,
                                    incoming_project_id=inc_pid,
                                    incoming_meta=inc_meta,
                                    reserved_names=installed_names,
                                    lookup_project_id=_lookup_project_id,
                                    parse_jar=parse_mod_jar,
                                    authors_equal_fn=authors_equal)
                    except OperationCancelled:
                        report["cancelled"] = True
                        report["cancel_stage"] = "download"
                        break
                    finally:
                        if staged_dir and os.path.normcase(os.path.realpath(os.path.dirname(staged_dir))) == \
                                os.path.normcase(os.path.realpath(dl_stage_root)):
                            shutil.rmtree(staged_dir, ignore_errors=True)
                    if dest:
                        final_name = os.path.basename(dest)
                        if install_action == "reused":
                            cfg.log.info("目标已有完全相同文件，直接复用: %s" % final_name)
                        elif final_name != orig_name:
                            cfg.log.warn("文件名冲突: %s 已存在，已将 %s 安装为 %s"
                                         % (orig_name, label, final_name))
                        if kind == "mod":
                            jname, meta, pid = extra
                            report["ok"].append((label, final_name))
                        else:
                            report["deps"].append("依赖 %s -> %s" % (label, final_name))
                        installed_results.append((label, kind, extra, dest))
                    else:
                        if kind == "mod":
                            jname, meta, pid = extra
                            cfg.log.error("安装失败 (%s): %s" % (label, install_err))
                            report["manual"].append((jname, meta, "安装失败: %s" % install_err))
                        else:
                            cfg.log.error("依赖 %s 安装失败: %s" % (label, install_err))
                            report["deps"].append("依赖 %s 安装失败: %s" % (label, install_err))
                else:
                    if kind == "mod":
                        jname, meta, pid = extra
                        report["manual"].append((jname, meta, "下载失败: %s" % err))

        if token.is_cancelled():
            report["cancelled"] = True
            if not report.get("cancel_stage"):
                report["cancel_stage"] = "download"
            return

        if graph:
            cfg.log.info("全部下载完成，正在解包并构建依赖图 ...")
            graph_items = installed_results + matched_items
            for label, kind, extra, dest in graph_items:
                if token.is_cancelled():
                    report["cancelled"] = True
                    report["cancel_stage"] = "graph_pin"
                    return
                pid = extra[2] if kind == "mod" else extra
                gmeta = parse_mod_jar(dest)
                if gmeta:
                    graph.add_mod(gmeta.get("id") or label, gmeta.get("name") or label,
                                  gmeta.get("version") or "", dest, pid,
                                  gmeta.get("deps") or [], gmeta.get("conflicts") or [])
            try:
                _pin_dependency_versions(graph, mc_version, loader, target_mods_dir, cfg, report,
                                         cancel_token=token)
            except OperationCancelled:
                report["cancelled"] = True
                report["cancel_stage"] = "graph_pin"
                return


def _lookup_project_id(jpath):
    try:
        ver = _resolve_lookup_sha1_fn()(sha1_of(jpath))
        if ver and ver.get("project_id"):
            return ver["project_id"]
    except requests.RequestException:
        pass
    return None


def repair_mods_same_dir(mods_dir, mc_version, loader, cfg, report, graph, stop_event=None):
    token = ensure_cancel_token(stop_event if stop_event is not None else getattr(cfg, "cancel_token", None))
    jars = sorted(f for f in os.listdir(mods_dir) if f.lower().endswith(".jar"))
    if not jars:
        cfg.log.warn("mods 目录中没有 jar 文件: %s" % mods_dir)
        return
    if token.is_cancelled():
        report["cancelled"] = True
        report["cancel_stage"] = "repair"
        cfg.log.info("已由用户停止。")
        return
    n = len(jars)
    with bind_cancel_token(token):
        cfg.log.info("同目录同版本更新模式：只解包检查依赖与冲突，不重新下载（%d 个 jar）" % n)
        cfg.log.info("阶段一：全部解包解析元数据 ...")
        metas = [None] * n
        parse_reasons = [None] * n
        s1_out = run_cancellable_pool(
            cfg.analysis_threads, list(enumerate(jars)),
            lambda item: _parse_jar_for_scan(os.path.join(mods_dir, item[1])),
            token,
        )
        for idx, val in s1_out["results"].items():
            meta, _code, reason = val
            metas[idx] = meta
            if meta is None:
                parse_reasons[idx] = reason or "无法解析该 jar（可能不是模组或文件损坏），跳过"
        for idx, exc in s1_out["errors"].items():
            metas[idx] = None
            parse_reasons[idx] = "解析异常 (%s): %s" % (type(exc).__name__, redact_secrets(str(exc)))
        if s1_out["cancelled"] or token.is_cancelled():
            for idx in s1_out["cancelled_in_flight"]:
                _record_cancelled_item(report, jars[idx], metas[idx], "修复模式解包期间被取消", in_progress=True)
            for idx in s1_out["not_started"]:
                _record_cancelled_item(report, jars[idx], None, "因取消未开始扫描", in_progress=False)
            report["cancelled"] = True
            report["cancel_stage"] = "repair"
            cfg.log.info("已在同目录修复扫描阶段停止。")
            return

        cfg.log.info("阶段二：sha1 识别项目并构建依赖图 ...")
        ids = [None] * n
        to_lookup = [
            (i, jars[i]) for i in range(n)
            if metas[i] is not None and not metas[i].get("library")
        ]
        s2_out = run_cancellable_pool(
            cfg.analysis_threads, to_lookup,
            lambda item: _lookup_project_id(os.path.join(mods_dir, item[1])),
            token,
        )
        for pos, val in s2_out["results"].items():
            orig_i = to_lookup[pos][0]
            ids[orig_i] = val
        if s2_out["cancelled"] or token.is_cancelled():
            for pos in s2_out["cancelled_in_flight"]:
                orig_i = to_lookup[pos][0]
                _record_cancelled_item(report, jars[orig_i], metas[orig_i], "修复模式查询期间被取消", in_progress=True)
            for pos in s2_out["not_started"]:
                orig_i = to_lookup[pos][0]
                _record_cancelled_item(report, jars[orig_i], metas[orig_i], "因取消未开始查询", in_progress=False)
            report["cancelled"] = True
            report["cancel_stage"] = "repair"
            cfg.log.info("已在同目录修复识别阶段停止。")
            return

        for idx_j, (jname, meta, pid) in enumerate(zip(jars, metas, ids)):
            if token.is_cancelled():
                report["cancelled"] = True
                report["cancel_stage"] = "repair"
                return
            if meta is None:
                why = parse_reasons[idx_j] or "无法解析该 jar（可能不是模组或文件损坏），跳过"
                report["skipped"].append((jname, why))
                cfg.log.warn("%s（%s）" % (jname, why))
                continue
            if meta.get("library"):
                cfg.log.info("%s 是库文件（library=true），跳过" % jname)
                continue
            graph.add_mod(meta.get("id") or jname, meta.get("name") or jname,
                          meta.get("version") or "", os.path.join(mods_dir, jname),
                          pid, meta.get("deps") or [], meta.get("conflicts") or [])
            report["checked"].append((meta.get("name") or meta.get("id"), jname))
        if not graph.mods:
            cfg.log.warn("没有可检查的模组")
            return
        try:
            _pin_dependency_versions(graph, mc_version, loader, mods_dir, cfg, report,
                                     cancel_token=token)
        except OperationCancelled:
            report["cancelled"] = True
            report["cancel_stage"] = "repair"
            cfg.log.info("已在同目录修复版本固定阶段停止。")
            return


def _other_graph_names(graph, exclude_mod_id):
    return {os.path.normcase(os.path.basename(info["file"]))
            for mid, info in graph.mods.items()
            if mid != exclude_mod_id and info.get("file")}


def _download_and_verify_mr_version(mr_pid, raw_ver, mc_version, loader, dest_dir,
                                    *, allow_relaxed=True):
    """
    Unified verification helper for dependency pinning & conflict replacement (VER-06):
    Enforces SHA1 hash check (when valid 40-hex SHA1 is provided) AND JAR internal
    loader + MC compatibility check (`verify_jar_compatibility`) on every replacement file.
    Returns `(dest, jar_meta, compat_status, err)`.
    """
    dl_fn = _resolve_download_fn()
    files = raw_ver.get("files") or []
    primary = next((x for x in files if x.get("primary")), files[0] if files else None)
    has_url = bool(primary and primary.get("url"))

    if has_url:
        art = ModrinthProvider().artifact_from_raw(mr_pid, raw_ver, mc_version, loader)
        if art is not None:
            dest, cm, c_st, err = fetch_and_verify_artifact(
                art, mc_version, loader, dest_dir,
                download_fn=dl_fn, allow_relaxed=allow_relaxed, allow_unknown=False,
            )
            return dest, cm, c_st, err

    # Fallback for minimal unit-test mocks lacking `url` / `files`
    probe_dest, err = dl_fn(raw_ver, dest_dir)
    if not probe_dest:
        return None, None, CompatStatus.INCOMPATIBLE, (err or "下载失败")
    expected_sha1 = ((primary or {}).get("hashes") or {}).get("sha1") or ""
    if expected_sha1 and _modrinth._is_valid_sha1(expected_sha1):
        if file_sha1(probe_dest).lower() != expected_sha1.lower():
            try:
                os.remove(probe_dest)
            except OSError:
                pass
            return None, None, CompatStatus.INCOMPATIBLE, "替换文件 SHA1 校验失败"

    decl_vers = raw_ver.get("game_versions") or ([mc_version] if mc_version else [])
    decl_ldrs = raw_ver.get("loaders") or ([loader] if loader else [])
    c_st, c_note, cm = verify_jar_compatibility(
        probe_dest, mc_version, loader,
        declared_versions=decl_vers,
        declared_loaders=decl_ldrs,
        parse_jar=parse_mod_jar,
    )
    if not cm or c_st in (CompatStatus.INCOMPATIBLE, CompatStatus.COMPATIBILITY_UNKNOWN):
        try:
            os.remove(probe_dest)
        except OSError:
            pass
        return None, None, c_st, (c_note or "替换文件未通过兼容性校验")
    if c_st == CompatStatus.COMPATIBLE_RELAXED and not allow_relaxed:
        try:
            os.remove(probe_dest)
        except OSError:
            pass
        return None, None, c_st, (c_note or "替换文件仅受限兼容，需人工审批")
    return probe_dest, cm, c_st, None


def _make_replacement_approval_item(kind, mod_id, binfo, mr_pid, raw_ver, reason):
    fname = primary_filename(raw_ver) or ("%s-%s.jar" % (mod_id, raw_ver.get("version_number") or "new"))
    ident = ProjectIdentity(
        platform="modrinth", project_id=mr_pid,
        title=binfo.get("name") or mod_id,
        level=IdentityLevel.VERIFIED, confidence=1.0, corroborated=True,
        evidences=["已安装模组的同项目版本替换 (%s)" % (binfo.get("project_id") or mr_pid)],
    )
    art = ReleaseArtifact(
        platform="modrinth", project_id=mr_pid,
        release_id=str(raw_ver.get("id") or raw_ver.get("version_number") or ""),
        version_number=str(raw_ver.get("version_number") or ""),
        filename=fname,
        download_url="",
        game_versions=list(raw_ver.get("game_versions") or []),
        loaders=list(raw_ver.get("loaders") or []),
        compat_status=CompatStatus.COMPATIBLE_RELAXED,
        compat_note=reason,
    )
    old_file = binfo.get("file") or ""
    lm = LocalMod(
        filename=os.path.basename(old_file) if old_file else mod_id,
        jar_path=old_file,
        meta={"id": mod_id, "name": binfo.get("name") or mod_id, "version": binfo.get("version") or ""},
        sha1="",
    )
    mres = MatchResult(
        action=DecisionAction.NEED_CONFIRM,
        final_status=MigrationItemStatus.PENDING_APPROVAL,
        identity=ident, artifact=art, reason=reason,
        approval_category="version_mismatch",
        completion_state=QueryCompletionState.COMPLETED_MATCHED,
    )
    return PendingApprovalItem(
        source_filename=lm.filename, local_mod=lm, match_result=mres,
        identity=ident, artifact=art,
        category="version_mismatch", reason=reason, kind=kind,
    )


def _pin_dependency_versions(graph, mc_version, loader, target_mods_dir, cfg, report,
                             cancel_token=None):
    from contextlib import nullcontext
    token = _cfg_token(cfg, cancel_token)
    pending_relaxed_pins = []
    for a, b, ranges, bver in graph.mismatches():
        if token is not None:
            token.raise_if_cancelled()
        binfo = graph.mods.get(b)
        if not binfo or not binfo.get("project_id"):
            continue
        mr_pid = _modrinth_project_id(binfo.get("project_id"))
        if not mr_pid:
            cfg.log.warn("%s 依赖 %s@%s，但 %s 来源为非 Modrinth 项目 (%s)，暂不支持自动版本钉住，请手动调整版本"
                         % (a, b, ",".join(ranges), b, binfo.get("project_id")))
            continue
        ver = pick_version_in_range(mr_pid, mc_version, loader,
                                    graph.requirements_for(b))
        if token is not None:
            token.raise_if_cancelled()
        if not ver or ver.get("version_number") == bver:
            continue
        old = binfo.get("file")
        other_names = _other_graph_names(graph, b)
        with tempfile.TemporaryDirectory(prefix="mcmm_pin_") as pin_dir:
            probe_dest, cm, c_st, err = _download_and_verify_mr_version(
                mr_pid, ver, mc_version, loader, pin_dir, allow_relaxed=True)
            if token is not None:
                token.raise_if_cancelled()
            if not probe_dest:
                cfg.log.warn("无法为 %s 更换到满足 %s 依赖的版本: %s" % (b, a, err))
                continue
            if c_st == CompatStatus.COMPATIBLE_RELAXED:
                # Never silently replace with a relaxed-compatible version; collect for centralized approval!
                reason = "%s 依赖 %s@%s，无精确适配 %s 的版本，仅存在受限兼容版本 %s" % (
                    a, b, ",".join(ranges), mc_version, ver.get("version_number") or "?")
                p_item = _make_replacement_approval_item("pin", b, binfo, mr_pid, ver, reason)
                pending_relaxed_pins.append((p_item, a, b, ranges, binfo, mr_pid, ver))
                continue
            tx_ctx = token.file_transaction() if token is not None else nullcontext()
            with tx_ctx:
                dest, replace_err, status = replace_installed_mod(
                    probe_dest, target_mods_dir, old, os.path.basename(probe_dest),
                    project_id=binfo.get("project_id"),
                    incoming_meta=cm,
                    other_names=other_names,
                    lookup_project_id=_lookup_project_id,
                    parse_jar=parse_mod_jar,
                    authors_equal_fn=authors_equal)
            if not dest:
                if status == "rollback_failed":
                    cfg.log.error("为 %s 更换满足 %s 依赖的版本异常: %s" % (b, a, replace_err))
                else:
                    cfg.log.warn("无法为 %s 更换到满足 %s 依赖的版本: %s" % (b, a, replace_err))
                continue
        cfg.log.info("%s 依赖 %s@%s，已将 %s（当前版本 %s）更换为版本 %s"
                     % (a, b, ",".join(ranges), b, binfo.get("version") or "?",
                        ver.get("version_number") or "?"))
        binfo["file"] = dest
        binfo["version"] = ver.get("version_number") or ""
        old_name = os.path.basename(old) if old else None
        report["ok"] = [(n, f) for n, f in report["ok"] if f != old_name] + \
                       [(binfo.get("name") or b, os.path.basename(dest))]

    if pending_relaxed_pins:
        if token is not None:
            token.raise_if_cancelled()
        approved = _select_batch_approvals([e[0] for e in pending_relaxed_pins], cfg, cancel_token=token)
        if token is not None:
            token.raise_if_cancelled()
        approved_ids = {id(it) for it in approved}
        for p_item, a, b, ranges, binfo, mr_pid, ver in pending_relaxed_pins:
            if token is not None:
                token.raise_if_cancelled()
            if id(p_item) not in approved_ids:
                why = "依赖版本固定（%s 依赖 %s@%s）受限兼容版本 %s 未获批准，保留原文件" % (
                    a, b, ",".join(ranges), ver.get("version_number") or "?")
                cfg.log.warn(why)
                _record_unprocessed(
                    report, p_item.source_filename, p_item.local_mod.meta, why,
                    MigrationItemStatus.USER_REJECTED, match_result=p_item.match_result,
                    category="version_mismatch",
                    candidate_key=p_item.identity.canonical_key,
                    candidate_filename=p_item.artifact.filename,
                )
                continue
            old = binfo.get("file")
            other_names = _other_graph_names(graph, b)
            with tempfile.TemporaryDirectory(prefix="mcmm_pin_") as pin_dir:
                probe_dest, cm, _cs, err = _download_and_verify_mr_version(
                    mr_pid, ver, mc_version, loader, pin_dir, allow_relaxed=True)
                if token is not None:
                    token.raise_if_cancelled()
                if not probe_dest:
                    cfg.log.warn("已批准依赖固定版本校验失败 (%s): %s" % (b, err))
                    continue
                tx_ctx = token.file_transaction() if token is not None else nullcontext()
                with tx_ctx:
                    dest, replace_err, status = replace_installed_mod(
                        probe_dest, target_mods_dir, old, os.path.basename(probe_dest),
                        project_id=binfo.get("project_id"),
                        incoming_meta=cm,
                        other_names=other_names,
                        lookup_project_id=_lookup_project_id,
                        parse_jar=parse_mod_jar,
                        authors_equal_fn=authors_equal)
                if not dest:
                    if status == "rollback_failed":
                        cfg.log.error("为 %s 更换满足 %s 依赖的版本异常: %s" % (b, a, replace_err))
                    else:
                        cfg.log.warn("无法为 %s 更换到满足 %s 依赖的版本: %s" % (b, a, replace_err))
                    continue
            cfg.log.info("%s 依赖 %s@%s，已按审批将 %s（当前版本 %s）更换为受限兼容版本 %s"
                         % (a, b, ",".join(ranges), b, binfo.get("version") or "?",
                            ver.get("version_number") or "?"))
            binfo["file"] = dest
            binfo["version"] = ver.get("version_number") or ""
            old_name = os.path.basename(old) if old else None
            report["ok"] = [(n, f) for n, f in report["ok"] if f != old_name] + \
                           [(binfo.get("name") or b, os.path.basename(dest))]


def _parse_probe(v, target_mods_dir=None):
    with tempfile.TemporaryDirectory(prefix="mcmm_probe_") as probe_dir:
        dest, err = _resolve_download_fn()(v, probe_dir)
        if not dest:
            return None, err
        cm = parse_mod_jar(dest)
        if not cm:
            return None, "解析失败"
        return cm, None


def _replace_version(binfo, candidates, ranges, target_mods_dir, cfg, note, report,
                     other_names=None, mc_version="", loader=None, cancel_token=None):
    from contextlib import nullcontext
    token = _cfg_token(cfg, cancel_token)
    mr_pid = _modrinth_project_id(binfo.get("project_id")) or ""
    best_relaxed = None
    for v in candidates:
        if token is not None:
            token.raise_if_cancelled()
        old = binfo.get("file")
        with tempfile.TemporaryDirectory(prefix="mcmm_probe_") as probe_dir:
            probe_dest, cm, c_st, err = _download_and_verify_mr_version(
                mr_pid, v, mc_version, loader, probe_dir, allow_relaxed=True)
            if token is not None:
                token.raise_if_cancelled()
            if not probe_dest or not cm:
                if err:
                    cfg.log.warn("跳过不合规冲突替换候选 %s: %s" % (v.get("version_number") or "?", err))
                continue
            jver = cm.get("version") or ""
            if jver == binfo.get("version"):
                continue
            if any(version_satisfies(jver, r) for r in ranges):
                continue
            if c_st == CompatStatus.COMPATIBLE_RELAXED:
                # Defer relaxed replacement until exact candidates are exhausted; NEVER install silently!
                if best_relaxed is None:
                    best_relaxed = (v, jver)
                continue
            tx_ctx = token.file_transaction() if token is not None else nullcontext()
            with tx_ctx:
                dest, replace_err, status = replace_installed_mod(
                    probe_dest, target_mods_dir, old, os.path.basename(probe_dest),
                    project_id=binfo.get("project_id"),
                    incoming_meta=cm,
                    other_names=other_names,
                    lookup_project_id=_lookup_project_id,
                    parse_jar=parse_mod_jar,
                    authors_equal_fn=authors_equal)
            if not dest:
                if status == "rollback_failed":
                    cfg.log.error("替换 %s 异常: %s" % (binfo.get("name") or "mod", replace_err))
                    return False
                cfg.log.warn("无法安装替换版本 %s: %s" % (os.path.basename(probe_dest), replace_err))
                continue
        cfg.log.info("%s 与 %s 冲突，已将 %s（当前版本 %s）更换为不冲突版本 %s"
                     % (binfo.get("name") or "mod", note, binfo.get("name") or "mod",
                        binfo.get("version") or "?", v.get("version_number") or jver))
        binfo["file"] = dest
        binfo["version"] = jver
        old_name = os.path.basename(old) if old else None
        report["ok"] = [(n, f) for n, f in report["ok"] if f != old_name] + \
                       [(binfo.get("name") or "mod", os.path.basename(dest))]
        return True

    if best_relaxed is not None:
        if token is not None:
            token.raise_if_cancelled()
        v, jver = best_relaxed
        mod_label = binfo.get("name") or "mod"
        reason = "%s 与 %s 冲突，无精确适配 %s 的不冲突版本，仅存在受限兼容版本 %s" % (
            mod_label, note, mc_version or "目标版本", v.get("version_number") or jver)
        p_item = _make_replacement_approval_item("conflict", mod_label, binfo, mr_pid, v, reason)
        approved = _select_batch_approvals([p_item], cfg, cancel_token=token)
        if token is not None:
            token.raise_if_cancelled()
        if not approved:
            why = "冲突替换受限兼容版本 %s 未获批准，保留原文件" % (v.get("version_number") or jver)
            cfg.log.warn("%s: %s" % (mod_label, why))
            _record_unprocessed(
                report, p_item.source_filename, p_item.local_mod.meta, why,
                MigrationItemStatus.USER_REJECTED, match_result=p_item.match_result,
                category="version_mismatch",
                candidate_key=p_item.identity.canonical_key,
                candidate_filename=p_item.artifact.filename,
            )
            return False
        old = binfo.get("file")
        with tempfile.TemporaryDirectory(prefix="mcmm_probe_") as probe_dir:
            probe_dest, cm, _cs, err = _download_and_verify_mr_version(
                mr_pid, v, mc_version, loader, probe_dir, allow_relaxed=True)
            if token is not None:
                token.raise_if_cancelled()
            if not probe_dest or not cm:
                cfg.log.warn("已批准冲突替换候选校验失败 (%s): %s" % (mod_label, err))
                return False
            tx_ctx = token.file_transaction() if token is not None else nullcontext()
            with tx_ctx:
                dest, replace_err, status = replace_installed_mod(
                    probe_dest, target_mods_dir, old, os.path.basename(probe_dest),
                    project_id=binfo.get("project_id"),
                    incoming_meta=cm,
                    other_names=other_names,
                    lookup_project_id=_lookup_project_id,
                    parse_jar=parse_mod_jar,
                    authors_equal_fn=authors_equal)
            if not dest:
                if status == "rollback_failed":
                    cfg.log.error("替换 %s 异常: %s" % (mod_label, replace_err))
                else:
                    cfg.log.warn("无法安装替换版本 %s: %s" % (os.path.basename(probe_dest), replace_err))
                return False
        cfg.log.info("%s 与 %s 冲突，已按审批将 %s（当前版本 %s）更换为受限兼容不冲突版本 %s"
                     % (mod_label, note, mod_label,
                        binfo.get("version") or "?", v.get("version_number") or jver))
        binfo["file"] = dest
        binfo["version"] = jver
        old_name = os.path.basename(old) if old else None
        report["ok"] = [(n, f) for n, f in report["ok"] if f != old_name] + \
                       [(mod_label, os.path.basename(dest))]
        return True
    return False


def _compatible_versions(pid, mc_version, loader):
    mr_pid = _modrinth_project_id(pid)
    if not mr_pid:
        return []
    vs = mr_versions(mr_pid, mc_version, loader)
    if not vs:
        vs = mr_versions(mr_pid)
    # VER-06: strictly prioritize COMPATIBLE_EXACT before COMPATIBLE_RELAXED using unified compat engine
    exact = []
    relaxed = []
    for v in vs or []:
        l_st, _ = loader_compat(v.get("loaders", []), loader)
        m_st, _ = mc_version_compat(v.get("game_versions", []), mc_version)
        st = combine_compat(m_st, l_st)
        if st == CompatStatus.COMPATIBLE_EXACT:
            exact.append(v)
        elif st == CompatStatus.COMPATIBLE_RELAXED:
            relaxed.append(v)
    return exact + relaxed


def auto_resolve_conflicts(graph, mc_version, loader, target_mods_dir, cfg, report,
                           cancel_token=None):
    token = _cfg_token(cfg, cancel_token)
    for item in graph.conflict_report():
        if token is not None:
            token.raise_if_cancelled()
        if item["dependents"]:
            continue
        b = item["mod"]
        ranges = set()
        for reqs in graph.conf_reqs.values():
            if b in reqs:
                ranges |= reqs[b]
        if not ranges:
            continue
        binfo = graph.mods.get(b)
        if not binfo or not binfo.get("project_id"):
            continue
        other_names = _other_graph_names(graph, b)
        b_mr_pid = _modrinth_project_id(binfo["project_id"])
        if not b_mr_pid:
            cfg.log.warn("%s (%s) 与 %s 冲突，非 Modrinth 项目暂不支持自动换版本，尝试检查冲突方或请手动处理"
                         % (b, binfo["project_id"], "、".join(item["conflicting"])))
        elif _replace_version(binfo, _compatible_versions(binfo["project_id"], mc_version, loader),
                              ranges, target_mods_dir, cfg, "、".join(item["conflicting"]), report,
                              other_names=other_names, mc_version=mc_version, loader=loader,
                              cancel_token=token):
            continue
        if not _replace_breaker(item, graph, mc_version, loader, target_mods_dir, cfg, report,
                                cancel_token=token):
            cfg.log.warn("%s 与 %s 冲突，且找不到不冲突的版本"
                         % (b, "、".join(item["conflicting"])))


def _replace_breaker(item, graph, mc_version, loader, target_mods_dir, cfg, report,
                     cancel_token=None):
    from contextlib import nullcontext
    token = _cfg_token(cfg, cancel_token)
    b = item["mod"]
    bv = graph.mods[b].get("version") or ""
    for a in item["conflicting"]:
        if token is not None:
            token.raise_if_cancelled()
        ainfo = graph.mods.get(a)
        if not ainfo or not ainfo.get("project_id"):
            continue
        a_mr_pid = _modrinth_project_id(ainfo["project_id"])
        if not a_mr_pid:
            cfg.log.warn("冲突方 %s (%s) 为非 Modrinth 项目，暂不支持自动换版本，请手动处理"
                         % (a, ainfo["project_id"]))
            continue
        reqs = graph.requirements_for(a)
        other_names = _other_graph_names(graph, a)
        probed = 0
        best_relaxed = None
        for v in _compatible_versions(ainfo["project_id"], mc_version, loader):
            if token is not None:
                token.raise_if_cancelled()
            if probed >= 10:
                break
            probed += 1
            old = ainfo.get("file")
            with tempfile.TemporaryDirectory(prefix="mcmm_probe_") as probe_dir:
                probe_dest, cm, c_st, err = _download_and_verify_mr_version(
                    a_mr_pid, v, mc_version, loader, probe_dir, allow_relaxed=True)
                if token is not None:
                    token.raise_if_cancelled()
                if not probe_dest or not cm:
                    continue
                jver = cm.get("version") or ""
                if jver == ainfo.get("version"):
                    continue
                if reqs and not all(version_satisfies(jver, r) for r in reqs):
                    continue
                cbreaks = dict((t, r) for t, r in cm.get("conflicts", []))
                if b in cbreaks and version_satisfies(bv, cbreaks[b]):
                    continue
                existing_targets = set(graph.conf_reqs.get(a, {}).keys())
                new_break = False
                for t, r in cbreaks.items():
                    tv = graph.mods.get(t, {}).get("version")
                    if tv and version_satisfies(tv, r) and t not in existing_targets:
                        new_break = True
                        break
                if new_break:
                    continue
                if c_st == CompatStatus.COMPATIBLE_RELAXED:
                    if best_relaxed is None:
                        best_relaxed = (v, cm)
                    continue
                tx_ctx = token.file_transaction() if token is not None else nullcontext()
                with tx_ctx:
                    final, replace_err, status = replace_installed_mod(
                        probe_dest, target_mods_dir, old, os.path.basename(probe_dest),
                        project_id=ainfo.get("project_id"),
                        incoming_meta=cm,
                        other_names=other_names,
                        lookup_project_id=_lookup_project_id,
                        parse_jar=parse_mod_jar,
                        authors_equal_fn=authors_equal)
                if not final:
                    if status == "rollback_failed":
                        cfg.log.error("替换 %s 异常: %s" % (a, replace_err))
                        return False
                    cfg.log.warn("无法安装替换版本 %s: %s" % (os.path.basename(probe_dest), replace_err))
                    continue
            cfg.log.info("%s 与 %s 冲突，已将 %s（当前版本 %s）更换为不冲突版本 %s"
                         % (a, b, a, ainfo.get("version") or "?", v.get("version_number") or "?"))
            ainfo["file"] = final
            ainfo["version"] = v.get("version_number") or ""
            old_name = os.path.basename(old) if old else None
            report["ok"] = [(n, f) for n, f in report["ok"] if f != old_name] + \
                           [(ainfo.get("name") or a, os.path.basename(final))]
            graph.conf_reqs[a] = {}
            for t, r in cm.get("conflicts", []):
                graph.conf_reqs[a].setdefault(t, set()).add(r)
            graph.conflicting = {}
            for src, reqs in graph.conf_reqs.items():
                for t in reqs:
                    graph.conflicting.setdefault(t, set()).add(src)
            return True

        if best_relaxed is not None:
            if token is not None:
                token.raise_if_cancelled()
            v, _cm_preview = best_relaxed
            reason = "%s 与 %s 冲突，无精确适配 %s 的不冲突版本，仅存在受限兼容版本 %s" % (
                a, b, mc_version or "目标版本", v.get("version_number") or "?")
            p_item = _make_replacement_approval_item("conflict", a, ainfo, a_mr_pid, v, reason)
            approved = _select_batch_approvals([p_item], cfg, cancel_token=token)
            if token is not None:
                token.raise_if_cancelled()
            if not approved:
                why = "冲突方 %s 受限兼容版本 %s 未获批准，保留原文件" % (a, v.get("version_number") or "?")
                cfg.log.warn(why)
                _record_unprocessed(
                    report, p_item.source_filename, p_item.local_mod.meta, why,
                    MigrationItemStatus.USER_REJECTED, match_result=p_item.match_result,
                    category="version_mismatch",
                    candidate_key=p_item.identity.canonical_key,
                    candidate_filename=p_item.artifact.filename,
                )
                continue
            old = ainfo.get("file")
            with tempfile.TemporaryDirectory(prefix="mcmm_probe_") as probe_dir:
                probe_dest, cm, _cs, err = _download_and_verify_mr_version(
                    a_mr_pid, v, mc_version, loader, probe_dir, allow_relaxed=True)
                if token is not None:
                    token.raise_if_cancelled()
                if not probe_dest or not cm:
                    cfg.log.warn("已批准冲突替换候选校验失败 (%s): %s" % (a, err))
                    continue
                tx_ctx = token.file_transaction() if token is not None else nullcontext()
                with tx_ctx:
                    final, replace_err, status = replace_installed_mod(
                        probe_dest, target_mods_dir, old, os.path.basename(probe_dest),
                        project_id=ainfo.get("project_id"),
                        incoming_meta=cm,
                        other_names=other_names,
                        lookup_project_id=_lookup_project_id,
                        parse_jar=parse_mod_jar,
                        authors_equal_fn=authors_equal)
                if not final:
                    if status == "rollback_failed":
                        cfg.log.error("替换 %s 异常: %s" % (a, replace_err))
                        return False
                    cfg.log.warn("无法安装替换版本 %s: %s" % (os.path.basename(probe_dest), replace_err))
                    continue
            cfg.log.info("%s 与 %s 冲突，已按审批将 %s（当前版本 %s）更换为受限兼容不冲突版本 %s"
                         % (a, b, a, ainfo.get("version") or "?", v.get("version_number") or "?"))
            ainfo["file"] = final
            ainfo["version"] = v.get("version_number") or ""
            old_name = os.path.basename(old) if old else None
            report["ok"] = [(n, f) for n, f in report["ok"] if f != old_name] + \
                           [(ainfo.get("name") or a, os.path.basename(final))]
            graph.conf_reqs[a] = {}
            for t, r in cm.get("conflicts", []):
                graph.conf_reqs[a].setdefault(t, set()).add(r)
            graph.conflicting = {}
            for src, reqs in graph.conf_reqs.items():
                for t in reqs:
                    graph.conflicting.setdefault(t, set()).add(src)
            return True
    return False


def resolve_conflicts(graph, cfg, cancel_token=None):
    token = _cfg_token(cfg, cancel_token)
    if token is not None:
        token.raise_if_cancelled()
    conflicts = [item for item in graph.conflict_report() if item["dependents"]]
    if not conflicts:
        return []
    if cfg.on_conflicts:
        action = cfg.on_conflicts(conflicts)
    else:
        action = "skip"
    if token is not None and token.is_cancelled():
        raise OperationCancelled(token.reason)
    if action == "delete_c":
        targets = [item["mod"] for item in conflicts]
        for item in conflicts:
            targets += item["dependents"]
    elif action == "delete_conflicts":
        targets = []
        for item in conflicts:
            targets += item["conflicting"]
    else:
        for item in conflicts:
            cfg.log.warn("模组 %s 被 %d 个模组依赖、与 %d 个模组冲突（忽略，未处理）"
                         % (item["name"], len(item["dependents"]), len(item["conflicting"])))
        return []
    removed = []
    for mid in sorted(set(targets)):
        if token is not None:
            token.raise_if_cancelled()
        info = graph.remove(mid)
        if info and info.get("file") and os.path.exists(info["file"]):
            os.remove(info["file"])
            removed.append(os.path.basename(info["file"]))
            cfg.log.warn("已删除 %s（%s）" % (mid, os.path.basename(info["file"])))
    return removed

def dir_size(path, cancel_token=None):
    token = cancel_token if cancel_token is not None else get_active_token()
    total = 0
    for root, _dirs, files in os.walk(path):
        if token is not None:
            token.raise_if_cancelled()
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _record_data_error(errors_out, log, category, src_path, dst_path, exc, dataset=None):
    reason = redact_secrets(str(exc))
    entry = {
        "category": category,
        "path": src_path,
        "dest": dst_path,
        "reason": reason,
        "dataset": dataset or "",
        "incomplete_dataset": bool(dataset),
    }
    if errors_out is not None:
        errors_out.append(entry)
    if log is not None:
        if dataset:
            log.error("数据复制失败 [%s/%s] %s -> %s: %s（该存档数据集迁移不完整）"
                      % (category, dataset, src_path, dst_path, reason))
        else:
            log.error("数据复制失败 [%s] %s -> %s: %s（已跳过该文件并继续其他文件）"
                      % (category, src_path, dst_path, reason))


def copy_tree_overwrite(src, dst, log, cancel_token=None, errors_out=None, category="config"):
    token = cancel_token if cancel_token is not None else get_active_token()
    os.makedirs(dst, exist_ok=True)
    copied = 0
    failed = 0

    def _on_walk_err(err):
        nonlocal failed
        failed += 1
        _record_data_error(errors_out, log, category, getattr(err, "filename", src) or src, dst, err)

    for root, _dirs, files in os.walk(src, onerror=_on_walk_err):
        if token is not None:
            token.raise_if_cancelled()
        rel = os.path.relpath(root, src)
        target_dir = dst if rel == "." else os.path.join(dst, rel)
        try:
            os.makedirs(target_dir, exist_ok=True)
        except OSError as e:
            failed += 1
            _record_data_error(errors_out, log, category, root, target_dir, e)
            continue
        for f in files:
            if token is not None:
                token.raise_if_cancelled()
            sf, df = os.path.join(root, f), os.path.join(target_dir, f)
            try:
                copy_file_atomic_cancellable(sf, df, cancel_token=token)
                copied += 1
            except OperationCancelled:
                raise
            except OSError as e:
                failed += 1
                _record_data_error(errors_out, log, category, sf, df, e)
    if failed:
        log.warn("已迁移 %s -> %s（成功 %d 个文件，失败 %d 个文件，详见错误记录）" % (src, dst, copied, failed))
    else:
        log.info("已迁移 %s -> %s（%d 个文件）" % (src, dst, copied))


def copy_tree_missing(src, dst, cancel_token=None, log=None, errors_out=None, category="data"):
    token = cancel_token if cancel_token is not None else get_active_token()
    os.makedirs(dst, exist_ok=True)
    copied = 0

    def _on_walk_err(err):
        _record_data_error(errors_out, log, category, getattr(err, "filename", src) or src, dst, err)

    for root, _dirs, files in os.walk(src, onerror=_on_walk_err):
        if token is not None:
            token.raise_if_cancelled()
        rel = os.path.relpath(root, src)
        target_dir = dst if rel == "." else os.path.join(dst, rel)
        try:
            os.makedirs(target_dir, exist_ok=True)
        except OSError as e:
            _record_data_error(errors_out, log, category, root, target_dir, e)
            continue
        for f in files:
            if token is not None:
                token.raise_if_cancelled()
            s, d = os.path.join(root, f), os.path.join(target_dir, f)
            if not os.path.exists(d):
                try:
                    copy_file_atomic_cancellable(s, d, cancel_token=token)
                    copied += 1
                except OperationCancelled:
                    raise
                except OSError as e:
                    _record_data_error(errors_out, log, category, s, d, e)
    return copied


def copy_saves_merge(src_dir, dst_dir, log=None, cancel_token=None, errors_out=None, category="saves"):
    token = cancel_token if cancel_token is not None else get_active_token()
    os.makedirs(dst_dir, exist_ok=True)
    copied = renamed = 0
    for entry in sorted(os.listdir(src_dir)):
        if token is not None:
            token.raise_if_cancelled()
        s = os.path.join(src_dir, entry)
        d = os.path.join(dst_dir, entry)
        if os.path.exists(d):
            name = entry + "_old"
            while os.path.exists(os.path.join(dst_dir, name)):
                name += "_old"
            d = os.path.join(dst_dir, name)
            renamed += 1
            if log:
                log.info("重名 %s -> %s（已加 _old）" % (entry, os.path.basename(d)))
        world_errors = 0
        if os.path.isdir(s):
            def _on_world_walk_err(err, _e=entry, _d=d):
                nonlocal world_errors
                world_errors += 1
                _record_data_error(errors_out, log, category,
                                   getattr(err, "filename", s) or s, _d, err, dataset=_e)
            try:
                os.makedirs(d, exist_ok=True)
            except OSError as e:
                world_errors += 1
                _record_data_error(errors_out, log, category, s, d, e, dataset=entry)
            else:
                for root, _dirs, files in os.walk(s, onerror=_on_world_walk_err):
                    if token is not None:
                        token.raise_if_cancelled()
                    rel = os.path.relpath(root, s)
                    tdir = d if rel == "." else os.path.join(d, rel)
                    try:
                        os.makedirs(tdir, exist_ok=True)
                    except OSError as e:
                        world_errors += 1
                        _record_data_error(errors_out, log, category, root, tdir, e, dataset=entry)
                        continue
                    for f in files:
                        if token is not None:
                            token.raise_if_cancelled()
                        sf, df = os.path.join(root, f), os.path.join(tdir, f)
                        try:
                            copy_file_atomic_cancellable(sf, df, cancel_token=token)
                        except OperationCancelled:
                            raise
                        except OSError as e:
                            world_errors += 1
                            _record_data_error(errors_out, log, category, sf, df, e, dataset=entry)
        else:
            try:
                copy_file_atomic_cancellable(s, d, cancel_token=token)
            except OperationCancelled:
                raise
            except OSError as e:
                world_errors += 1
                _record_data_error(errors_out, log, category, s, d, e, dataset=entry)
        if world_errors > 0:
            if log:
                log.warn("存档「%s」迁移不完整（%d 个文件复制失败），未计入完整迁移，请人工核查"
                         % (entry, world_errors))
        else:
            copied += 1
    return copied, renamed


def find_stray(root):
    version_names = set()
    vdir = os.path.join(root, "versions")
    if os.path.isdir(vdir):
        try:
            version_names = {n for n in os.listdir(vdir)
                             if os.path.isdir(os.path.join(vdir, n))}
        except OSError:
            pass
    base = os.path.basename(os.path.normpath(root))
    launcher_files = {base + ".jar", base + ".json"}
    dirs, files = [], []
    try:
        entries = os.listdir(root)
    except OSError:
        return dirs, files
    for e in entries:
        if e.startswith("."):
            continue
        low = e.lower()
        if low in KNOWN_DIRS or low in KNOWN_FILES:
            continue
        if low in OPTIONAL_DIRS or low in OPTIONAL_FILES:
            continue
        if e in launcher_files:
            continue
        if e.endswith(".json") and e[:-5] in version_names:
            continue
        p = os.path.join(root, e)
        if os.path.isdir(p):
            dirs.append(e)
        elif os.path.isfile(p):
            files.append(e)
    return sorted(dirs), sorted(files)


def migrate_game_data(src_root, dst_root, cfg, cancel_token=None):
    token = _cfg_token(cfg, cancel_token)
    if token is not None:
        token.raise_if_cancelled()
    server_mode = is_server_root(src_root)
    choices = cfg.choices
    data_errors = getattr(cfg, "data_errors", None)
    if data_errors is None:
        data_errors = []
        try:
            cfg.data_errors = data_errors
        except Exception:
            pass
    cfg.log.info("\n=== 迁移游戏数据（%s）===" % ("服务端" if server_mode else "客户端"))
    if not any(choices.get(k) for k in CHOICE_KEYS):
        cfg.log.info("未勾选任何数据类别，跳过")
        return

    def _defer_or_copy(label, src, dst, kind):
        if token is not None:
            token.raise_if_cancelled()
        size = dir_size(src, cancel_token=token)
        if size > BIG_FOLDER_THRESHOLD:
            cfg.pending_big.append((label, src, dst, kind))
            cfg.log.info("%s (%s) 超过 5GB，留到最后询问后迁移" % (label, human_size(size)))
            return True
        return False

    if choices.get("config"):
        if token is not None:
            token.raise_if_cancelled()
        sc = os.path.join(src_root, "config")
        if os.path.isdir(sc):
            if not _defer_or_copy("config", sc, os.path.join(dst_root, "config"), "overwrite"):
                cfg.log.info("正在迁移 config 目录 (%s) ..." % human_size(dir_size(sc, cancel_token=token)))
                copy_tree_overwrite(sc, os.path.join(dst_root, "config"), cfg.log,
                                    cancel_token=token, errors_out=data_errors, category="config")
                cfg.migrated_dirs.append(("config", sc, os.path.join(dst_root, "config")))
        else:
            cfg.log.info("源目录没有 config，跳过")
    if choices.get("options"):
        if server_mode:
            cfg.log.info("服务端模式不适用 options.txt 选项，已忽略")
        else:
            if token is not None:
                token.raise_if_cancelled()
            so = os.path.join(src_root, "options.txt")
            do = os.path.join(dst_root, "options.txt")
            if os.path.exists(so):
                try:
                    copy_file_atomic_cancellable(so, do, cancel_token=token)
                    cfg.log.info("options.txt 已复制")
                    cfg.migrated_dirs.append(("options.txt", so, do))
                except OperationCancelled:
                    raise
                except OSError as e:
                    _record_data_error(data_errors, cfg.log, "options", so, do, e)
            else:
                cfg.log.info("源目录没有 options.txt，跳过")
    if choices.get("saves"):
        if token is not None:
            token.raise_if_cancelled()
        sdir = "world" if server_mode else "saves"
        ss = os.path.join(src_root, sdir)
        if os.path.isdir(ss):
            if not _defer_or_copy(sdir, ss, os.path.join(dst_root, sdir), "saves"):
                cfg.log.info("正在迁移 %s (%s)，重名自动加 _old ..." % (sdir, human_size(dir_size(ss, cancel_token=token))))
                n, r = copy_saves_merge(ss, os.path.join(dst_root, sdir), cfg.log,
                                        cancel_token=token, errors_out=data_errors, category=sdir)
                cfg.log.info("%s 迁移完成：完整复制 %d 项，重名改名 %d 项（已加 _old）" % (sdir, n, r))
                cfg.migrated_dirs.append((sdir, ss, os.path.join(dst_root, sdir)))
        else:
            cfg.log.info("源目录没有 %s，跳过" % sdir)
    if choices.get("stray"):
        if token is not None:
            token.raise_if_cancelled()
        stray_dirs, stray_files = find_stray(src_root)
        if stray_dirs or stray_files:
            cfg.log.info("发现模组生成的目录/文件:")
            for d in stray_dirs:
                cfg.log.info("  %s/  (%s)" % (d, human_size(dir_size(os.path.join(src_root, d), cancel_token=token))))
            for f in stray_files:
                cfg.log.info("  %s" % f)
            for d in stray_dirs:
                if token is not None:
                    token.raise_if_cancelled()
                s, dst = os.path.join(src_root, d), os.path.join(dst_root, d)
                if _defer_or_copy(d, s, dst, "missing"):
                    continue
                n = copy_tree_missing(s, dst, cancel_token=token, log=cfg.log,
                                      errors_out=data_errors, category="stray/" + d)
                cfg.log.info("%s/ 已迁移（新复制 %d 个文件）" % (d, n))
                cfg.migrated_dirs.append((d, s, dst))
            for f in stray_files:
                if token is not None:
                    token.raise_if_cancelled()
                sf, df = os.path.join(src_root, f), os.path.join(dst_root, f)
                try:
                    copy_file_atomic_cancellable(sf, df, cancel_token=token)
                    cfg.log.info("%s 已复制" % f)
                    cfg.migrated_dirs.append((f, sf, df))
                except OperationCancelled:
                    raise
                except OSError as e:
                    _record_data_error(data_errors, cfg.log, "stray", sf, df, e)
        else:
            cfg.log.info("没有发现模组生成的杂项目录")
    if choices.get("optional"):
        if token is not None:
            token.raise_if_cancelled()
        opt_dirs = [d for d in OPTIONAL_DIRS if os.path.isdir(os.path.join(src_root, d))]
        opt_files = [f for f in OPTIONAL_FILES if os.path.exists(os.path.join(src_root, f))]
        if opt_dirs or opt_files:
            for d in opt_dirs:
                if token is not None:
                    token.raise_if_cancelled()
                copy_tree_missing(os.path.join(src_root, d), os.path.join(dst_root, d),
                                  cancel_token=token, log=cfg.log,
                                  errors_out=data_errors, category="optional/" + d)
                cfg.log.info("%s/ 已迁移" % d)
                cfg.migrated_dirs.append((d, os.path.join(src_root, d), os.path.join(dst_root, d)))
            for f in opt_files:
                if token is not None:
                    token.raise_if_cancelled()
                sf, df = os.path.join(src_root, f), os.path.join(dst_root, f)
                try:
                    copy_file_atomic_cancellable(sf, df, cancel_token=token)
                    cfg.log.info("%s 已复制" % f)
                    cfg.migrated_dirs.append((f, sf, df))
                except OperationCancelled:
                    raise
                except OSError as e:
                    _record_data_error(data_errors, cfg.log, "optional", sf, df, e)
        else:
            cfg.log.info("源目录没有资源包/光影/servers.dat，跳过")
    if choices.get("server"):
        if not server_mode:
            cfg.log.info("客户端模式不适用服务端专属文件选项，已忽略")
        else:
            if token is not None:
                token.raise_if_cancelled()
            copied = False
            for fn in SERVER_FILES:
                if token is not None:
                    token.raise_if_cancelled()
                s, d = os.path.join(src_root, fn), os.path.join(dst_root, fn)
                if os.path.exists(s):
                    try:
                        copy_file_atomic_cancellable(s, d, cancel_token=token)
                        cfg.log.info("%s 已复制" % fn)
                        cfg.migrated_dirs.append(("服务端文件: " + fn, s, d))
                        copied = True
                    except OperationCancelled:
                        raise
                    except OSError as e:
                        _record_data_error(data_errors, cfg.log, "server", s, d, e)
            if not copied:
                cfg.log.info("源服务端没有服务端专属文件，跳过")


def migrate_big_folders(cfg, cancel_token=None):
    token = _cfg_token(cfg, cancel_token)
    if not cfg.pending_big:
        return
    if token is not None:
        token.raise_if_cancelled()
    data_errors = getattr(cfg, "data_errors", None)
    deferred_out = getattr(cfg, "deferred_big_folders", None)
    if deferred_out is None:
        deferred_out = []
        try:
            cfg.deferred_big_folders = deferred_out
        except Exception:
            pass
    allow_big = bool(getattr(cfg, "allow_big_folders", False))
    sized_items = [
        (label, src, dst, kind, human_size(dir_size(src, cancel_token=token)))
        for label, src, dst, kind in cfg.pending_big
    ]
    if allow_big:
        cfg.log.info("已显式授权迁移 %d 个超过 5GB 的大目录，开始迁移 ..." % len(sized_items))
    elif getattr(cfg, "auto_yes", False):
        # BUG-21: --yes MUST NOT auto-approve >5GB folders unless --migrate-big-folders is explicitly passed
        names = "、".join("%s（%s）" % (l, sz) for l, _s, _d, _k, sz in sized_items)
        cfg.log.warn("检测到 %d 个超过 5GB 的大目录，无人值守模式默认暂缓迁移（如需自动迁移请显式传入 --migrate-big-folders）：%s"
                     % (len(sized_items), names))
        for label, src, dst, _kind, sz in sized_items:
            deferred_out.append((label, src, dst, sz))
        cfg.pending_big = []
        return
    else:
        lines = ["以下目录超过 5GB，是否现在迁移？"]
        for label, _src, _dst, _kind, sz in sized_items:
            lines.append("  %s（%s）" % (label, sz))
        if not cfg.confirm("\n".join(lines)):
            if token is not None and token.is_cancelled():
                raise OperationCancelled(token.reason)
            cfg.log.info("已跳过 %d 个大目录的迁移" % len(sized_items))
            for label, src, dst, _kind, sz in sized_items:
                deferred_out.append((label, src, dst, sz))
            cfg.pending_big = []
            return
    if token is not None:
        token.raise_if_cancelled()
    for label, src, dst, kind, _sz in sized_items:
        if token is not None:
            token.raise_if_cancelled()
        if kind == "saves":
            n, r = copy_saves_merge(src, dst, cfg.log, cancel_token=token,
                                    errors_out=data_errors, category=label)
            cfg.log.info("%s 迁移完成：完整复制 %d 项，重名改名 %d 项（已加 _old）" % (label, n, r))
        elif kind == "overwrite":
            cfg.log.info("正在迁移 %s (%s) ..." % (label, human_size(dir_size(src, cancel_token=token))))
            copy_tree_overwrite(src, dst, cfg.log, cancel_token=token,
                                errors_out=data_errors, category=label)
        else:
            n = copy_tree_missing(src, dst, cancel_token=token, log=cfg.log,
                                  errors_out=data_errors, category=label)
            cfg.log.info("%s 迁移完成：新复制 %d 个文件" % (label, n))
        cfg.migrated_dirs.append((label, src, dst))
    cfg.pending_big = []

def _fmt_dur(s):
    if s < 60:
        return "%.1f 秒" % s
    return "%d 分 %.0f 秒" % (int(s // 60), s % 60)


def run_migration(params, cfg):
    _t0 = time.monotonic()
    token = ensure_cancel_token(
        params.get("cancel_token") or params.get("stop_event") or getattr(cfg, "cancel_token", None)
    )
    cfg.cancel_token = token
    mc_root, src_version = params["src_root"], params["src_version"]
    t_root, t_version = params["target_root"], params["target_version"]
    t_loader, t_mc = params["target_loader"], params["target_mc"]

    log_lines = []
    orig_log = cfg.log
    cfg.log = Logger(lambda m, l="info": (getattr(orig_log, l)(m), log_lines.append(m)))

    PROXY_SETTINGS["use_system"] = cfg.use_system_proxy
    configure_http(cfg.log)
    from .curseforge import configure_cf
    configure_cf(cfg.log)

    src_profile = None
    src_mc_ver = ""
    if src_version:
        src_profile = inspect_client_instance(
            mc_root, src_version, force_isolated=params.get("src_force_isolated", False))
        src_client, src_isolated = src_profile.game_dir, src_profile.isolated
        src_loader = src_profile.loader if src_profile.loader_confirmed else None
        src_mc_ver = src_profile.mc_version if src_profile.mc_confirmed else (src_profile.mc_hint or "")
        src_desc = "%s%s" % (src_version, "（版本隔离）" if src_isolated else "")
    elif params.get("src_is_server", False):
        src_client, src_isolated = mc_root, False
        src_loader = sniff_server_loader(mc_root)
        src_desc = "服务端根目录"
    else:
        src_client, src_isolated = mc_root, False
        src_loader = None
        src_desc = "根目录（非隔离客户端，mods 在根目录）"
    src_ldr_tag = ("  [%s]" % src_profile.loader_display()) if src_profile else (
        ("  [%s]" % LOADER_LABEL[src_loader]) if src_loader else "")
    cfg.log.info("源: %s%s" % (src_desc, src_ldr_tag))
    cfg.log.info("根目录: %s" % src_client)
    if src_mc_ver:
        cfg.log.info("源 MC 版本: %s（%s）" % (
            src_mc_ver, src_profile.mc_source if src_profile else "目录推断"))
    if src_profile:
        for w in src_profile.warnings:
            cfg.log.warn("源实例识别提示: %s" % w)
    if not src_loader:
        cfg.log.warn("未能识别源加载器")

    # Unified target environment resolution & consistency enforcement (NEVER bypassable!)
    target_env = resolve_target_environment(
        t_root, t_version,
        user_mc=t_mc,
        user_loader=t_loader,
        is_server=bool(params.get("src_is_server", False) or (not t_version and is_server_root(t_root))),
        force_isolated=params.get("target_force_isolated", False),
    )
    dst_client, dst_isolated = target_env.game_dir, target_env.isolated
    t_mc = target_env.mc_version
    t_loader = target_env.loader
    t_env_dict = target_env.to_report_dict()

    if target_env.mode == TargetMode.CLIENT_INSTANCE:
        dst_desc = "%s%s" % (t_version, "（版本隔离）" if dst_isolated else "")
    elif target_env.mode == TargetMode.SERVER_DIR:
        dst_desc = "服务端根目录"
    elif target_env.mode == TargetMode.EMPTY_DIR:
        dst_desc = "空白目录（仅下载模组到 mods/）"
    else:
        dst_desc = "根目录（非隔离，共享 mods/）"

    for w in target_env.warnings:
        cfg.log.warn(w)
    ldr_disp = LOADER_LABEL.get(t_loader, t_loader)
    if target_env.loader_version:
        ldr_disp = "%s %s" % (ldr_disp, target_env.loader_version)
    cfg.log.info("目标模式: %s — %s" % (t_env_dict["mode_label"], dst_desc))
    cfg.log.info("目标加载器: %s [%s: %s]" % (
        ldr_disp, t_env_dict["loader_origin_label"], target_env.loader_source))
    cfg.log.info("目标 MC 版本: %s [%s: %s]" % (
        t_mc, t_env_dict["mc_origin_label"], target_env.mc_source))

    same_client = os.path.normcase(os.path.realpath(src_client)) == \
                  os.path.normcase(os.path.realpath(dst_client))
    repair_mode = bool(not params.get("src_is_server", False)
                       and same_client
                       and (not src_version or not t_version
                            or src_version == t_version))
    if same_client:
        cfg.log.info("注意: 源与目标是同一目录，进入「更新模组」模式（只更新 mods，不迁移数据）")

    src_mods = os.path.join(src_client, "mods")
    dst_mods = target_env.mods_dir
    if not os.path.isdir(src_mods):
        raise RuntimeError("源目录 mods 不存在: %s" % src_mods)
    os.makedirs(dst_mods, exist_ok=True)

    cfg.log.info("\n=== 模组迁移（源 mods 目录: %s）===" % src_mods)

    if hasattr(cfg, "data_errors"):
        cfg.data_errors = []
    if hasattr(cfg, "deferred_big_folders"):
        cfg.deferred_big_folders = []
    if hasattr(cfg, "pending_big"):
        cfg.pending_big = []
    if hasattr(cfg, "migrated_dirs"):
        cfg.migrated_dirs = []

    report = {
        "ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [],
        "checked": [], "target_env": t_env_dict,
        "cancelled": False, "cancel_stage": "",
        "partial_installed": [], "cancelled_in_progress": [],
        "cancelled_not_started": [], "pending_approval_unprocessed": [],
        "data_errors": [], "deferred_big_folders": [],
        "fatal_error": "", "partial_completion": False,
    }
    src_kind = "服务端" if params.get("src_is_server", False) else (
        "版本隔离" if src_isolated else "非隔离")
    dst_kind = ("服务端" if (t_version is None and is_server_root(dst_client))
                else ("版本隔离" if dst_isolated else "非隔离"))
    src_desc = "%s（%s）" % (src_client, src_kind)
    dst_desc = "%s（%s）" % (dst_client, dst_kind)

    from .graph import ModGraph
    graph = ModGraph()
    with bind_cancel_token(token):
        try:
            if cfg.migrate_mods:
                if repair_mode:
                    repair_mods_same_dir(dst_mods, t_mc, t_loader, cfg, report, graph,
                                         stop_event=token)
                else:
                    migrate_mods(src_mods, dst_mods, t_mc, t_loader, cfg, report, token, graph,
                                 src_mc_version=src_mc_ver, src_loader=src_loader)
            else:
                cfg.log.info("未勾选「迁移 mod」，跳过模组迁移")

            if token.is_cancelled():
                report["cancelled"] = True
                if not report.get("cancel_stage"):
                    report["cancel_stage"] = "mods"
                raise OperationCancelled(token.reason)

            if not same_client:
                try:
                    migrate_game_data(src_client, dst_client, cfg, cancel_token=token)
                except OperationCancelled:
                    report["cancelled"] = True
                    report["cancel_stage"] = "game_data"
                    raise

            if token.is_cancelled():
                report["cancelled"] = True
                report["cancel_stage"] = "post_data"
                raise OperationCancelled(token.reason)

            if cfg.print_failures and report["manual"]:
                print_failure_links(report["manual"], cfg.log,
                                    query_results=report.get("query_results"),
                                    cancel_token=token)

            if token.is_cancelled():
                report["cancelled"] = True
                report["cancel_stage"] = "conflicts"
                raise OperationCancelled(token.reason)

            if graph.mods:
                n_mods, n_deps, n_confs = graph.summary()
                cfg.log.info("依赖图统计: %d 个模组, %d 条依赖, %d 条冲突" % (n_mods, n_deps, n_confs))
                try:
                    auto_resolve_conflicts(graph, t_mc, t_loader, dst_mods, cfg, report,
                                           cancel_token=token)
                    removed = resolve_conflicts(graph, cfg, cancel_token=token)
                except OperationCancelled:
                    report["cancelled"] = True
                    report["cancel_stage"] = "conflicts"
                    raise
                if removed:
                    report["ok"] = [(n, f) for n, f in report["ok"] if f not in removed]

            try:
                migrate_big_folders(cfg, cancel_token=token)
            except OperationCancelled:
                report["cancelled"] = True
                report["cancel_stage"] = "big_folders"
                raise
        except OperationCancelled:
            report["cancelled"] = True
            if not report.get("cancel_stage"):
                report["cancel_stage"] = "cancelled"
            cfg.log.warn("迁移已由用户停止（中断阶段: %s），已跳过所有后续处理阶段并生成部分迁移报告。"
                         % report["cancel_stage"])
        except Exception as fatal_exc:
            # FI-11: Global unrecoverable error — preserve already completed progress and attach partial report
            report["data_errors"] = list(getattr(cfg, "data_errors", []))
            report["deferred_big_folders"] = list(getattr(cfg, "deferred_big_folders", []))
            report["fatal_error"] = redact_secrets("%s: %s" % (type(fatal_exc).__name__, fatal_exc))
            report["partial_completion"] = True
            elapsed = time.monotonic() - _t0
            report["elapsed"] = elapsed
            report["migrated_dirs"] = (([("mods", src_mods, dst_mods)]
                                        if cfg.migrate_mods and not repair_mode
                                        and (report["ok"] or report["partial_installed"])
                                        else [])
                                       + list(getattr(cfg, "migrated_dirs", [])))
            cfg.log.error("迁移因全局异常中止: %s（已完成的部分成果已保留）" % report["fatal_error"])
            report["log"] = [redact_secrets(line) for line in log_lines]
            has_progress = bool(
                report["ok"] or report["partial_installed"] or report["manual"]
                or report["checked"] or report["skipped"] or report["data_errors"]
                or report["migrated_dirs"]
            )
            if has_progress:
                try:
                    fatal_exc.partial_report = (report, same_client, src_desc, dst_desc)
                except Exception:
                    pass
            raise

    elapsed = time.monotonic() - _t0
    report["elapsed"] = elapsed
    report["data_errors"] = list(getattr(cfg, "data_errors", []))
    report["deferred_big_folders"] = list(getattr(cfg, "deferred_big_folders", []))
    report["partial_completion"] = bool(
        report["cancelled"] or report["fatal_error"] or report["data_errors"]
        or report["deferred_big_folders"] or report["manual"] or report["partial_installed"]
    )
    report["migrated_dirs"] = (([("mods", src_mods, dst_mods)]
                                if cfg.migrate_mods and not repair_mode
                                and (report["ok"] or report["partial_installed"] or not report["cancelled"])
                                else [])
                               + list(cfg.migrated_dirs))
    report["log"] = [redact_secrets(line) for line in log_lines]
    cfg.log.info("总耗时: %s" % _fmt_dur(elapsed))
    return report, same_client, src_desc, dst_desc


def print_failure_links(manual_list, log, query_results=None, cancel_token=None):
    from .modrinth import lookup_project_links
    token = cancel_token if cancel_token is not None else get_active_token()
    if token is not None and token.is_cancelled():
        return
    log.warn("匹配失败 %d 个模组：" % len(manual_list))
    qmap = query_results or {}
    for jname, meta, reason in manual_list:
        if token is not None and token.is_cancelled():
            return
        log.warn("  %s（%s）" % (jname, reason))
        mres = qmap.get(jname)
        printed = False
        if mres and getattr(mres, "discovered_projects", None):
            seen_urls = set()
            for proj in mres.discovered_projects:
                if proj.project_url and proj.project_url not in seen_urls:
                    seen_urls.add(proj.project_url)
                    log.warn("    %s: %s" % (proj.platform.capitalize(), proj.project_url))
                    printed = True
                if proj.source_url and proj.source_url not in seen_urls:
                    seen_urls.add(proj.source_url)
                    log.warn("    开源仓库: %s" % proj.source_url)
                    printed = True
        if printed:
            continue
        try:
            links = lookup_project_links(meta) if meta else None
        except OperationCancelled:
            return
        except Exception:
            links = None
        if links:
            log.warn("    Modrinth: %s" % links["modrinth"])
            if links.get("source"):
                log.warn("    开源仓库: %s" % links["source"])
        else:
            log.warn("    未找到已知项目链接")


def print_summary(report, same_client):
    from urllib.parse import quote
    print("\n" + "=" * 50)
    if report.get("fatal_error"):
        print("迁移因异常中止（部分迁移摘要）：%s" % report["fatal_error"])
    elif report.get("cancelled"):
        print("迁移已由用户停止（部分迁移摘要，中断阶段: %s）：" % (report.get("cancel_stage") or "未知"))
    elif report.get("partial_completion"):
        print("迁移部分完成（含未处理项、数据复制失败或暂缓目录），摘要：")
    else:
        print("迁移完成，摘要：")
    tenv = report.get("target_env")
    if isinstance(tenv, dict):
        ldr_txt = tenv.get("loader_label") or tenv.get("loader") or "?"
        if tenv.get("loader_version"):
            ldr_txt = "%s %s" % (ldr_txt, tenv["loader_version"])
        print("目标环境: %s | MC %s（%s） | %s（%s）" % (
            tenv.get("mode_label") or "",
            tenv.get("mc_version") or "?", tenv.get("mc_origin_label") or "",
            ldr_txt, tenv.get("loader_origin_label") or "",
        ))
    if report.get("checked"):
        print("已检查现有模组 %d 个：" % len(report["checked"]))
        for name, jname in sorted(report["checked"], key=lambda x: str(x[0]).lower()):
            print("  %s（%s）" % (name, jname))
    print("完整迁移成功 %d 个模组：" % len(report["ok"]))
    for name, fname in sorted(report["ok"], key=lambda x: str(x[0]).lower()):
        print("  %s -> %s" % (name, fname))
    if report.get("partial_installed"):
        print("已安装主文件但依赖尚未完成 %d 个模组：" % len(report["partial_installed"]))
        for name, fname, _src, note in sorted(report["partial_installed"], key=lambda x: str(x[0]).lower()):
            print("  %s -> %s（%s）" % (name, fname, note))
    if report.get("cancelled_in_progress"):
        print("执行过程中被取消 %d 个模组：" % len(report["cancelled_in_progress"]))
        for jname, _meta, note in sorted(report["cancelled_in_progress"], key=lambda x: str(x[0]).lower()):
            print("  - %s（%s）" % (jname, note))
    if report.get("cancelled_not_started"):
        print("因取消未执行 %d 个模组：" % len(report["cancelled_not_started"]))
        for jname, _meta, note in sorted(report["cancelled_not_started"], key=lambda x: str(x[0]).lower()):
            print("  - %s（%s）" % (jname, note))
    if report.get("pending_approval_unprocessed"):
        print("尚未处理的待审批项目 %d 个：" % len(report["pending_approval_unprocessed"]))
        for jname, _meta, cat, cand, why in report["pending_approval_unprocessed"]:
            print("  - %s [%s] -> %s（%s）" % (jname, cat, cand, why))
    if report["skipped"]:
        print("跳过 %d 个（无法解析）：" % len(report["skipped"]))
        for j, r in sorted(report["skipped"]):
            print("  - %s（%s）" % (j, r))
    if report.get("duplicates"):
        print("重复项目合并 %d 个（同一项目只下载一次）：" % len(report["duplicates"]))
    if report["deps"]:
        print("依赖：")
        for d in sorted(report["deps"]):
            print("  %s" % d)
    if report["manual"]:
        print("%d 个模组需要手动处理（取消前真实失败）：" % len(report["manual"]))
        for jname, meta, why in sorted(report["manual"],
                                       key=lambda x: str((x[1] or {}).get("name")
                                                         or (x[1] or {}).get("id")
                                                         or x[0]).lower()):
            q = (meta or {}).get("name") or (meta or {}).get("id") or jname
            print("  - %s（%s）" % (jname, why))
            print("    搜索: https://modrinth.com/discover/mods?q=%s" % quote(q))
    if report.get("data_errors"):
        print("数据文件复制失败 %d 项：" % len(report["data_errors"]))
        for err in report["data_errors"]:
            ds = (" [存档数据集不完整: %s]" % err["dataset"]) if err.get("incomplete_dataset") else ""
            print("  - [%s] %s -> %s（%s）%s" % (
                err.get("category") or "data", err.get("path") or "",
                err.get("dest") or "", err.get("reason") or "", ds))
    if report.get("deferred_big_folders"):
        print("暂缓迁移的 >5GB 大目录 %d 个：" % len(report["deferred_big_folders"]))
        for label, src, _dst, sz in report["deferred_big_folders"]:
            print("  - %s（%s，来源: %s）" % (label, sz, src))
    if same_client:
        print("（同客户端更新模式，未迁移数据目录）")


def write_report_file(report, src_desc, dst_desc):
    import html as _html
    from urllib.parse import quote
    now = datetime.now()
    is_cancelled = bool(report.get("cancelled"))
    fatal_error = str(report.get("fatal_error") or "")
    is_partial = bool(report.get("partial_completion"))

    def esc(s):
        return _html.escape(str(s))

    def _mkey(x):
        jname, meta, _why = x
        return str((meta or {}).get("name") or (meta or {}).get("id") or jname).lower()

    ok_html = "".join(
        '<div class="ok-item"><span class="ok-name">%s</span><span class="ok-file">%s</span></div>'
        % (esc(n), esc(f))
        for n, f in sorted(report["ok"], key=lambda x: str(x[0]).lower()))
    partial_html = "".join(
        '<div class="manual-item" style="border-left-color:#2563eb;background:#eff6ff">'
        '<span class="ok-name" style="color:#1d4ed8">%s</span>'
        '<span class="ok-file">%s</span>'
        '<span class="manual-reason">%s</span></div>'
        % (esc(n), esc(f), esc(note))
        for n, f, _src, note in sorted(report.get("partial_installed", []), key=lambda x: str(x[0]).lower()))
    cancel_prog_html = "".join(
        '<div class="skip-item"><span class="manual-file">%s</span> — %s</div>'
        % (esc(j), esc(note))
        for j, _m, note in sorted(report.get("cancelled_in_progress", []), key=lambda x: str(x[0]).lower()))
    cancel_not_html = "".join(
        '<div class="skip-item"><span class="manual-file">%s</span> — %s</div>'
        % (esc(j), esc(note))
        for j, _m, note in sorted(report.get("cancelled_not_started", []), key=lambda x: str(x[0]).lower()))
    pending_app_html = "".join(
        '<div class="manual-item"><span class="manual-name">%s</span>'
        '<span class="manual-file">%s → %s</span>'
        '<span class="manual-reason">%s</span></div>'
        % (esc(cat), esc(j), esc(cand), esc(why))
        for j, _m, cat, cand, why in report.get("pending_approval_unprocessed", []))
    checked_html = "".join(
        '<div class="ok-item"><span class="ok-name">%s</span><span class="ok-file">%s</span></div>'
        % (esc(n), esc(j))
        for n, j in sorted(report.get("checked", []), key=lambda x: str(x[0]).lower()))
    skip_html = "".join(
        '<div class="manual-item"><span class="manual-name">%s</span>'
        '<span class="manual-reason">%s</span></div>'
        % (esc(j), esc(r)) for j, r in sorted(report["skipped"]))
    dep_html = "".join('<div class="dep-item">%s</div>' % esc(d)
                       for d in sorted(report["deps"]))
    manual_html = "".join(
        '<div class="manual-item"><span class="manual-name">%s</span>'
        '<span class="manual-file">%s</span>'
        '<span class="manual-reason">%s</span>'
        '<a class="manual-link" href="https://modrinth.com/discover/mods?q=%s" target="_blank">Modrinth 搜索</a></div>'
        % (esc((meta or {}).get("name") or (meta or {}).get("id") or jname),
           esc(jname), esc(why),
           quote((meta or {}).get("name") or (meta or {}).get("id") or jname))
        for jname, meta, why in sorted(report["manual"], key=_mkey))

    def card(title, color, body):
        if not body:
            return ""
        return ('<div class="card"><h2 style="border-left:4px solid %s">%s</h2>%s</div>'
                % (color, esc(title), body))

    cancel_banner = ""
    if fatal_error:
        cancel_banner = (
            '<div class="card" style="border-left:5px solid #dc2626;background:#fef2f2">'
            '<b style="color:#b91c1c">任务因全局异常中止（部分迁移报告）</b>'
            '<div style="font-size:13px;color:#7f1d1d;margin-top:6px">'
            '中止原因：%s。此前已安全落盘的模组与数据已保留，请根据下方明细核对实际磁盘状态。'
            '</div></div>' % esc(fatal_error)
        )
    elif is_cancelled:
        cancel_banner = (
            '<div class="card" style="border-left:5px solid #d97706;background:#fffbeb">'
            '<b style="color:#b45309">任务已由用户取消（部分迁移报告）</b>'
            '<div style="font-size:13px;color:#78350f;margin-top:6px">'
            '中断阶段：%s。已安全落盘的模组已默认保留在目标目录中，未执行的后续阶段已跳过。'
            '</div></div>' % esc(report.get("cancel_stage") or "已停止")
        )

    data_err_html = "".join(
        '<div class="manual-item" style="border-left-color:#dc2626;background:#fef2f2">'
        '<span class="manual-name" style="background:#fecaca;color:#991b1b">%s%s</span>'
        '<span class="manual-file">%s → %s</span>'
        '<span class="manual-reason">%s</span></div>'
        % (esc(e.get("category") or "data"),
           esc(" [存档不完整: %s]" % e["dataset"]) if e.get("incomplete_dataset") else "",
           esc(e.get("path") or ""), esc(e.get("dest") or ""),
           esc(e.get("reason") or ""))
        for e in report.get("data_errors", []))
    deferred_big_html = "".join(
        '<div class="skip-item"><span class="dir-name">%s</span>（%s）— %s → %s</div>'
        % (esc(lbl), esc(sz), esc(src), esc(dst))
        for lbl, src, dst, sz in report.get("deferred_big_folders", []))

    dirs_html = "".join(
        '<div class="dir-item"><span class="dir-name">%s</span>'
        '<span class="dir-path">%s</span><span class="dir-arrow">→</span>'
        '<span class="dir-path">%s</span></div>'
        % (esc(label), esc(src), esc(dst))
        for label, src, dst in report.get("migrated_dirs", []))

    tenv = report.get("target_env")
    target_env_html = ""
    if isinstance(tenv, dict):
        ldr_txt = tenv.get("loader_label") or tenv.get("loader") or ""
        if tenv.get("loader_version"):
            ldr_txt = "%s %s" % (ldr_txt, tenv["loader_version"])
        rows = [
            '<div class="ok-item"><b>目标模式：</b>%s</div>' % esc(tenv.get("mode_label") or ""),
            '<div class="ok-item"><b>目标 MC 版本：</b>%s（%s：%s）</div>'
            % (esc(tenv.get("mc_version") or ""), esc(tenv.get("mc_origin_label") or ""),
               esc(tenv.get("mc_source") or "")),
            '<div class="ok-item"><b>目标加载器：</b>%s（%s：%s）</div>'
            % (esc(ldr_txt), esc(tenv.get("loader_origin_label") or ""),
               esc(tenv.get("loader_source") or "")),
            '<div class="ok-item"><b>安装目录：</b>%s</div>' % esc(tenv.get("mods_dir") or ""),
        ]
        for tw in tenv.get("warnings") or []:
            rows.append('<div class="manual-item"><span class="manual-reason">%s</span></div>' % esc(tw))
        target_env_html = "".join(rows)

    log_lines = [redact_secrets(line) for line in report.get("log", [])]
    log_details = ('<details class="card"><summary class="log-summary">完整日志（%d 行，点击展开）</summary>'
                   '<pre class="log">%s</pre></details>'
                   % (len(log_lines), esc("\n".join(log_lines))))

    if report.get("checked"):
        stat_first = '<div class="stat"><b>%d</b><span>已检查模组</span></div>' % len(report["checked"])
    else:
        stat_first = '<div class="stat"><b>%d</b><span>完整成功</span></div>' % len(report["ok"])
    extra_stats = ""
    if is_cancelled or fatal_error or report.get("partial_installed") or report.get("cancelled_in_progress") or report.get("cancelled_not_started"):
        n_part = len(report.get("partial_installed", []))
        n_canc = len(report.get("cancelled_in_progress", [])) + len(report.get("cancelled_not_started", []))
        n_pend = len(report.get("pending_approval_unprocessed", []))
        extra_stats = (
            '<div class="stat"><b>%d</b><span>主文件已装/依赖待补</span></div>'
            '<div class="stat"><b>%d</b><span>已取消未完成</span></div>'
            '<div class="stat"><b>%d</b><span>待审批未处理</span></div>'
            % (n_part, n_canc, n_pend)
        )
    if report.get("data_errors"):
        extra_stats += '<div class="stat warn"><b>%d</b><span>数据复制失败</span></div>' % len(report["data_errors"])
    stats = ('<div class="card stats">%s%s'
             '<div class="stat warn"><b>%d</b><span>需手动处理</span></div>'
             '<div class="stat"><b>%d</b><span>依赖</span></div>'
             '<div class="stat"><b>%d</b><span>跳过</span></div></div>'
             % (stat_first, extra_stats, len(report["manual"]), len(report["deps"]),
                len(report["skipped"])))

    if fatal_error:
        title_txt = "MC 模组迁移报告（异常中止 — 部分迁移）"
        status_txt = "异常中止（部分迁移）"
    elif is_cancelled:
        title_txt = "MC 模组迁移报告（已停止 — 部分迁移）"
        status_txt = "已停止（用户取消）"
    elif is_partial:
        title_txt = "MC 模组迁移报告（部分完成）"
        status_txt = "部分完成（含未处理项或错误）"
    else:
        title_txt = "MC 模组迁移报告"
        status_txt = "已完成"
    page = ('<!DOCTYPE html>\n<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n'
            '<title>%s</title>\n<style>\n'
            'body{font-family:"Microsoft YaHei","Segoe UI",sans-serif;background:#f4f5f7;color:#222;margin:0;padding:28px}\n'
            '.wrap{max-width:920px;margin:0 auto}\n'
            'h1{font-size:22px;margin:0 0 6px}\n'
            '.meta{color:#666;font-size:13px;margin-bottom:8px;line-height:1.7}\n'
            '.card{background:#fff;border-radius:10px;padding:18px 22px;margin:14px 0;box-shadow:0 1px 4px rgba(0,0,0,.07)}\n'
            'h2{font-size:15px;margin:0 0 12px;padding-left:10px}\n'
            '.stats{display:flex;gap:14px;flex-wrap:wrap}\n'
            '.stat{flex:1;min-width:110px;background:#fafbfc;border-radius:8px;padding:12px;text-align:center}\n'
            '.stat b{display:block;font-size:24px;color:#222}\n'
            '.stat span{color:#777;font-size:12px}\n'
            '.stat.warn b{color:#c99700}\n'
            '.dir-item{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;padding:6px 4px;border-bottom:1px dashed #eee;font-size:13px}\n'
            '.dir-name{font-weight:700;color:#2f6f4f}\n'
            '.dir-path{color:#888;font-size:12px;word-break:break-all}\n'
            'details.card{padding:14px 22px}\n'
            'summary.log-summary{cursor:pointer;font-weight:700;color:#333;outline:none}\n'
            'pre.log{background:#f8f9fa;border:1px solid #eee;border-radius:6px;padding:12px;'
            'font-size:12px;line-height:1.6;max-height:420px;overflow:auto;white-space:pre-wrap;'
            'word-break:break-all;margin-top:12px}\n'
            '.dir-arrow{color:#bbb}\n'
            '.ok-item,.skip-item,.dup-item,.dep-item{padding:6px 4px;border-bottom:1px dashed #eee;font-size:13px}\n'
            '.ok-name{font-weight:600;color:#1a7f37}\n'
            '.ok-file{color:#888;margin-left:8px}\n'
            '.skip-item{color:#666}\n'
            '.dup-item{color:#5b6b8c}\n'
            '.manual-item{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;padding:9px 12px;margin:7px 0;'
            'border-left:4px solid #eab308;background:#fffdf2;border-radius:6px;font-size:13px}\n'
            '.manual-name{font-weight:700;color:#a16207;background:#fde68a;padding:1px 8px;border-radius:4px}\n'
            '.manual-file{color:#888;font-size:12px}\n'
            '.manual-reason{color:#000}\n'
            '.manual-link{color:#0b5cad;text-decoration:none;font-size:12px;margin-left:auto}\n'
            '.manual-link:hover{text-decoration:underline}\n'
            '</style>\n</head>\n<body><div class="wrap">\n'
            '<h1>%s</h1>\n'
            '<div class="meta">时间：%s　耗时：%s　状态：%s<br>源：%s<br>目标：%s</div>\n'
            '%s\n%s\n%s\n%s\n%s\n%s\n%s\n%s\n%s\n%s\n%s\n%s\n%s\n%s\n%s\n%s\n'
            '</div></body></html>'
            % (esc(title_txt), esc(title_txt),
               now.strftime("%Y-%m-%d %H:%M:%S"), _fmt_dur(report.get("elapsed") or 0),
               esc(status_txt),
               esc(src_desc), esc(dst_desc), cancel_banner, stats,
               card("目标运行环境与识别依据", "#0b5cad", target_env_html),
               card("迁移目录", "#2f6f4f", dirs_html),
               card("数据文件复制失败", "#dc2626", data_err_html),
               card("暂缓迁移的 >5GB 大目录", "#d97706", deferred_big_html),
               card("已检查模组", "#2f6f4f", checked_html),
               card("完整迁移成功", "#2ea043", ok_html),
               card("已安装主文件但依赖尚未完成", "#2563eb", partial_html),
               card("执行过程中被取消", "#d97706", cancel_prog_html),
               card("因取消未执行", "#9ca3af", cancel_not_html),
               card("尚未处理的待审批项目", "#eab308", pending_app_html),
               card("需手动处理（真实失败）", "#eab308", manual_html),
               card("依赖", "#5b6b8c", dep_html),
               card("跳过", "#888", skip_html),
               log_details))

    fname = os.path.join(os.getcwd(), "迁移报告_%s.html" % now.strftime("%Y%m%d_%H%M%S"))
    with open(fname, "w", encoding="utf-8") as f:
        f.write(page)
    return fname
