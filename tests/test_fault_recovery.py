"""Comprehensive fault-injection, crash/hang recovery, and unified exception tests.

Covers:
  - BUG-08: Legacy migrate_mods() single-mod exception isolation (no meta=None crash)
  - BUG-17: Shared per-platform rate limiter (pre-request cooldown, lock-free cancel,
            scope isolation, CurseForge offline 429, download 429 exhaustion reason)
  - BUG-21: CLI non-interactive contract (non-TTY / --yes never blocks, --target-version "",
            EOFError clean exit, >5GB big folders deferred by default & --migrate-big-folders)
  - BUG-22: Mode-scoped data options (GUI + core), checked display, dead _confirm removed,
            sync modal rapid/cancel regression
  - BUG-23: Default RunConfig().log.info/warn/error signature
  - FI-01:  Detailed JAR parse error reasons (corrupt ZIP, permission denied, no manifest, invalid JSON)
  - FI-03:  Defensive optional metadata typing (contact: null, non-dict contact, malformed rows)
  - FI-05:  Malformed platform API responses -> ProviderUnavailableError + cross-platform fallback
  - FI-11:  Single-file data copy error isolation, saves/ world incomplete dataset tracking,
            global fatal error partial HTML report (CLI + GUI), report write PermissionError recovery
  - Unified principles: OperationCancelled never swallowed; API key/secret redaction in logs & reports
"""

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import zipfile
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

from mc_migrator import (
    CancellationToken,
    CompatStatus,
    DecisionAction,
    IdentityLevel,
    LocalMod,
    Logger,
    MatchResult,
    MigrationItemStatus,
    OperationCancelled,
    PendingApprovalItem,
    PlatformRateLimiter,
    ProjectIdentity,
    ProviderStatus,
    ProviderUnavailableError,
    QueryCompletionState,
    ReleaseArtifact,
    RunConfig,
    copy_saves_merge,
    copy_tree_overwrite,
    migrate_game_data,
    parse_mod_jar,
    parse_mod_jar_detailed,
    plain_log_sink,
    print_summary,
    redact_secrets,
    run_migration,
    write_report_file,
)
from mc_migrator import cli as _cli
from mc_migrator import curseforge as _cf
from mc_migrator import migrator as _mig
from mc_migrator import modrinth as _mr
from mc_migrator import providers as _prov
from mc_migrator import __main__ as _main
from mc_migrator.query_engine import QueryOrchestrator
from mc_migrator.providers import QueryContext, ModrinthProvider, CurseForgeProvider

passed = 0
failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print("  ✓ %s" % name)
    else:
        failed += 1
        print("  ✗ %s%s" % (name, (" — " + str(detail)) if detail else ""))


def _make_fabric_jar(path, mod_id, name=None, version="1.0.0", extra=None):
    data = {
        "schemaVersion": 1,
        "id": mod_id,
        "name": name or mod_id.title(),
        "version": version,
        "depends": {"minecraft": ">=1.20.1"},
    }
    if extra:
        data.update(extra)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("fabric.mod.json", json.dumps(data))
    return path


def _make_client_instance(root, ver_name, mc_ver="1.20.1", loader="fabric"):
    vdir = os.path.join(root, "versions", ver_name)
    os.makedirs(os.path.join(vdir, "mods"), exist_ok=True)
    libs = []
    main_class = "net.minecraft.client.main.Main"
    if loader == "fabric":
        libs.append({"name": "net.fabricmc:fabric-loader:0.16.10"})
        main_class = "net.fabricmc.loader.impl.launch.knot.KnotClient"
    meta = {
        "id": ver_name,
        "inheritsFrom": mc_ver,
        "mainClass": main_class,
        "libraries": libs,
    }
    with open(os.path.join(vdir, ver_name + ".json"), "w", encoding="utf-8") as f:
        json.dump(meta, f)
    return vdir


def _collect_logger():
    logs = []
    return logs, Logger(lambda m, l="info": logs.append((l, m)))


# =====================================================================
# 1. BUG-23: Default RunConfig().log & plain_log_sink
# =====================================================================
print("== 1. BUG-23: 默认日志签名与脱敏 ==")
buf = io.StringIO()
with mock.patch("sys.stdout", buf):
    cfg_default = RunConfig()
    cfg_default.log.info("hello info")
    cfg_default.log.warn("hello warn")
    cfg_default.log.error("hello error")
    plain_log_sink("direct 1-arg")
    plain_log_sink("direct 2-arg", "warn")
out_txt = buf.getvalue()
check("RunConfig().log.info/warn/error 正常调用不抛 TypeError",
      "hello info" in out_txt and "hello warn" in out_txt and "hello error" in out_txt, out_txt)
check("plain_log_sink 兼容 1 参与 2 参",
      "direct 1-arg" in out_txt and "direct 2-arg" in out_txt)

fake_cf_key = "$2a$10$" + "A" * 53
redacted = redact_secrets("Header x-api-key: %s Bearer secret_tok_999" % fake_cf_key, [fake_cf_key])
check("redact_secrets 脱敏 CurseForge 密钥", fake_cf_key not in redacted and "***" in redacted, redacted)
check("redact_secrets 脱敏 Bearer Token", "secret_tok_999" not in redacted and "Bearer ***" in redacted, redacted)


# =====================================================================
# 2. FI-01 & FI-03: JAR 解析详细原因保留 + 非必要字段防御降级
# =====================================================================
print("\n== 2. FI-01 & FI-03: JAR 解析错误细分与元数据防御 ==")
with tempfile.TemporaryDirectory(prefix="mcmm_fi01_") as td:
    corrupt_jar = os.path.join(td, "corrupt.jar")
    with open(corrupt_jar, "wb") as f:
        f.write(b"NOT_A_ZIP_TRUNCATED_DATA")
    m, code, reason = parse_mod_jar_detailed(corrupt_jar)
    check("FI-01 损坏 ZIP 返回 corrupt_zip 与具体原因",
          m is None and code == "corrupt_zip" and ("损坏" in reason or "ZIP" in reason), (code, reason))

    nomanifest_jar = os.path.join(td, "empty.jar")
    with zipfile.ZipFile(nomanifest_jar, "w") as zf:
        zf.writestr("README.txt", "hello")
    m, code, reason = parse_mod_jar_detailed(nomanifest_jar)
    check("FI-01 缺少清单返回 no_manifest", m is None and code == "no_manifest" and "元数据" in reason, (code, reason))

    badjson_jar = os.path.join(td, "badjson.jar")
    with zipfile.ZipFile(badjson_jar, "w") as zf:
        zf.writestr("fabric.mod.json", "{not valid json!!!")
    m, code, reason = parse_mod_jar_detailed(badjson_jar)
    check("FI-01 损坏清单 JSON 返回 invalid_manifest",
          m is None and code == "invalid_manifest" and ("无效" in reason or "JSON" in reason), (code, reason))

    rootlist_jar = os.path.join(td, "rootlist.jar")
    with zipfile.ZipFile(rootlist_jar, "w") as zf:
        zf.writestr("fabric.mod.json", "[1, 2, 3]")
    m, code, reason = parse_mod_jar_detailed(rootlist_jar)
    check("FI-03 非对象 JSON 根返回 invalid_manifest 不崩溃", m is None and code == "invalid_manifest", (code, reason))

    with mock.patch("zipfile.ZipFile", side_effect=PermissionError("Access denied")):
        m, code, reason = parse_mod_jar_detailed(corrupt_jar)
    check("FI-01 权限不足返回 permission_denied",
          m is None and code == "permission_denied" and "权限" in reason, (code, reason))

    # FI-03: contact: null, authors: null, depends: null -> safe degradation, valid mod preserved!
    null_contact_jar = _make_fabric_jar(
        os.path.join(td, "nullcontact.jar"), "nullcontact", "NullContact", "2.0.0",
        extra={"contact": None, "authors": None, "depends": None, "breaks": "bad_type"}
    )
    m, code, reason = parse_mod_jar_detailed(null_contact_jar)
    check("FI-03 contact:null 不丢弃有效模组",
          m is not None and m["id"] == "nullcontact" and m["contact"] == {} and m["authors"] == [], m)

    list_contact_jar = _make_fabric_jar(
        os.path.join(td, "listcontact.jar"), "listcontact", "ListContact", "2.1.0",
        extra={"contact": ["https://github.com/a/b"], "authors": [None, 123, {"name": "Alice"}]}
    )
    m = parse_mod_jar(list_contact_jar)
    check("FI-03 非字典 contact 降级为空字典且保留有效作者",
          m is not None and m["id"] == "listcontact" and m["contact"] == {} and m["authors"] == ["Alice"], m)

    mcmod_jar = os.path.join(td, "legacy.jar")
    with zipfile.ZipFile(mcmod_jar, "w") as zf:
        zf.writestr("mcmod.info", json.dumps([None, "bad", {"modid": "legmod", "name": "Legacy", "version": "1.0"}]))
    m = parse_mod_jar(mcmod_jar)
    check("FI-03 mcmod.info 含非法行时仍解析有效行", m is not None and m["id"] == "legmod", m)

    # Verify _migrate_mods_v2 preserves detailed parse error reason in report["skipped"]
    src_mods = os.path.join(td, "src_mods")
    dst_mods = os.path.join(td, "dst_mods")
    os.makedirs(src_mods)
    shutil.copy2(corrupt_jar, os.path.join(src_mods, "broken.jar"))
    shutil.copy2(nomanifest_jar, os.path.join(src_mods, "nonmod.jar"))
    logs, log = _collect_logger()
    cfg = RunConfig(auto_yes=True, skip_deps=True, log=log)
    rep = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
    _mig.migrate_mods(src_mods, dst_mods, "1.20.1", "fabric", cfg, rep)
    skip_map = dict(rep["skipped"])
    check("FI-01 _migrate_mods_v2 保留损坏 ZIP 具体原因",
          "broken.jar" in skip_map and ("损坏" in skip_map["broken.jar"] or "ZIP" in skip_map["broken.jar"]), skip_map)
    check("FI-01 _migrate_mods_v2 保留缺少清单具体原因",
          "nonmod.jar" in skip_map and "元数据" in skip_map["nonmod.jar"], skip_map)


# =====================================================================
# 3. BUG-08: Legacy migrate_mods() meta=None crash isolation
# =====================================================================
print("\n== 3. BUG-08: 旧版兼容路径单模组异常隔离 ==")
with tempfile.TemporaryDirectory(prefix="mcmm_bug08_") as td:
    src_mods = os.path.join(td, "src")
    dst_mods = os.path.join(td, "dst")
    os.makedirs(src_mods)
    _make_fabric_jar(os.path.join(src_mods, "aaa_crash.jar"), "crashmod", "CrashMod", "1.0.0")
    _make_fabric_jar(os.path.join(src_mods, "bbb_good.jar"), "goodmod", "GoodMod", "1.0.0")

    def fake_match(meta, mc_ver, loader, jpath, **kwargs):
        if meta["id"] == "crashmod":
            raise RuntimeError("boom in legacy match")
        return "good_pid", 1.0, "exact", None

    def fake_pick(pid, mc_ver, loader):
        return {"id": "v1", "version_number": "1.0.0",
                "files": [{"filename": "goodmod-1.0.0.jar", "primary": True, "url": "http://example/good.jar"}]}, None

    def fake_dl(ver, ddir):
        p = os.path.join(ddir, "goodmod-1.0.0.jar")
        _make_fabric_jar(p, "goodmod", "GoodMod", "1.0.0")
        return p, None

    logs, log = _collect_logger()
    cfg = RunConfig(auto_yes=True, skip_deps=True, log=log)
    rep = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
    with mock.patch.object(_mig, "match_to_project", fake_match), \
         mock.patch.object(_mig, "pick_version", fake_pick), \
         mock.patch.object(_mig, "mr_download_file", fake_dl):
        _mig.migrate_mods(src_mods, dst_mods, "1.20.1", "fabric", cfg, rep)

    check("BUG-08 单模组分析异常不崩溃且兄弟模组成功",
          len(rep["ok"]) == 1 and rep["ok"][0][1] == "goodmod-1.0.0.jar", rep["ok"])
    check("BUG-08 异常模组保留原元数据并记入 manual",
          len(rep["manual"]) == 1 and rep["manual"][0][0] == "aaa_crash.jar"
          and (rep["manual"][0][1] or {}).get("id") == "crashmod"
          and "boom in legacy match" in rep["manual"][0][2], rep["manual"])

    # Also ensure print_summary & write_report_file handle meta=None safely
    rep_none_meta = {
        "ok": [], "manual": [("mystery.jar", None, "分析异常: null")],
        "deps": [], "skipped": [], "duplicates": [], "checked": [], "log": [],
    }
    old_cwd = os.getcwd()
    try:
        os.chdir(td)
        buf2 = io.StringIO()
        with mock.patch("sys.stdout", buf2):
            print_summary(rep_none_meta, False)
        html_path = write_report_file(rep_none_meta, "src", "dst")
        check("BUG-08 meta=None 生成摘要与 HTML 报告不崩溃",
              os.path.isfile(html_path) and "mystery.jar" in buf2.getvalue())
    finally:
        os.chdir(old_cwd)


# =====================================================================
# 4. FI-05: 平台响应格式异常 -> ProviderUnavailableError + 跨平台回退
# =====================================================================
print("\n== 4. FI-05: 平台响应异常与跨平台回退 ==")
with tempfile.TemporaryDirectory(prefix="mcmm_fi05_") as td:
    src_jar = _make_fabric_jar(
        os.path.join(td, "fbmod.jar"), "fbmod", "FallbackMod", "1.0.0",
        extra={"contact": {"sources": "https://github.com/example/fbmod"}},
    )
    local_mod = _prov.build_local_mod(src_jar, parse_mod_jar(src_jar))

    # 4a: Modrinth returns invalid JSON / non-list / files:[null]
    bad_resp = SimpleNamespace(
        status_code=200, headers={},
        json=mock.Mock(side_effect=ValueError("Expecting value")),
        raise_for_status=lambda: None,
    )
    with mock.patch.object(_mr._SESSION, "get", return_value=bad_resp):
        try:
            _mr.mr_get("project/bad")
            got_err = False
        except requests.RequestException:
            got_err = True
    check("FI-05 mr_get 非法 JSON 转为 RequestException", got_err)

    dest, dl_err = _mr.mr_download_file({"files": [None]}, td)
    check("FI-05b mr_download_file files:[null] 安全返回错误而非 AttributeError",
          dest is None and "没有可下载文件" in (dl_err or ""), dl_err)
    check("FI-05b primary_filename files:[null] 安全返回 None",
          _mr.primary_filename({"files": [None]}) is None)

    # 4b: ModrinthProvider raises ProviderUnavailableError on malformed shape -> orchestrator falls back to GitHub!
    gh_art = ReleaseArtifact(
        platform="github", project_id="example/fbmod", release_id="v1.0.0",
        version_number="1.0.0", filename="fbmod-fabric-1.20.1.jar",
        download_url="https://example.invalid/fbmod.jar",
        game_versions=["1.20.1"], loaders=["fabric"],
        compat_status=CompatStatus.COMPATIBLE_EXACT,
    )
    gh_ident = ProjectIdentity(
        platform="github", project_id="example/fbmod", title="FallbackMod",
        source_url="https://github.com/example/fbmod",
        level=IdentityLevel.VERIFIED, confidence=0.95, corroborated=True,
        evidences=["jar contact.sources"],
    )

    class _FakeGH:
        name = "github"
        def is_available(self, ctx): return True
        def probe_releases(self, identity, target_mc, target_loader, ctx, stage_dir):
            from mc_migrator import ProviderAttempt
            return ProviderAttempt(
                platform="github", status=ProviderStatus.MATCHED,
                identity=identity, artifact=gh_art,
                discovered_releases=[gh_art], probed_count=1,
            )

    class _FakeCFDisabled:
        name = "curseforge"
        def is_available(self, ctx): return False

    ctx = QueryContext()
    ctx.cf_available_override = False
    orch = QueryOrchestrator(
        modrinth=ModrinthProvider(),
        curseforge=_FakeCFDisabled(),
        github=_FakeGH(),
    )
    # Modrinth returns malformed non-dict / non-list payloads
    with mock.patch.object(_mr, "mr_get", return_value="NOT_A_DICT_OR_LIST"), \
         mock.patch.object(_mr, "mr_lookup_sha1", side_effect=requests.RequestException("bad json")), \
         mock.patch.object(_mr, "mr_search", side_effect=requests.RequestException("bad search")):
        mres = orch.query_mod(local_mod, "1.20.1", "fabric", ctx, stage_dir=td)

    mr_unavail = any(a.platform == "modrinth" and a.status == ProviderStatus.SOURCE_UNAVAILABLE
                     for a in mres.attempts)
    check("FI-05 Modrinth 异常被记录为 SOURCE_UNAVAILABLE", mr_unavail, mres.attempts)
    check("FI-05 Modrinth 异常后成功回退至 GitHub 候选",
          mres.action == DecisionAction.AUTO_ACCEPT and mres.identity is not None
          and mres.identity.platform == "github" and mres.artifact.filename == "fbmod-fabric-1.20.1.jar",
          (mres.action, mres.identity, mres.reason))

    # 4c: CurseForgeProvider malformed response -> ProviderUnavailableError (never raw TypeError/AttributeError)
    cf_prov = CurseForgeProvider()
    ctx_cf = QueryContext()
    ctx_cf.cf_available_override = True
    with mock.patch.object(_cf, "cf_post", return_value=["bad_top_level"]):
        try:
            cf_prov.lookup_by_hash(local_mod, ctx_cf)
            cf_raised = False
        except ProviderUnavailableError:
            cf_raised = True
    check("FI-05 CurseForge 非法响应转为 ProviderUnavailableError", cf_raised)


# =====================================================================
# 5. BUG-17: 平台共享限流器 + 预检冷却 + 作用域隔离 + 取消响应 + 429 耗尽原因
# =====================================================================
print("\n== 5. BUG-17: 平台共享限流、预检冷却、作用域隔离与 429 耗尽原因 ==")
limiter_a = PlatformRateLimiter("TestA")
limiter_b = PlatformRateLimiter("TestB")
tok_rl = CancellationToken()

# Set cooldown on limiter_a for 0.30s; verify Thread B waits BEFORE sending request, and limiter_b is unaffected
limiter_a.set_until(time.time() + 0.30)
check("BUG-17 limiter_a 处于冷却期", limiter_a.remaining() > 0.15)
check("BUG-17 limiter_b 作用域独立不受影响", limiter_b.remaining() == 0.0)

b_started = threading.Event()
b_elapsed = [0.0]
def _thread_b():
    t_s = time.monotonic()
    b_started.set()
    limiter_a.wait_if_needed(tok_rl)
    b_elapsed[0] = time.monotonic() - t_s

tb = threading.Thread(target=_thread_b)
tb.start()
b_started.wait(1.0)
tb.join(2.0)
check("BUG-17 并发线程预检冷却等待生效（不盲发请求）", b_elapsed[0] >= 0.22, "%.3fs" % b_elapsed[0])

# Verify cancel interrupts cooldown wait immediately
limiter_c = PlatformRateLimiter("TestCancel")
limiter_c.set_until(time.time() + 5.0)
tok_c = CancellationToken()
t_cancel = threading.Timer(0.12, lambda: tok_c.cancel("stop during 429"))
t_cancel.start()
t0_c = time.monotonic()
got_cancelled = False
try:
    limiter_c.wait_if_needed(tok_c)
except OperationCancelled:
    got_cancelled = True
t_cancel.cancel()
dt_c = time.monotonic() - t0_c
check("BUG-17 限流冷却等待可被取消立即打断", got_cancelled and dt_c < 0.8, (got_cancelled, "%.3fs" % dt_c))

# Verify mr_download_file 429 exhaustion preserves explicit HTTP 429 reason
with tempfile.TemporaryDirectory(prefix="mcmm_rl429_") as td:
    class _Resp429:
        status_code = 429
        headers = {"Retry-After": "0"}
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def close(self): pass
        def iter_content(self, chunk_size=65536): return iter(())

    ver_429 = {"files": [{"primary": True, "filename": "rl.jar", "url": "https://cdn.modrinth.com/data/x/rl.jar"}]}
    _mr._CDN_LIMITER.reset()
    with mock.patch.object(_mr._SESSION, "get", return_value=_Resp429()), \
         mock.patch.object(_mr._CDN_LIMITER, "on_rate_limited", return_value=None):
        dest, err = _mr.mr_download_file(ver_429, td)
    check("BUG-17 下载 429 重试耗尽保留 HTTP 429 限速原因",
          dest is None and err is not None and "429" in err and "限速" in err, err)

# Verify CurseForge _cf_request handles HTTP 429 via shared _CF_LIMITER (offline mock, zero network)
cf_calls = [0]
def _fake_cf_get(url, **kwargs):
    cf_calls[0] += 1
    if cf_calls[0] == 1:
        return SimpleNamespace(status_code=429, headers={"Retry-After": "1"},
                               json=lambda: {}, raise_for_status=lambda: None)
    return SimpleNamespace(status_code=200, headers={},
                           json=lambda: {"data": {"ok": True}}, raise_for_status=lambda: None)

_cf._CF_LIMITER.reset()
with mock.patch.object(_cf, "CF_API_KEY", "offline-dummy-key"), \
     mock.patch.object(_cf._SESSION, "get", side_effect=_fake_cf_get), \
     mock.patch.object(_cf, "_parse_cf_retry_after", return_value=0.05):
    cf_res = _cf._cf_request("GET", "mods/123", raise_unavailable=True)
check("BUG-17 CurseForge 共享限流 429 自动冷却重试成功（离线模拟）",
      cf_calls[0] == 2 and cf_res == {"data": {"ok": True}}, (cf_calls[0], cf_res))


# =====================================================================
# 6. BUG-21: CLI 非交互契约、--target-version ""、EOFError、大目录默认暂缓
# =====================================================================
print("\n== 6. BUG-21: CLI 非交互契约、EOFError 与大目录策略 ==")
with mock.patch.object(sys, "argv", ["mod_migrator.py", "--cli"]):
    p_args = _main.parse_args()
check("BUG-21 parse_args 默认 target_version 为 None（区分未传与空串）",
      p_args.target_version is None and p_args.src_version is None and p_args.migrate_big_folders is False)

with mock.patch.object(sys, "argv", ["mod_migrator.py", "--cli", "--target-version", "", "--migrate-big-folders"]):
    p_args2 = _main.parse_args()
check("BUG-21 显式传入 --target-version '' 与 --migrate-big-folders 解析正确",
      p_args2.target_version == "" and p_args2.migrate_big_folders is True)

# EOFError inside ask/ask_yes_no exits cleanly via die() (SystemExit 1, no raw EOFError traceback)
for fn_name, call in [
    ("ask", lambda: _cli.ask("prompt")),
    ("ask_yes_no", lambda: _cli.ask_yes_no("prompt")),
    ("pick_from_list", lambda: _cli.pick_from_list("title", ["a", "b"])),
]:
    buf_eof = io.StringIO()
    with mock.patch("builtins.input", side_effect=EOFError), mock.patch("sys.stdout", buf_eof):
        try:
            call()
            code_eof = 0
        except SystemExit as se:
            code_eof = se.code
    check("BUG-21 %s 遇到 EOFError 干净退出码 1" % fn_name,
          code_eof == 1 and "EOF" in buf_eof.getvalue(), (code_eof, buf_eof.getvalue()))

# Non-interactive CLI missing required params -> fails fast without ever calling input()
with tempfile.TemporaryDirectory(prefix="mcmm_cli_") as td:
    mc_dir = os.path.join(td, ".minecraft")
    _make_client_instance(mc_dir, "1.20.1-fabric", "1.20.1", "fabric")
    _make_client_instance(mc_dir, "1.21.1-fabric", "1.21.1", "fabric")

    def _forbid_input(*a, **kw):
        raise AssertionError("Non-interactive CLI must NEVER call input()!")

    # Missing --target-version when profiles exist and --yes is set
    with mock.patch.object(sys, "argv", [
        "mod_migrator.py", "--cli", "--yes",
        "--src-root", mc_dir, "--src-version", "1.20.1-fabric",
        "--target-root", mc_dir,
    ]):
        args_missing_tv = _main.parse_args()
    buf_cli = io.StringIO()
    with mock.patch("builtins.input", side_effect=_forbid_input), mock.patch("sys.stdout", buf_cli):
        try:
            _cli.run_cli(args_missing_tv)
            rc = 0
        except SystemExit as se:
            rc = se.code
    check("BUG-21 --yes 缺 --target-version 明确报错不阻塞",
          rc == 1 and "--target-version" in buf_cli.getvalue(), (rc, buf_cli.getvalue()))

    # Non-TTY without --yes missing --target-mc in empty dir -> fails fast
    empty_dst = os.path.join(td, "empty_dst")
    os.makedirs(empty_dst)
    with mock.patch.object(sys, "argv", [
        "mod_migrator.py", "--cli",
        "--src-root", mc_dir, "--src-version", "1.20.1-fabric",
        "--target-root", empty_dst, "--target-loader", "fabric",
    ]):
        args_missing_mc = _main.parse_args()
    buf_cli2 = io.StringIO()
    with mock.patch("builtins.input", side_effect=_forbid_input), \
         mock.patch.object(_cli, "_is_stdin_tty", return_value=False), \
         mock.patch("sys.stdout", buf_cli2):
        try:
            _cli.run_cli(args_missing_mc)
            rc2 = 0
        except SystemExit as se:
            rc2 = se.code
    check("BUG-21 非 TTY 缺 --target-mc 明确报错不阻塞",
          rc2 == 1 and "--target-mc" in buf_cli2.getvalue(), (rc2, buf_cli2.getvalue()))

    # Explicit --target-version "" selects non-isolated shared root cleanly without prompting!
    with mock.patch.object(sys, "argv", [
        "mod_migrator.py", "--cli", "--yes", "--skip-data", "--no-mods",
        "--src-root", mc_dir, "--src-version", "1.20.1-fabric",
        "--target-root", mc_dir, "--target-version", "",
        "--target-loader", "fabric", "--target-mc", "1.21.1",
    ]):
        args_noniso = _main.parse_args()
    captured_params = {}
    def _fake_run_mig(params, cfg):
        captured_params.update(params)
        return ({"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [],
                 "checked": [], "cancelled": False, "log": []}, False, "s", "d")
    old_cwd = os.getcwd()
    try:
        os.chdir(td)
        buf_cli3 = io.StringIO()
        with mock.patch("builtins.input", side_effect=_forbid_input), \
             mock.patch.object(_cli, "run_migration", side_effect=_fake_run_mig), \
             mock.patch("sys.stdout", buf_cli3):
            _cli.run_cli(args_noniso)
    finally:
        os.chdir(old_cwd)
    check("BUG-21 显式 --target-version '' 走非隔离共享根目录且不阻塞",
          captured_params.get("target_version") is None and "非版本隔离" in buf_cli3.getvalue(), captured_params)

    # Empty EOF stdin during Pass-2 batch approval defers cleanly (never crashes or auto-approves)
    # while piped "all\n" still works for scripted approval!
    captured_approve = {}
    def _capture_approve_run(params, cfg):
        captured_approve["fn"] = cfg.approve_batch
        return ({"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [],
                 "checked": [], "cancelled": False, "log": []}, False, "s", "d")
    with mock.patch.object(sys, "argv", [
        "mod_migrator.py", "--cli", "--skip-data", "--no-mods",
        "--src-root", mc_dir, "--src-version", "1.20.1-fabric",
        "--target-root", mc_dir, "--target-version", "1.21.1-fabric",
    ]):
        args_pipe = _main.parse_args()
    old_cwd = os.getcwd()
    try:
        os.chdir(td)
        with mock.patch.object(_cli, "run_migration", side_effect=_capture_approve_run), \
             mock.patch("sys.stdout", io.StringIO()):
            _cli.run_cli(args_pipe)
    finally:
        os.chdir(old_cwd)
    dummy_p = PendingApprovalItem(
        source_filename="a.jar",
        local_mod=LocalMod(filename="a.jar", jar_path="", meta={"id": "a", "name": "A"}, sha1=""),
        match_result=MatchResult(action=DecisionAction.NEED_CONFIRM,
                                 final_status=MigrationItemStatus.PENDING_APPROVAL),
        identity=ProjectIdentity(platform="modrinth", project_id="p", title="A"),
        artifact=ReleaseArtifact(platform="modrinth", project_id="p", release_id="v",
                                 version_number="1", filename="a.jar", download_url=""),
        category="identity_uncertain", reason="test",
    )
    with mock.patch("builtins.input", side_effect=EOFError), mock.patch("sys.stdout", io.StringIO()):
        res_eof_batch = captured_approve["fn"]([dummy_p], "warn")
    with mock.patch("builtins.input", return_value="all"), mock.patch("sys.stdout", io.StringIO()):
        res_all_batch = captured_approve["fn"]([dummy_p], "warn")
    check("BUG-21 集中审批遇 EOFError 安全暂缓不崩溃不自动批准", res_eof_batch == [])
    check("BUG-21 集中审批管道输入 'all' 正常生效", res_all_batch == [dummy_p])

# Big folder policy: auto_yes=True defers >5GB by default; allow_big_folders=True migrates!
with tempfile.TemporaryDirectory(prefix="mcmm_big_") as td:
    src_big = os.path.join(td, "src_big")
    dst_big = os.path.join(td, "dst_big")
    os.makedirs(src_big)
    with open(os.path.join(src_big, "data.bin"), "wb") as f:
        f.write(b"payload")

    logs_b, log_b = _collect_logger()
    confirm_called = [0]
    cfg_defer = RunConfig(auto_yes=True, allow_big_folders=False, log=log_b,
                          confirm=lambda p: (confirm_called.__setitem__(0, confirm_called[0] + 1), True)[1])
    cfg_defer.pending_big = [("saves", src_big, dst_big, "overwrite")]
    _mig.migrate_big_folders(cfg_defer)
    check("BUG-21 --yes 默认暂缓 >5GB 大目录且不调用 confirm",
          confirm_called[0] == 0 and not os.path.exists(dst_big) and len(cfg_defer.deferred_big_folders) == 1,
          (confirm_called[0], cfg_defer.deferred_big_folders))

    cfg_allow = RunConfig(auto_yes=True, allow_big_folders=True, log=log_b,
                          confirm=lambda p: (confirm_called.__setitem__(0, confirm_called[0] + 1), False)[1])
    cfg_allow.pending_big = [("saves", src_big, dst_big, "overwrite")]
    _mig.migrate_big_folders(cfg_allow)
    check("BUG-21 --migrate-big-folders 显式授权后自动迁移大目录",
          confirm_called[0] == 0 and os.path.isfile(os.path.join(dst_big, "data.bin")))

# Verify --yes STILL does NOT widen approval to fork / identity_uncertain / compatibility_unknown
def _mk_pending(cat, ident_lvl, compat_st):
    ident = ProjectIdentity(platform="modrinth", project_id="p1", title="M", level=ident_lvl,
                            confidence=0.95 if ident_lvl == IdentityLevel.VERIFIED else 0.7,
                            corroborated=(ident_lvl == IdentityLevel.VERIFIED))
    art = ReleaseArtifact(platform="modrinth", project_id="p1", release_id="v1", version_number="1.0",
                          filename="m.jar", download_url="https://example/m.jar", compat_status=compat_st)
    lm = LocalMod(filename="m.jar", jar_path="", meta={"id": "m", "name": "M"}, sha1="")
    mr = MatchResult(action=DecisionAction.NEED_CONFIRM, final_status=MigrationItemStatus.PENDING_APPROVAL,
                     identity=ident, artifact=art, approval_category=cat)
    return PendingApprovalItem(source_filename="m.jar", local_mod=lm, match_result=mr,
                               identity=ident, artifact=art, category=cat, reason="test")

_, log_y = _collect_logger()
cfg_y = RunConfig(auto_yes=True, log=log_y)
p_relaxed = _mk_pending("version_mismatch", IdentityLevel.VERIFIED, CompatStatus.COMPATIBLE_RELAXED)
p_fork = _mk_pending("fork", IdentityLevel.VERIFIED, CompatStatus.COMPATIBLE_EXACT)
p_unc = _mk_pending("identity_uncertain", IdentityLevel.UNCERTAIN, CompatStatus.COMPATIBLE_EXACT)
p_unk = _mk_pending("compatibility_unknown", IdentityLevel.VERIFIED, CompatStatus.COMPATIBILITY_UNKNOWN)
chosen_y = _mig._select_batch_approvals([p_relaxed, p_fork, p_unc, p_unk], cfg_y)
check("BUG-21 --yes 严格仅批准已确认身份的受限小版本兼容（不放宽 fork/uncertain/unknown）",
      chosen_y == [p_relaxed], [c.category for c in chosen_y])


# =====================================================================
# 7. FI-11: 单文件复制异常隔离、存档数据集完整性标记、全局异常部分报告
# =====================================================================
print("\n== 7. FI-11: 数据复制异常隔离、存档完整性与全局异常部分报告 ==")
with tempfile.TemporaryDirectory(prefix="mcmm_fi11_") as td:
    src_c = os.path.join(td, "src_client")
    dst_c = os.path.join(td, "dst_client")
    os.makedirs(os.path.join(src_c, "config"))
    os.makedirs(os.path.join(src_c, "saves", "world_good"))
    os.makedirs(os.path.join(src_c, "saves", "world_bad"))
    os.makedirs(dst_c)
    with open(os.path.join(src_c, "config", "ok.cfg"), "w") as f:
        f.write("ok=1")
    with open(os.path.join(src_c, "config", "locked.cfg"), "w") as f:
        f.write("locked=1")
    with open(os.path.join(src_c, "saves", "world_good", "level.dat"), "wb") as f:
        f.write(b"goodworld")
    with open(os.path.join(src_c, "saves", "world_bad", "level.dat"), "wb") as f:
        f.write(b"badworld_ok")
    with open(os.path.join(src_c, "saves", "world_bad", "session.lock"), "wb") as f:
        f.write(b"locked_file")
    with open(os.path.join(src_c, "server.properties"), "w") as f:
        f.write("motd=test")

    orig_copy = _mig.copy_file_atomic_cancellable
    def _faulty_copy(s, d, cancel_token=None):
        base = os.path.basename(s)
        if base in ("locked.cfg", "session.lock"):
            raise PermissionError("Simulated lock on " + base)
        return orig_copy(s, d, cancel_token=cancel_token)

    # First test client mode (no server.properties in src_c for client test)
    os.remove(os.path.join(src_c, "server.properties"))
    logs_d, log_d = _collect_logger()
    cfg_d = RunConfig(choices={"config": True, "options": False, "saves": True,
                               "stray": False, "optional": False, "server": True}, log=log_d)
    with mock.patch.object(_mig, "copy_file_atomic_cancellable", side_effect=_faulty_copy):
        migrate_game_data(src_c, dst_c, cfg_d)

    check("FI-11 config 单文件失败隔离，其他独立文件成功复制",
          os.path.isfile(os.path.join(dst_c, "config", "ok.cfg"))
          and not os.path.exists(os.path.join(dst_c, "config", "locked.cfg")))
    check("FI-11 saves 独立世界 world_good 完整复制",
          os.path.isfile(os.path.join(dst_c, "saves", "world_good", "level.dat")))
    bad_world_errs = [e for e in cfg_d.data_errors if e.get("dataset") == "world_bad"]
    check("FI-11 saves 失败世界 world_bad 标记为 incomplete_dataset=True",
          len(bad_world_errs) == 1 and bad_world_errs[0]["incomplete_dataset"] is True, cfg_d.data_errors)
    check("BUG-22 核心层客户端模式忽略 server=True 选项",
          any("客户端模式不适用服务端专属文件" in m for _, m in logs_d))

    # Server mode core enforcement: options=True MUST NOT copy options.txt
    src_s = os.path.join(td, "src_srv")
    dst_s = os.path.join(td, "dst_srv")
    os.makedirs(src_s)
    os.makedirs(dst_s)
    with open(os.path.join(src_s, "server.properties"), "w") as f:
        f.write("motd=srv")
    with open(os.path.join(src_s, "options.txt"), "w") as f:
        f.write("fov:70")
    logs_s, log_s = _collect_logger()
    cfg_s = RunConfig(choices={"config": False, "options": True, "saves": False,
                               "stray": False, "optional": False, "server": True}, log=log_s)
    migrate_game_data(src_s, dst_s, cfg_s)
    check("BUG-22 核心层服务端模式忽略 options=True（不复制 options.txt）",
          not os.path.exists(os.path.join(dst_s, "options.txt"))
          and os.path.isfile(os.path.join(dst_s, "server.properties")))

    # Global fatal error AFTER mods already installed -> partial_report attached + CLI writes partial HTML!
    mc_fatal = os.path.join(td, "mc_fatal")
    src_v = _make_client_instance(mc_fatal, "1.20.1-fabric", "1.20.1", "fabric")
    dst_v = _make_client_instance(mc_fatal, "1.21.1-fabric", "1.21.1", "fabric")
    _make_fabric_jar(os.path.join(src_v, "mods", "alpha.jar"), "alpha", "Alpha", "1.0.0")

    def _fake_mig_mods(src_m, dst_m, mc, ldr, cfg, report, *a, **kw):
        p = os.path.join(dst_m, "alpha-1.21.1.jar")
        _make_fabric_jar(p, "alpha", "Alpha", "1.1.0")
        report["ok"].append(("Alpha", "alpha-1.21.1.jar"))

    params_f = {
        "src_root": mc_fatal, "src_version": "1.20.1-fabric",
        "target_root": mc_fatal, "target_version": "1.21.1-fabric",
        "target_loader": "fabric", "target_mc": "1.21.1",
    }
    _, log_f = _collect_logger()
    cfg_f = RunConfig(auto_yes=True, skip_deps=True, log=log_f)
    caught_exc = None
    with mock.patch.object(_mig, "migrate_mods", side_effect=_fake_mig_mods), \
         mock.patch.object(_mig, "migrate_game_data", side_effect=PermissionError("Target disk read-only")):
        try:
            run_migration(params_f, cfg_f)
        except PermissionError as pe:
            caught_exc = pe
    partial = getattr(caught_exc, "partial_report", None)
    check("FI-11 全局致命异常保留已安装模组并附加 partial_report",
          caught_exc is not None and partial is not None
          and len(partial[0]["ok"]) == 1
          and "Target disk read-only" in partial[0]["fatal_error"]
          and os.path.isfile(os.path.join(dst_v, "mods", "alpha-1.21.1.jar")),
          (caught_exc, partial[0]["fatal_error"] if partial else None))

    old_cwd = os.getcwd()
    try:
        os.chdir(td)
        p_html = write_report_file(partial[0], partial[2], partial[3])
        txt = open(p_html, encoding="utf-8").read()
        check("FI-11 部分迁移 HTML 报告包含异常中止横幅与已安装模组",
              "全局异常中止" in txt and "alpha-1.21.1.jar" in txt)
    finally:
        os.chdir(old_cwd)


# =====================================================================
# 8. OperationCancelled 永不被普通异常吞没
# =====================================================================
print("\n== 8. OperationCancelled 独立语义保障 ==")
tok_ind = CancellationToken()
tok_ind.cancel("user cancelled")
with tempfile.TemporaryDirectory(prefix="mcmm_oc_") as td:
    src_oc = os.path.join(td, "src_oc")
    dst_oc = os.path.join(td, "dst_oc")
    os.makedirs(src_oc)
    with open(os.path.join(src_oc, "a.txt"), "w") as f:
        f.write("x")
    _, log_oc = _collect_logger()
    errs_oc = []
    oc_raised = False
    try:
        copy_tree_overwrite(src_oc, dst_oc, log_oc, cancel_token=tok_ind, errors_out=errs_oc)
    except OperationCancelled:
        oc_raised = True
    check("OperationCancelled 在 copy_tree_overwrite 中穿透且不记入 data_errors",
          oc_raised and len(errs_oc) == 0)

    # Provider also never converts OperationCancelled into ProviderUnavailableError
    mr_prov = ModrinthProvider()
    ctx_oc = QueryContext(cancel_token=tok_ind)
    lm_oc = LocalMod(filename="a.jar", jar_path="", meta={"id": "a", "name": "A"}, sha1="0" * 40)
    oc_prov = False
    with mock.patch.object(_mr, "mr_lookup_sha1", side_effect=OperationCancelled("cancelled")):
        try:
            mr_prov.lookup_by_hash(lm_oc, ctx_oc)
        except OperationCancelled:
            oc_prov = True
    check("OperationCancelled 在 Provider 中直接传播不转成 ProviderUnavailableError", oc_prov)


# =====================================================================
# 9. BUG-22 & FI-11 GUI 专项验证（过滤隐藏项、checked 展示、死代码清除、失败恢复、报告保存失败、二次启动）
# =====================================================================
print("\n== 9. BUG-22 & FI-11 GUI 专项回归 ==")
try:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets, QtCore
    from mc_migrator.gui import MainWindow, MigrateWorker, TaskState

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    win = MainWindow()
    check("BUG-22 死代码 MainWindow._confirm 已移除", not hasattr(MainWindow, "_confirm"))

    # Test S2S mode hides & filters choices["options"] = False
    with tempfile.TemporaryDirectory(prefix="mcmm_gui_") as td:
        srv_src = os.path.join(td, "srv_src")
        srv_dst = os.path.join(td, "srv_dst")
        os.makedirs(os.path.join(srv_src, "mods"))
        os.makedirs(os.path.join(srv_dst, "mods"))
        with open(os.path.join(srv_src, "server.properties"), "w") as f:
            f.write("motd=s")
        with open(os.path.join(srv_dst, "server.properties"), "w") as f:
            f.write("motd=d")

        win.s2s_radio.setChecked(True)
        win.src_root_edit.setText(srv_src)
        win.dst_root_edit.setText(srv_dst)
        win.data_checks["options"].setChecked(True)
        win.data_checks["server"].setChecked(True)
        win.loader_combo.setCurrentIndex(0)
        win.mc_combo.setEditText("1.21.1")

        captured_cfg = {}
        def _fake_worker_run(self):
            captured_cfg["choices"] = dict(self.cfg.choices)
            self.msg_queue.put(("done", {
                "report": {"ok": [], "manual": [], "deps": [], "skipped": [],
                           "duplicates": [], "checked": [("Sodium", "sodium.jar")],
                           "cancelled": False, "data_errors": [], "deferred_big_folders": []},
                "same": True, "src_desc": "s", "dst_desc": "d",
            }))

        old_cwd = os.getcwd()
        try:
            os.chdir(td)
            with mock.patch.object(MigrateWorker, "run", _fake_worker_run):
                win._start()
                deadline = time.time() + 5.0
                while win.task_state == TaskState.RUNNING and time.time() < deadline:
                    app.processEvents()
                    time.sleep(0.02)
            check("BUG-22 GUI 服务端模式过滤隐藏的 options=False",
                  captured_cfg.get("choices", {}).get("options") is False
                  and captured_cfg.get("choices", {}).get("server") is True, captured_cfg)
            log_text = win.log_view.toPlainText()
            check("BUG-22 GUI _on_finished 正确展示 checked 模组且不误报 0 下载",
                  "已检查现有模组 1 个" in log_text and "成功下载 0 个模组" not in log_text, log_text)
        finally:
            os.chdir(old_cwd)

        # Test GUI _on_failed with partial report + report write PermissionError -> recovers & runs Run 2!
        partial_rep = (
            {"ok": [("Alpha", "alpha.jar")], "manual": [], "deps": [], "skipped": [],
             "duplicates": [], "checked": [], "cancelled": False,
             "fatal_error": "PermissionError: disk full", "log": []},
            False, "src", "dst",
        )
        win.log_view.clear()
        with mock.patch.object(QtWidgets.QMessageBox, "critical") as mock_crit, \
             mock.patch("mc_migrator.migrator.write_report_file", side_effect=PermissionError("no write")):
            win._on_failed("PermissionError: disk full", partial=partial_rep)
            app.processEvents()
        check("FI-11 GUI 全局失败 + 报告保存失败不崩溃且恢复可启动状态",
              win.task_state == TaskState.FAILED and win.start_btn.isEnabled()
              and mock_crit.called and "报告保存失败" in win.log_view.toPlainText(),
              (win.task_state, win.start_btn.isEnabled()))

        # Run 2 immediately after failure succeeds cleanly
        run2_done = [False]
        def _fake_run2(self):
            run2_done[0] = True
            self.msg_queue.put(("done", {
                "report": {"ok": [("Beta", "beta.jar")], "manual": [], "deps": [],
                           "skipped": [], "duplicates": [], "checked": [],
                           "cancelled": False, "data_errors": [], "deferred_big_folders": []},
                "same": False, "src_desc": "s", "dst_desc": "d",
            }))
        old_cwd = os.getcwd()
        try:
            os.chdir(td)
            with mock.patch.object(MigrateWorker, "run", _fake_run2):
                win._start()
                deadline = time.time() + 5.0
                while win.task_state == TaskState.RUNNING and time.time() < deadline:
                    app.processEvents()
                    time.sleep(0.02)
            check("FI-11 GUI 失败恢复后可正常开启第二轮迁移",
                  run2_done[0] and win.task_state == TaskState.COMPLETED and win.start_btn.isEnabled())
        finally:
            os.chdir(old_cwd)

    # Sync modal 20-round stress test (rapid, delayed, cancelled) — BUG-22 regression
    tok_m = CancellationToken()
    w_sync = MigrateWorker(
        {"src_root": "", "src_version": None, "target_root": "", "target_version": None,
         "target_loader": "fabric", "target_mc": "1.20.1", "cancel_token": tok_m},
        RunConfig(cancel_token=tok_m),
    )
    results_m = []
    def _responder():
        for i in range(20):
            kind, _prompt = w_sync.msg_queue.get(timeout=2.0)
            assert kind == "confirm"
            if i % 5 == 0:
                time.sleep(0.01)
            w_sync.set_answer(i % 2 == 0)
    t_resp = threading.Thread(target=_responder)
    t_resp.start()
    for i in range(20):
        results_m.append(w_sync.confirm_sync("q%d" % i))
    t_resp.join(3.0)
    check("BUG-22 同步弹窗 20 轮快速/延迟响应无死锁且答案严格一致",
          results_m == [i % 2 == 0 for i in range(20)], results_m)

    win.close()
except ImportError:
    print("  (跳过 GUI 部分：PySide6 未安装)")


# =====================================================================
# 10. Pre-PR 补充回归：源实例只读保护、改名模组识别、网络超时/断连隔离
# =====================================================================
print("\n== 10. Pre-PR 补充回归：源实例完整性、改名模组识别与网络超时隔离 ==")
with tempfile.TemporaryDirectory(prefix="mcmm_prepr_") as td:
    import hashlib

    def _dir_hashes(root_dir):
        out = {}
        for r, _ds, fs in os.walk(root_dir):
            for fn in sorted(fs):
                fp = os.path.join(r, fn)
                rel = os.path.relpath(fp, root_dir)
                out[rel] = hashlib.sha256(open(fp, "rb").read()).hexdigest()
        return out

    # 10a: Renamed JAR (Chinese/random filename) identified via SHA1 AND via metadata+source_url
    renamed_jar = _make_fabric_jar(
        os.path.join(td, "我的自定义重命名模组_xyz999.jar"),
        "sodium", "Sodium", "0.5.8",
        extra={"contact": {"sources": "https://github.com/CaffeineMC/sodium"}},
    )
    lm_ren = _prov.build_local_mod(renamed_jar, parse_mod_jar(renamed_jar))
    target_art = ReleaseArtifact(
        platform="modrinth", project_id="AANobbMI", release_id="v_new",
        version_number="0.6.0", filename="sodium-fabric-0.6.0+mc1.21.1.jar",
        download_url="https://cdn.modrinth.com/data/AANobbMI/versions/v_new/sodium.jar",
        game_versions=["1.21.1"], loaders=["fabric"],
        compat_status=CompatStatus.COMPATIBLE_EXACT,
    )
    class _FakeMRRenamed:
        name = "modrinth"
        def __init__(self, use_hash): self.use_hash = use_hash
        def is_available(self, ctx): return True
        def lookup_by_hash(self, lm, ctx):
            if not self.use_hash:
                return None
            return ProjectIdentity(
                platform="modrinth", project_id="AANobbMI", slug="sodium", title="Sodium",
                source_url="https://github.com/CaffeineMC/sodium",
                level=IdentityLevel.VERIFIED, confidence=1.0, corroborated=True,
                evidences=["modrinth_sha1_exact"],
            )
        def search_candidates(self, lm, target_mc, target_loader, ctx):
            return [ProjectIdentity(
                platform="modrinth", project_id="AANobbMI", slug="sodium", title="Sodium",
                source_url="https://github.com/CaffeineMC/sodium",
                level=IdentityLevel.PROBABLE, confidence=1.0, corroborated=False,
                evidences=["modid 与 Modrinth slug 精确匹配"],
            )]
        def list_releases(self, ident, target_mc, target_loader, ctx):
            return [target_art]
        def get_project_links(self, ident, ctx):
            return {"modrinth": "https://modrinth.com/project/sodium",
                    "source": "https://github.com/CaffeineMC/sodium"}
        def fetch_all_raw_versions(self, pid, ctx):
            return []

    class _NoOpProv:
        def __init__(self, n): self.name = n
        def is_available(self, ctx): return False

    ctx_r1 = QueryContext()
    ctx_r1.cf_available_override = False
    mres_sha = QueryOrchestrator(
        modrinth=_FakeMRRenamed(use_hash=True),
        curseforge=_NoOpProv("curseforge"),
        github=_NoOpProv("github"),
    ).query_mod(lm_ren, "1.21.1", "fabric", ctx_r1, stage_dir=td)
    check("Pre-PR 改名 JAR 通过 SHA1 精确识别并自动通过",
          mres_sha.action == DecisionAction.AUTO_ACCEPT
          and mres_sha.identity is not None and mres_sha.identity.project_id == "AANobbMI",
          (mres_sha.action, mres_sha.reason))

    ctx_r2 = QueryContext()
    ctx_r2.cf_available_override = False
    mres_meta = QueryOrchestrator(
        modrinth=_FakeMRRenamed(use_hash=False),
        curseforge=_NoOpProv("curseforge"),
        github=_NoOpProv("github"),
    ).query_mod(lm_ren, "1.21.1", "fabric", ctx_r2, stage_dir=td)
    check("Pre-PR 改名 JAR 在 SHA1 未命中时通过内部元数据+源码仓库佐证准确识别",
          mres_meta.action == DecisionAction.AUTO_ACCEPT
          and mres_meta.identity is not None and mres_meta.identity.project_id == "AANobbMI",
          (mres_meta.action, mres_meta.reason))

    # 10b: Source instance immutability + ConnectionError/Timeout isolation + temp cleanup
    mc_iso = os.path.join(td, "mc_iso")
    sv = _make_client_instance(mc_iso, "1.20.1-fabric", "1.20.1", "fabric")
    dv = _make_client_instance(mc_iso, "1.21.1-fabric", "1.21.1", "fabric")
    _make_fabric_jar(os.path.join(sv, "mods", "alpha.jar"), "alpha", "Alpha", "1.0.0",
                     extra={"contact": {"sources": "https://github.com/example/alpha"}})
    _make_fabric_jar(os.path.join(sv, "mods", "netfail.jar"), "netfail", "NetFail", "1.0.0")
    os.makedirs(os.path.join(sv, "config"), exist_ok=True)
    with open(os.path.join(sv, "config", "sample.toml"), "w", encoding="utf-8") as f:
        f.write("enabled = true\n")
    # Pre-existing target mod that must NOT be deleted when sibling fails
    existing_target = _make_fabric_jar(os.path.join(dv, "mods", "keep_me.jar"), "keepme", "KeepMe", "1.0.0")
    keep_sha_before = hashlib.sha256(open(existing_target, "rb").read()).hexdigest()
    src_hashes_before = _dir_hashes(sv)

    def _fake_query_mod(self, lm, target_mc, target_loader, ctx, **kw):
        if lm.meta.get("id") == "netfail":
            return MatchResult(
                action=DecisionAction.UNRESOLVED,
                final_status=MigrationItemStatus.SOURCE_UNAVAILABLE,
                reason="网络超时/连接失败，未穷尽查询",
                unavailable_platforms={"modrinth": "ConnectionError: simulated reset"},
                completion_state=QueryCompletionState.PARTIAL_PLATFORM_FAILURE,
            )
        ident = ProjectIdentity(platform="modrinth", project_id="P_ALPHA", slug="alpha", title="Alpha",
                                level=IdentityLevel.VERIFIED, confidence=1.0, corroborated=True)
        art = ReleaseArtifact(platform="modrinth", project_id="P_ALPHA", release_id="v2",
                              version_number="2.0.0", filename="alpha-2.0.0.jar",
                              download_url="https://example.invalid/alpha-2.0.0.jar",
                              game_versions=["1.21.1"], loaders=["fabric"],
                              compat_status=CompatStatus.COMPATIBLE_EXACT)
        return MatchResult(
            action=DecisionAction.AUTO_ACCEPT, final_status=MigrationItemStatus.SUCCESS,
            identity=ident, artifact=art,
            completion_state=QueryCompletionState.COMPLETED_MATCHED,
        )

    def _fake_dl_ok(ver_or_url, dest_dir, **kw):
        p = os.path.join(dest_dir, "alpha-2.0.0.jar")
        _make_fabric_jar(p, "alpha", "Alpha", "2.0.0",
                         extra={"depends": {"minecraft": ">=1.21.1"}})
        return p, None

    _, log_iso = _collect_logger()
    cfg_iso = RunConfig(auto_yes=True, skip_deps=True, print_failures=False, log=log_iso)
    params_iso = {
        "src_root": mc_iso, "src_version": "1.20.1-fabric",
        "target_root": mc_iso, "target_version": "1.21.1-fabric",
        "target_loader": "fabric", "target_mc": "1.21.1",
    }
    with mock.patch.object(QueryOrchestrator, "query_mod", _fake_query_mod), \
         mock.patch.object(_mig, "mr_download_file", _fake_dl_ok):
        rep_iso, _, _, _ = run_migration(params_iso, cfg_iso)

    src_hashes_after = _dir_hashes(sv)
    keep_sha_after = hashlib.sha256(open(existing_target, "rb").read()).hexdigest()
    leftover_tmps = [f for f in os.listdir(os.path.join(dv, "mods")) if ".tmp" in f or f.startswith("mcmm_")]
    check("Pre-PR 源实例全部文件字节级只读未改动 (SHA-256 100% 一致)",
          src_hashes_before == src_hashes_after, (src_hashes_before, src_hashes_after))
    check("Pre-PR 目标实例已有模组未被误删或篡改",
          keep_sha_before == keep_sha_after)
    check("Pre-PR 单个模组网络失败被隔离记录且兄弟模组成功安装",
          len(rep_iso["ok"]) == 1 and rep_iso["ok"][0][1] == "alpha-2.0.0.jar"
          and len(rep_iso["manual"]) == 1 and rep_iso["manual"][0][0] == "netfail.jar"
          and any(u.status == MigrationItemStatus.SOURCE_UNAVAILABLE for u in rep_iso.get("unprocessed", [])),
          (rep_iso["ok"], rep_iso["manual"]))
    check("Pre-PR 迁移结束后目标 mods 目录零临时文件残留", len(leftover_tmps) == 0, leftover_tmps)


print("\n故障恢复与统一异常处理测试完成: 通过 %d 项, 失败 %d 项" % (passed, failed))
sys.exit(0 if failed == 0 else 1)
