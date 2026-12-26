"""Comprehensive deterministic regression test suite for unified cooperative cancellation.

Covers:
- CancellationToken primitives, interruptible sleep, file_transaction() mutex, run_cancellable_pool
- Scenarios A-J across all migration stages (scan, query, download, streaming/429/retry,
  verify-before-install, atomic install/rollback boundary, deps + disk/report consistency,
  modal approval/confirm/conflict dialogs, graph pinning & conflicts, game data & saves & big folders,
  same-dir repair mode, legacy path, CLI SIGINT exit 130, GUI 5-state machine + closeEvent + Run-2)
- Response time measurements across cancellation points
- Zero live network access, zero CurseForge API key usage, 100% isolated temp directories
"""

import io
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import requests

import mc_migrator as mm
import mc_migrator.cancellation as canc
import mc_migrator.cli as cli_mod
import mc_migrator.curseforge as cf
import mc_migrator.file_safety as fs
import mc_migrator.migrator as mig
import mc_migrator.modrinth as mr
import mc_migrator.providers as prov
import mc_migrator.query_models as qm

PASS = 0
FAIL = 0
TIMINGS = {}


def check(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ✓ " + msg)
    else:
        FAIL += 1
        print("  ✗ FAIL: " + msg)


def make_jar_bytes(meta_dict, extra_files=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("fabric.mod.json", json.dumps(meta_dict))
        z.writestr("com/example/Mod.class", b"\xca\xfe\xba\xbe" + b"\x00" * 16)
        for k, v in (extra_files or {}).items():
            z.writestr(k, v)
    return buf.getvalue()


def make_client(root, ver_name, mods_map, *, add_config=True, add_saves=False):
    vdir = os.path.join(root, "versions", ver_name)
    mdir = os.path.join(vdir, "mods")
    os.makedirs(mdir, exist_ok=True)
    with open(os.path.join(vdir, ver_name + ".json"), "w", encoding="utf-8") as f:
        json.dump({
            "id": ver_name,
            "clientVersion": "1.21.4",
            "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
            "libraries": [{"name": "net.fabricmc:fabric-loader:0.16.0"}],
        }, f)
    for fn, meta in mods_map.items():
        with open(os.path.join(mdir, fn), "wb") as f:
            f.write(make_jar_bytes(meta))
    if add_config:
        cdir = os.path.join(vdir, "config")
        os.makedirs(cdir, exist_ok=True)
        with open(os.path.join(cdir, "test.cfg"), "w", encoding="utf-8") as f:
            f.write("setting=1\n")
    if add_saves:
        sdir = os.path.join(vdir, "saves", "World1")
        os.makedirs(sdir, exist_ok=True)
        with open(os.path.join(sdir, "level.dat"), "wb") as f:
            f.write(b"LEVELDATA" * 1024)
    return vdir


def dummy_match(mod_id, filename, *, deps=None, action=qm.DecisionAction.AUTO_ACCEPT,
                approval_category=""):
    ident = qm.ProjectIdentity(
        platform="modrinth", project_id="P_" + mod_id, slug=mod_id,
        title=mod_id, level=qm.IdentityLevel.VERIFIED, confidence=1.0,
        corroborated=True, evidences=["sha1"],
    )
    art = qm.ReleaseArtifact(
        platform="modrinth", project_id="P_" + mod_id, release_id="V_" + mod_id,
        version_number="2.0", filename=filename,
        download_url="https://cdn.invalid/" + filename,
        game_versions=["1.21.4"], loaders=["fabric"],
        dependencies=list(deps or []),
        compat_status=qm.CompatStatus.COMPATIBLE_EXACT,
    )
    st = (qm.MigrationItemStatus.SUCCESS if action == qm.DecisionAction.AUTO_ACCEPT
          else qm.MigrationItemStatus.PENDING_APPROVAL)
    return qm.MatchResult(
        action=action, final_status=st, identity=ident, artifact=art,
        reason="sha1 精确命中" if action == qm.DecisionAction.AUTO_ACCEPT else "需人工确认",
        attempted_platforms=["modrinth"],
        approval_category=approval_category,
        completion_state=qm.QueryCompletionState.COMPLETED_MATCHED,
    )


def save_hooks():
    return {
        "parse": mig.parse_mod_jar,
        "query": mig.QueryOrchestrator.query_mod,
        "mr_dl": mr.mr_download_file,
        "mig_dl": mig.mr_download_file,
        "orig_dl": prov._ORIG_MR_DOWNLOAD_FILE,
        "mr_ver": mr.mr_versions,
        "mr_get": mr.mr_get,
        "mr_sess_get": mr._SESSION.get,
        "cf_sess_get": cf._SESSION.get,
        "cf_sess_post": cf._SESSION.post,
        "cf_key": cf.CF_API_KEY,
        "install_mod": mig.install_mod_file,
        "replace_mod": mig.replace_installed_mod,
        "pin": mig._pin_dependency_versions,
        "auto_conf": mig.auto_resolve_conflicts,
        "match_legacy": mig.match_to_project,
        "pick_legacy": mig.pick_version,
        "lookup_sha1": mig.mr_lookup_sha1,
        "mr_lookup_sha1": mr.mr_lookup_sha1,
    }


def restore_hooks(saved):
    mig.parse_mod_jar = saved["parse"]
    mig.QueryOrchestrator.query_mod = saved["query"]
    mr.mr_download_file = saved["mr_dl"]
    mig.mr_download_file = saved["mig_dl"]
    prov._ORIG_MR_DOWNLOAD_FILE = saved["orig_dl"]
    mr.mr_versions = saved["mr_ver"]
    mr.mr_get = saved["mr_get"]
    mr._SESSION.get = saved["mr_sess_get"]
    cf._SESSION.get = saved["cf_sess_get"]
    cf._SESSION.post = saved["cf_sess_post"]
    cf.CF_API_KEY = saved["cf_key"]
    mig.install_mod_file = saved["install_mod"]
    mig.replace_installed_mod = saved["replace_mod"]
    mig._pin_dependency_versions = saved["pin"]
    mig.auto_resolve_conflicts = saved["auto_conf"]
    mig.match_to_project = saved["match_legacy"]
    mig.pick_version = saved["pick_legacy"]
    mig.mr_lookup_sha1 = saved["lookup_sha1"]
    mr.mr_lookup_sha1 = saved["mr_lookup_sha1"]


# ======================================================================
# 1. CancellationToken & run_cancellable_pool primitives
# ======================================================================
def test_primitives():
    print("== 1. CancellationToken 与可取消线程池原语 ==")
    tok1 = canc.CancellationToken()
    tok2 = canc.CancellationToken()
    tok1.cancel("run1 stopped")
    check(tok1.is_cancelled() and not tok2.is_cancelled(), "独立 CancellationToken 互不污染")

    # Interruptible wait_or_raise exits promptly
    tok = canc.CancellationToken()
    t0 = time.monotonic()
    threading.Timer(0.05, lambda: tok.cancel("wake")).start()
    caught = False
    try:
        tok.wait_or_raise(30.0)
    except canc.OperationCancelled:
        caught = True
    dt = time.monotonic() - t0
    TIMINGS["interruptible_wait_sec"] = round(dt, 4)
    check(caught and dt < 0.5, "可中断等待在 %.3fs 内立即响应（而非等待 30s）" % dt)

    # file_transaction mutex coordination
    tok_tx = canc.CancellationToken()
    entered = threading.Event()
    proceed = threading.Event()
    tx_done = threading.Event()

    def _tx_worker():
        with tok_tx.file_transaction():
            entered.set()
            proceed.wait(timeout=2)
        tx_done.set()

    th = threading.Thread(target=_tx_worker)
    th.start()
    entered.wait(timeout=2)
    tok_tx.cancel("mid-tx cancel")
    check(tok_tx.active_transactions == 1, "已开始的 file_transaction 不被强行中止")
    proceed.set()
    th.join(timeout=2)
    check(tx_done.is_set() and tok_tx.active_transactions == 0, "已开始的 file_transaction 安全完成")

    refused = False
    try:
        with tok_tx.file_transaction():
            pass
    except canc.OperationCancelled:
        refused = True
    check(refused, "取消后再尝试开启新 file_transaction 被立即拒绝")

    # run_cancellable_pool cancels queued tasks and classifies accurately
    tok_p = canc.CancellationToken()
    started = []
    gate = threading.Event()

    def _w(x):
        started.append(x)
        if x == 0:
            gate.set()
            tok_p.wait_or_raise(5.0)
        else:
            tok_p.wait_or_raise(5.0)
        return x

    def _trigger():
        gate.wait(timeout=2)
        time.sleep(0.05)
        tok_p.cancel("stop pool")

    t_tr = threading.Thread(target=_trigger)
    t_tr.start()
    t0 = time.monotonic()
    out = canc.run_cancellable_pool(2, list(range(10)), _w, tok_p, poll_interval=0.02)
    t_tr.join(timeout=2)
    dt_p = time.monotonic() - t0
    TIMINGS["pool_cancel_queued_sec"] = round(dt_p, 4)
    check(out["cancelled"], "run_cancellable_pool 标记 cancelled=True")
    check(len(started) <= 2, "有界提交仅启动 <= max_workers 个任务 (实际=%d)" % len(started))
    check(len(out["not_started"]) >= 8, "未启动任务准确记入 not_started (%d/10)" % len(out["not_started"]))
    check(len(out["cancelled_in_flight"]) >= 1, "执行中被取消任务准确记入 cancelled_in_flight")
    check(dt_p < 0.6, "线程池在 %.3fs 内取消排队任务并全部退出" % dt_p)


# ======================================================================
# 2. Network cancellation: streaming, HTTP 429, retries, CF, mcmod
# ======================================================================
def test_network_cancellation(saved, tmp):
    print("== 2. 网络操作取消（流式下载 / 429 限流 / 重试 / CF / mcmod）==")
    restore_hooks(saved)

    # 2a. Streaming download chunk-level cancellation + resource close + tmp cleanup
    tok = canc.CancellationToken()
    chunks_after = [0]
    resp_closed = [False]

    class SlowStreamResp:
        status_code = 200
        headers = {"content-length": str(20 * 1024)}
        def raise_for_status(self): pass
        def __enter__(self): return self
        def __exit__(self, *a):
            resp_closed[0] = True
        def iter_content(self, chunk_size=65536):
            for i in range(20):
                time.sleep(0.02)
                if i == 2:
                    tok.cancel("stop stream")
                elif tok.is_cancelled():
                    chunks_after[0] += 1
                yield b"A" * 1024

    mr._SESSION.get = lambda *a, **k: SlowStreamResp()
    d_dir = os.path.join(tmp, "net_stream")
    os.makedirs(d_dir, exist_ok=True)
    t0 = time.monotonic()
    caught = False
    try:
        mr.mr_download_file(
            {"files": [{"primary": True, "filename": "big.jar", "url": "https://cdn.invalid/big.jar"}]},
            d_dir, cancel_token=tok,
        )
    except canc.OperationCancelled:
        caught = True
    dt = time.monotonic() - t0
    TIMINGS["streaming_download_cancel_sec"] = round(dt, 4)
    check(caught, "mr_download_file 在流式分块期间抛出 OperationCancelled")
    check(chunks_after[0] == 0, "取消后不再继续读取后续数据块 (after=%d)" % chunks_after[0])
    check(resp_closed[0], "取消后响应对象正常关闭释放连接")
    check(os.listdir(d_dir) == [], "取消的未完成下载绝不落盘目标目录")

    # 2b. Modrinth HTTP 429 Retry-After: 60s interruptible wait
    restore_hooks(saved)
    mr._RATE_UNTIL = 0.0
    tok429 = canc.CancellationToken()
    mr_calls = [0]

    class Resp429:
        status_code = 429
        headers = {"Retry-After": "60"}
        def raise_for_status(self): pass

    def _fake_429(*a, **k):
        mr_calls[0] += 1
        return Resp429()

    mr._SESSION.get = _fake_429
    threading.Timer(0.06, lambda: tok429.cancel("cancel 429")).start()
    t0 = time.monotonic()
    caught_429 = False
    try:
        mr.mr_get("project/sodium", cancel_token=tok429)
    except canc.OperationCancelled:
        caught_429 = True
    dt_429 = time.monotonic() - t0
    TIMINGS["http_429_cancel_sec"] = round(dt_429, 4)
    check(caught_429 and dt_429 < 0.5, "Modrinth 429 (Retry-After=60s) 在 %.3fs 内立即退出" % dt_429)
    check(mr_calls[0] == 1, "取消后不触发无意义重试 (calls=%d)" % mr_calls[0])
    mr._RATE_UNTIL = 0.0

    # 2c. Modrinth network retry backoff interruptible
    restore_hooks(saved)
    tok_rt = canc.CancellationToken()
    rt_calls = [0]
    def _fake_net_err(*a, **k):
        rt_calls[0] += 1
        raise requests.ConnectionError("boom")
    mr._SESSION.get = _fake_net_err
    threading.Timer(0.06, lambda: tok_rt.cancel("cancel retry")).start()
    t0 = time.monotonic()
    caught_rt = False
    try:
        mr.mr_get("project/sodium", retries=3, cancel_token=tok_rt)
    except canc.OperationCancelled:
        caught_rt = True
    dt_rt = time.monotonic() - t0
    check(caught_rt and dt_rt < 0.5 and rt_calls[0] == 1,
          "Modrinth 重试退避在 %.3fs 内取消且不继续重试" % dt_rt)

    # 2d. CurseForge HTTP 429 interruptible wait (offline stub, zero real key usage)
    restore_hooks(saved)
    tok_cf = canc.CancellationToken()
    cf.CF_API_KEY = "offline-test-dummy-key"
    cf._SESSION.get = lambda *a, **k: Resp429()
    threading.Timer(0.06, lambda: tok_cf.cancel("cancel cf")).start()
    t0 = time.monotonic()
    caught_cf = False
    try:
        cf._cf_request("GET", "mods/123", raise_unavailable=True, cancel_token=tok_cf)
    except canc.OperationCancelled:
        caught_cf = True
    dt_cf = time.monotonic() - t0
    check(caught_cf and dt_cf < 0.5, "CurseForge 429 在 %.3fs 内取消且不触发平台熔断" % dt_cf)

    # 2e. McmodLocator interruptible retry wait
    restore_hooks(saved)
    tok_mc = canc.CancellationToken()
    mr._SESSION.get = lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("offline"))
    ctx_mc = prov.QueryContext(cancel_token=tok_mc)
    lm_mc = qm.LocalMod(jar_path="", filename="x.jar", meta={"id": "x", "name": "TestMod"}, sha1="0" * 40)
    threading.Timer(0.06, lambda: tok_mc.cancel("cancel mcmod")).start()
    t0 = time.monotonic()
    caught_mc = False
    try:
        prov.McmodLocator().locate(lm_mc, ctx_mc)
    except canc.OperationCancelled:
        caught_mc = True
    dt_mc = time.monotonic() - t0
    check(caught_mc and dt_mc < 0.5, "McmodLocator 重试等待在 %.3fs 内取消" % dt_mc)

    # 2f. Blocking HTTP read completes within bounded timeout (simulated socket block)
    restore_hooks(saved)
    tok_blk = canc.CancellationToken()
    blk_done = threading.Event()
    def _slow_get(*a, **k):
        time.sleep(0.18)
        blk_done.set()
        raise requests.ReadTimeout("simulated bounded timeout")
    mr._SESSION.get = _slow_get
    threading.Timer(0.03, lambda: tok_blk.cancel("stop blocked")).start()
    t0 = time.monotonic()
    caught_blk = False
    try:
        mr.mr_get("project/slow", retries=3, cancel_token=tok_blk)
    except canc.OperationCancelled:
        caught_blk = True
    dt_blk = time.monotonic() - t0
    TIMINGS["blocked_http_unwind_sec"] = round(dt_blk, 4)
    check(caught_blk and blk_done.is_set() and dt_blk < 0.5,
          "阻塞 HTTP 请求返回后立即识别取消并跳过重试 (%.3fs)" % dt_blk)


# ======================================================================
# 3. Migration Stage Gates (A, B, C, E, F, G, I, Repair, Game Data, Legacy)
# ======================================================================
def test_migration_stages(saved, tmp):
    print("== 3. 全迁移阶段取消门控与文件事务保护 ==")

    # --- A. Scan stage ---
    restore_hooks(saved)
    src_a = os.path.join(tmp, "a_src")
    dst_a = os.path.join(tmp, "a_dst")
    make_client(src_a, "1.21.4-fab", {"m%02d.jar" % i: {"id": "m%02d" % i, "name": "M%02d" % i, "version": "1.0"} for i in range(6)})
    make_client(dst_a, "1.21.4-fab", {}, add_config=False)
    tok_a = canc.CancellationToken()
    parsed_after = [0]
    orig_parse = saved["parse"]
    def slow_parse(path, **kw):
        if tok_a.is_cancelled():
            parsed_after[0] += 1
        time.sleep(0.06)
        if os.path.basename(path) == "m00.jar":
            tok_a.cancel("stop scan")
        return orig_parse(path, **kw)
    mig.parse_mod_jar = slow_parse
    queries_a = [0]
    mig.QueryOrchestrator.query_mod = lambda self, lm, *a, **k: (queries_a.__setitem__(0, queries_a[0] + 1), dummy_match("x", "x.jar"))[1]
    rep_a, _, _, _ = mig.run_migration({
        "src_root": src_a, "src_version": "1.21.4-fab",
        "target_root": dst_a, "target_version": "1.21.4-fab",
        "src_force_isolated": False, "src_is_server": False, "target_force_isolated": False,
        "target_loader": "fabric", "target_mc": "1.21.4", "cancel_token": tok_a,
    }, mm.RunConfig(analysis_threads=1, download_threads=2, skip_deps=True,
                    choices={k: (k == "config") for k in mm.CHOICE_KEYS},
                    log=mm.Logger(lambda m, l="info": None)))
    check(rep_a["cancelled"] and rep_a["cancel_stage"] == "scan", "场景 A：扫描阶段取消标记准确")
    check(parsed_after[0] == 0 and queries_a[0] == 0, "场景 A：取消后不再扫描剩余 JAR 也不进入查询")
    check(not os.path.exists(os.path.join(dst_a, "versions", "1.21.4-fab", "config", "test.cfg")),
          "场景 A：取消后不迁移 config 目录")
    check(len(rep_a["cancelled_not_started"]) >= 5, "场景 A：未扫描模组记入 cancelled_not_started")

    # --- B. Query stage ---
    restore_hooks(saved)
    src_b = os.path.join(tmp, "b_src")
    dst_b = os.path.join(tmp, "b_dst")
    make_client(src_b, "1.21.4-fab", {"m%02d.jar" % i: {"id": "m%02d" % i, "name": "M%02d" % i, "version": "1.0"} for i in range(6)})
    make_client(dst_b, "1.21.4-fab", {}, add_config=False)
    tok_b = canc.CancellationToken()
    q_after = [0]
    dl_b = []
    def slow_q_b(self, lm, *a, **k):
        if tok_b.is_cancelled():
            q_after[0] += 1
        if lm.filename == "m00.jar":
            tok_b.cancel("stop query")
            tok_b.raise_if_cancelled()
        time.sleep(0.05)
        return dummy_match(lm.meta["id"], lm.filename)
    mig.QueryOrchestrator.query_mod = slow_q_b
    mr.mr_download_file = mig.mr_download_file = lambda fi, d, ua=None: (dl_b.append(fi), (None, "should not run"))[1]
    rep_b, _, _, _ = mig.run_migration({
        "src_root": src_b, "src_version": "1.21.4-fab",
        "target_root": dst_b, "target_version": "1.21.4-fab",
        "src_force_isolated": False, "src_is_server": False, "target_force_isolated": False,
        "target_loader": "fabric", "target_mc": "1.21.4", "cancel_token": tok_b,
    }, mm.RunConfig(analysis_threads=1, download_threads=2, skip_deps=True,
                    choices={k: (k == "config") for k in mm.CHOICE_KEYS},
                    log=mm.Logger(lambda m, l="info": None)))
    check(rep_b["cancelled"] and rep_b["cancel_stage"] == "query", "场景 B：查询阶段取消标记准确")
    check(q_after[0] == 0 and len(dl_b) == 0, "场景 B：取消后绝不继续查询也绝不进入 Stage 3 下载")
    check(not os.path.exists(os.path.join(dst_b, "versions", "1.21.4-fab", "config", "test.cfg")),
          "场景 B：取消后不迁移 config 目录")

    # --- C. Multi-thread download stage (8 mods, 2 threads) ---
    restore_hooks(saved)
    src_c = os.path.join(tmp, "c_src")
    dst_c = os.path.join(tmp, "c_dst")
    make_client(src_c, "1.21.4-fab", {"m%02d.jar" % i: {"id": "m%02d" % i, "name": "M%02d" % i, "version": "1.0"} for i in range(8)})
    make_client(dst_c, "1.21.4-fab", {}, add_config=False)
    tok_c = canc.CancellationToken()
    mig.QueryOrchestrator.query_mod = lambda self, lm, *a, **k: dummy_match(lm.meta["id"], lm.filename)
    dl_after_c = [0]
    stop_ts_c = [0.0]
    def slow_dl_c(fi, d, ua=None):
        fn = fi["files"][0]["filename"]
        if tok_c.is_cancelled():
            dl_after_c[0] += 1
            tok_c.raise_if_cancelled()
        if fn == "m00.jar":
            stop_ts_c[0] = time.monotonic()
            tok_c.cancel("stop dl")
        tok_c.wait_or_raise(0.25)
        p = os.path.join(d, fn)
        open(p, "wb").write(make_jar_bytes({"id": fn[:-4], "name": fn[:-4], "version": "2.0", "depends": {"minecraft": "1.21.4"}}))
        return p, None
    mr.mr_download_file = mig.mr_download_file = slow_dl_c
    rep_c, _, _, _ = mig.run_migration({
        "src_root": src_c, "src_version": "1.21.4-fab",
        "target_root": dst_c, "target_version": "1.21.4-fab",
        "src_force_isolated": False, "src_is_server": False, "target_force_isolated": False,
        "target_loader": "fabric", "target_mc": "1.21.4", "cancel_token": tok_c,
    }, mm.RunConfig(analysis_threads=4, download_threads=2, skip_deps=True,
                    choices={k: (k == "config") for k in mm.CHOICE_KEYS},
                    log=mm.Logger(lambda m, l="info": None)))
    dt_c = time.monotonic() - stop_ts_c[0]
    check(rep_c["cancelled"] and rep_c["cancel_stage"] == "download", "场景 C：下载阶段取消标记准确")
    check(dl_after_c[0] == 0, "场景 C：零排队下载在取消后启动 (after=%d)" % dl_after_c[0])
    check(dt_c < 0.4, "场景 C：8 模组下载池在 %.3fs 内退出（无排队拖尾）" % dt_c)
    check(not os.path.exists(os.path.join(dst_c, "versions", "1.21.4-fab", "config", "test.cfg")),
          "场景 C：取消后不复制 config 目录")
    check(len(rep_c["cancelled_not_started"]) >= 6, "场景 C：未开始下载模组准确记入 cancelled_not_started")

    # --- E. Stop after verification, right before install ---
    restore_hooks(saved)
    src_e = os.path.join(tmp, "e_src")
    dst_e = os.path.join(tmp, "e_dst")
    make_client(src_e, "1.21.4-fab", {"m0.jar": {"id": "m0", "name": "M0", "version": "1.0"}})
    make_client(dst_e, "1.21.4-fab", {}, add_config=False)
    tok_e = canc.CancellationToken()
    mig.QueryOrchestrator.query_mod = lambda self, lm, *a, **k: dummy_match("m0", "m0-2.0.jar")
    def dl_e(fi, d, ua=None):
        p = os.path.join(d, "m0-2.0.jar")
        open(p, "wb").write(make_jar_bytes({"id": "m0", "name": "M0", "version": "2.0", "depends": {"minecraft": "1.21.4"}}))
        tok_e.cancel("stop right after verify")
        return p, None
    mr.mr_download_file = mig.mr_download_file = dl_e
    rep_e, _, _, _ = mig.run_migration({
        "src_root": src_e, "src_version": "1.21.4-fab",
        "target_root": dst_e, "target_version": "1.21.4-fab",
        "src_force_isolated": False, "src_is_server": False, "target_force_isolated": False,
        "target_loader": "fabric", "target_mc": "1.21.4", "cancel_token": tok_e,
    }, mm.RunConfig(download_threads=1, skip_deps=True, choices={k: False for k in mm.CHOICE_KEYS},
                    log=mm.Logger(lambda m, l="info": None)))
    check(os.listdir(os.path.join(dst_e, "versions", "1.21.4-fab", "mods")) == [],
          "场景 E：校验后安装前取消，零文件写入目标 mods/")

    # --- F. File transaction boundary: atomic completion & rollback preservation ---
    restore_hooks(saved)
    src_f = os.path.join(tmp, "f_src")
    dst_f = os.path.join(tmp, "f_dst")
    make_client(src_f, "1.21.4-fab", {
        "m0.jar": {"id": "m0", "name": "M0", "version": "1.0"},
        "m1.jar": {"id": "m1", "name": "M1", "version": "1.0"},
    })
    vdir_f = make_client(dst_f, "1.21.4-fab", {"keep.jar": {"id": "keep", "name": "Keep", "version": "1.0"}}, add_config=False)
    keep_path = os.path.join(vdir_f, "mods", "keep.jar")
    keep_sha_before = fs.file_sha1(keep_path)
    tok_f = canc.CancellationToken()
    mig.QueryOrchestrator.query_mod = lambda self, lm, *a, **k: dummy_match(lm.meta["id"], lm.filename)
    def dl_f(fi, d, ua=None):
        fn = fi["files"][0]["filename"]
        p = os.path.join(d, fn)
        open(p, "wb").write(make_jar_bytes({"id": fn[:-4], "name": fn[:-4], "version": "2.0", "depends": {"minecraft": "1.21.4"}}))
        return p, None
    orig_inst = saved["install_mod"]
    def wrap_inst(src_p, dest_d, *a, **k):
        t_tx0 = time.monotonic()
        tok_f.cancel("mid-tx")  # Cancel arrives DURING atomic install of m0!
        res = orig_inst(src_p, dest_d, *a, **k)
        TIMINGS["file_tx_finish_sec"] = round(time.monotonic() - t_tx0, 5)
        return res
    mr.mr_download_file = mig.mr_download_file = dl_f
    mig.install_mod_file = wrap_inst
    rep_f, _, _, _ = mig.run_migration({
        "src_root": src_f, "src_version": "1.21.4-fab",
        "target_root": dst_f, "target_version": "1.21.4-fab",
        "src_force_isolated": False, "src_is_server": False, "target_force_isolated": False,
        "target_loader": "fabric", "target_mc": "1.21.4", "cancel_token": tok_f,
    }, mm.RunConfig(download_threads=1, skip_deps=True, choices={k: False for k in mm.CHOICE_KEYS},
                    log=mm.Logger(lambda m, l="info": None)))
    f_files = sorted(os.listdir(os.path.join(vdir_f, "mods")))
    check("m0.jar" in f_files and "m1.jar" not in f_files,
          "场景 F：已进入原子事务的 m0.jar 安全完成，后续 m1.jar 不再启动安装 (%s)" % f_files)
    check(all(zipfile.is_zipfile(os.path.join(vdir_f, "mods", x)) for x in f_files),
          "场景 F：所有落盘 JAR 均为完整有效 ZIP")
    check(not any(x.endswith(".tmp") or x.startswith(".mcmm_") for x in f_files),
          "场景 F：目标 mods/ 零 .tmp/.mcmm_ 残留")
    check(fs.file_sha1(keep_path) == keep_sha_before, "场景 F：已有未涉及模组 SHA1 100% 不变")
    check([f for _n, f in rep_f["ok"]] == ["m0.jar"], "场景 F：已安全落盘且无依赖待补的 m0.jar 准确记入 ok")

    # --- G. Dep stage cancel + disk-to-report consistency (partial_installed!) ---
    restore_hooks(saved)
    src_g = os.path.join(tmp, "g_src")
    dst_g = os.path.join(tmp, "g_dst")
    make_client(src_g, "1.21.4-fab", {
        "main.jar": {"id": "main", "name": "Main", "version": "1.0"},
        "nodep.jar": {"id": "nodep", "name": "NoDep", "version": "1.0"},
    })
    vdir_g = make_client(dst_g, "1.21.4-fab", {}, add_config=False)
    tok_g = canc.CancellationToken()
    deps_g = [qm.ArtifactDependency("modrinth", "DEP%d" % i, required=True) for i in range(4)]
    mig.QueryOrchestrator.query_mod = lambda self, lm, *a, **k: (
        dummy_match("main", "main-2.0.jar", deps=deps_g) if lm.filename == "main.jar"
        else dummy_match("nodep", "nodep-2.0.jar", deps=[])
    )
    mr.mr_versions = lambda pid, mc=None, ldr=None: [{
        "id": "v_" + pid, "version_number": "1.0", "date_published": "2026-06-01",
        "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
        "files": [{"primary": True, "filename": pid.lower() + ".jar", "url": "https://mr.invalid/" + pid}],
    }]
    deps_after_g = []
    def dl_g(fi, d, ua=None):
        fn = fi["files"][0]["filename"]
        if fn.startswith("dep"):
            if tok_g.is_cancelled():
                deps_after_g.append(fn)
                tok_g.raise_if_cancelled()
            tok_g.cancel("stop deps")
            tok_g.raise_if_cancelled()
        p = os.path.join(d, fn)
        open(p, "wb").write(make_jar_bytes({"id": fn[:-4], "name": fn[:-4], "version": "2.0", "depends": {"minecraft": "1.21.4"}}))
        return p, None
    mr.mr_download_file = mig.mr_download_file = dl_g
    rep_g, _, src_desc_g, dst_desc_g = mig.run_migration({
        "src_root": src_g, "src_version": "1.21.4-fab",
        "target_root": dst_g, "target_version": "1.21.4-fab",
        "src_force_isolated": False, "src_is_server": False, "target_force_isolated": False,
        "target_loader": "fabric", "target_mc": "1.21.4", "cancel_token": tok_g,
    }, mm.RunConfig(download_threads=1, skip_deps=False,
                    choices={k: (k == "config") for k in mm.CHOICE_KEYS},
                    log=mm.Logger(lambda m, l="info": None)))
    g_disk = sorted(os.listdir(os.path.join(vdir_g, "mods")))
    g_reported_on_disk = sorted([f for _n, f in rep_g["ok"]] + [f for _n, f, _s, _note in rep_g["partial_installed"]])
    check(rep_g["cancelled"] and rep_g["cancel_stage"] == "deps", "场景 G：依赖阶段取消标记准确")
    check(deps_after_g == [], "场景 G：取消后不再下载剩余排队依赖")
    check([f for _n, f in rep_g["ok"]] == ["nodep-2.0.jar"], "场景 G：无依赖模组保留在 ok")
    check([f for _n, f, _s, _note in rep_g["partial_installed"]] == ["main-2.0.jar"],
          "场景 G：已装主文件但依赖未完成的模组准确归入 partial_installed")
    check(g_disk == g_reported_on_disk,
          "场景 G：磁盘实际落盘文件与报告 (ok + partial_installed) 100%% 一致 (%s)" % g_disk)
    check(rep_g["manual"] == [], "场景 G：取消不污染 manual 真实失败清单")
    check(not os.path.exists(os.path.join(vdir_g, "config", "test.cfg")), "场景 G：取消后不复制 config")

    # Verify HTML partial report rendering
    orig_cwd = os.getcwd()
    os.chdir(tmp)
    try:
        rep_path = mig.write_report_file(rep_g, src_desc_g, dst_desc_g)
        html_txt = open(rep_path, encoding="utf-8").read()
        check("任务已由用户取消" in html_txt and "已安装主文件但依赖尚未完成" in html_txt
              and "main-2.0.jar" in html_txt and "nodep-2.0.jar" in html_txt,
              "场景 G：部分迁移 HTML 报告清晰展示取消态、完整成功与主文件已装/依赖待补")
    finally:
        os.chdir(orig_cwd)

    # --- I. Pinning & Conflict detection/resolution stage ---
    restore_hooks(saved)
    src_i = os.path.join(tmp, "i_src")
    dst_i = os.path.join(tmp, "i_dst")
    make_client(src_i, "1.21.4-fab", {
        "a.jar": {"id": "a", "name": "A", "version": "1.0"},
        "b.jar": {"id": "b", "name": "B", "version": "1.0"},
        "c.jar": {"id": "c", "name": "C", "version": "1.0"},
    })
    make_client(dst_i, "1.21.4-fab", {}, add_config=False)
    tok_i = canc.CancellationToken()
    mig.QueryOrchestrator.query_mod = lambda self, lm, *a, **k: dummy_match(lm.meta["id"], lm.filename)
    def dl_i(fi, d, ua=None):
        fn = fi["files"][0]["filename"]
        p = os.path.join(d, fn)
        if fn == "a.jar":
            meta = {"id": "a", "name": "A", "version": "1.0", "depends": {"minecraft": "1.21.4", "b": "*"}}
        elif fn == "b.jar":
            meta = {"id": "b", "name": "B", "version": "1.0", "depends": {"minecraft": "1.21.4"}}
        else:
            meta = {"id": "c", "name": "C", "version": "1.0", "depends": {"minecraft": "1.21.4"}, "breaks": {"b": "*"}}
        open(p, "wb").write(make_jar_bytes(meta))
        return p, None
    mr.mr_download_file = mig.mr_download_file = dl_i
    mr.mr_versions = lambda *a, **k: []
    auto_called_i = [0]
    conflict_cb_i = [0]
    orig_pin = saved["pin"]
    def trigger_at_pin(g, *a, **k):
        tok_i.cancel("stop at pin")
        return orig_pin(g, *a, **k)
    mig._pin_dependency_versions = trigger_at_pin
    mig.auto_resolve_conflicts = lambda *a, **k: auto_called_i.__setitem__(0, auto_called_i[0] + 1)
    cfg_i = mm.RunConfig(download_threads=1, skip_deps=True, choices={k: False for k in mm.CHOICE_KEYS},
                         log=mm.Logger(lambda m, l="info": None))
    cfg_i.on_conflicts = lambda cs: (conflict_cb_i.__setitem__(0, conflict_cb_i[0] + 1), "skip")[1]
    rep_i, _, _, _ = mig.run_migration({
        "src_root": src_i, "src_version": "1.21.4-fab",
        "target_root": dst_i, "target_version": "1.21.4-fab",
        "src_force_isolated": False, "src_is_server": False, "target_force_isolated": False,
        "target_loader": "fabric", "target_mc": "1.21.4", "cancel_token": tok_i,
    }, cfg_i)
    check(rep_i["cancelled"] and auto_called_i[0] == 0 and conflict_cb_i[0] == 0,
          "场景 I：版本固定阶段取消后跳过冲突自动替换与冲突弹窗回调")

    # --- Same-dir repair mode ---
    restore_hooks(saved)
    rep_dir = os.path.join(tmp, "repair_mc")
    vdir_r = make_client(rep_dir, "1.21.4-fab", {
        "r%02d.jar" % i: {"id": "r%02d" % i, "name": "R%02d" % i, "version": "1.0"} for i in range(6)
    })
    tok_r = canc.CancellationToken()
    sha_calls_r = [0]
    def slow_sha(sha):
        sha_calls_r[0] += 1
        tok_r.cancel("stop repair")
        tok_r.raise_if_cancelled()
        return None
    mig.mr_lookup_sha1 = mr.mr_lookup_sha1 = slow_sha
    rep_r, _, _, _ = mig.run_migration({
        "src_root": rep_dir, "src_version": "1.21.4-fab",
        "target_root": rep_dir, "target_version": "1.21.4-fab",
        "src_force_isolated": False, "src_is_server": False, "target_force_isolated": False,
        "target_loader": "fabric", "target_mc": "1.21.4", "cancel_token": tok_r,
    }, mm.RunConfig(analysis_threads=1, skip_deps=True, choices={k: False for k in mm.CHOICE_KEYS},
                    log=mm.Logger(lambda m, l="info": None)))
    check(rep_r["cancelled"] and rep_r["cancel_stage"] == "repair" and sha_calls_r[0] == 1,
          "同目录修复模式响应取消并立即停止后续 SHA1 查询")

    # --- Game data, saves, big folders atomic cancellable copy ---
    restore_hooks(saved)
    gd_src = os.path.join(tmp, "gd_src")
    gd_dst = os.path.join(tmp, "gd_dst")
    os.makedirs(os.path.join(gd_src, "config"), exist_ok=True)
    os.makedirs(os.path.join(gd_dst, "config"), exist_ok=True)
    # Create a multi-chunk file (~1MB) + existing destination file to test zero-truncation on mid-file cancel
    big_src_file = os.path.join(gd_src, "config", "large.bin")
    big_dst_file = os.path.join(gd_dst, "config", "large.bin")
    open(big_src_file, "wb").write(b"NEWDATA!" * (128 * 1024))  # 1MB
    open(big_dst_file, "wb").write(b"OLD_INTACT_CONTENT")
    old_sha = fs.file_sha1(big_dst_file)

    tok_cp = canc.CancellationToken()
    orig_copy_atomic = fs.copy_file_atomic_cancellable
    # Cancel mid-chunk using a tiny chunk_size and timer or token cancel inside wrapper
    tok_cp2 = canc.CancellationToken()
    chunks_seen = [0]
    orig_open = open
    # Direct chunk cancel test:
    class CancelAfter2Chunks(canc.CancellationToken):
        def raise_if_cancelled(self):
            chunks_seen[0] += 1
            if chunks_seen[0] >= 3:
                self.cancel("mid-copy")
            super().raise_if_cancelled()

    tok_mid = CancelAfter2Chunks()
    caught_cp = False
    try:
        fs.copy_file_atomic_cancellable(big_src_file, big_dst_file, cancel_token=tok_mid, chunk_size=16384)
    except canc.OperationCancelled:
        caught_cp = True
    dst_cfg_files = os.listdir(os.path.join(gd_dst, "config"))
    check(caught_cp, "大文件复制中途响应取消抛出 OperationCancelled")
    check(fs.file_sha1(big_dst_file) == old_sha, "复制中途取消不截断/破坏已有正式文件")
    check(not any(f.startswith(".mcmm_cp_") for f in dst_cfg_files), "复制取消后零 .mcmm_cp_*.tmp 残留")

    # Big folder confirm skipped when cancelled
    tok_bf = canc.CancellationToken()
    tok_bf.cancel("stop before big")
    bf_confirm_called = [0]
    cfg_bf = mm.RunConfig(confirm=lambda p: (bf_confirm_called.__setitem__(0, 1), True)[1],
                          log=mm.Logger(lambda m, l="info": None), cancel_token=tok_bf)
    cfg_bf.pending_big = [("saves", gd_src, gd_dst, "saves")]
    caught_bf = False
    try:
        mig.migrate_big_folders(cfg_bf, cancel_token=tok_bf)
    except canc.OperationCancelled:
        caught_bf = True
    check(caught_bf and bf_confirm_called[0] == 0, "取消后跳过大目录迁移且不弹出确认框")

    # --- Legacy migrate_mods path ---
    restore_hooks(saved)
    src_l = os.path.join(tmp, "l_src")
    dst_l = os.path.join(tmp, "l_dst")
    make_client(src_l, "1.21.4-fab", {"l0.jar": {"id": "l0", "name": "L0", "version": "1.0"},
                                      "l1.jar": {"id": "l1", "name": "L1", "version": "1.0"}})
    make_client(dst_l, "1.21.4-fab", {}, add_config=False)
    tok_l = canc.CancellationToken()
    legacy_calls = [0]
    def fake_legacy_match(*a, **k):
        legacy_calls[0] += 1
        tok_l.cancel("stop legacy")
        tok_l.raise_if_cancelled()
        return None, 0.0, "", None
    mig.match_to_project = fake_legacy_match
    rep_l, _, _, _ = mig.run_migration({
        "src_root": src_l, "src_version": "1.21.4-fab",
        "target_root": dst_l, "target_version": "1.21.4-fab",
        "src_force_isolated": False, "src_is_server": False, "target_force_isolated": False,
        "target_loader": "fabric", "target_mc": "1.21.4", "cancel_token": tok_l,
    }, mm.RunConfig(analysis_threads=1, skip_deps=True, choices={k: False for k in mm.CHOICE_KEYS},
                    log=mm.Logger(lambda m, l="info": None)))
    check(rep_l["cancelled"] and legacy_calls[0] == 1, "旧版兼容路径同样支持协作式取消")


# ======================================================================
# 4. GUI State Machine, Modal Dialogs, Safe closeEvent & Run-2 Restart
# ======================================================================
def test_gui_cancellation(saved, tmp):
    print("== 4. GUI 状态机、模态弹窗取消、安全关闭与第二轮重启 ==")
    if not mm.HAVE_QT:
        print("  (跳过 GUI 测试：PySide6 不可用)")
        return
    import mc_migrator.gui as gui_mod
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6 import QtCore, QtWidgets

    restore_hooks(saved)
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    # 4a. MigrateWorker sync waits all wake promptly on cancel and NEVER approve
    tok_w = canc.CancellationToken()
    w = gui_mod.MigrateWorker({"cancel_token": tok_w}, mm.RunConfig())
    results_w = {}
    def _wait_all(name, fn):
        t0 = time.monotonic()
        results_w[name] = (fn(), round(time.monotonic() - t0, 3))
    threads_w = [
        threading.Thread(target=_wait_all, args=("confirm", lambda: w.confirm_sync("ok?"))),
        threading.Thread(target=_wait_all, args=("batch", lambda: w.approve_batch_sync([], "warn"))),
        threading.Thread(target=_wait_all, args=("conflicts", lambda: w.conflicts_sync([]))),
    ]
    for th in threads_w:
        th.start()
    time.sleep(0.05)
    tok_w.cancel("stop dialogs")
    for th in threads_w:
        th.join(timeout=2)
    check(all(not th.is_alive() for th in threads_w), "MigrateWorker 全部同步弹窗等待在取消后立即唤醒")
    check(results_w["confirm"][0] is False and results_w["batch"][0] == [] and results_w["conflicts"][0] == "skip",
          "取消唤醒弹窗绝不误解释为同意审批 (confirm=False, batch=[], conflicts=skip)")

    # 4b. BatchApprovalDialog explicit "停止迁移" button never approves even if items checked
    p_item = qm.PendingApprovalItem(
        source_filename="fork.jar",
        local_mod=qm.LocalMod(jar_path="", filename="fork.jar", meta={"id": "f", "name": "Fork"}, sha1="0" * 40),
        match_result=dummy_match("f", "fork-2.0.jar", action=qm.DecisionAction.NEED_CONFIRM, approval_category="fork"),
        identity=qm.ProjectIdentity(platform="modrinth", project_id="PF", title="Fork"),
        artifact=qm.ReleaseArtifact(platform="modrinth", project_id="PF", release_id="VF", version_number="2.0", filename="fork-2.0.jar", download_url=""),
        category="fork", reason="fork",
    )
    stopped_flag = [False]
    dlg = gui_mod.BatchApprovalDialog([p_item], qm.APPROVAL_WARNING, on_stop=lambda: stopped_flag.__setitem__(0, True))
    dlg.select_all_btn.click()
    QTimer.singleShot(30, dlg.stop_task_btn.click)
    ret = dlg.exec()
    check(stopped_flag[0] and dlg.stop_requested and ret == QtWidgets.QDialog.DialogCode.Rejected,
          "集中审批弹窗内「停止迁移」按钮触发取消并拒绝审批（即使已勾选项目）")

    # 4c. Full GUI run: RUNNING -> STOPPING -> STOPPED -> clean thread exit -> Run 2 COMPLETED
    restore_hooks(saved)
    orig_vf = gui_mod.VersionFetcher.run
    gui_mod.VersionFetcher.run = lambda self: self.done.emit(["1.21.4"], ["1.21.4"])
    src_j = os.path.join(tmp, "j_src")
    dst_j = os.path.join(tmp, "j_dst")
    make_client(src_j, "1.21.4-fab", {"m%02d.jar" % i: {"id": "m%02d" % i, "name": "M%02d" % i, "version": "1.0"} for i in range(6)})
    make_client(dst_j, "1.21.4-fab", {}, add_config=False)
    mig.QueryOrchestrator.query_mod = lambda self, lm, *a, **k: dummy_match(lm.meta["id"], lm.filename)
    run1_dl = [0]
    run_phase = [1]
    def slow_dl_j(fi, d, ua=None):
        tok = canc.get_active_token()
        if run_phase[0] == 1:
            run1_dl[0] += 1
            if tok is not None:
                tok.wait_or_raise(0.35)
            else:
                time.sleep(0.35)
        fn = fi["files"][0]["filename"]
        p = os.path.join(d, fn)
        open(p, "wb").write(make_jar_bytes({"id": fn[:-4], "name": fn[:-4], "version": "2.0", "depends": {"minecraft": "1.21.4"}}))
        return p, None
    mr.mr_download_file = mig.mr_download_file = slow_dl_j

    orig_cwd = os.getcwd()
    os.chdir(tmp)
    win = None
    try:
        win = gui_mod.MainWindow()
        win._on_versions_fetched(["1.21.4"], ["1.21.4"])
        win.src_root_edit.setText(src_j)
        win.src_version_combo.setCurrentIndex(1)
        win.dst_root_edit.setText(dst_j)
        win.dst_version_combo.setCurrentIndex(1)
        win.deps_chk.setChecked(False)
        for ck in win.data_checks.values():
            ck.setChecked(False)
        win.threads_spin.setValue(2)

        win.start_btn.click()
        check(win.task_state == gui_mod.TaskState.RUNNING, "GUI 启动后进入 RUNNING 状态")
        # Pump until downloads begin
        t_wait = time.monotonic()
        while run1_dl[0] == 0 and (time.monotonic() - t_wait) < 5:
            lp = QEventLoop(); QTimer.singleShot(20, lp.quit); lp.exec()

        t_click = time.monotonic()
        win.stop_btn.click()
        dt_gui_ack = time.monotonic() - t_click
        TIMINGS["gui_click_ack_sec"] = round(dt_gui_ack, 5)
        check(win.task_state == gui_mod.TaskState.STOPPING, "点击停止立即进入 STOPPING 状态")
        check((not win.stop_btn.isEnabled()) and win.stop_btn.text() == "正在停止……",
              "点击停止后按钮立即禁用并改为「正在停止……」")
        check(not win.start_btn.isEnabled(), "正在停止期间开始迁移按钮保持禁用")

        while win.task_state == gui_mod.TaskState.STOPPING and (time.monotonic() - t_click) < 10:
            lp = QEventLoop(); QTimer.singleShot(20, lp.quit); lp.exec()
        dt_rec = time.monotonic() - t_click
        TIMINGS["gui_stop_to_recover_sec"] = round(dt_rec, 4)
        log1 = win.log_view.toPlainText()
        check(win.task_state == gui_mod.TaskState.STOPPED, "停止完成后进入 STOPPED 状态")
        check(win._worker_thread is None and win.worker is None and win.start_btn.isEnabled(),
              "全部后台线程安全退出后恢复开始按钮")
        check(win.stop_btn.text() == "停止" and not win.stop_btn.isEnabled(),
              "停止完成后恢复停止按钮默认文案与禁用状态")
        check("===== 已停止 =====" in log1 and "===== 完成 =====" not in log1,
              "GUI 日志显示「===== 已停止 =====」而非「===== 完成 =====」")
        check(run1_dl[0] <= 2 and dt_rec < 1.0,
              "场景 J：第一轮停止迅速恢复 (%.3fs, 仅启动 %d/6 下载)" % (dt_rec, run1_dl[0]))

        # Immediate Run 2
        run_phase[0] = 2
        win.start_btn.click()
        t_r2 = time.monotonic()
        while win.task_state in (gui_mod.TaskState.RUNNING, gui_mod.TaskState.STOPPING) and (time.monotonic() - t_r2) < 15:
            lp = QEventLoop(); QTimer.singleShot(20, lp.quit); lp.exec()
        check(win.task_state == gui_mod.TaskState.COMPLETED, "场景 J：第二轮立即重启并正常进入 COMPLETED 状态")
        check(len(os.listdir(os.path.join(dst_j, "versions", "1.21.4-fab", "mods"))) == 6,
              "场景 J：第二轮完整迁移全部 6 个模组")

        # 4d. Safe closeEvent while running cooperatively stops & waits for thread exit
        run_phase[0] = 1
        run1_dl[0] = 0
        orig_q_box = QtWidgets.QMessageBox.question
        QtWidgets.QMessageBox.question = staticmethod(lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes)
        try:
            win.show()
            win.start_btn.click()
            t_w2 = time.monotonic()
            while run1_dl[0] == 0 and (time.monotonic() - t_w2) < 5:
                lp = QEventLoop(); QTimer.singleShot(20, lp.quit); lp.exec()
            bg_thread = win._worker_thread
            win.close()  # First close triggers cooperative stop + defers close until worker exits
            t_cl = time.monotonic()
            while (bg_thread.is_alive() or win.isVisible()) and (time.monotonic() - t_cl) < 10:
                lp = QEventLoop(); QTimer.singleShot(20, lp.quit); lp.exec()
            check((not bg_thread.is_alive()) and (not win.isVisible()),
                  "窗口关闭期间安全触发停止、等待后台线程完全退出后才关闭窗口")
        finally:
            QtWidgets.QMessageBox.question = orig_q_box
    finally:
        os.chdir(orig_cwd)
        if win is not None:
            win.close()
        gui_mod.VersionFetcher.run = orig_vf


# ======================================================================
# 5. CLI Ctrl+C (SIGINT) integration
# ======================================================================
def test_cli_sigint(saved, tmp):
    print("== 5. CLI Ctrl+C (SIGINT) 优雅取消与退出码 130 ==")
    restore_hooks(saved)
    src_cli = os.path.join(tmp, "cli_src")
    dst_cli = os.path.join(tmp, "cli_dst")
    make_client(src_cli, "1.21.4-fab", {
        "c%02d.jar" % i: {"id": "c%02d" % i, "name": "C%02d" % i, "version": "1.0"} for i in range(4)
    })
    make_client(dst_cli, "1.21.4-fab", {}, add_config=False)

    # Mock query & download so SIGINT fires mid-download in same process (deterministic & cross-platform)
    mig.QueryOrchestrator.query_mod = lambda self, lm, *a, **k: dummy_match(lm.meta["id"], lm.filename)
    def slow_dl_cli(fi, d, ua=None):
        tok = canc.get_active_token()
        if tok is not None:
            tok.wait_or_raise(5.0)
        return None, "cancelled"
    mr.mr_download_file = mig.mr_download_file = slow_dl_cli

    def _send_sigint():
        time.sleep(0.15)
        signal.raise_signal(signal.SIGINT)

    import argparse as _argparse
    cli_args = _argparse.Namespace(
        cli=True, src_root=src_cli, src_version="1.21.4-fab",
        target_root=dst_cli, target_version="1.21.4-fab",
        target_loader=None, target_mc=None, yes=True,
        threads=2, analysis_threads=2, github_probe_limit=3,
        no_system_proxy=True, no_failures=True, ignore_fork=False,
        skip_deps=True, skip_data=True, no_mods=False,
        migrate=None, overwrite=False,
    )
    orig_cwd = os.getcwd()
    cli_out_dir = os.path.join(tmp, "cli_out")
    os.makedirs(cli_out_dir, exist_ok=True)
    os.chdir(cli_out_dir)
    t_sig = threading.Thread(target=_send_sigint, daemon=True)
    exit_code = None
    try:
        t_sig.start()
        try:
            cli_mod.run_cli(cli_args)
            exit_code = 0
        except SystemExit as e:
            exit_code = e.code
        t_sig.join(timeout=2)
    finally:
        os.chdir(orig_cwd)

    reps = [f for f in os.listdir(cli_out_dir) if f.startswith("迁移报告_")]
    check(exit_code == 130, "CLI 收到 Ctrl+C (SIGINT) 优雅取消并以退出码 130 结束 (actual=%r)" % (exit_code,))
    check(bool(reps), "CLI 取消后仍生成部分迁移 HTML 报告")
    if reps:
        txt = open(os.path.join(cli_out_dir, reps[0]), encoding="utf-8").read()
        check("任务已由用户取消" in txt, "CLI 取消报告正确标注用户取消状态而非正常完成")


def main():
    saved = save_hooks()
    tmp = tempfile.mkdtemp(prefix="mcmm_test_cancel_")
    try:
        test_primitives()
        test_network_cancellation(saved, tmp)
        test_migration_stages(saved, tmp)
        test_gui_cancellation(saved, tmp)
        test_cli_sigint(saved, tmp)
    finally:
        restore_hooks(saved)
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n响应时间测量摘要:", json.dumps(TIMINGS, ensure_ascii=False))
    if FAIL:
        print("\n取消机制回归测试失败: 通过 %d / 失败 %d" % (PASS, FAIL))
        sys.exit(1)
    print("\n取消机制回归测试全部通过: %d 项断言" % PASS)


if __name__ == "__main__":
    main()
