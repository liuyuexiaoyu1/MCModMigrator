import errno
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402
import mc_migrator as mm  # noqa: E402
import mc_migrator.curseforge as cf  # noqa: E402
import mc_migrator.file_safety as fs  # noqa: E402
import mc_migrator.migrator as mig  # noqa: E402
import mc_migrator.modrinth as mr  # noqa: E402

PASS = 0


def ok(cond, msg):
    global PASS
    if cond:
        PASS += 1
        print("  ✓ %s" % msg)
    else:
        print("  ✗ FAIL: %s" % msg)
        raise SystemExit(1)


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for ch in iter(lambda: fp.read(1 << 16), b""):
            h.update(ch)
    return h.hexdigest()


def make_jar(path, entries):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in entries.items():
            z.writestr(name, content)


def make_jar_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in entries.items():
            z.writestr(name, content)
    return buf.getvalue()


class _FakeStreamResp:
    def __init__(self, chunks, status_code=200, content_length=None, raise_after=None):
        self._chunks = list(chunks)
        self.status_code = status_code
        self.headers = {}
        if content_length is not None:
            self.headers["content-length"] = str(content_length)
        self._raise_after = raise_after
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.closed = True
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.RequestException("HTTP %d" % self.status_code)

    def iter_content(self, chunk_size=65536):
        for idx, ch in enumerate(self._chunks):
            if self._raise_after is not None and idx >= self._raise_after:
                raise requests.RequestException("simulated mid-stream disconnect")
            yield ch


def test_download_filename_validation(tmp):
    print("== 1. 下载路径安全：合法文件名与非法文件名拒绝 ==")
    dest_dir = os.path.join(tmp, "path_dest")
    os.makedirs(dest_dir, exist_ok=True)

    valid_names = [
        "sodium-fabric-0.5.8+mc1.20.1.jar",
        "my mod (1.20.1) [fabric].jar",
        "模组-中文_v1.2.jar",
        "a.b.c.jar",
    ]
    for name in valid_names:
        safe, err = fs.validate_download_filename(name)
        ok(safe == name and err is None, "合法文件名通过校验: %r" % (name,))
        p, perr = fs.resolve_safe_dest_path(dest_dir, name)
        ok(p is not None and perr is None and os.path.basename(p) == name,
           "合法目标路径通过边界校验: %r" % (name,))

    invalid_names = [
        "",
        ".",
        "..",
        "../evil.jar",
        "..\\evil.jar",
        "sub/evil.jar",
        "sub\\evil.jar",
        "/etc/passwd",
        "/tmp/evil.jar",
        "C:\\Windows\\evil.jar",
        "C:evil.jar",
        "\\\\server\\share\\evil.jar",
        "mod.jar:stream",
        "CON",
        "CON.jar",
        "nul.jar",
        "AUX.txt",
        "com1.jar",
        "LPT9.jar",
        "mod.jar.",
        " mod.jar",
        "mod.jar ",
        "   ",
        "evil\x00.jar",
        "evil\n.jar",
        "bad<name>.jar",
        "bad|name.jar",
        "bad?name.jar",
        "bad*name.jar",
        "a" * 256 + ".jar",
    ]

    net_calls = []
    orig_get = mr._SESSION.get
    mr._SESSION.get = lambda *a, **kw: (net_calls.append(a), _FakeStreamResp([b"x"]))[1]
    try:
        for bad in invalid_names:
            safe, err = fs.validate_download_filename(bad)
            ok(safe is None and bool(err), "validate_download_filename 拒绝: %r (%s)" % (bad, err))

            if bad:
                dest, dl_err = mr.mr_download_file(
                    {"files": [{"primary": True, "filename": bad, "url": "https://example.invalid/x.jar"}]},
                    dest_dir,
                )
                ok(dest is None and bool(dl_err), "Modrinth mr_download_file 拒绝: %r" % (bad,))

                cf_dest, cf_err = cf._cf_download_file(
                    {"id": 12345, "fileName": bad, "downloadUrl": "https://example.invalid/x.jar"},
                    dest_dir,
                )
                ok(cf_dest is None and bool(cf_err), "CurseForge _cf_download_file 拒绝: %r" % (bad,))

        # URL fallback with encoded traversal (%2e%2e%2fevil.jar)
        dest, dl_err = mr.mr_download_file(
            {"files": [{"primary": True, "url": "https://example.invalid/files/%2e%2e%2fevil.jar"}]},
            dest_dir,
        )
        ok(dest is None and bool(dl_err), "URL 回退含编码路径穿越被拒绝: %s" % dl_err)

        # GitHub release with malicious asset name is rejected without network download
        saved_gh = (mr._gh_releases, mr.mc_release_date)
        mr._gh_releases = lambda repo: [{
            "tag_name": "v1",
            "published_at": "2026-07-01T00:00:00Z",
            "assets": [{
                "name": "../escape.jar",
                "browser_download_url": "https://github.com/o/r/releases/download/v1/escape.jar",
            }],
        }]
        mr.mc_release_date = lambda v: "2026-01-01T00:00:00Z"
        try:
            gh_res = mr.resolve_via_github(
                {"id": "x", "name": "X", "contact": {"sources": "https://github.com/o/r"}},
                "1.20.1", None, dest_dir,
            )
            ok(gh_res is None, "GitHub resolve_via_github 拒绝非法 asset 文件名")
        finally:
            mr._gh_releases, mr.mc_release_date = saved_gh

        ok(len(net_calls) == 0, "所有非法文件名均在发起网络请求前被拦截（网络调用=0）")
        ok(os.listdir(dest_dir) == [], "目标目录未产生任何残留文件")
    finally:
        mr._SESSION.get = orig_get


def test_symlink_and_boundary_safety(tmp):
    print("== 2. 符号链接与目录边界安全 ==")
    base_dir = os.path.join(tmp, "sym_mods")
    outside_dir = os.path.join(tmp, "sym_outside")
    os.makedirs(base_dir, exist_ok=True)
    os.makedirs(outside_dir, exist_ok=True)

    outside_file = os.path.join(outside_dir, "victim.jar")
    with open(outside_file, "wb") as fp:
        fp.write(b"OUTSIDE_SENTINEL")

    # 2a. Existing directory with same name as target filename
    os.makedirs(os.path.join(base_dir, "dir_as_jar.jar"), exist_ok=True)
    p, err = fs.resolve_safe_dest_path(base_dir, "dir_as_jar.jar")
    ok(p is None and "目录" in err, "拒绝覆盖同名目录: %s" % err)

    # 2b. Real OS symlink test if OS allows symlink creation
    real_link = os.path.join(base_dir, "real_link.jar")
    broken_link = os.path.join(base_dir, "broken_link.jar")
    dir_link = os.path.join(tmp, "link_to_mods")
    can_symlink = False
    try:
        os.symlink(outside_file, real_link)
        os.symlink(os.path.join(outside_dir, "nonexistent.jar"), broken_link)
        os.symlink(base_dir, dir_link, target_is_directory=True)
        can_symlink = True
    except (OSError, NotImplementedError):
        can_symlink = False

    if can_symlink:
        p, err = fs.resolve_safe_dest_path(base_dir, "real_link.jar")
        ok(p is None and "符号链接" in err, "真实指向外部文件的符号链接被拒绝: %s" % err)
        p, err = fs.resolve_safe_dest_path(base_dir, "broken_link.jar")
        ok(p is None and "符号链接" in err, "真实断链符号链接被拒绝: %s" % err)
        # dest_dir itself being a symlink to a real dir is valid for regular files inside it
        p, err = fs.resolve_safe_dest_path(dir_link, "legit.jar")
        ok(p is not None and err is None, "mods 目录自身为符号链接时合法文件仍可正常写入")
        ok(open(outside_file, "rb").read() == b"OUTSIDE_SENTINEL", "外部文件未被篡改")
    else:
        print("  [SKIP] 当前环境不支持 os.symlink（权限受限），跳过真实文件符号链接用例；改用可控边界模拟覆盖")

    # 2b-win. Real Windows NTFS directory junction test (works without admin privileges)
    if sys.platform == "win32":
        import subprocess
        junc_path = os.path.join(base_dir, "junction_escape.jar")
        r_junc = subprocess.run(["cmd", "/c", "mklink", "/J", junc_path, outside_dir],
                                capture_output=True)
        if r_junc.returncode == 0:
            try:
                p, err = fs.resolve_safe_dest_path(base_dir, "junction_escape.jar")
                ok(p is None and bool(err), "真实 Windows NTFS 联接点被拒绝: %s" % err)
            finally:
                try:
                    os.rmdir(junc_path)
                except OSError:
                    pass
        else:
            print("  [SKIP] mklink /J 不可用，跳过真实 NTFS 联接点用例")
    else:
        print("  [SKIP] 非 Windows 平台，跳过 Windows NTFS 联接点用例")

    # 2c. Deterministic symlink & realpath escape simulation (runs on all OS/privilege levels)
    orig_islink = os.path.islink
    orig_realpath = os.path.realpath
    target_name = "sneaky.jar"
    sneaky_src = os.path.join(tmp, "sneaky_payload.jar")
    with open(sneaky_src, "wb") as fp:
        fp.write(b"NEW_PAYLOAD")

    try:
        os.path.islink = lambda p: os.path.basename(str(p)) == target_name or orig_islink(p)
        dest, err = fs.install_file_atomic(sneaky_src, base_dir, target_name, keep_src=True)
        ok(dest is None and "符号链接" in err, "模拟目标符号链接被 install_file_atomic 拒绝: %s" % err)
    finally:
        os.path.islink = orig_islink

    try:
        def fake_realpath(p):
            if os.path.basename(str(p)) == target_name:
                return orig_realpath(outside_file)
            return orig_realpath(p)
        os.path.realpath = fake_realpath
        dest, err = fs.resolve_safe_dest_path(base_dir, target_name)
        ok(dest is None and ("边界" in err or "范围" in err),
           "realpath 逃逸至目录外被 commonpath 边界校验拒绝: %s" % err)
    finally:
        os.path.realpath = orig_realpath
    ok(open(outside_file, "rb").read() == b"OUTSIDE_SENTINEL", "边界逃逸测试后外部文件完好")


def test_download_interruption_and_replace_failure(tmp):
    print("== 3. 下载中断与正式文件替换失败保留原文件 ==")
    mods_dir = os.path.join(tmp, "dl_mods")
    os.makedirs(mods_dir, exist_ok=True)
    existing = os.path.join(mods_dir, "sodium.jar")
    with open(existing, "wb") as fp:
        fp.write(b"ORIGINAL_VALID_JAR")

    orig_get = mr._SESSION.get
    try:
        # 3a. Mid-stream disconnect does not corrupt existing file
        mr._SESSION.get = lambda *a, **kw: _FakeStreamResp([b"PARTIAL", b"REST"], content_length=100, raise_after=1)
        dest, err = mr.mr_download_file(
            {"files": [{"primary": True, "filename": "sodium.jar", "url": "https://example.invalid/sodium.jar"}]},
            mods_dir,
        )
        ok(dest is None and "下载失败" in err, "下载中途断开返回错误: %s" % err)
        ok(open(existing, "rb").read() == b"ORIGINAL_VALID_JAR", "下载中断后原正式文件完好无损")
        ok(os.listdir(mods_dir) == ["sodium.jar"], "目标目录无半成品或临时文件残留")

        # 3b. Truncated download (content-length mismatch) does not corrupt existing file
        mr._SESSION.get = lambda *a, **kw: _FakeStreamResp([b"SHORT"], content_length=500)
        dest, err = mr.mr_download_file(
            {"files": [{"primary": True, "filename": "sodium.jar", "url": "https://example.invalid/sodium.jar"}]},
            mods_dir,
        )
        ok(dest is None and "下载不完整" in err, "下载长度不足返回错误: %s" % err)
        ok(open(existing, "rb").read() == b"ORIGINAL_VALID_JAR", "下载不完整后原正式文件完好无损")
        ok(os.listdir(mods_dir) == ["sodium.jar"], "目标目录无残留文件")

        # 3c. Normal valid download atomically replaces existing file
        good_bytes = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "sodium", "name": "Sodium", "version": "0.6.0"})})
        mr._SESSION.get = lambda *a, **kw: _FakeStreamResp([good_bytes], content_length=len(good_bytes))
        dest, err = mr.mr_download_file(
            {"files": [{"primary": True, "filename": "sodium.jar", "url": "https://example.invalid/sodium.jar"}]},
            mods_dir,
        )
        ok(dest == os.path.realpath(existing) and err is None, "正常下载成功安装并覆盖原文件")
        ok(open(existing, "rb").read() == good_bytes, "新文件内容完整正确")

        # 3d. Atomic replacement failure (PermissionError) preserves original file
        with open(existing, "wb") as fp:
            fp.write(b"KEEP_ME_SAFE")
        orig_replace = os.replace
        try:
            def deny_replace(src, dst):
                raise PermissionError("file is locked by another process")
            os.replace = deny_replace
            dest, err = mr.mr_download_file(
                {"files": [{"primary": True, "filename": "sodium.jar", "url": "https://example.invalid/sodium.jar"}]},
                mods_dir,
            )
            ok(dest is None and "安装文件失败" in err, "os.replace 权限拒绝时返回安装失败: %s" % err)
            ok(open(existing, "rb").read() == b"KEEP_ME_SAFE", "替换失败时原正式文件保持原状")
            ok(os.listdir(mods_dir) == ["sodium.jar"], "替换失败后目标目录无残留临时文件")
        finally:
            os.replace = orig_replace

        # 3e. Cross-device EXDEV fallback: succeeds normally & cleans up stage file on failure
        src_new = os.path.join(tmp, "exdev_new.jar")
        with open(src_new, "wb") as fp:
            fp.write(b"EXDEV_NEW_CONTENT")
        calls = []
        try:
            def exdev_then_ok(src, dst):
                calls.append((src, dst))
                if len(calls) == 1:
                    raise OSError(errno.EXDEV, "Invalid cross-device link")
                return orig_replace(src, dst)
            os.replace = exdev_then_ok
            dest, err = fs.install_file_atomic(src_new, mods_dir, "sodium.jar")
            ok(dest is not None and err is None and len(calls) == 2,
               "跨设备 EXDEV 自动回退为同目录暂存后原子替换")
            ok(open(existing, "rb").read() == b"EXDEV_NEW_CONTENT", "EXDEV 回退替换后内容正确")
            ok(os.listdir(mods_dir) == ["sodium.jar"], "EXDEV 回退后无暂存文件残留")
        finally:
            os.replace = orig_replace

        # EXDEV followed by second replace failure preserves original file and removes stage tmp
        src_fail = os.path.join(tmp, "exdev_fail.jar")
        with open(src_fail, "wb") as fp:
            fp.write(b"SHOULD_NOT_REPLACE")
        try:
            def exdev_then_fail(src, dst):
                if src == src_fail:
                    raise OSError(errno.EXDEV, "Invalid cross-device link")
                raise PermissionError("locked target on second replace")
            os.replace = exdev_then_fail
            dest, err = fs.install_file_atomic(src_fail, mods_dir, "sodium.jar")
            ok(dest is None and "安装文件失败" in err, "EXDEV 第二阶段替换失败返回错误")
            ok(open(existing, "rb").read() == b"EXDEV_NEW_CONTENT", "EXDEV 替换失败时保留原文件")
            ok(os.listdir(mods_dir) == ["sodium.jar"], "EXDEV 替换失败时清理暂存 .tmp 文件")
        finally:
            os.replace = orig_replace
    finally:
        mr._SESSION.get = orig_get


def test_conflict_probe_preserves_installed_mod(tmp):
    print("== 4. BUG-03 回归：冲突探测不误删同名已安装模组 ==")
    mods_dir = os.path.join(tmp, "conflict_mods")
    os.makedirs(mods_dir, exist_ok=True)
    mod_a = os.path.join(mods_dir, "moda-1.0.jar")
    mod_b = os.path.join(mods_dir, "modb-1.0.jar")
    make_jar(mod_a, {"fabric.mod.json": json.dumps({"id": "moda", "name": "ModA", "version": "1.0",
                                                    "breaks": {"modb": "*"}})})
    make_jar(mod_b, {"fabric.mod.json": json.dumps({"id": "modb", "name": "ModB", "version": "1.0"})})
    orig_b_bytes = open(mod_b, "rb").read()

    g = mm.ModGraph()
    g.add_mod("moda", "ModA", "1.0", mod_a, "PA", [], [("modb", "*")])
    g.add_mod("modb", "ModB", "1.0", mod_b, "PB", [], [])

    probe_dirs_seen = []
    saved = (mig.mr_versions, mig.mr_download_file)

    def fake_versions(pid, mc=None, loader=None):
        if pid == "PB":
            return [
                {"id": "v1", "version_number": "1.0", "game_versions": ["1.20.1"], "loaders": ["fabric"],
                 "files": [{"primary": True, "filename": "modb-1.0.jar"}]},
                {"id": "v0", "version_number": "0.9", "game_versions": ["1.20.1"], "loaders": ["fabric"],
                 "files": [{"primary": True, "filename": "modb-0.9.jar"}]},
            ]
        if pid == "PA":
            return [
                {"id": "va1", "version_number": "1.0", "game_versions": ["1.20.1"], "loaders": ["fabric"],
                 "files": [{"primary": True, "filename": "moda-1.0.jar"}]},
            ]
        return []

    def fake_dl(v, dest_dir):
        probe_dirs_seen.append(dest_dir)
        fname = v["files"][0]["filename"]
        p = os.path.join(dest_dir, fname)
        if "moda" in fname:
            make_jar(p, {"fabric.mod.json": json.dumps({"id": "moda", "name": "ModA", "version": v["version_number"],
                                                        "breaks": {"modb": "*"}})})
        else:
            make_jar(p, {"fabric.mod.json": json.dumps({"id": "modb", "name": "ModB", "version": v["version_number"]})})
        return p, None

    mig.mr_versions = fake_versions
    mig.mr_download_file = fake_dl
    try:
        rep = {"ok": [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")]}
        cfg = mm.RunConfig(log=mm.Logger(lambda m, l="info": None))
        mig.auto_resolve_conflicts(g, "1.20.1", "fabric", mods_dir, cfg, rep)

        ok(os.path.exists(mod_b) and open(mod_b, "rb").read() == orig_b_bytes,
           "所有候选均无法解决冲突时，目标目录已有同名模组 modb-1.0.jar 完好保留")
        ok(os.path.exists(mod_a), "breaker 探测失败后 moda-1.0.jar 完好保留")
        ok(sorted(os.listdir(mods_dir)) == ["moda-1.0.jar", "modb-1.0.jar"],
           "冲突探测未在目标目录留下任何候选文件")
        ok(all(not fs.is_same_dir(d, mods_dir) for d in probe_dirs_seen),
           "所有探测下载均落在独立临时目录，而非目标 mods 目录")
        ok(all(not os.path.exists(d) for d in probe_dirs_seen),
           "所有探测临时目录均已自动清理")
        ok(rep["ok"] == [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")],
           "无解时报告未发生不一致变更")
    finally:
        mig.mr_versions, mig.mr_download_file = saved

    # 4b. When replacement install fails during conflict resolution, original jar is preserved
    saved2 = (mig.mr_versions, mig.mr_download_file, os.replace)
    g2 = mm.ModGraph()
    g2.add_mod("moda", "ModA", "1.0", mod_a, "PA", [], [("modb", ">=1.0")])
    g2.add_mod("modb", "ModB", "1.0", mod_b, "PB", [], [])
    mig.mr_versions = lambda pid, mc=None, loader=None: (
        [{"id": "v0", "version_number": "0.9", "game_versions": ["1.20.1"], "loaders": ["fabric"],
          "files": [{"primary": True, "filename": "modb-1.0.jar"}]}] if pid == "PB" else []
    )
    mig.mr_download_file = fake_dl
    try:
        def fail_replace(src, dst):
            raise PermissionError("locked")
        os.replace = fail_replace
        rep2 = {"ok": [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")]}
        cfg2 = mm.RunConfig(log=mm.Logger(lambda m, l="info": None))
        mig.auto_resolve_conflicts(g2, "1.20.1", "fabric", mods_dir, cfg2, rep2)
        ok(os.path.exists(mod_b) and open(mod_b, "rb").read() == orig_b_bytes,
           "冲突替换安装失败时原有 modb-1.0.jar 完好保留")
        ok(g2.mods["modb"]["version"] == "1.0" and rep2["ok"] == [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")],
           "替换失败时依赖图与报告均保持原状态")
    finally:
        mig.mr_versions, mig.mr_download_file, os.replace = saved2

    # 4c. _pin_dependency_versions preserves original jar when install fails
    saved3 = (mig.pick_version_in_range, mig.mr_download_file, os.replace)
    g3 = mm.ModGraph()
    g3.add_mod("moda", "ModA", "1.0", mod_a, "PA", [("modb", ">=2.0")], [])
    g3.add_mod("modb", "ModB", "1.0", mod_b, "PB", [], [])
    mig.pick_version_in_range = lambda pid, mc, ldr, rngs: {
        "id": "v2", "version_number": "2.0",
        "files": [{"primary": True, "filename": "modb-1.0.jar"}]
    }
    mig.mr_download_file = fake_dl
    try:
        def fail_replace_pin(src, dst):
            raise PermissionError("locked during pin")
        os.replace = fail_replace_pin
        rep3 = {"ok": [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")]}
        cfg3 = mm.RunConfig(log=mm.Logger(lambda m, l="info": None))
        mig._pin_dependency_versions(g3, "1.20.1", "fabric", mods_dir, cfg3, rep3)
        ok(os.path.exists(mod_b) and open(mod_b, "rb").read() == orig_b_bytes,
           "依赖版本钉住替换失败时原 modb-1.0.jar 完好保留")
        ok(g3.mods["modb"]["version"] == "1.0" and rep3["ok"] == [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")],
           "依赖版本钉住失败时依赖图与报告保持一致")
    finally:
        mig.pick_version_in_range, mig.mr_download_file, os.replace = saved3


def test_concurrent_analysis_isolation_and_cleanup(tmp):
    print("== 5. BUG-09 回归：并发分析线程隔离与清理互不干扰 ==")
    src_dir = os.path.join(tmp, "conc_src")
    dst_dir = os.path.join(tmp, "conc_dst")
    os.makedirs(src_dir, exist_ok=True)
    os.makedirs(dst_dir, exist_ok=True)

    # Pre-existing file in target mods dir with the exact same name as probe downloads
    preexisting = os.path.join(dst_dir, "shared.jar")
    with open(preexisting, "wb") as fp:
        fp.write(b"PREEXISTING_USER_MOD")

    n_threads = 4
    for i in range(n_threads):
        make_jar(os.path.join(src_dir, "mod_%d.jar" % i), {
            "fabric.mod.json": json.dumps({
                "id": "mod_%d" % i,
                "name": "Mod %d" % i,
                "version": "1.0.0",
                "authors": ["Author%d" % i],
            })
        })

    barrier = threading.Barrier(n_threads, timeout=10)
    task0_cleaned = threading.Event()
    task1_checked = threading.Event()
    seen_dirs = []
    seen_lock = threading.Lock()
    isolation_errors = []

    saved = (mr.mr_lookup_sha1, mr.mr_search, mr.mr_versions, mr.mr_download_file,
             mr.resolve_via_github, mig.pick_version, mig.mr_download_file)

    mr.mr_lookup_sha1 = lambda s: None
    mr.mr_search = lambda q, mc=None, loader=None, limit=10: [
        {"project_id": "P_" + q.replace(" ", "_"), "slug": q.lower().replace(" ", "_"), "title": q}
    ]
    mr.mr_versions = lambda pid, mc=None, loader=None: [{
        "id": "v_" + pid,
        "version_number": "1.0.0",
        "date_published": "2026-01-01",
        "game_versions": ["1.20.1"],
        "loaders": ["fabric"],
        "files": [{"primary": True, "filename": "shared.jar", "url": "https://example.invalid/shared.jar"}],
    }]
    mr.resolve_via_github = lambda *a, **kw: None
    mig.pick_version = lambda pid, mc, ldr: (None, None)

    def concurrent_probe_dl(file_info, dest_dir):
        tag = file_info["id"]
        with seen_lock:
            seen_dirs.append(dest_dir)
        # Synchronize all 4 threads to write the exact same filename simultaneously
        barrier.wait()
        p = os.path.join(dest_dir, "shared.jar")
        # Each thread writes a jar with its own distinct author
        idx = int(tag.split("_")[-1])
        make_jar(p, {"fabric.mod.json": json.dumps({
            "id": "mod_%d" % idx, "name": "Mod %d" % idx, "version": "1.0.0",
            "authors": ["Author%d" % idx],
        })})
        # Force thread 0 to finish & clean up while thread 1 still holds its file
        if idx == 1:
            if not task0_cleaned.wait(timeout=5):
                isolation_errors.append("timeout waiting for task 0 cleanup")
            if not os.path.exists(p):
                isolation_errors.append("task 1 temp file vanished when task 0 cleaned up!")
            task1_checked.set()
        return p, None

    orig_parse = mr.parse_mod_jar

    def wrapped_parse(path):
        res = orig_parse(path)
        if res and res.get("id") == "mod_0":
            # Signal after parse (when thread 0's TemporaryDirectory is about to exit)
            threading.Timer(0.05, task0_cleaned.set).start()
        return res

    mr.mr_download_file = concurrent_probe_dl
    mr.parse_mod_jar = wrapped_parse
    mig.mr_download_file = concurrent_probe_dl
    mr._versions_cache.clear()
    try:
        rep = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        cfg = mm.RunConfig(analysis_threads=n_threads, download_threads=2,
                           skip_deps=True, log=mm.Logger(lambda m, l="info": None))
        mig.migrate_mods(src_dir, dst_dir, "1.20.1", "fabric", cfg, rep)

        ok(not isolation_errors, "并发清理未影响其他活跃任务: %s" % isolation_errors)
        ok(task1_checked.is_set(), "线程同步验证完成（线程 0 清理后线程 1 文件仍可读）")
        ok(len(seen_dirs) == n_threads and len(set(seen_dirs)) == n_threads,
           "4 个并发分析线程各自使用互不相同的独立临时目录: %d 个" % len(set(seen_dirs)))
        ok(all(not fs.is_same_dir(d, dst_dir) for d in seen_dirs),
           "并发分析阶段临时下载从未写入目标 mods 目录")
        ok(all(not os.path.exists(d) for d in seen_dirs),
           "并发分析结束后所有临时目录已清理")
        ok(open(preexisting, "rb").read() == b"PREEXISTING_USER_MOD",
           "目标目录已有同名文件 shared.jar 在并发分析与失败后完好无损")
    finally:
        (mr.mr_lookup_sha1, mr.mr_search, mr.mr_versions, mr.mr_download_file,
         mr.resolve_via_github, mig.pick_version, mig.mr_download_file) = saved
        mr.parse_mod_jar = orig_parse


def test_different_mods_same_filename_and_report_consistency(tmp):
    print("== 6. 不同模组相同发行文件名、失败隔离与报告一致性 ==")
    src_dir = os.path.join(tmp, "samefn_src")
    dst_dir = os.path.join(tmp, "samefn_dst")
    os.makedirs(src_dir, exist_ok=True)
    os.makedirs(dst_dir, exist_ok=True)

    # Pre-existing same-project file whose atomic replacement will be forced to fail for Mod E
    locked_file = os.path.join(dst_dir, "locked.jar")
    make_jar(locked_file, {"fabric.mod.json": json.dumps({"id": "mode", "name": "ModE", "version": "1.0"})})
    locked_sha_before = sha256_of(locked_file)
    locked_sha1 = fs.file_sha1(locked_file)

    mods_spec = [
        ("a_mod.jar", {"id": "moda", "name": "ModA", "version": "1.0"}),
        ("b_mod.jar", {"id": "modb", "name": "ModB", "version": "1.0"}),
        ("c_evil.jar", {"id": "modc", "name": "ModC", "version": "1.0"}),
        ("d_fail.jar", {"id": "modd", "name": "ModD", "version": "1.0"}),
        ("e_locked.jar", {"id": "mode", "name": "ModE", "version": "1.0"}),
    ]
    for fn, meta in mods_spec:
        make_jar(os.path.join(src_dir, fn), {"fabric.mod.json": json.dumps(meta)})

    # Force ModA and ModB to download the exact same filename "release.jar" concurrently!
    dl_barrier = threading.Barrier(2, timeout=10)
    dl_dirs = []
    dl_lock = threading.Lock()

    saved = (mig.match_to_project, mig.pick_version, mig.mr_download_file,
             mig.mr_lookup_sha1, mr._SESSION.get, os.replace)

    def fake_match(meta, mc, ldr, jpath, **kw):
        return "P_" + meta["id"], 1.0, "exact", None

    def fake_pick(pid, mc, ldr):
        mapping = {
            "P_moda": ("release.jar", "https://example.invalid/a/release.jar"),
            "P_modb": ("release.jar", "https://example.invalid/b/release.jar"),
            "P_modc": ("../escape.jar", "https://example.invalid/c/evil.jar"),
            "P_modd": ("broken.jar", "https://example.invalid/d/broken.jar"),
            "P_mode": ("locked.jar", "https://example.invalid/e/locked.jar"),
        }
        fname, url = mapping[pid]
        return {"id": "v_" + pid, "version_number": "2.0",
                "files": [{"primary": True, "filename": fname, "url": url}]}, None

    jar_a = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "moda", "name": "ModA", "version": "2.0"})})
    jar_b = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "modb", "name": "ModB", "version": "2.0"})})
    jar_e = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "mode", "name": "ModE", "version": "2.0"})})

    def fake_session_get(url, **kw):
        if "/a/" in url:
            dl_barrier.wait()
            return _FakeStreamResp([jar_a], content_length=len(jar_a))
        if "/b/" in url:
            dl_barrier.wait()
            return _FakeStreamResp([jar_b], content_length=len(jar_b))
        if "/d/" in url:
            return _FakeStreamResp([b"TRUNC"], content_length=9999)
        if "/e/" in url:
            return _FakeStreamResp([jar_e], content_length=len(jar_e))
        raise AssertionError("Unexpected URL fetched: %s" % url)

    orig_mr_dl = mr.mr_download_file
    orig_replace = os.replace

    def wrapped_dl(file_info, dest_dir):
        with dl_lock:
            dl_dirs.append(dest_dir)
        return orig_mr_dl(file_info, dest_dir)

    def selective_replace(src, dst):
        if os.path.normcase(os.path.realpath(os.path.dirname(dst))) == os.path.normcase(os.path.realpath(dst_dir)) \
                and os.path.basename(dst) == "locked.jar":
            raise PermissionError("simulated locked target file")
        return orig_replace(src, dst)

    mig.match_to_project = fake_match
    mig.pick_version = fake_pick
    mig.mr_download_file = wrapped_dl
    mig.mr_lookup_sha1 = lambda s: ({"project_id": "P_mode"} if s == locked_sha1 else None)
    mr._SESSION.get = fake_session_get
    os.replace = selective_replace

    try:
        rep = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        cfg = mm.RunConfig(analysis_threads=4, download_threads=4,
                           skip_deps=True, log=mm.Logger(lambda m, l="info": None))
        g = mm.ModGraph()
        mig.migrate_mods(src_dir, dst_dir, "1.20.1", "fabric", cfg, rep, graph=g)

        ok_names = sorted(f for _, f in rep["ok"])
        ok(ok_names == ["release.jar", "release_2.jar"],
           "两个同名模组均已安装并自动避让重名: %s" % ok_names)
        disk_files = sorted(os.listdir(dst_dir))
        ok(disk_files == ["locked.jar", "release.jar", "release_2.jar"],
           "目标目录实际文件与预期完全一致: %s" % disk_files)

        # Verify both ModA and ModB jars are intact on disk (neither overwritten!)
        installed_ids = set()
        for fn in ("release.jar", "release_2.jar"):
            m = mm.parse_mod_jar(os.path.join(dst_dir, fn))
            ok(m is not None, "已安装文件可正常解包: %s" % fn)
            installed_ids.add(m["id"])
        ok(installed_ids == {"moda", "modb"},
           "两个同名发行模组内容均完整保留: %s" % sorted(installed_ids))

        # Verify ModC (path traversal), ModD (truncated), ModE (replace failed) are all in manual, NOT in ok
        manual_by_jar = {j: why for j, _m, why in rep["manual"]}
        ok(set(manual_by_jar) == {"c_evil.jar", "d_fail.jar", "e_locked.jar"},
           "失败项全部进入手动清单且未混入 ok: %s" % manual_by_jar)
        ok("非法下载文件名" in manual_by_jar["c_evil.jar"],
           "路径穿越拒绝原因清晰记录: %s" % manual_by_jar["c_evil.jar"])
        ok("下载不完整" in manual_by_jar["d_fail.jar"],
           "下载中断原因清晰记录: %s" % manual_by_jar["d_fail.jar"])
        ok("安装失败" in manual_by_jar["e_locked.jar"],
           "替换失败原因清晰记录: %s" % manual_by_jar["e_locked.jar"])
        ok(sha256_of(locked_file) == locked_sha_before,
           "替换失败的 locked.jar 原文件内容保持原状")
        ok(all(not fs.is_same_dir(d, dst_dir) for d in dl_dirs),
           "所有并发下载均先落入独立临时目录")
        ok(all(not os.path.exists(d) for d in dl_dirs),
           "下载暂存目录已全部清理")
        ok(set(g.mods) == {"moda", "modb"},
           "依赖图仅包含实际安装成功的模组: %s" % sorted(g.mods))
    finally:
        (mig.match_to_project, mig.pick_version, mig.mr_download_file,
         mig.mr_lookup_sha1, mr._SESSION.get, os.replace) = saved


def test_stop_event_and_exception_cleanup(tmp):
    print("== 7. 取消任务与异常退出时的临时目录清理 ==")
    src_dir = os.path.join(tmp, "stop_src")
    dst_dir = os.path.join(tmp, "stop_dst")
    os.makedirs(src_dir, exist_ok=True)
    os.makedirs(dst_dir, exist_ok=True)
    make_jar(os.path.join(src_dir, "m1.jar"), {"fabric.mod.json": json.dumps({"id": "m1", "name": "M1"})})

    created_task_dirs = []
    saved_match = mig.match_to_project
    stop_ev = threading.Event()

    def raising_match(meta, mc, ldr, jpath, **kw):
        created_task_dirs.append(kw.get("compare_dir"))
        raise RuntimeError("simulated analysis crash")

    mig.match_to_project = raising_match
    try:
        rep = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        cfg = mm.RunConfig(analysis_threads=2, skip_deps=True, log=mm.Logger(lambda m, l="info": None))
        try:
            mig.migrate_mods(src_dir, dst_dir, "1.20.1", "fabric", cfg, rep, stop_event=stop_ev)
        except Exception:
            pass
        ok(len(created_task_dirs) == 1 and created_task_dirs[0] is not None,
           "异常路径确实分配了独立任务临时目录")
        ok(not os.path.exists(created_task_dirs[0]),
           "异常退出后任务临时目录已彻底清理")
        ok(not os.path.exists(os.path.dirname(created_task_dirs[0])),
           "异常退出后父级 staging 临时目录已彻底清理")
    finally:
        mig.match_to_project = saved_match

    # 7b. stop_event set mid-analysis cleans up staging dirs and leaves target untouched
    pre_file = os.path.join(dst_dir, "keep.jar")
    with open(pre_file, "wb") as fp:
        fp.write(b"KEEP_ON_STOP")
    make_jar(os.path.join(src_dir, "m2.jar"), {"fabric.mod.json": json.dumps({"id": "m2", "name": "M2"})})
    stop_ev2 = threading.Event()
    task_dirs_stop = []

    def stop_match(meta, mc, ldr, jpath, **kw):
        tdir = kw.get("compare_dir")
        task_dirs_stop.append(tdir)
        stop_ev2.set()
        return None, 0.0, "cancelled", None

    mig.match_to_project = stop_match
    try:
        rep2 = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        cfg2 = mm.RunConfig(analysis_threads=2, skip_deps=True, log=mm.Logger(lambda m, l="info": None))
        mig.migrate_mods(src_dir, dst_dir, "1.20.1", "fabric", cfg2, rep2, stop_event=stop_ev2)
        ok(all(not os.path.exists(d) for d in task_dirs_stop if d),
           "stop_event 取消后所有分析临时目录均已清理")
        ok(open(pre_file, "rb").read() == b"KEEP_ON_STOP",
           "stop_event 取消后目标目录已有文件完好")
    finally:
        mig.match_to_project = saved_match


def test_cf_and_github_probe_isolation_and_matched_collision(tmp):
    print("== 8. CurseForge/GitHub 候选探测隔离与 matched 同名冲突避让 ==")
    dst_dir = os.path.join(tmp, "cf_gh_dst")
    os.makedirs(dst_dir, exist_ok=True)
    existing = os.path.join(dst_dir, "same.jar")
    with open(existing, "wb") as fp:
        fp.write(b"EXISTING_TARGET")

    # 8a. CurseForge candidate fails MC version check -> target dir untouched
    saved_cf = cf._cf_download_file
    cf_dirs = []

    def fake_cf_bad(cf_file, dest_dir):
        cf_dirs.append(dest_dir)
        p = os.path.join(dest_dir, cf_file["fileName"])
        make_jar(p, {"fabric.mod.json": json.dumps({
            "id": "wrongmc", "name": "WrongMC", "version": "1.0",
            "depends": {"minecraft": ">=1.21"}})})
        return p, None

    cf._cf_download_file = fake_cf_bad
    try:
        res = cf._cf_accept(111, {"id": 1, "fileName": "same.jar"}, "1.20.1", dst_dir, "cf")
        ok(res is None, "CurseForge 候选不兼容时返回 None")
        ok(open(existing, "rb").read() == b"EXISTING_TARGET",
           "CurseForge 探测失败未影响目标目录已有同名文件")
        ok(cf_dirs and all(not fs.is_same_dir(d, dst_dir) and not os.path.exists(d) for d in cf_dirs),
           "CurseForge 探测在独立临时目录执行并已清理")
    finally:
        cf._cf_download_file = saved_cf

    # 8b. Two distinct matched mods (CF + GitHub) with identical filename "same.jar"
    src_dir = os.path.join(tmp, "matched_src")
    dst_dir2 = os.path.join(tmp, "matched_dst")
    os.makedirs(src_dir, exist_ok=True)
    os.makedirs(dst_dir2, exist_ok=True)
    make_jar(os.path.join(src_dir, "m_cf.jar"), {"fabric.mod.json": json.dumps({"id": "mcf", "name": "MCF"})})
    make_jar(os.path.join(src_dir, "m_gh.jar"), {"fabric.mod.json": json.dumps({"id": "mgh", "name": "MGH"})})

    saved_match = mig.match_to_project
    mb = threading.Barrier(2, timeout=10)
    m_dirs = []
    m_lock = threading.Lock()

    def matched_same_name(meta, mc, ldr, jpath, **kw):
        cdir = kw["compare_dir"]
        with m_lock:
            m_dirs.append(cdir)
        mb.wait()
        p = os.path.join(cdir, "same.jar")
        make_jar(p, {"fabric.mod.json": json.dumps({"id": meta["id"], "name": meta["name"], "version": "2.0"})})
        pid = ("cf:101" if meta["id"] == "mcf" else "github:o/r")
        return pid, 1.0, "matched", p

    mig.match_to_project = matched_same_name
    try:
        rep = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        cfg = mm.RunConfig(analysis_threads=2, skip_deps=True, log=mm.Logger(lambda m, l="info": None))
        mig.migrate_mods(src_dir, dst_dir2, "1.20.1", "fabric", cfg, rep)
        ok(len(set(m_dirs)) == 2 and all(not fs.is_same_dir(d, dst_dir2) for d in m_dirs),
           "matched 并发任务使用各自独立暂存目录")
        ok(all(not os.path.exists(d) for d in m_dirs), "matched 暂存目录已全部清理")
        ok(sorted(os.listdir(dst_dir2)) == ["same.jar", "same_2.jar"],
           "matched 路径同名不同模组均安全安装且不互相覆盖: %s" % sorted(os.listdir(dst_dir2)))
        ok(sorted(f for _, f in rep["ok"]) == ["same.jar", "same_2.jar"],
           "matched 路径迁移报告与磁盘安装结果完全一致")
    finally:
        mig.match_to_project = saved_match


def test_new02_version_replace_rollback_and_failure_reporting(tmp):
    print("== 9. NEW-02 回归：旧文件删除失败回滚与回滚失败异常报告 ==")
    mods_dir = os.path.join(tmp, "new02_mods")
    os.makedirs(mods_dir, exist_ok=True)
    orig_remove = os.remove

    # 9a. _replace_version: new version installed, old remove fails -> rollback succeeds
    old_b = os.path.join(mods_dir, "modb-1.0.jar")
    mod_a = os.path.join(mods_dir, "moda-1.0.jar")
    make_jar(old_b, {"fabric.mod.json": json.dumps({"id": "modb", "name": "ModB", "version": "1.0"})})
    make_jar(mod_a, {"fabric.mod.json": json.dumps({"id": "moda", "name": "ModA", "version": "1.0",
                                                    "breaks": {"modb": "<2.0"}})})
    old_b_sha = sha256_of(old_b)

    g = mm.ModGraph()
    g.add_mod("moda", "ModA", "1.0", mod_a, "PA", [], [("modb", "<2.0")])
    g.add_mod("modb", "ModB", "1.0", old_b, "PB", [], [])

    saved = (mig.mr_versions, mig.mr_download_file, mig.mr_lookup_sha1, os.remove)
    mig.mr_lookup_sha1 = lambda s: None
    mig.mr_versions = lambda pid, mc=None, ldr=None: (
        [{"id": "v2", "version_number": "2.0", "game_versions": ["1.20.1"], "loaders": ["fabric"],
          "files": [{"primary": True, "filename": "modb-2.0.jar"}]}] if pid == "PB" else []
    )

    def dl_v2(v, dest_dir):
        p = os.path.join(dest_dir, v["files"][0]["filename"])
        make_jar(p, {"fabric.mod.json": json.dumps({"id": "modb", "name": "ModB", "version": v["version_number"]})})
        return p, None

    def fail_rm_old_only(path):
        if os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(old_b)):
            raise PermissionError("old jar locked by JVM")
        return orig_remove(path)

    mig.mr_download_file = dl_v2
    os.remove = fail_rm_old_only
    try:
        logs = []
        rep = {"ok": [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")]}
        mig.auto_resolve_conflicts(g, "1.20.1", "fabric", mods_dir,
                                   mm.RunConfig(log=mm.Logger(lambda m, l="info": logs.append((l, m)))), rep)
        ok(sorted(os.listdir(mods_dir)) == ["moda-1.0.jar", "modb-1.0.jar"],
           "_replace_version 删旧失败后新文件 modb-2.0.jar 已安全回滚删除: %s" % sorted(os.listdir(mods_dir)))
        ok(sha256_of(old_b) == old_b_sha, "回滚后原 modb-1.0.jar 哈希完全不变")
        ok(g.mods["modb"]["version"] == "1.0" and g.mods["modb"]["file"] == old_b,
           "回滚后依赖图保持原版本与原文件路径")
        ok(rep["ok"] == [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")],
           "回滚后迁移报告保持原状，未误报替换成功")
        ok(any(lvl == "warn" and "回滚" in msg and "modb-1.0.jar" in msg for lvl, msg in logs),
           "回滚成功时明确记录失败与回滚原因日志")
    finally:
        (mig.mr_versions, mig.mr_download_file, mig.mr_lookup_sha1, os.remove) = saved

    # 9b. _replace_version: old remove fails AND rollback remove also fails -> explicit error report
    def fail_rm_both(path):
        bn = os.path.basename(path)
        if bn in ("modb-1.0.jar", "modb-2.0.jar"):
            raise PermissionError("locked: %s" % bn)
        return orig_remove(path)

    g2 = mm.ModGraph()
    g2.add_mod("moda", "ModA", "1.0", mod_a, "PA", [], [("modb", "<2.0")])
    g2.add_mod("modb", "ModB", "1.0", old_b, "PB", [], [])
    mig.mr_lookup_sha1 = lambda s: None
    mig.mr_versions = lambda pid, mc=None, ldr=None: (
        [{"id": "v2", "version_number": "2.0", "game_versions": ["1.20.1"], "loaders": ["fabric"],
          "files": [{"primary": True, "filename": "modb-2.0.jar"}]}] if pid == "PB" else []
    )
    mig.mr_download_file = dl_v2
    os.remove = fail_rm_both
    try:
        logs2 = []
        rep2 = {"ok": [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")]}
        mig.auto_resolve_conflicts(g2, "1.20.1", "fabric", mods_dir,
                                   mm.RunConfig(log=mm.Logger(lambda m, l="info": logs2.append((l, m)))), rep2)
        ok(sorted(os.listdir(mods_dir)) == ["moda-1.0.jar", "modb-1.0.jar", "modb-2.0.jar"],
           "双删失败时磁盘实际同时存在新旧文件")
        ok(sha256_of(old_b) == old_b_sha, "双删失败时原 modb-1.0.jar 内容仍未被篡改")
        ok(g2.mods["modb"]["version"] == "1.0" and rep2["ok"] == [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")],
           "回滚失败时不错误将替换标记为成功")
        ok(any(lvl == "error" and "回滚失败" in msg and "modb-1.0.jar" in msg and "modb-2.0.jar" in msg
               for lvl, msg in logs2),
           "回滚失败时以 error 明确报告磁盘双文件状态并提示人工处理")
    finally:
        (mig.mr_versions, mig.mr_download_file, mig.mr_lookup_sha1, os.remove) = saved
        if os.path.exists(os.path.join(mods_dir, "modb-2.0.jar")):
            orig_remove(os.path.join(mods_dir, "modb-2.0.jar"))

    # 9c. _pin_dependency_versions: old remove fails -> rollback succeeds
    g3 = mm.ModGraph()
    g3.add_mod("moda", "ModA", "1.0", mod_a, "PA", [("modb", ">=2.0")], [])
    g3.add_mod("modb", "ModB", "1.0", old_b, "PB", [], [])
    saved3 = (mig.pick_version_in_range, mig.mr_download_file, mig.mr_lookup_sha1, os.remove)
    mig.mr_lookup_sha1 = lambda s: None
    mig.pick_version_in_range = lambda pid, mc, ldr, rngs: {
        "id": "v2", "version_number": "2.0",
        "files": [{"primary": True, "filename": "modb-2.0.jar"}]
    }
    mig.mr_download_file = dl_v2
    os.remove = fail_rm_old_only
    try:
        logs3 = []
        rep3 = {"ok": [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")]}
        mig._pin_dependency_versions(g3, "1.20.1", "fabric", mods_dir,
                                     mm.RunConfig(log=mm.Logger(lambda m, l="info": logs3.append((l, m)))), rep3)
        ok(sorted(os.listdir(mods_dir)) == ["moda-1.0.jar", "modb-1.0.jar"],
           "_pin_dependency_versions 删旧失败后已安全回滚新文件")
        ok(sha256_of(old_b) == old_b_sha and g3.mods["modb"]["version"] == "1.0"
           and rep3["ok"] == [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")],
           "_pin_dependency_versions 回滚后原文件、依赖图与报告保持一致")
    finally:
        (mig.pick_version_in_range, mig.mr_download_file, mig.mr_lookup_sha1, os.remove) = saved3

    # 9d. _replace_breaker: old breaker remove fails -> rollback succeeds
    g4 = mm.ModGraph()
    g4.add_mod("moda", "ModA", "1.0", mod_a, "PA", [], [("modb", "<2.0")])
    g4.add_mod("modb", "ModB", "1.0", old_b, "PB", [], [])
    mod_a_sha = sha256_of(mod_a)
    saved4 = (mig.mr_versions, mig.mr_download_file, mig.mr_lookup_sha1, os.remove)
    mig.mr_lookup_sha1 = lambda s: None
    mig.mr_versions = lambda pid, mc=None, ldr=None: (
        [{"id": "va2", "version_number": "2.0", "game_versions": ["1.20.1"], "loaders": ["fabric"],
          "files": [{"primary": True, "filename": "moda-2.0.jar"}]}] if pid == "PA" else []
    )

    def dl_a2(v, dest_dir):
        p = os.path.join(dest_dir, v["files"][0]["filename"])
        make_jar(p, {"fabric.mod.json": json.dumps({"id": "moda", "name": "ModA", "version": "2.0"})})
        return p, None

    def fail_rm_a(path):
        if os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(mod_a)):
            raise PermissionError("breaker jar locked")
        return orig_remove(path)

    mig.mr_download_file = dl_a2
    os.remove = fail_rm_a
    try:
        logs4 = []
        rep4 = {"ok": [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")]}
        mig.auto_resolve_conflicts(g4, "1.20.1", "fabric", mods_dir,
                                   mm.RunConfig(log=mm.Logger(lambda m, l="info": logs4.append((l, m)))), rep4)
        ok(sorted(os.listdir(mods_dir)) == ["moda-1.0.jar", "modb-1.0.jar"],
           "_replace_breaker 删旧失败后已安全回滚新文件 moda-2.0.jar")
        ok(sha256_of(mod_a) == mod_a_sha and g4.mods["moda"]["version"] == "1.0"
           and rep4["ok"] == [("ModA", "moda-1.0.jar"), ("ModB", "modb-1.0.jar")],
           "_replace_breaker 回滚后原文件、依赖图与报告保持一致")
    finally:
        (mig.mr_versions, mig.mr_download_file, mig.mr_lookup_sha1, os.remove) = saved4

    # 9e. Rollback MUST NOT delete a pre-existing identical-hash file!
    pre_existing_v2 = os.path.join(mods_dir, "modb-2.0.jar")
    make_jar(pre_existing_v2, {"fabric.mod.json": json.dumps({"id": "modb", "name": "ModB", "version": "2.0"})})
    pre_v2_sha = sha256_of(pre_existing_v2)
    staged_identical = os.path.join(tmp, "staged_identical_v2.jar")
    shutil.copy2(pre_existing_v2, staged_identical)
    os.remove = fail_rm_old_only
    try:
        dest, err, status = fs.replace_installed_mod(
            staged_identical, mods_dir, old_b, "modb-2.0.jar",
            project_id="PB", lookup_project_id=lambda p: None,
            parse_jar=mm.parse_mod_jar, authors_equal_fn=mr.authors_equal)
        ok(dest is None and status == "rollback_failed" and "预先存在" in err,
           "目标文件预先存在且复用时删旧失败不误删已有文件，明确报错: %s" % err)
        ok(os.path.exists(pre_existing_v2) and sha256_of(pre_existing_v2) == pre_v2_sha,
           "预先存在的 modb-2.0.jar 未被回滚误删且哈希不变")
        ok(os.path.exists(old_b) and sha256_of(old_b) == old_b_sha,
           "原 modb-1.0.jar 完好保留")
    finally:
        os.remove = orig_remove


def test_new03_preexisting_file_conflict_policy(tmp):
    print("== 10. NEW-03 回归：迁移前已有同名文件冲突与归属策略 ==")
    src_dir = os.path.join(tmp, "new03_src")
    dst_dir = os.path.join(tmp, "new03_dst")
    os.makedirs(src_dir, exist_ok=True)
    os.makedirs(dst_dir, exist_ok=True)

    # Prepare incoming jar payloads
    jar_identical = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "samehash", "name": "SameHash", "version": "1.0"})})
    jar_same_proj_v2 = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "sameproj", "name": "SameProj", "version": "2.0"})})
    jar_diff_proj = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "incoming_diff", "name": "IncomingDiff", "version": "1.0"})})
    jar_same_id_official = make_jar_bytes({"fabric.mod.json": json.dumps({
        "id": "sharedid", "name": "SharedOfficial", "version": "2.0", "authors": ["OfficialTeam"]})})
    jar_same_id_ambig = make_jar_bytes({"fabric.mod.json": json.dumps({
        "id": "ambigid", "name": "AmbigMod", "version": "2.0"})})
    jar_for_unknown = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "unkmod", "name": "UnkMod", "version": "2.0"})})
    jar_secondary = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "sec_new", "name": "SecNew", "version": "1.0"})})

    # Pre-populate target_mods_dir with existing files BEFORE migration:
    # (1) identical.jar: exact same bytes as incoming
    p_ident = os.path.join(dst_dir, "identical.jar")
    open(p_ident, "wb").write(jar_identical)
    sha_ident = sha256_of(p_ident)

    # (2) sameproj.jar: older v1.0 of confirmed same project P_sameproj
    p_sameproj = os.path.join(dst_dir, "sameproj.jar")
    make_jar(p_sameproj, {"fabric.mod.json": json.dumps({"id": "sameproj", "name": "SameProj", "version": "1.0"})})
    sha1_sameproj_v1 = fs.file_sha1(p_sameproj)

    # (3) diffproj.jar: confirmed different project (different project_id AND different mod_id)
    p_diffproj = os.path.join(dst_dir, "diffproj.jar")
    make_jar(p_diffproj, {"fabric.mod.json": json.dumps({"id": "other_existing", "name": "OtherExisting", "version": "9.0"})})
    sha_diffproj = sha256_of(p_diffproj)
    sha1_diffproj = fs.file_sha1(p_diffproj)

    # (4) fork_sameid.jar: SAME mod_id ("sharedid") but DIFFERENT authors (Fork!) & unindexed on Modrinth
    p_fork = os.path.join(dst_dir, "fork_sameid.jar")
    make_jar(p_fork, {"fabric.mod.json": json.dumps({
        "id": "sharedid", "name": "SharedFork", "version": "1.5", "authors": ["CommunityForker"]})})
    sha_fork = sha256_of(p_fork)

    # (5) ambig_sameid.jar: SAME mod_id ("ambigid"), unindexed, no conflicting authors -> cannot reliably confirm ownership!
    p_ambig = os.path.join(dst_dir, "ambig_sameid.jar")
    make_jar(p_ambig, {"fabric.mod.json": json.dumps({"id": "ambigid", "name": "AmbigMod", "version": "1.0"})})
    sha_ambig = sha256_of(p_ambig)

    # (6) unknown_bin.jar: unparseable non-mod file -> unknown ownership -> must preserve!
    p_unk = os.path.join(dst_dir, "unknown_bin.jar")
    open(p_unk, "wb").write(b"OPAQUE_USER_DATA_DO_NOT_OVERWRITE")
    sha_unk = sha256_of(p_unk)

    # (7) secondary.jar + secondary_2.jar already exist -> incoming different project must pick secondary_3.jar!
    p_sec1 = os.path.join(dst_dir, "secondary.jar")
    p_sec2 = os.path.join(dst_dir, "secondary_2.jar")
    make_jar(p_sec1, {"fabric.mod.json": json.dumps({"id": "sec_old1", "name": "SecOld1", "version": "1.0"})})
    open(p_sec2, "wb").write(b"PREEXISTING_SECONDARY_2")
    sha_sec1 = sha256_of(p_sec1)
    sha_sec2 = sha256_of(p_sec2)

    # Create source jars for all 7 cases
    cases = [
        ("01_ident.jar", "samehash", "SameHash", "P_ident", "identical.jar", jar_identical),
        ("02_sameproj.jar", "sameproj", "SameProj", "P_sameproj", "sameproj.jar", jar_same_proj_v2),
        ("03_diffproj.jar", "incoming_diff", "IncomingDiff", "P_diff_new", "diffproj.jar", jar_diff_proj),
        ("04_fork.jar", "sharedid", "SharedOfficial", "P_shared_official", "fork_sameid.jar", jar_same_id_official),
        ("05_ambig.jar", "ambigid", "AmbigMod", "P_ambig", "ambig_sameid.jar", jar_same_id_ambig),
        ("06_unk.jar", "unkmod", "UnkMod", "P_unk", "unknown_bin.jar", jar_for_unknown),
        ("07_sec.jar", "sec_new", "SecNew", "P_sec_new", "secondary.jar", jar_secondary),
    ]
    by_mid = {}
    by_pid = {}
    for src_fn, mid, name, pid, rel_fn, payload in cases:
        make_jar(os.path.join(src_dir, src_fn), {"fabric.mod.json": json.dumps({"id": mid, "name": name, "version": "1.0"})})
        by_mid[mid] = pid
        by_pid[pid] = (rel_fn, payload)

    replace_targets = []
    orig_replace = os.replace

    def track_replace(src, dst):
        if fs.is_same_dir(os.path.dirname(dst), dst_dir):
            replace_targets.append(os.path.basename(dst))
        return orig_replace(src, dst)

    saved = (mig.match_to_project, mig.pick_version, mig.mr_lookup_sha1, mr._SESSION.get, os.replace)
    mig.match_to_project = lambda meta, *a, **kw: (by_mid[meta["id"]], 1.0, "exact", None)
    mig.pick_version = lambda pid, *a: (
        {"id": "v_" + pid, "version_number": "2.0",
         "files": [{"primary": True, "filename": by_pid[pid][0], "url": "https://x.invalid/" + pid}]},
        None,
    )
    mig.mr_lookup_sha1 = lambda s: (
        {"project_id": "P_sameproj"} if s == sha1_sameproj_v1
        else ({"project_id": "P_other_existing"} if s == sha1_diffproj else None)
    )
    mr._SESSION.get = lambda url, **kw: (
        lambda data: _FakeStreamResp([data], content_length=len(data))
    )(by_pid[url.rsplit("/", 1)[-1]][1])
    os.replace = track_replace

    try:
        rep = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        cfg = mm.RunConfig(analysis_threads=4, download_threads=4, skip_deps=True,
                           log=mm.Logger(lambda m, l="info": None))
        g = mm.ModGraph()
        mig.migrate_mods(src_dir, dst_dir, "1.20.1", "fabric", cfg, rep, graph=g)

        # (1) Identical hash -> reused without calling os.replace on identical.jar
        ok(sha256_of(p_ident) == sha_ident and "identical.jar" not in replace_targets,
           "同名且哈希完全一致时直接复用，不重复写入磁盘")
        ok(("SameHash", "identical.jar") in rep["ok"], "复用文件正确计入 report['ok']")

        # (2) Confirmed same project -> safely replaced with v2.0
        ok("sameproj.jar" in replace_targets
           and mm.parse_mod_jar(p_sameproj)["version"] == "2.0"
           and ("SameProj", "sameproj.jar") in rep["ok"],
           "确认为同一项目时安全替换为新版本 2.0")

        # (3) Confirmed different project -> auto-renamed to diffproj_2.jar, both kept
        ok(sha256_of(p_diffproj) == sha_diffproj
           and os.path.exists(os.path.join(dst_dir, "diffproj_2.jar"))
           and mm.parse_mod_jar(os.path.join(dst_dir, "diffproj_2.jar"))["id"] == "incoming_diff"
           and ("IncomingDiff", "diffproj_2.jar") in rep["ok"],
           "确认为不同项目时自动避让重命名为 diffproj_2.jar 且保留原文件")

        # (4) Same Mod ID but Fork (different authors) -> auto-renamed to fork_sameid_2.jar, fork kept!
        ok(sha256_of(p_fork) == sha_fork
           and os.path.exists(os.path.join(dst_dir, "fork_sameid_2.jar"))
           and ("SharedOfficial", "fork_sameid_2.jar") in rep["ok"],
           "Mod ID 相同但作者不同（Fork）时自动避让重命名，保留双方")

        # (5) Same Mod ID without verified project identity -> preserved, NOT overwritten, recorded in manual!
        ok(sha256_of(p_ambig) == sha_ambig
           and not os.path.exists(os.path.join(dst_dir, "ambig_sameid_2.jar")),
           "仅 Mod ID 相同但无法可靠确认项目归属时保留原文件不覆盖")

        # (6) Unparseable unknown file -> preserved, NOT overwritten, recorded in manual!
        ok(sha256_of(p_unk) == sha_unk
           and not os.path.exists(os.path.join(dst_dir, "unknown_bin_2.jar")),
           "无法解析归属的已有文件被完整保留，不进行破坏性覆盖")

        # (7) Secondary filename collision -> skips secondary.jar & secondary_2.jar, picks secondary_3.jar!
        ok(sha256_of(p_sec1) == sha_sec1 and sha256_of(p_sec2) == sha_sec2
           and os.path.exists(os.path.join(dst_dir, "secondary_3.jar"))
           and ("SecNew", "secondary_3.jar") in rep["ok"],
           "二次文件名冲突时跳过 secondary_2.jar，自动避让为 secondary_3.jar 并保留已有文件")

        # Consistency across report["manual"], report["ok"], and ModGraph
        manual_jars = {j: why for j, _m, why in rep["manual"]}
        ok(set(manual_jars) == {"05_ambig.jar", "06_unk.jar"},
           "无法确认归属的冲突项准确进入 manual 清单: %s" % manual_jars)
        ok(all("无法确认归属" in why for why in manual_jars.values()),
           "manual 原因清晰说明归属无法确认")
        ok_files = sorted(f for _, f in rep["ok"])
        ok(ok_files == ["diffproj_2.jar", "fork_sameid_2.jar", "identical.jar", "sameproj.jar", "secondary_3.jar"],
           "report['ok'] 与实际落地/复用文件完全一致: %s" % ok_files)
        ok(set(g.mods) == {"samehash", "sameproj", "incoming_diff", "sharedid", "sec_new"},
           "ModGraph 仅包含实际成功安装/复用的模组且路径一致: %s" % sorted(g.mods))
        for mid, info in g.mods.items():
            ok(os.path.exists(info["file"]), "ModGraph 节点 %s 指向实际存在文件: %s" % (mid, os.path.basename(info["file"])))
    finally:
        (mig.match_to_project, mig.pick_version, mig.mr_lookup_sha1, mr._SESSION.get, os.replace) = saved

    # 10b. Direct unit check: same Mod ID + different Modrinth project_id -> different_project (auto-rename)
    d10b = os.path.join(tmp, "new03_sameid_diffpid")
    os.makedirs(d10b, exist_ok=True)
    p_ex = os.path.join(d10b, "sodium.jar")
    make_jar(p_ex, {"fabric.mod.json": json.dumps({"id": "sodium", "name": "Sodium", "version": "1.0"})})
    sha_ex = sha256_of(p_ex)
    p_in = os.path.join(tmp, "in_sodium.jar")
    make_jar(p_in, {"fabric.mod.json": json.dumps({"id": "sodium", "name": "Sodium", "version": "2.0"})})
    dest10b, err10b, act10b = fs.install_mod_file(
        p_in, d10b, "sodium.jar",
        incoming_project_id="P_OFFICIAL",
        lookup_project_id=lambda p: "P_OTHER_PROJECT",
        parse_jar=mm.parse_mod_jar,
        authors_equal_fn=mr.authors_equal,
        keep_src=True,
    )
    ok(dest10b is not None and act10b == "renamed" and os.path.basename(dest10b) == "sodium_2.jar"
       and sha256_of(p_ex) == sha_ex,
       "Mod ID 相同但 Modrinth 项目 ID 不同时自动避让重命名为 sodium_2.jar，原文件完好")


def main():
    tmp = tempfile.mkdtemp(prefix="mcmod_safety_test_")
    try:
        test_download_filename_validation(tmp)
        test_symlink_and_boundary_safety(tmp)
        test_download_interruption_and_replace_failure(tmp)
        test_conflict_probe_preserves_installed_mod(tmp)
        test_concurrent_analysis_isolation_and_cleanup(tmp)
        test_different_mods_same_filename_and_report_consistency(tmp)
        test_stop_event_and_exception_cleanup(tmp)
        test_cf_and_github_probe_isolation_and_matched_collision(tmp)
        test_new02_version_replace_rollback_and_failure_reporting(tmp)
        test_new03_preexisting_file_conflict_policy(tmp)
        print("\n安全回归测试全部通过: %d 项断言" % PASS)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
