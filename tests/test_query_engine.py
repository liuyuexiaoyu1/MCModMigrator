"""Comprehensive regression tests for the refactored multi-platform mod query engine.

Covers T01-T16 from mod-query-redesign-proposal.md plus all supplementary requirements:
- BUG-01, BUG-02, BUG-05, BUG-14, BUG-15 (version_satisfies), BUG-16
- GitHub per-Release probe limit (default 3, configurable, budget exhaustion telemetry)
- Layer 3 download / hash / post-download JAR verification fallback (same & cross platform)
- Incomplete query telemetry preservation (unavailable platforms + budget exhaustion)
- Cross-platform project identity isolation (no blind merge by name/Mod ID)
- CurseForge MurmurHash2 cross-validation & mcmod.cn non-authoritative hint cap
- End-to-end migrate_mods + P0 file_safety consistency
"""

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402
import mc_migrator as mm  # noqa: E402
import mc_migrator.curseforge as cf  # noqa: E402
import mc_migrator.file_safety as fs  # noqa: E402
import mc_migrator.migrator as mig  # noqa: E402
import mc_migrator.modrinth as mr  # noqa: E402
from mc_migrator.__main__ import parse_args  # noqa: E402
from mc_migrator.compat import (  # noqa: E402
    combine_compat,
    loader_compat,
    mc_version_compat,
    verify_jar_compatibility,
)
from mc_migrator.providers import (  # noqa: E402
    CurseForgeProvider,
    GitHubProvider,
    JarContactLocator,
    McmodLocator,
    ModrinthProvider,
    QueryContext,
    build_local_mod,
)
from mc_migrator.query_engine import (  # noqa: E402
    QueryOrchestrator,
    download_and_verify_with_fallback,
)
from mc_migrator.query_models import (  # noqa: E402
    APPROVAL_WARNING,
    CompatStatus,
    DecisionAction,
    IdentityLevel,
    MatchResult,
    MigrationItemStatus,
    PendingApprovalItem,
    ProjectIdentity,
    ProviderStatus,
    ProviderUnavailableError,
    QueryCompletionState,
    ReleaseArtifact,
)

PASS = 0


def ok(cond, msg):
    global PASS
    if cond:
        PASS += 1
        print("  ✓ %s" % msg)
    else:
        print("  ✗ FAIL: %s" % msg)
        raise SystemExit(1)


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


def sha1_bytes(data):
    return hashlib.sha1(data).hexdigest()


def make_local_mod(tmp, filename, entries):
    p = os.path.join(tmp, filename)
    make_jar(p, entries)
    meta = mm.parse_mod_jar(p)
    assert meta is not None, "failed to parse test jar %s" % filename
    return build_local_mod(p, meta)


def _save_hooks():
    return {
        "mr_lookup_sha1": mr.mr_lookup_sha1,
        "mr_search": mr.mr_search,
        "mr_versions": mr.mr_versions,
        "mr_get": mr.mr_get,
        "mr_download_file": mr.mr_download_file,
        "_gh_releases": mr._gh_releases,
        "mc_release_date": mr.mc_release_date,
        "_mcmod_search": mr._mcmod_search,
        "mr_session_get": mr._SESSION.get,
        "cf_post": cf.cf_post,
        "cf_search": cf.cf_search,
        "cf_files": cf.cf_files,
        "cf_project": cf.cf_project,
        "cf_get": cf.cf_get,
        "cf_session_get": cf._SESSION.get,
        "cf_session_post": cf._SESSION.post,
        "mig_dl": mig.mr_download_file,
        "mig_sha1": mig.mr_lookup_sha1,
    }


def _restore_hooks(s):
    mr.mr_lookup_sha1 = s["mr_lookup_sha1"]
    mr.mr_search = s["mr_search"]
    mr.mr_versions = s["mr_versions"]
    mr.mr_get = s["mr_get"]
    mr.mr_download_file = s["mr_download_file"]
    mr._gh_releases = s["_gh_releases"]
    mr.mc_release_date = s["mc_release_date"]
    mr._mcmod_search = s["_mcmod_search"]
    mr._SESSION.get = s["mr_session_get"]
    cf.cf_post = s["cf_post"]
    cf.cf_search = s["cf_search"]
    cf.cf_files = s["cf_files"]
    cf.cf_project = s["cf_project"]
    cf.cf_get = s["cf_get"]
    cf._SESSION.get = s["cf_session_get"]
    cf._SESSION.post = s["cf_session_post"]
    mig.mr_download_file = s["mig_dl"]
    mig.mr_lookup_sha1 = s["mig_sha1"]


def test_bug15_version_satisfies():
    print("== 1. BUG-15 回归：version_satisfies 版本约束解析 ==")
    # Maven exact range [1.0]
    ok(mm.version_satisfies("1.0", "[1.0]"), "Maven 单点精确区间 [1.0] 匹配 1.0")
    ok(mm.version_satisfies("1.0.0", "[1.0]"), "Maven 单点精确区间 [1.0] 匹配 1.0.0")
    ok(not mm.version_satisfies("1.0.1", "[1.0]"), "Maven 单点精确区间 [1.0] 拒绝 1.0.1")
    ok(not mm.version_satisfies("0.9.9", "[1.0]"), "Maven 单点精确区间 [1.0] 拒绝 0.9.9")

    # Maven disjoint ranges [1.0,2.0),[3.0,4.0)
    ok(mm.version_satisfies("1.5", "[1.0,2.0),[3.0,4.0)"), "Maven 离散并集命中左区间")
    ok(mm.version_satisfies("3.5", "[1.0,2.0),[3.0,4.0)"), "Maven 离散并集命中右区间")
    ok(not mm.version_satisfies("2.5", "[1.0,2.0),[3.0,4.0)"), "Maven 离散并集拒绝中间空隙 2.5")
    ok(not mm.version_satisfies("2.0", "[1.0,2.0),[3.0,4.0)"), "Maven 离散并集拒绝开区间端点 2.0")

    # != and = operators
    ok(mm.version_satisfies("1.0.1", "!=1.0.0"), "!=1.0.0 允许 1.0.1")
    ok(not mm.version_satisfies("1.0.0", "!=1.0.0"), "!=1.0.0 拒绝 1.0.0")
    ok(mm.version_satisfies("26.4", "=26.4"), "=26.4 匹配 26.4")
    ok(not mm.version_satisfies("26.4.1", "=26.4"), "=26.4 拒绝 26.4.1")
    ok(mm.version_satisfies("1.20.1", "==1.20.1"), "==1.20.1 匹配 1.20.1")

    # Wildcard false-trigger on prerelease containing letter 'x' (e.g. -fix.2)
    ok(mm.version_satisfies("1.0.0-fix.3", ">=1.0.0-fix.2"), ">=1.0.0-fix.2 不误触发 x 通配符（允许 fix.3）")
    ok(not mm.version_satisfies("1.0.0-fix.1", ">=1.0.0-fix.2"), ">=1.0.0-fix.2 拒绝 fix.1")
    ok(not mm.version_satisfies("1.0.0-alpha.1", ">=1.0.0-fix.2"), ">=1.0.0-fix.2 拒绝 alpha.1")

    # Single-component tilde ~1
    ok(mm.version_satisfies("1.5.0", "~1"), "~1 允许 1.5.0")
    ok(not mm.version_satisfies("2.0.0", "~1"), "~1 拒绝 2.0.0")
    ok(not mm.version_satisfies("2.0.0-alpha.1", "~1"), "~1 拒绝 2.0.0-alpha.1")

    # Empty interval ()
    ok(not mm.version_satisfies("1.0.0", "()"), "空区间 () 拒绝所有版本")


def test_bug16_mc_and_loader_compat(tmp):
    print("== 2. BUG-16 / T11 / T12 回归：Minecraft 版本与加载器兼容判定 ==")
    # Exact declaration ALWAYS wins (never overridden by conservative boundary table)
    st, _ = mc_version_compat(["1.20.4", "1.20.5"], "1.20.5")
    ok(st == CompatStatus.COMPATIBLE_EXACT, "平台明确声明 1.20.5 -> COMPATIBLE_EXACT（不受边界表覆盖）")

    # Conservative patch compatibility within safe bucket -> COMPATIBLE_RELAXED (not exact!)
    st, _ = mc_version_compat(["1.20"], "1.20.1")
    ok(st == CompatStatus.COMPATIBLE_RELAXED, "1.20 -> 1.20.1 同桶保守推断 -> COMPATIBLE_RELAXED")
    st, _ = mc_version_compat(["26.4"], "26.4.1")
    ok(st == CompatStatus.COMPATIBLE_RELAXED, "26.4 -> 26.4.1 未知系列紧邻补丁 -> COMPATIBLE_RELAXED")
    st, _ = mc_version_compat(["26.4"], "26.4.3")
    ok(st == CompatStatus.INCOMPATIBLE, "26.4 -> 26.4.3 跨多补丁 -> INCOMPATIBLE")

    # Breaking minor/patch traps MUST be INCOMPATIBLE
    for cand, target in [
        ("1.20.6", "1.20"),
        ("1.20", "1.20.6"),
        ("1.20.4", "1.20.5"),
        ("1.21", "1.21.4"),
        ("1.21.1", "1.21.2"),
        ("1.20.1", "1.20"),
    ]:
        st, _ = mc_version_compat([cand], target)
        ok(st == CompatStatus.INCOMPATIBLE, "拒绝跨破坏性边界/降级 (%s -> %s)" % (cand, target))

    # Snapshots, pre-releases, RCs require exact match (T12)
    for cand, target, expect in [
        ("25w14a", "25w14a", CompatStatus.COMPATIBLE_EXACT),
        ("25w14a", "25w14b", CompatStatus.INCOMPATIBLE),
        ("1.21.5", "1.21.5-pre1", CompatStatus.INCOMPATIBLE),
        ("1.21.5-pre1", "1.21.5-pre2", CompatStatus.INCOMPATIBLE),
        ("1.21.5-rc1", "1.21.5-rc1", CompatStatus.COMPATIBLE_EXACT),
        ("1.21.5-rc1", "1.21.5", CompatStatus.INCOMPATIBLE),
    ]:
        st, _ = mc_version_compat([cand], target)
        ok(st == expect, "快照/预发布判定 (%s -> %s): %s" % (cand, target, st.value))

    # JAR internal veto overrides platform declaration!
    st, note = mc_version_compat(["26.4.1"], "26.4.1", jar_mc_ranges=["=26.4"])
    ok(st == CompatStatus.INCOMPATIBLE and "JAR" in note,
       "JAR 内部声明 =26.4 否决目标 26.4.1，禁止自动安装: %s" % note)

    # Missing evidence -> COMPATIBILITY_UNKNOWN (never COMPATIBLE_EXACT)
    st, _ = mc_version_compat([], "1.21.4", jar_mc_ranges=["*"])
    ok(st == CompatStatus.COMPATIBILITY_UNKNOWN, "无版本声明且仅含 '*' -> COMPATIBILITY_UNKNOWN")

    # Loader compatibility (Quilt adopting Fabric -> COMPATIBLE_RELAXED!)
    lst, _ = loader_compat(["fabric"], "fabric")
    ok(lst == CompatStatus.COMPATIBLE_EXACT, "Fabric -> Fabric 精确兼容")
    lst, note = loader_compat(["fabric"], "quilt")
    ok(lst == CompatStatus.COMPATIBLE_RELAXED and "Quilt" in note,
       "Quilt 采用 Fabric 模组 -> COMPATIBLE_RELAXED（需确认）")
    lst, _ = loader_compat(["forge"], "fabric")
    ok(lst == CompatStatus.INCOMPATIBLE, "Forge -> Fabric 不兼容")
    lst, _ = loader_compat(["fabric", "neoforge"], "neoforge")
    ok(lst == CompatStatus.COMPATIBLE_EXACT, "多加载器模组匹配 NeoForge -> COMPATIBLE_EXACT")

    # Multi-loader fat JAR verification
    fat_jar = os.path.join(tmp, "fat_multi.jar")
    make_jar(fat_jar, {
        "fabric.mod.json": json.dumps({"id": "fatmod", "name": "FatMod", "version": "1.0",
                                       "depends": {"minecraft": "1.21.4"}}),
        "META-INF/neoforge.mods.toml": (
            'modLoader="javafml"\n[[mods]]\nmodId="fatmod"\ndisplayName="FatMod"\nversion="1.0"\n'
            '[[dependencies.fatmod]]\nmodId="minecraft"\nmandatory=true\nversionRange="[1.21.4]"\n'
        ),
        "com/example/FatMod.class": b"\xca\xfe\xba\xbe",
    })
    st_f, _, meta_f = verify_jar_compatibility(fat_jar, "1.21.4", "fabric")
    st_n, _, _ = verify_jar_compatibility(fat_jar, "1.21.4", "neoforge")
    st_fg, _, _ = verify_jar_compatibility(fat_jar, "1.21.4", "forge")
    ok(meta_f and set(meta_f.get("kinds") or []) == {"fabric", "neoforge"},
       "多加载器 fat jar 识别全部 kinds: %s" % (meta_f and meta_f.get("kinds")))
    ok(st_f == CompatStatus.COMPATIBLE_EXACT and st_n == CompatStatus.COMPATIBLE_EXACT
       and st_fg == CompatStatus.INCOMPATIBLE,
       "多加载器 fat jar 精确匹配 Fabric/NeoForge，拒绝 Forge")


def test_t01_t02_t15_multiplatform_reachability_and_early_stop(tmp):
    print("== 3. BUG-01 / T01 / T02 / T15：多平台可达性、保留受限兼容与精确命中提前终止 ==")
    saved = _save_hooks()
    try:
        lm = make_local_mod(tmp, "coolmod-1.0.jar", {
            "fabric.mod.json": json.dumps({
                "id": "coolmod", "name": "CoolMod", "version": "1.0.0",
                "authors": ["DevA"],
                "contact": {"sources": "https://github.com/deva/coolmod"},
            }),
            "com/deva/Cool.class": b"\xca\xfe\xba\xbe",
        })

        # T01: Modrinth returns low-similarity candidate (0.35) -> MUST NOT stop -> CurseForge exact hit!
        mr.mr_lookup_sha1 = lambda s: None
        cf.cf_post = lambda *a, **k: None
        cf.cf_search = lambda *a, **k: []
        cf.cf_files = lambda *a, **k: []
        mr.mr_search = lambda q, mc=None, ldr=None, limit=10: [
            {"project_id": "MR_NOISE", "slug": "completely-other-cool", "title": "Other Cool Thing"}
        ]
        mr.mr_versions = lambda *a, **k: []
        mr.mr_get = lambda *a, **k: None
        mr._mcmod_search = lambda q: None
        cf.cf_post = lambda *a, **k: None
        cf.cf_search = lambda q, mc=None, ldr=None, limit=10: [
            {"id": 555, "slug": "coolmod", "name": "CoolMod", "authors": [{"name": "DevA"}]}
        ]
        cf.cf_files = lambda mid, mc=None, ldr=None, limit=50: [
            {"id": 9001, "fileName": "coolmod-2.0-fabric.jar", "releaseType": 1,
             "fileDate": "2026-03-01T00:00:00Z", "downloadUrl": "https://cf.invalid/coolmod-2.0.jar",
             "gameVersions": ["1.21.4", "Fabric"]}
        ]
        gh_called = []
        mr._gh_releases = lambda repo: (gh_called.append(repo), [])[1]

        ctx = QueryContext()
        ctx.cf_available_override = True
        orch = QueryOrchestrator()
        res1 = orch.query_mod(lm, "1.21.4", "fabric", ctx, stage_dir=tmp)
        ok(res1.action == DecisionAction.AUTO_ACCEPT
           and res1.identity and res1.identity.canonical_key == "curseforge:555"
           and res1.artifact and res1.artifact.filename == "coolmod-2.0-fabric.jar",
           "T01: Modrinth 低置信度结果不阻断 CurseForge 精确命中: %s" % (res1.identity and res1.identity.canonical_key))
        ok(len(gh_called) == 0 and "github" in res1.unattempted_platforms,
           "T01/T15: CurseForge 精确命中后提前终止，未冗余查询 GitHub")

        # T02 + S11: Modrinth has project with ONLY COMPATIBLE_RELAXED (26.4 -> 26.4.1),
        # CurseForge has nothing, GitHub has COMPATIBLE_EXACT (26.4.1) -> MUST continue & pick GitHub exact!
        mr.mr_lookup_sha1 = lambda s: {"project_id": "MR_COOL", "project_slug": "coolmod"}
        mr.mr_versions = lambda pid, mc=None, ldr=None: (
            [] if mc == "26.4.1" else [{
                "id": "mv1", "version_number": "1.0+26.4", "date_published": "2026-01-01",
                "game_versions": ["26.4"], "loaders": ["fabric"], "version_type": "release",
                "files": [{"primary": True, "filename": "coolmod-26.4.jar", "url": "https://mr.invalid/26.4.jar"}],
            }]
        )
        mr.mr_get = lambda p: {"id": "MR_COOL", "slug": "coolmod", "source_url": "https://github.com/deva/coolmod"}
        cf.cf_search = lambda *a, **k: []
        cf.cf_files = lambda *a, **k: []
        mr.mc_release_date = lambda v: "2026-01-01T00:00:00Z"
        mr._gh_releases = lambda repo: [{
            "tag_name": "v2.0", "name": "26.4.1", "published_at": "2026-05-01T00:00:00Z",
            "assets": [{"name": "coolmod-26.4.1-fabric.jar",
                        "browser_download_url": "https://gh.invalid/coolmod-26.4.1-fabric.jar"}],
        }]
        def fake_gh_dl(file_info, dest_dir):
            fn = file_info["files"][0]["filename"]
            p = os.path.join(dest_dir, fn)
            make_jar(p, {
                "fabric.mod.json": json.dumps({"id": "coolmod", "name": "CoolMod", "version": "2.0",
                                               "depends": {"minecraft": "26.4.1"}}),
                "com/deva/Cool.class": b"\xca\xfe\xba\xbe",
            })
            return p, None
        mr.mr_download_file = fake_gh_dl

        ctx2 = QueryContext()
        ctx2.cf_available_override = True
        res2 = orch.query_mod(lm, "26.4.1", "fabric", ctx2, stage_dir=tmp)
        ok(res2.action == DecisionAction.AUTO_ACCEPT
           and res2.identity and res2.identity.canonical_key == "github:deva/coolmod"
           and res2.artifact and res2.artifact.compat_status == CompatStatus.COMPATIBLE_EXACT,
           "T02/S11: Modrinth 仅受限兼容时继续查 GitHub 并命中精确兼容版本")
        ok(any(ident.platform == "modrinth" for ident, _ in res2.fallback_candidates),
           "T02/S11: Modrinth 的受限兼容候选保留在 fallback_candidates 中")

        # S11b: If GitHub has NO release, retained Modrinth COMPATIBLE_RELAXED becomes NEED_CONFIRM!
        mr._gh_releases = lambda repo: []
        ctx2b = QueryContext()
        ctx2b.cf_available_override = True
        res2b = orch.query_mod(lm, "26.4.1", "fabric", ctx2b, stage_dir=tmp)
        ok(res2b.action == DecisionAction.NEED_CONFIRM
           and res2b.identity and res2b.identity.canonical_key == "modrinth:MR_COOL"
           and res2b.artifact and res2b.artifact.compat_status == CompatStatus.COMPATIBLE_RELAXED,
           "S11b: 其他平台无精确版本时回退采用保留的 Modrinth 受限兼容候选并要求确认")

        # T15: Modrinth exact SHA1 + exact target version -> early stop, ZERO CurseForge/mcmod/GitHub calls!
        cf_called = []
        cf.cf_post = lambda *a, **k: (cf_called.append("post"), None)[1]
        cf.cf_search = lambda *a, **k: (cf_called.append("search"), [])[1]
        mr.mr_versions = lambda pid, mc=None, ldr=None: [{
            "id": "mv_exact", "version_number": "2.0+26.4.1", "date_published": "2026-05-01",
            "game_versions": ["26.4.1"], "loaders": ["fabric"], "version_type": "release",
            "files": [{"primary": True, "filename": "coolmod-26.4.1.jar", "url": "https://mr.invalid/exact.jar"}],
        }]
        ctx3 = QueryContext()
        ctx3.cf_available_override = True
        res3 = orch.query_mod(lm, "26.4.1", "fabric", ctx3, stage_dir=tmp)
        ok(res3.action == DecisionAction.AUTO_ACCEPT
           and res3.identity.canonical_key == "modrinth:MR_COOL"
           and len(cf_called) == 0
           and "curseforge" in res3.unattempted_platforms
           and "github" in res3.unattempted_platforms,
           "T15: Modrinth 精确命中提前终止，不冗余查询 CurseForge/GitHub")
    finally:
        _restore_hooks(saved)


def test_t03_t05_t06_t07_t08_identity_and_bug02(tmp):
    print("== 4. BUG-02 / T03 / T05 / T06 / T07 / T08：身份验证、作者变化、Wrapper 与禁止源版本充当成品 ==")
    saved = _save_hooks()
    try:
        # T03: Modrinth SHA1 exact match ignores author change
        lm_sha = make_local_mod(tmp, "renamed_local.jar", {
            "fabric.mod.json": json.dumps({"id": "origmod", "name": "RenamedLocal",
                                           "version": "1.0", "authors": ["OldAuthor"]}),
        })
        mr.mr_lookup_sha1 = lambda s: {"project_id": "MR_SHA"} if s == lm_sha.sha1 else None
        mr.mr_versions = lambda pid, mc=None, ldr=None: [{
            "id": "v_new", "version_number": "2.0", "date_published": "2026-04-01",
            "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
            "files": [{"primary": True, "filename": "origmod-2.0.jar", "url": "https://mr.invalid/2.0.jar"}],
        }]
        res_sha = QueryOrchestrator().query_mod(lm_sha, "1.21.4", "fabric", QueryContext(), stage_dir=tmp)
        ok(res_sha.action == DecisionAction.AUTO_ACCEPT
           and res_sha.identity.level == IdentityLevel.VERIFIED
           and res_sha.artifact.version_number == "2.0",
           "T03: Modrinth SHA1 精确匹配直接 VERIFIED 且不受本地名称/作者变更影响")

        # T06: Author overlap (co-author added: ["Alice"] vs ["Alice", "Bob"]) -> NOT rejected as fork!
        lm_co = make_local_mod(tmp, "coauthor-1.0.jar", {
            "fabric.mod.json": json.dumps({"id": "comod", "name": "CoMod",
                                           "version": "1.0.0", "authors": ["Alice"]}),
        })
        mr.mr_lookup_sha1 = lambda s: None
        cf.cf_post = lambda *a, **k: None
        cf.cf_search = lambda *a, **k: []
        cf.cf_files = lambda *a, **k: []
        mr.mr_search = lambda q, mc=None, ldr=None, limit=10: [
            {"project_id": "MR_CO", "slug": "comod", "title": "CoMod", "author": "Bob"}
        ]
        mr.mr_versions = lambda pid, mc=None, ldr=None: (
            [{"id": "v_t", "version_number": "2.0.0", "date_published": "2026-05-01",
              "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
              "files": [{"primary": True, "filename": "comod-2.0.0.jar", "url": "https://mr.invalid/co2.jar"}]}]
            if mc == "1.21.4" else
            [{"id": "v_s", "version_number": "1.0.0", "date_published": "2026-01-01",
              "game_versions": ["1.20.1"], "loaders": ["fabric"], "version_type": "release",
              "files": [{"primary": True, "filename": "comod-1.0.0.jar", "url": "https://mr.invalid/co1.jar"}]},
             {"id": "v_t", "version_number": "2.0.0", "date_published": "2026-05-01",
              "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
              "files": [{"primary": True, "filename": "comod-2.0.0.jar", "url": "https://mr.invalid/co2.jar"}]}]
        )
        def dl_co(file_info, dest_dir):
            p = os.path.join(dest_dir, "co_probe.jar")
            make_jar(p, {"fabric.mod.json": json.dumps({
                "id": "comod", "name": "CoMod", "version": "1.0.0",
                "authors": ["Alice", "Bob"],
            })})
            return p, None
        mr.mr_download_file = dl_co
        res_co = QueryOrchestrator().query_mod(
            lm_co, "1.21.4", "fabric", QueryContext(), src_mc_version="1.20.1", stage_dir=tmp)
        ok(res_co.action == DecisionAction.NEED_CONFIRM
           and res_co.identity.level == IdentityLevel.PROBABLE
           and not res_co.identity.corroborated
           and res_co.identity.canonical_key == "modrinth:MR_CO"
           and any("交集" in e for e in res_co.identity.evidences),
           "T06: 新增协作者（作者有交集）不被误拒为 Fork，且无强佐证时不自动安装: %s" % res_co.identity.evidences)

        # T06b: Author overlap WITH strong corroboration (matching source repo) -> AUTO_ACCEPT!
        lm_co_repo = make_local_mod(tmp, "comod-repo-1.0.jar", {
            "fabric.mod.json": json.dumps({
                "id": "comod", "name": "CoMod", "version": "1.0.0",
                "authors": ["Alice"],
                "contact": {"sources": "https://github.com/Alice/CoMod"},
            }),
        })
        mr.mr_get = lambda path, *a, **k: (
            {"id": "MR_CO", "slug": "comod", "source_url": "https://github.com/Alice/CoMod"}
            if "MR_CO" in str(path) else None
        )
        res_co_repo = QueryOrchestrator().query_mod(
            lm_co_repo, "1.21.4", "fabric", QueryContext(), src_mc_version="1.20.1", stage_dir=tmp)
        ok(res_co_repo.action == DecisionAction.AUTO_ACCEPT
           and res_co_repo.identity.corroborated is True,
           "T06b: 作者交集结合一致仓库强佐证 -> AUTO_ACCEPT")

        # T07 + T08 (BUG-02): Wrapper mod verifies via nested rep SHA1 (zero download!)
        # and MUST select 1.21.4 target version, NEVER returning 1.20.1 source verification jar!
        inner_bytes = make_jar_bytes({
            "fabric.mod.json": json.dumps({"id": "realmod", "name": "RealMod", "version": "1.4.0"})
        })
        inner_sha1 = sha1_bytes(inner_bytes)
        lm_wrap = make_local_mod(tmp, "realmod_wrapper-1.0.jar", {
            "fabric.mod.json": json.dumps({"id": "realmod_wrapper", "name": "RealMod-Wrapper", "version": "1.0"}),
            "META-INF/jars/realmod-1.4.0.jar": inner_bytes,
            "META-INF/jars/realmod-1.4.0-dup.jar": inner_bytes,
        })
        dl_probe_calls = []
        mr.mr_lookup_sha1 = lambda s: None
        cf.cf_post = lambda *a, **k: None
        cf.cf_search = lambda *a, **k: []
        cf.cf_files = lambda *a, **k: []
        mr.mr_search = lambda q, mc=None, ldr=None, limit=10: [
            {"project_id": "MR_REAL", "slug": "realmod", "title": "RealMod"}
        ]
        mr.mr_versions = lambda pid, mc=None, ldr=None: (
            [{"id": "v_target", "version_number": "2.0.0+mc1.21.4", "date_published": "2026-06-01",
              "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
              "files": [{"primary": True, "filename": "realmod-2.0.0-1.21.4.jar",
                         "url": "https://mr.invalid/target.jar"}]}]
            if mc == "1.21.4" else
            [{"id": "v_src", "version_number": "1.4.0+mc1.20.1", "date_published": "2025-01-01",
              "game_versions": ["1.20.1"], "loaders": ["fabric"], "version_type": "release",
              "files": [{"primary": True, "filename": "realmod-1.4.0-1.20.1.jar",
                         "url": "https://mr.invalid/src.jar",
                         "hashes": {"sha1": inner_sha1}}]},
             {"id": "v_target", "version_number": "2.0.0+mc1.21.4", "date_published": "2026-06-01",
              "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
              "files": [{"primary": True, "filename": "realmod-2.0.0-1.21.4.jar",
                         "url": "https://mr.invalid/target.jar"}]}]
        )
        mr.mr_download_file = lambda *a, **k: (dl_probe_calls.append(a), (None, "should not download"))[1]
        res_wrap = QueryOrchestrator().query_mod(
            lm_wrap, "1.21.4", "fabric", QueryContext(), src_mc_version="1.20.1", stage_dir=tmp)
        ok(res_wrap.action == DecisionAction.AUTO_ACCEPT
           and res_wrap.identity.level == IdentityLevel.VERIFIED
           and res_wrap.artifact.version_number == "2.0.0+mc1.21.4"
           and res_wrap.artifact.staged_path is None
           and len(dl_probe_calls) == 0,
           "BUG-02 / T07 / T08: Wrapper 零下载 SHA1 校验通过，且选用目标 1.21.4 而非源 1.20.1 校验包")

        # T08b (BUG-02): If project has ONLY 1.20.1 (no 1.21.4), MUST return VERSION_NOT_FOUND, NEVER 1.20.1!
        mr.mr_versions = lambda pid, mc=None, ldr=None: (
            [] if mc == "1.21.4" else
            [{"id": "v_src", "version_number": "1.4.0+mc1.20.1", "date_published": "2025-01-01",
              "game_versions": ["1.20.1"], "loaders": ["fabric"], "version_type": "release",
              "files": [{"primary": True, "filename": "realmod-1.4.0-1.20.1.jar",
                         "url": "https://mr.invalid/src.jar",
                         "hashes": {"sha1": inner_sha1}}]}]
        )
        mr.mr_get = lambda *a, **k: None
        mr._mcmod_search = lambda q: None
        cf.cf_post = lambda *a, **k: None
        cf.cf_search = lambda *a, **k: []
        ctx_nv = QueryContext()
        ctx_nv.cf_available_override = True
        res_nv = QueryOrchestrator().query_mod(
            lm_wrap, "1.21.4", "fabric", ctx_nv, src_mc_version="1.20.1", stage_dir=tmp)
        ok(res_nv.action == DecisionAction.UNRESOLVED
           and res_nv.final_status == MigrationItemStatus.VERSION_NOT_FOUND
           and res_nv.artifact is None,
           "BUG-02 / T08b: 源版本校验通过但无目标 1.21.4 时绝不把源 1.20.1 充当成品")

        # T05: Same Mod ID but disjoint authors (Fork) -> Modrinth rejected -> falls back to Fork's GitHub!
        lm_fork = make_local_mod(tmp, "somemod-fork.jar", {
            "fabric.mod.json": json.dumps({
                "id": "somemod", "name": "SomeMod", "version": "1.0.0",
                "authors": ["ForkAuthor"],
                "contact": {"sources": "https://github.com/forkauthor/somemod-fork"},
            }),
        })
        mr.mr_lookup_sha1 = lambda s: None
        cf.cf_post = lambda *a, **k: None
        cf.cf_search = lambda *a, **k: []
        cf.cf_files = lambda *a, **k: []
        mr.mr_search = lambda q, mc=None, ldr=None, limit=10: [
            {"project_id": "MR_ORIG", "slug": "somemod", "title": "SomeMod", "author": "OrigAuthor"}
        ]
        mr.mr_versions = lambda pid, mc=None, ldr=None: [{
            "id": "v1", "version_number": "1.0.0", "date_published": "2026-01-01",
            "game_versions": ["1.20.1", "1.21.4"], "loaders": ["fabric"], "version_type": "release",
            "files": [{"primary": True, "filename": "orig.jar", "url": "https://mr.invalid/orig.jar",
                       "hashes": {"sha1": "a" * 40}}],
        }]
        mr.mc_release_date = lambda v: "2026-01-01T00:00:00Z"
        mr._gh_releases = lambda repo: [{
            "tag_name": "v2", "name": "1.21.4", "published_at": "2026-04-01T00:00:00Z",
            "assets": [{"name": "somemod-fork-1.21.4-fabric.jar",
                        "browser_download_url": "https://gh.invalid/fork.jar"}],
        }]
        def dl_fork(file_info, dest_dir):
            url = file_info["files"][0]["url"]
            fn = file_info["files"][0]["filename"]
            p = os.path.join(dest_dir, fn)
            if "mr.invalid" in url:
                make_jar(p, {"fabric.mod.json": json.dumps({
                    "id": "somemod", "name": "SomeMod", "version": "1.0.0", "authors": ["OrigAuthor"]})})
            else:
                make_jar(p, {
                    "fabric.mod.json": json.dumps({
                        "id": "somemod", "name": "SomeMod", "version": "2.0.0",
                        "authors": ["ForkAuthor"], "depends": {"minecraft": "1.21.4"}}),
                    "com/fork/F.class": b"\xca\xfe\xba\xbe",
                })
            return p, None
        mr.mr_download_file = dl_fork
        ctx_fk = QueryContext()
        ctx_fk.cf_available_override = False
        res_fk = QueryOrchestrator().query_mod(
            lm_fork, "1.21.4", "fabric", ctx_fk, src_mc_version="1.20.1", stage_dir=tmp)
        ok(res_fk.action == DecisionAction.AUTO_ACCEPT
           and res_fk.identity.canonical_key == "github:forkauthor/somemod-fork"
           and any(r.status == ProviderStatus.IDENTITY_REJECTED_FORK for r in res_fk.rejected_candidates),
           "T05: 同 Mod ID 不同作者（Fork）拒绝 Modrinth 原版并自动回退到 Fork 的 GitHub 仓库")
    finally:
        _restore_hooks(saved)


def test_bug05_t04_t09_s10_curseforge_threshold_loader_and_crosscheck(tmp):
    print("== 5. BUG-05 / T04 / T09 / S10：CurseForge 阈值、加载器校验、指纹交叉验证与 mcmod 上限 ==")
    saved = _save_hooks()
    try:
        lm = make_local_mod(tmp, "myunique-1.0.jar", {
            "fabric.mod.json": json.dumps({"id": "myunique", "name": "MyUnique", "version": "1.0",
                                           "authors": ["Maker"]}),
        })
        mr.mr_lookup_sha1 = lambda s: None
        mr.mr_search = lambda *a, **k: []
        mr._mcmod_search = lambda q: None
        cf.cf_post = lambda *a, **k: None

        # T04 / BUG-05a: CurseForge returns low-score unrelated mod (0.25) -> MUST reject!
        cf.cf_search = lambda q, mc=None, ldr=None, limit=10: [
            {"id": 999, "slug": "completely-unrelated", "name": "Unrelated Mod", "authors": [{"name": "Other"}]}
        ]
        cf.cf_files = lambda mid, mc=None, ldr=None, limit=50: [
            {"id": 1, "fileName": "unrelated-1.21.4.jar", "releaseType": 1,
             "fileDate": "2026-01-01", "downloadUrl": "https://cf.invalid/u.jar",
             "gameVersions": ["1.21.4", "Fabric"]}
        ]
        ctx = QueryContext()
        ctx.cf_available_override = True
        res = QueryOrchestrator().query_mod(lm, "1.21.4", "fabric", ctx, stage_dir=tmp)
        ok(res.action == DecisionAction.UNRESOLVED
           and res.final_status == MigrationItemStatus.IDENTITY_UNCERTAIN,
           "BUG-05 / T04: CurseForge 低匹配度候选被拒绝（不再 best_s > 0 误匹配）: %s" % res.final_status.value)

        # T09 / BUG-05b: CurseForge fallback `cf_files(mid)` returns Forge-only file for Fabric target -> REJECTED!
        cf.cf_search = lambda q, mc=None, ldr=None, limit=10: [
            {"id": 1001, "slug": "myunique", "name": "MyUnique", "authors": [{"name": "Maker"}]}
        ]
        cf.cf_files = lambda mid, mc=None, ldr=None, limit=50: (
            [] if ldr == "fabric" else [
                {"id": 2, "fileName": "myunique-1.21.4-forge.jar", "releaseType": 1,
                 "fileDate": "2026-02-01", "downloadUrl": "https://cf.invalid/forge.jar",
                 "gameVersions": ["1.21.4", "Forge"]}
            ]
        )
        ctx2 = QueryContext()
        ctx2.cf_available_override = True
        res2 = QueryOrchestrator().query_mod(lm, "1.21.4", "fabric", ctx2, stage_dir=tmp)
        ok(res2.action == DecisionAction.UNRESOLVED
           and res2.final_status == MigrationItemStatus.LOADER_INCOMPATIBLE,
           "BUG-05 / T09: CurseForge 无筛选回退时严格校验加载器，拒绝 Forge 文件用于 Fabric")

        # S10a: CurseForge MurmurHash2 fingerprint cross-validation
        # Case 1: project metadata matches -> VERIFIED
        cf.cf_post = lambda path, payload: {"data": {"exactMatches": [
            {"file": {"id": 701, "modId": 1001, "fileName": "myunique-1.0.jar"}}
        ]}}
        cf.cf_project = lambda mid: {"id": 1001, "slug": "myunique", "name": "MyUnique",
                                     "authors": [{"name": "Maker"}]}
        cf.cf_files = lambda mid, mc=None, ldr=None, limit=50: [
            {"id": 702, "fileName": "myunique-2.0-fabric.jar", "releaseType": 1,
             "fileDate": "2026-03-01", "downloadUrl": "https://cf.invalid/f.jar",
             "gameVersions": ["1.21.4", "Fabric"]}
        ]
        ctx_fp1 = QueryContext()
        ctx_fp1.cf_available_override = True
        id_fp1 = CurseForgeProvider().lookup_by_hash(lm, ctx_fp1)
        ok(id_fp1 and id_fp1.level == IdentityLevel.VERIFIED and id_fp1.confidence == 1.0,
           "S10a: CurseForge 指纹命中且元数据交叉验证通过 -> VERIFIED")

        # Case 2: project metadata CONTRADICTS local mod -> UNCERTAIN (needs confirmation!)
        cf.cf_project = lambda mid: {"id": 2002, "slug": "totally-different", "name": "Totally Different",
                                     "authors": [{"name": "Stranger"}]}
        cf.cf_post = lambda path, payload: {"data": {"exactMatches": [
            {"file": {"id": 701, "modId": 2002, "fileName": "different-1.0.jar"}}
        ]}}
        ctx_fp2 = QueryContext()
        ctx_fp2.cf_available_override = True
        id_fp2 = CurseForgeProvider().lookup_by_hash(lm, ctx_fp2)
        ok(id_fp2 and id_fp2.level == IdentityLevel.UNCERTAIN and id_fp2.confidence < mm.HIGH_CONF,
           "S10a: CurseForge 指纹命中但元数据冲突 -> 降级 UNCERTAIN 需人工确认")

        # S10b: mcmod.cn locator NEVER assigns 1.0 confidence (capped <= 0.75 -> NEED_CONFIRM!)
        import base64
        cf.cf_post = lambda *a, **k: None
        cf.cf_search = lambda *a, **k: []
        mr._mcmod_search = lambda q: "https://www.mcmod.cn/class/12345.html"
        enc = base64.b64encode(b"https://modrinth.com/mod/myunique-mcmod").decode()

        class _Resp:
            text = '<h3>MyUnique</h3><a href="//link.mcmod.cn/target/%s">mr</a>' % enc
            encoding = "utf-8"
            def raise_for_status(self): pass

        mr._SESSION.get = lambda url, **kw: _Resp()
        mr.mr_get = lambda p: {"id": "MR_MCMOD", "slug": "myunique-mcmod", "title": "MyUnique"}
        mr.mr_download_file = lambda fi, d, **kw: (
            (lambda p: (make_jar(p, {"fabric.mod.json": json.dumps(
                {"id": "myunique", "name": "MyUnique", "version": "2.0", "authors": ["Maker"]})}), (p, None))[1])
            (os.path.join(d, "mcmod_probe.jar"))
        )
        mr.mr_versions = lambda pid, mc=None, ldr=None: [{
            "id": "vm1", "version_number": "2.0", "date_published": "2026-04-01",
            "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
            "files": [{"primary": True, "filename": "myunique-2.0.jar", "url": "https://mr.invalid/m.jar"}],
        }]
        ctx_mc = QueryContext()
        ctx_mc.cf_available_override = False
        res_mc = QueryOrchestrator().query_mod(lm, "1.21.4", "fabric", ctx_mc, stage_dir=tmp)
        ok(res_mc.action == DecisionAction.NEED_CONFIRM
           and res_mc.identity and res_mc.identity.confidence <= 0.75,
           "S10b: mcmod.cn 仅提供候选线索（置信度 %.2f <= 0.75），不直接赋予 1.0 置信度" % res_mc.identity.confidence)
    finally:
        _restore_hooks(saved)


def test_bug14_t10_s01_s02_s03_s04_github_loader_and_probe_budget(tmp):
    print("== 6. BUG-14 / T10 / S01-S04：GitHub 加载器校验、探测上限与未知兼容性处理 ==")
    saved = _save_hooks()
    try:
        # S01: Default probe limit is 3 everywhere
        ok(QueryContext().github_probe_limit == 3, "S01: QueryContext 默认 github_probe_limit == 3")
        ok(mm.RunConfig().github_probe_limit == 3, "S01: RunConfig 默认 github_probe_limit == 3")
        orig_argv = sys.argv
        try:
            sys.argv = ["mod_migrator.py"]
            ok(parse_args().github_probe_limit == 3, "S01: CLI 默认 --github-probe-limit == 3")
            sys.argv = ["mod_migrator.py", "--github-probe-limit", "5"]
            ok(parse_args().github_probe_limit == 5, "S01: CLI --github-probe-limit 5 解析正确")
        finally:
            sys.argv = orig_argv

        lm = make_local_mod(tmp, "ghmod-1.0.jar", {
            "fabric.mod.json": json.dumps({
                "id": "ghmod", "name": "GHMod", "version": "1.0",
                "contact": {"sources": "https://github.com/dev/ghmod"},
            }),
        })
        mr.mr_lookup_sha1 = lambda s: None
        mr.mr_search = lambda *a, **k: []
        mr._mcmod_search = lambda q: None
        mr.mc_release_date = lambda v: "2026-01-01T00:00:00Z"

        # T10 / BUG-14: Release has Forge-named jar + neutrally named Forge-inside jar + Fabric jar
        probed_names = []
        mr._gh_releases = lambda repo: [{
            "tag_name": "v2.0", "name": "v2.0 for 1.21.4", "published_at": "2026-05-01T00:00:00Z",
            "assets": [
                {"name": "ghmod-1.21.4-forge.jar", "browser_download_url": "https://gh.invalid/1"},
                {"name": "ghmod-1.21.4-universal.jar", "browser_download_url": "https://gh.invalid/2"},
                {"name": "ghmod-1.21.4-fabric.jar", "browser_download_url": "https://gh.invalid/3"},
                {"name": "ghmod-1.21.4-sources.jar", "browser_download_url": "https://gh.invalid/4"},
            ],
        }]
        def dl_t10(file_info, dest_dir):
            fn = file_info["files"][0]["filename"]
            probed_names.append(fn)
            p = os.path.join(dest_dir, fn)
            if "fabric" in fn:
                make_jar(p, {
                    "fabric.mod.json": json.dumps({"id": "ghmod", "name": "GHMod", "version": "2.0",
                                                   "depends": {"minecraft": "1.21.4"}}),
                    "com/dev/G.class": b"\xca\xfe\xba\xbe",
                })
            else:
                # Forge-only inside despite neutral filename
                make_jar(p, {
                    "META-INF/mods.toml": 'modLoader="javafml"\n[[mods]]\nmodId="ghmod"\ndisplayName="GHMod"\nversion="2.0"\n',
                    "com/dev/G.class": b"\xca\xfe\xba\xbe",
                })
            return p, None
        mr.mr_download_file = dl_t10

        ctx10 = QueryContext(github_probe_limit=3)
        ctx10.cf_available_override = False
        res10 = QueryOrchestrator().query_mod(lm, "1.21.4", "fabric", ctx10, stage_dir=tmp)
        ok(res10.action == DecisionAction.AUTO_ACCEPT
           and res10.artifact and res10.artifact.filename == "ghmod-1.21.4-fabric.jar",
           "BUG-14 / T10: GitHub 优先选 Fabric 候选并校验 JAR 内部加载器成功")
        ok("ghmod-1.21.4-forge.jar" not in probed_names
           and "ghmod-1.21.4-sources.jar" not in probed_names,
           "BUG-14 / T10: Forge 与 sources 文件在下载前即被预过滤跳过，未浪费探测次数: %s" % probed_names)

        # BUG-14b: Release ONLY has neutral-named jar that is Forge inside -> MUST REJECT!
        mr._gh_releases = lambda repo: [{
            "tag_name": "v2.0", "name": "v2.0 for 1.21.4", "published_at": "2026-05-01T00:00:00Z",
            "assets": [
                {"name": "ghmod-1.21.4.jar", "browser_download_url": "https://gh.invalid/forge_disguised"},
            ],
        }]
        ctx10b = QueryContext(github_probe_limit=3)
        ctx10b.cf_available_override = False
        res10b = QueryOrchestrator().query_mod(lm, "1.21.4", "fabric", ctx10b, stage_dir=tmp)
        ok(res10b.action == DecisionAction.UNRESOLVED
           and res10b.final_status == MigrationItemStatus.LOADER_INCOMPATIBLE,
           "BUG-14b: 中性文件名内含 Forge JAR 时解包校验拒绝并标记 LOADER_INCOMPATIBLE")

        # S02 + S03: 5 neutral assets in one Release; target compatible one is #4!
        # With limit=2 -> probes 2, hits budget_exhausted=True, exhausted=False, remaining=3, status=BUDGET_EXHAUSTED!
        # With limit=5 -> probes 4, finds target #4 and succeeds!
        mr._gh_releases = lambda repo: [{
            "tag_name": "v3.0", "name": "v3.0", "published_at": "2026-05-01T00:00:00Z",
            "assets": [
                {"name": "ghmod-cand-%d.jar" % i, "browser_download_url": "https://gh.invalid/c%d" % i}
                for i in range(1, 6)
            ],
        }]
        probe_log = []
        def dl_budget(file_info, dest_dir):
            fn = file_info["files"][0]["filename"]
            probe_log.append(fn)
            p = os.path.join(dest_dir, fn)
            mc_dep = "1.21.4" if "cand-4" in fn else "1.20.1"
            make_jar(p, {
                "fabric.mod.json": json.dumps({"id": "ghmod", "name": "GHMod", "version": "3.0",
                                               "depends": {"minecraft": mc_dep}}),
                "com/dev/G.class": b"\xca\xfe\xba\xbe",
            })
            return p, None
        mr.mr_download_file = dl_budget

        probe_log.clear()
        ctx_lim2 = QueryContext(github_probe_limit=2)
        ctx_lim2.cf_available_override = False
        res_lim2 = QueryOrchestrator().query_mod(lm, "1.21.4", "fabric", ctx_lim2, stage_dir=tmp)
        ok(len(probe_log) == 2
           and res_lim2.action == DecisionAction.UNRESOLVED
           and res_lim2.final_status == MigrationItemStatus.BUDGET_EXHAUSTED
           and res_lim2.budget_exhausted is True
           and res_lim2.exhausted is False
           and res_lim2.probe_summary["github"]["probed_count"] == 2
           and res_lim2.probe_summary["github"]["remaining_candidates"] == 3,
           "S02/S03: 探测上限=2 时实际探测 2 个、剩余 3 个，准确标记 BUDGET_EXHAUSTED 且 exhausted=False")

        probe_log.clear()
        ctx_lim5 = QueryContext(github_probe_limit=5)
        ctx_lim5.cf_available_override = False
        res_lim5 = QueryOrchestrator().query_mod(lm, "1.21.4", "fabric", ctx_lim5, stage_dir=tmp)
        ok(len(probe_log) == 4
           and res_lim5.action == DecisionAction.AUTO_ACCEPT
           and res_lim5.artifact and res_lim5.artifact.filename == "ghmod-cand-4.jar",
           "S02: 调高探测上限=5 后探测至第 4 个候选并成功命中")

        # S04: GitHub candidate lacking MC version evidence -> COMPATIBILITY_UNKNOWN (NEVER AUTO_ACCEPT!)
        mr._gh_releases = lambda repo: [{
            "tag_name": "latest", "name": "Latest Build", "published_at": "2026-05-01T00:00:00Z",
            "assets": [{"name": "ghmod-latest.jar", "browser_download_url": "https://gh.invalid/unk"}],
        }]
        def dl_unk(file_info, dest_dir):
            p = os.path.join(dest_dir, file_info["files"][0]["filename"])
            make_jar(p, {
                "fabric.mod.json": json.dumps({"id": "ghmod", "name": "GHMod", "version": "9.0"}),
                "com/dev/G.class": b"\xca\xfe\xba\xbe",
            })
            return p, None
        mr.mr_download_file = dl_unk

        ctx_unk = QueryContext()
        ctx_unk.cf_available_override = False
        res_unk = QueryOrchestrator().query_mod(lm, "1.21.4", "fabric", ctx_unk, stage_dir=tmp)
        ok(res_unk.action == DecisionAction.NEED_CONFIRM
           and res_unk.final_status == MigrationItemStatus.COMPATIBILITY_UNKNOWN
           and res_unk.artifact and res_unk.artifact.compat_status == CompatStatus.COMPATIBILITY_UNKNOWN,
           "S04: GitHub 候选缺少版本证据 -> COMPATIBILITY_UNKNOWN（不静默 AUTO_ACCEPT）")
    finally:
        _restore_hooks(saved)


def test_s05_s06_layer3_download_and_verify_fallback(tmp):
    print("== 7. S05 / S06：首选候选下载失败与平台/JAR 声明不一致时的自动回退 ==")
    saved = _save_hooks()
    try:
        lm = make_local_mod(tmp, "fbmod-1.0.jar", {
            "fabric.mod.json": json.dumps({
                "id": "fbmod", "name": "FBMod", "version": "1.0",
                "authors": ["DevFB"],
                "contact": {"sources": "https://github.com/dev/fbmod"},
            }),
        })
        good_jar_bytes = make_jar_bytes({
            "fabric.mod.json": json.dumps({"id": "fbmod", "name": "FBMod", "version": "2.0",
                                           "authors": ["DevFB"],
                                           "depends": {"minecraft": "1.21.4"}}),
            "com/dev/FB.class": b"\xca\xfe\xba\xbe",
        })
        good_sha1 = sha1_bytes(good_jar_bytes)

        # S05: Modrinth primary release download fails -> falls back to 2nd Modrinth release and succeeds!
        mr.mr_lookup_sha1 = lambda s: {"project_id": "MR_FB"}
        mr.mr_versions = lambda pid, mc=None, ldr=None: [
            {"id": "v_bad_dl", "version_number": "2.1", "date_published": "2026-06-01",
             "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
             "files": [{"primary": True, "filename": "fbmod-2.1.jar", "url": "https://mr.invalid/bad_dl"}]},
            {"id": "v_good", "version_number": "2.0", "date_published": "2026-05-01",
             "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
             "files": [{"primary": True, "filename": "fbmod-2.0.jar", "url": "https://mr.invalid/good",
                        "hashes": {"sha1": good_sha1}}]},
        ]
        def dl_s05(file_info, dest_dir):
            url = file_info["files"][0]["url"]
            fn = file_info["files"][0]["filename"]
            if "bad_dl" in url:
                return None, "simulated 503 network failure"
            p = os.path.join(dest_dir, fn)
            open(p, "wb").write(good_jar_bytes)
            return p, None

        ctx5 = QueryContext()
        orch = QueryOrchestrator()
        mres5 = orch.query_mod(lm, "1.21.4", "fabric", ctx5, stage_dir=tmp)
        dl_root = tempfile.mkdtemp(prefix="dl_s05_", dir=tmp)
        dest5, id5, art5, err5, _def5 = download_and_verify_with_fallback(
            lm, mres5, "1.21.4", "fabric", dl_root, ctx5, orchestrator=orch, download_fn=dl_s05)
        ok(dest5 is not None and err5 is None and art5.version_number == "2.0",
           "S05: 首选候选下载失败后自动采用备选候选 2.0 并通过校验")

        # S06: Modrinth tags release as Fabric+1.21.4 (causing early stop!),
        # BUT downloaded JAR actually contains Forge-only mods.toml (platform lie!).
        # Layer 3 MUST reject it AND expand to unattempted CurseForge platform and succeed!
        mr.mr_versions = lambda pid, mc=None, ldr=None: [
            {"id": "v_lie", "version_number": "2.2", "date_published": "2026-06-01",
             "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
             "files": [{"primary": True, "filename": "fbmod-lie.jar", "url": "https://mr.invalid/lie"}]},
        ]
        cf.cf_post = lambda *a, **k: None
        cf.cf_search = lambda q, mc=None, ldr=None, limit=10: [
            {"id": 888, "slug": "fbmod", "name": "FBMod", "authors": [{"name": "DevFB"}]}
        ]
        cf.cf_files = lambda mid, mc=None, ldr=None, limit=50: [
            {"id": 8881, "fileName": "fbmod-cf-real-fabric.jar", "releaseType": 1,
             "fileDate": "2026-06-01", "downloadUrl": "https://cf.invalid/real_fabric",
             "gameVersions": ["1.21.4", "Fabric"]}
        ]
        def dl_s06(file_info, dest_dir):
            url = file_info["files"][0]["url"]
            fn = file_info["files"][0]["filename"]
            p = os.path.join(dest_dir, fn)
            if "lie" in url:
                make_jar(p, {
                    "META-INF/mods.toml": 'modLoader="javafml"\n[[mods]]\nmodId="fbmod"\ndisplayName="FBMod"\nversion="2.2"\n',
                    "com/dev/FB.class": b"\xca\xfe\xba\xbe",
                })
            else:
                open(p, "wb").write(good_jar_bytes)
            return p, None

        ctx6 = QueryContext()
        ctx6.cf_available_override = True
        mres6 = orch.query_mod(lm, "1.21.4", "fabric", ctx6, stage_dir=tmp)
        ok(mres6.action == DecisionAction.AUTO_ACCEPT
           and mres6.identity.platform == "modrinth"
           and "curseforge" in mres6.unattempted_platforms,
           "S06 前置: 初筛命中 Modrinth 提前终止")
        dest6, id6, art6, err6, _def6 = download_and_verify_with_fallback(
            lm, mres6, "1.21.4", "fabric", dl_root, ctx6, orchestrator=orch, download_fn=dl_s06)
        ok(dest6 is not None and err6 is None
           and id6.canonical_key == "curseforge:888"
           and art6.filename == "fbmod-cf-real-fabric.jar",
           "S06: Modrinth 平台标签与 JAR 内部加载器不一致时，自动回退扩展至 CurseForge 并成功")
        ok(any("二次校验失败" in r.reason and r.status == ProviderStatus.LOADER_INCOMPATIBLE
               for r in mres6.rejected_candidates),
           "S06: 错误候选的拒绝原因准确记录在 rejected_candidates")

        # S05b: SHA1 hash mismatch triggers fallback!
        mr.mr_versions = lambda pid, mc=None, ldr=None: [
            {"id": "v_corrupt", "version_number": "2.3", "date_published": "2026-07-01",
             "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
             "files": [{"primary": True, "filename": "fbmod-2.3.jar", "url": "https://mr.invalid/corrupt",
                        "hashes": {"sha1": "0" * 40}}]},
            {"id": "v_good", "version_number": "2.0", "date_published": "2026-05-01",
             "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
             "files": [{"primary": True, "filename": "fbmod-2.0.jar", "url": "https://mr.invalid/good",
                        "hashes": {"sha1": good_sha1}}]},
        ]
        def dl_s05b(file_info, dest_dir):
            p = os.path.join(dest_dir, file_info["files"][0]["filename"])
            open(p, "wb").write(good_jar_bytes)
            return p, None
        ctx5b = QueryContext()
        mres5b = orch.query_mod(lm, "1.21.4", "fabric", ctx5b, stage_dir=tmp)
        dest5b, id5b, art5b, err5b, _def5b = download_and_verify_with_fallback(
            lm, mres5b, "1.21.4", "fabric", dl_root, ctx5b, orchestrator=orch, download_fn=dl_s05b)
        ok(dest5b is not None and art5b.version_number == "2.0"
           and any("SHA1" in r.reason for r in mres5b.rejected_candidates),
           "S05b: 文件 SHA1 校验失败时自动回退至有效备选候选 2.0")
    finally:
        _restore_hooks(saved)


def test_t13_t14_s08_unavailable_and_incomplete_telemetry(tmp):
    print("== 8. T13 / T14 / S08：平台不可用、熔断与失败聚合不丢失信息 ==")
    saved = _save_hooks()
    try:
        lm = make_local_mod(tmp, "unavail-1.0.jar", {
            "fabric.mod.json": json.dumps({"id": "unavail", "name": "UnavailMod", "version": "1.0"}),
        })

        # S08: Modrinth finds project -> VERSION_NOT_FOUND, AND CurseForge returns HTTP 403!
        # Final status is VERSION_NOT_FOUND, BUT unavailable_platforms["curseforge"] MUST be preserved
        # AND exhausted MUST be False AND CurseForge circuit breaker MUST trip!
        mr.mr_lookup_sha1 = lambda s: {"project_id": "MR_U"}
        mr.mr_versions = lambda *a, **k: []
        mr.mr_get = lambda *a, **k: {"id": "MR_U", "slug": "unavail"}
        mr._mcmod_search = lambda q: None

        class _Resp403:
            status_code = 403
            headers = {}
            def raise_for_status(self): raise requests.HTTPError("403")

        cf_http_calls = []
        cf._SESSION.post = lambda *a, **k: (cf_http_calls.append("post"), _Resp403())[1]
        cf._SESSION.get = lambda *a, **k: (cf_http_calls.append("get"), _Resp403())[1]

        ctx = QueryContext()
        ctx.cf_available_override = True
        orch = QueryOrchestrator()
        res = orch.query_mod(lm, "1.21.4", "fabric", ctx, stage_dir=tmp)
        ok(res.action == DecisionAction.UNRESOLVED
           and res.final_status == MigrationItemStatus.VERSION_NOT_FOUND,
           "S08: Modrinth 已识别项目但无目标版本 -> 聚合为 VERSION_NOT_FOUND")
        ok("curseforge" in res.unavailable_platforms
           and "403" in res.unavailable_platforms["curseforge"]
           and res.exhausted is False,
           "S08: 聚合为 VERSION_NOT_FOUND 时仍完整保留 CurseForge 不可用信息且 exhausted=False")
        ok(ctx.is_circuit_broken("curseforge"), "T13: CurseForge 403 触发熔断器")

        # Subsequent query in same QueryContext must NOT hit CurseForge HTTP again!
        calls_before = len(cf_http_calls)
        res_next = orch.query_mod(lm, "1.21.4", "fabric", ctx, stage_dir=tmp)
        ok(len(cf_http_calls) == calls_before and "curseforge" in res_next.unavailable_platforms,
           "T13: 熔断后后续查询跳过 CurseForge 网络请求并继续记录不可用状态")

        # T13b: Modrinth timeout + CurseForge unavailable -> SOURCE_UNAVAILABLE (not PROJECT_NOT_FOUND!)
        def raise_timeout(*a, **k):
            raise requests.Timeout("simulated timeout")
        mr.mr_lookup_sha1 = raise_timeout
        ctx_to = QueryContext()
        ctx_to.trip_circuit("curseforge", "CurseForge API Key 无效或被拒绝 (HTTP 403)")
        res_to = orch.query_mod(lm, "1.21.4", "fabric", ctx_to, stage_dir=tmp)
        ok(res_to.final_status == MigrationItemStatus.SOURCE_UNAVAILABLE
           and "modrinth" in res_to.unavailable_platforms
           and "curseforge" in res_to.unavailable_platforms
           and res_to.exhausted is False,
           "T13b: 全部平台超时/不可用时准确返回 SOURCE_UNAVAILABLE，不误报为项目不存在")
    finally:
        _restore_hooks(saved)


def test_t16_s09_cross_platform_identity_and_e2e_file_safety(tmp):
    print("== 9. T16 / S09：跨平台同名项目不误合并与端到端迁移+P0文件安全一致性 ==")
    saved = _save_hooks()
    try:
        src_dir = os.path.join(tmp, "e2e_src")
        dst_dir = os.path.join(tmp, "e2e_dst")
        os.makedirs(src_dir, exist_ok=True)
        os.makedirs(dst_dir, exist_ok=True)

        # Two source mods with SAME mod_id ("sharedmod") & SAME name ("SharedMod"),
        # one resolves on Modrinth (modrinth:MR_SHARED) and one on CurseForge (curseforge:777),
        # AND both publish the exact same filename "sharedmod-2.0.jar"!
        # They MUST NOT be wrongly merged as duplicates, and BOTH must install safely (auto-rename)!
        j1 = os.path.join(src_dir, "01_mr.jar")
        j2 = os.path.join(src_dir, "02_cf.jar")
        make_jar(j1, {"fabric.mod.json": json.dumps({"id": "sharedmod", "name": "SharedMod", "version": "1.0",
                                                     "authors": ["TeamA"]})})
        make_jar(j2, {"fabric.mod.json": json.dumps({"id": "sharedmod", "name": "SharedMod", "version": "1.0",
                                                     "authors": ["TeamB"]})})
        sha_j1 = mm.sha1_of(j1)
        sha_j2 = mm.sha1_of(j2)

        mr_payload = make_jar_bytes({
            "fabric.mod.json": json.dumps({"id": "sharedmod", "name": "SharedMod", "version": "2.0",
                                           "authors": ["TeamA"], "depends": {"minecraft": "1.21.4"}}),
            "com/a/A.class": b"\xca\xfe\xba\xbe",
        })
        cf_payload = make_jar_bytes({
            "fabric.mod.json": json.dumps({"id": "sharedmod", "name": "SharedMod", "version": "2.0",
                                           "authors": ["TeamB"], "depends": {"minecraft": "1.21.4"}}),
            "com/b/B.class": b"\xca\xfe\xba\xbe",
        })

        mr.mr_lookup_sha1 = lambda s: ({"project_id": "MR_SHARED"} if s == sha_j1 else None)
        mr.mr_search = lambda *a, **k: []
        mr.mr_versions = lambda pid, mc=None, ldr=None: (
            [{"id": "vm_s", "version_number": "2.0", "date_published": "2026-05-01",
              "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
              "files": [{"primary": True, "filename": "sharedmod-2.0.jar",
                         "url": "https://mr.invalid/shared",
                         "hashes": {"sha1": sha1_bytes(mr_payload)}}]}]
            if pid == "MR_SHARED" else []
        )
        mr._mcmod_search = lambda q: None
        cf.cf_post = lambda path, payload: {"data": {"exactMatches": [
            {"file": {"id": 7771, "modId": 777, "fileName": "sharedmod-1.0.jar"}}
        ]}}
        cf.cf_project = lambda mid: {"id": 777, "slug": "sharedmod", "name": "SharedMod",
                                     "authors": [{"name": "TeamB"}]}
        cf.cf_files = lambda mid, mc=None, ldr=None, limit=50: [
            {"id": 7772, "fileName": "sharedmod-2.0.jar", "releaseType": 1,
             "fileDate": "2026-05-01", "downloadUrl": "https://cf.invalid/shared",
             "gameVersions": ["1.21.4", "Fabric"],
             "hashes": [{"algo": 1, "value": sha1_bytes(cf_payload)}]}
        ]

        def fake_dl(file_info, dest_dir, ua=None):
            url = file_info["files"][0]["url"]
            fn = file_info["files"][0]["filename"]
            safe, err = fs.validate_download_filename(fn)
            if err:
                return None, err
            p = os.path.join(dest_dir, safe)
            open(p, "wb").write(mr_payload if "mr.invalid" in url else cf_payload)
            return p, None

        mr.mr_download_file = fake_dl
        mig.mr_download_file = fake_dl
        mig.mr_lookup_sha1 = lambda s: ({"project_id": "MR_SHARED"} if s == sha1_bytes(mr_payload) else None)

        rep = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        cfg = mm.RunConfig(analysis_threads=2, download_threads=2, skip_deps=True,
                           auto_yes=True, log=mm.Logger(lambda m, l="info": None))
        g = mm.ModGraph()
        mig.migrate_mods(src_dir, dst_dir, "1.21.4", "fabric", cfg, rep, graph=g)

        ok(len(rep["duplicates"]) == 0, "S09: 跨平台同 Mod ID / 同名项目不被错误合并去重")
        ok(sorted(f for _, f in rep["ok"]) == ["sharedmod-2.0.jar", "sharedmod-2.0_2.jar"],
           "S09/T16: 两个跨平台项目均安装且 P0 同名冲突自动避让: %s" % rep["ok"])
        ok(sorted(os.listdir(dst_dir)) == ["sharedmod-2.0.jar", "sharedmod-2.0_2.jar"],
           "T16: 磁盘文件与 report['ok'] 完全一致")
        ok(set(rep.get("query_results", {}).keys()) == {"01_mr.jar", "02_cf.jar"}
           and rep["query_results"]["01_mr.jar"].identity.canonical_key == "modrinth:MR_SHARED"
           and rep["query_results"]["02_cf.jar"].identity.canonical_key == "curseforge:777",
           "T16/S09: query_results 保留带平台前缀的 canonical_key 且结构完整")

        # S09b: Direct file_safety check — existing modrinth:MR_SHARED vs incoming curseforge:777
        # with same filename MUST classify as different_project (NOT silently overwrite!)
        p_mr_disk = os.path.join(dst_dir, "cross_test.jar")
        open(p_mr_disk, "wb").write(mr_payload)
        p_cf_src = os.path.join(tmp, "cross_cf_in.jar")
        open(p_cf_src, "wb").write(cf_payload)
        rel = fs.classify_existing_file(
            p_mr_disk, p_cf_src,
            incoming_project_id="curseforge:777",
            lookup_project_id=lambda p: "MR_SHARED",
            parse_jar=mm.parse_mod_jar,
            authors_equal_fn=mr.authors_equal,
        )
        ok(rel == "different_project",
           "S09b: file_safety 面对跨平台同名文件（modrinth vs curseforge）不盲目覆盖: different_project")
    finally:
        _restore_hooks(saved)


def test_supplementary_verification_boundaries(tmp):
    print("== 10. 补充验收回归：CF 递归依赖、非 Modrinth 冲突降级、授权边界、GUI 探测参数与复合失败状态 ==")
    saved = _save_hooks()
    try:
        # V1: CurseForge required dependency (relationType == 3) collected, SHA1-verified & installed
        src_cf = os.path.join(tmp, "v1_cf_src")
        dst_cf = os.path.join(tmp, "v1_cf_dst")
        os.makedirs(src_cf, exist_ok=True)
        os.makedirs(dst_cf, exist_ok=True)
        j_main = os.path.join(src_cf, "cfmain-1.0.jar")
        make_jar(j_main, {"fabric.mod.json": json.dumps({"id": "cfmain", "name": "CFMain", "version": "1.0", "authors": ["CFDev"]})})

        main_bytes = make_jar_bytes({
            "fabric.mod.json": json.dumps({
                "id": "cfmain", "name": "CFMain", "version": "2.0",
                "depends": {"minecraft": "1.21.4", "cflib": ">=1.0"},
            }),
            "com/cf/Main.class": b"\xca\xfe\xba\xbe",
        })
        dep_bytes = make_jar_bytes({
            "fabric.mod.json": json.dumps({
                "id": "cflib", "name": "CFLib", "version": "1.5",
                "depends": {"minecraft": "1.21.4"},
            }),
            "com/cf/Lib.class": b"\xca\xfe\xba\xbe",
        })

        mr.mr_lookup_sha1 = lambda s: None
        mr.mr_search = lambda *a, **k: []
        mr._mcmod_search = lambda q: None
        cf.cf_post = lambda *a, **k: None
        cf.cf_search = lambda q, mc=None, ldr=None, limit=10: [
            {"id": 5001, "slug": "cfmain", "name": "CFMain", "authors": [{"name": "CFDev"}]}
        ]
        def cf_files_v1(mid, mc=None, ldr=None, limit=50):
            if str(mid) == "5001":
                return [{
                    "id": 50011, "fileName": "cfmain-2.0.jar", "releaseType": 1,
                    "fileDate": "2026-05-01", "downloadUrl": "https://cf.invalid/cfmain",
                    "gameVersions": ["1.21.4", "Fabric"],
                    "dependencies": [{"modId": 5002, "relationType": 3}],
                    "hashes": [{"algo": 1, "value": sha1_bytes(main_bytes)}],
                }]
            if str(mid) == "5002":
                return [{
                    "id": 50021, "fileName": "cflib-1.5.jar", "releaseType": 1,
                    "fileDate": "2026-05-01", "downloadUrl": "https://cf.invalid/cflib",
                    "gameVersions": ["1.21.4", "Fabric"],
                    "dependencies": [],
                    "hashes": [{"algo": 1, "value": sha1_bytes(dep_bytes)}],
                }]
            return []
        cf.cf_files = cf_files_v1

        def dl_v1(file_info, dest_dir, ua=None):
            url = file_info["files"][0]["url"]
            fn = file_info["files"][0]["filename"]
            p = os.path.join(dest_dir, fn)
            open(p, "wb").write(main_bytes if "cfmain" in url else dep_bytes)
            return p, None

        mr.mr_download_file = dl_v1
        mig.mr_download_file = dl_v1
        mig.mr_lookup_sha1 = lambda s: None

        rep1 = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        cfg1 = mm.RunConfig(analysis_threads=2, download_threads=2, skip_deps=False,
                            auto_yes=True, log=mm.Logger(lambda m, l="info": None))
        g1 = mm.ModGraph()
        mig.migrate_mods(src_cf, dst_cf, "1.21.4", "fabric", cfg1, rep1, graph=g1)
        ok(sorted(os.listdir(dst_cf)) == ["cflib-1.5.jar", "cfmain-2.0.jar"],
           "V1: CurseForge 必需依赖 (relationType=3) 自动收集并安全安装: %s" % sorted(os.listdir(dst_cf)))
        ok(any("5002" in d and "cflib-1.5.jar" in d for d in rep1["deps"])
           and set(g1.mods) == {"cfmain", "cflib"},
           "V1: CurseForge 依赖记录与 ModGraph 节点一致")

        # V2: Non-Modrinth (curseforge:/github:) projects in ModGraph:
        # _pin_dependency_versions & auto_resolve_conflicts NEVER send non-Modrinth IDs to Modrinth API,
        # while resolve_conflicts manual action works cleanly!
        mr_ver_calls = []
        orig_mig_mr_versions = mig.mr_versions
        mig.mr_versions = lambda pid, *a, **k: (mr_ver_calls.append(pid), [])[1]
        mr.mr_versions = lambda pid, *a, **k: (mr_ver_calls.append(pid), [])[1]
        try:
            d_nonmr = os.path.join(tmp, "v2_nonmr")
            os.makedirs(d_nonmr, exist_ok=True)
            f_cf = os.path.join(d_nonmr, "cf_a.jar")
            f_gh = os.path.join(d_nonmr, "gh_b.jar")
            f_dep = os.path.join(d_nonmr, "gh_c.jar")
            open(f_cf, "wb").write(main_bytes)
            open(f_gh, "wb").write(dep_bytes)
            open(f_dep, "wb").write(dep_bytes)

            g2 = mm.ModGraph()
            g2.add_mod("mod_a", "ModA", "1.0", f_cf, "curseforge:5001", [("mod_b", ">=2.0")], [])
            g2.add_mod("mod_b", "ModB", "1.0", f_gh, "github:dev/modb", [], [])
            g2.add_mod("mod_c", "ModC", "1.0", f_dep, "curseforge:5009", [], [("mod_b", "*")])
            ok(len(g2.mismatches()) == 1 and len(g2.conflict_report()) == 1,
               "V2: ModGraph 正常识别非 Modrinth 项目的版本不匹配与冲突")
            logs2 = []
            cfg2 = mm.RunConfig(log=mm.Logger(lambda m, l="info": logs2.append((l, m))))
            rep2 = {"ok": [("ModA", "cf_a.jar"), ("ModB", "gh_b.jar"), ("ModC", "gh_c.jar")]}
            mig._pin_dependency_versions(g2, "1.21.4", "fabric", d_nonmr, cfg2, rep2)
            mig.auto_resolve_conflicts(g2, "1.21.4", "fabric", d_nonmr, cfg2, rep2)
            ok(len(mr_ver_calls) == 0,
               "V2: 非 Modrinth 项目 (curseforge:/github:) 不会向 Modrinth API 发起非法查询: %s" % mr_ver_calls)
            cfg2.on_conflicts = lambda cs: "delete_conflicts"
            removed2 = mig.resolve_conflicts(g2, cfg2)
            ok(removed2 == ["gh_c.jar"] and not os.path.exists(f_dep) and os.path.exists(f_gh),
               "V2: 人工冲突处理 (resolve_conflicts) 对非 Modrinth 模组正常生效: %s" % removed2)
        finally:
            mig.mr_versions = orig_mig_mr_versions

        # V3: User rejection & --yes guardrails (cannot bypass INCOMPATIBLE / FORK / COMPATIBILITY_UNKNOWN)
        src_v3 = os.path.join(tmp, "v3_src")
        dst_v3 = os.path.join(tmp, "v3_dst")
        os.makedirs(src_v3, exist_ok=True)
        os.makedirs(dst_v3, exist_ok=True)
        j_rel = os.path.join(src_v3, "01_relaxed.jar")
        j_unk = os.path.join(src_v3, "02_unknown.jar")
        make_jar(j_rel, {"fabric.mod.json": json.dumps({"id": "relmod", "name": "RelMod", "version": "1.0"})})
        make_jar(j_unk, {"fabric.mod.json": json.dumps({
            "id": "unkmod", "name": "UnkMod", "version": "1.0",
            "contact": {"sources": "https://github.com/dev/unkmod"},
        })})
        sha_rel = mm.sha1_of(j_rel)
        mr.mr_lookup_sha1 = lambda s: ({"project_id": "MR_REL"} if s == sha_rel else None)
        mr.mr_search = lambda *a, **k: []
        mr.mr_get = lambda *a, **k: None
        mr.mr_versions = lambda pid, mc=None, ldr=None: (
            [] if mc == "26.4.1" else [{
                "id": "vr1", "version_number": "1.0+26.4", "date_published": "2026-01-01",
                "game_versions": ["26.4"], "loaders": ["fabric"], "version_type": "release",
                "files": [{"primary": True, "filename": "relmod-26.4.jar", "url": "https://mr.invalid/rel"}],
            }]
        ) if pid == "MR_REL" else []
        cf.cf_search = lambda *a, **k: []
        cf.cf_files = lambda *a, **k: []
        mr.mc_release_date = lambda v: "2026-01-01T00:00:00Z"
        mr._gh_releases = lambda repo: [{
            "tag_name": "latest", "name": "Latest", "published_at": "2026-06-01T00:00:00Z",
            "assets": [{"name": "unkmod-latest.jar", "browser_download_url": "https://gh.invalid/unk"}],
        }]
        def dl_v3(file_info, dest_dir, ua=None):
            fn = file_info["files"][0]["filename"]
            p = os.path.join(dest_dir, fn)
            make_jar(p, {
                "fabric.mod.json": json.dumps({"id": "unkmod", "name": "UnkMod", "version": "9.0"}),
                "com/u/U.class": b"\xca\xfe\xba\xbe",
            })
            return p, None
        mr.mr_download_file = dl_v3
        mig.mr_download_file = dl_v3

        # 3a: Interactive user rejects relaxed mod -> USER_REJECTED, not installed
        rep3a = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        confirm_prompts = []
        cfg3a = mm.RunConfig(
            analysis_threads=2, download_threads=2, skip_deps=True, auto_yes=False,
            log=mm.Logger(lambda m, l="info": None),
            confirm=lambda p: (confirm_prompts.append(p), False)[1],
        )
        mig.migrate_mods(src_v3, dst_v3, "26.4.1", "fabric", cfg3a, rep3a)
        ok(len(confirm_prompts) == 2 and os.listdir(dst_v3) == []
           and rep3a["query_results"]["01_relaxed.jar"].final_status == MigrationItemStatus.USER_REJECTED
           and rep3a["query_results"]["02_unknown.jar"].final_status == MigrationItemStatus.COMPATIBILITY_UNKNOWN,
           "V3a: 用户拒绝后两个候选均未安装且保留准确未处理状态 (USER_REJECTED / COMPATIBILITY_UNKNOWN)")

        # 3b: auto_yes=True MUST NOT silently install COMPATIBILITY_UNKNOWN
        dst_v3b = os.path.join(tmp, "v3b_dst")
        os.makedirs(dst_v3b, exist_ok=True)
        rep3b = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        cfg3b = mm.RunConfig(
            analysis_threads=2, download_threads=2, skip_deps=True, auto_yes=True,
            log=mm.Logger(lambda m, l="info": None),
        )
        mig.migrate_mods(src_v3, dst_v3b, "26.4.1", "fabric", cfg3b, rep3b)
        ok(rep3b["query_results"]["02_unknown.jar"].final_status == MigrationItemStatus.COMPATIBILITY_UNKNOWN
           and not os.path.exists(os.path.join(dst_v3b, "unkmod-latest.jar")),
           "V3b: --yes 不得静默自动安装 COMPATIBILITY_UNKNOWN 候选")

        # V5: Per-Release GitHub probe budget scoping across multiple Releases + simultaneous telemetry preservation
        lm_v5 = make_local_mod(tmp, "budget_combo.jar", {
            "fabric.mod.json": json.dumps({
                "id": "bcombo", "name": "BCombo", "version": "1.0",
                "contact": {"sources": "https://github.com/dev/bcombo"},
            }),
        })
        mr.mr_lookup_sha1 = lambda s: None
        mr.mr_search = lambda *a, **k: []
        mr._mcmod_search = lambda q: None
        mr.mc_release_date = lambda v: "2026-01-01T00:00:00Z"
        mr._gh_releases = lambda repo: [
            {"tag_name": "v2", "name": "v2", "published_at": "2026-06-01T00:00:00Z",
             "assets": [{"name": "bcombo-r2-%d.jar" % i, "browser_download_url": "https://gh.invalid/r2_%d" % i}
                        for i in range(4)]},
            {"tag_name": "v1", "name": "v1", "published_at": "2026-05-01T00:00:00Z",
             "assets": [{"name": "bcombo-r1-%d.jar" % i, "browser_download_url": "https://gh.invalid/r1_%d" % i}
                        for i in range(4)]},
        ]
        probed_v5 = []
        def dl_v5(file_info, dest_dir, ua=None):
            fn = file_info["files"][0]["filename"]
            probed_v5.append(fn)
            if "r2-0" in fn:
                return None, "simulated github asset 502"
            p = os.path.join(dest_dir, fn)
            make_jar(p, {
                "fabric.mod.json": json.dumps({"id": "bcombo", "name": "BCombo", "version": "1.0",
                                               "depends": {"minecraft": "1.20.1"}}),
                "com/b/B.class": b"\xca\xfe\xba\xbe",
            })
            return p, None
        mr.mr_download_file = dl_v5

        ctx5 = QueryContext(github_probe_limit=2)
        ctx5.trip_circuit("curseforge", "CurseForge API Key 无效 (HTTP 403)")
        res5 = QueryOrchestrator().query_mod(lm_v5, "1.21.4", "fabric", ctx5, stage_dir=tmp)
        ok(len(probed_v5) == 4
           and res5.budget_exhausted is True
           and res5.exhausted is False
           and res5.probe_summary["github"]["probed_count"] == 4
           and res5.probe_summary["github"]["remaining_candidates"] == 4
           and "curseforge" in res5.unavailable_platforms
           and any("502" in r.reason for r in res5.rejected_candidates),
           "V5/V6: 多 Release 按单 Release 上限=2 共探测 4 个、剩余 4 个，且同时保留预算耗尽+下载失败+CF 不可用信息")

        # V5b: GUI gh_probe_spin control exists, defaults to 3, range 1..20 (when PySide6 available)
        if mm.HAVE_QT and mm.QtWidgets is not None:
            orig_vf = mm.MainWindow._start_version_fetch
            mm.MainWindow._start_version_fetch = lambda self: None
            try:
                app = mm.QtWidgets.QApplication.instance() or mm.QtWidgets.QApplication([])
                win = mm.MainWindow()
                try:
                    ok(win.gh_probe_spin.value() == 3
                       and win.gh_probe_spin.minimum() == 1
                       and win.gh_probe_spin.maximum() == 20,
                       "V5b: GUI gh_probe_spin 控件默认值为 3、范围 1..20")
                    win.gh_probe_spin.setValue(7)
                    ok(win.gh_probe_spin.value() == 7, "V5b: GUI gh_probe_spin 可正常修改为 7")
                finally:
                    win.close()
            finally:
                mm.MainWindow._start_version_fetch = orig_vf
        else:
            print("  [SKIP] PySide6 不可用，跳过 GUI gh_probe_spin 检查")
    finally:
        _restore_hooks(saved)


def test_ver01_to_ver08_and_batch_approval(tmp):
    print("== 11. VER-01 ~ VER-08 缺陷闭环与集中批量审批工作流回归 ==")
    saved = _save_hooks()
    try:
        # --- 11.1 VER-01 & Batch Approval: Pass-1 non-blocking + partial / all / defer + warning ---
        src_ba = os.path.join(tmp, "ba_src")
        os.makedirs(src_ba, exist_ok=True)
        ja = os.path.join(src_ba, "01_auto.jar")
        jb = os.path.join(src_ba, "02_relaxed.jar")
        jc = os.path.join(src_ba, "03_fork.jar")
        make_jar(ja, {"fabric.mod.json": json.dumps({"id": "automod", "name": "AutoMod", "version": "1.0"})})
        make_jar(jb, {"fabric.mod.json": json.dumps({"id": "relaxmod", "name": "RelaxMod", "version": "1.0"})})
        make_jar(jc, {"fabric.mod.json": json.dumps({
            "id": "forkmod", "name": "ForkMod", "version": "1.0",
            "authors": ["OrigDev", "ForkAuthor"],
            "contact": {"sources": "https://github.com/forker/forkmod-custom"},
        })})
        sha_a, sha_b = mm.sha1_of(ja), mm.sha1_of(jb)

        auto_bytes = make_jar_bytes({"fabric.mod.json": json.dumps({
            "id": "automod", "name": "AutoMod", "version": "2.0", "depends": {"minecraft": "26.4.1"}}), "a.class": b"1"})
        relax_bytes = make_jar_bytes({"fabric.mod.json": json.dumps({
            "id": "relaxmod", "name": "RelaxMod", "version": "1.9", "depends": {"minecraft": "~26.4"}}), "b.class": b"1"})
        fork_up_bytes = make_jar_bytes({"fabric.mod.json": json.dumps({
            "id": "forkmod", "name": "ForkMod", "version": "2.0", "authors": ["OrigDev"],
            "depends": {"minecraft": "26.4.1"}}), "c.class": b"1"})

        mr.mr_lookup_sha1 = lambda s: (
            {"project_id": "MR_AUTO"} if s == sha_a else ({"project_id": "MR_RELAX"} if s == sha_b else None)
        )
        mr.mr_search = lambda q, mc=None, ldr=None, limit=10: (
            [{"project_id": "MR_FORKUP", "slug": "forkmod", "title": "ForkMod", "author": "OrigDev"}]
            if "fork" in q.lower() else []
        )
        mr.mr_get = lambda p: (
            {"id": "MR_FORKUP", "slug": "forkmod", "source_url": "https://github.com/orig/forkmod"}
            if "MR_FORKUP" in p else None
        )
        mr.mr_versions = lambda pid, mc=None, ldr=None: (
            [{"id": "va", "version_number": "2.0", "date_published": "2026-06-01",
              "game_versions": ["26.4.1"], "loaders": ["fabric"], "version_type": "release",
              "files": [{"primary": True, "filename": "automod-2.0.jar", "url": "https://mr.invalid/auto",
                         "hashes": {"sha1": sha1_bytes(auto_bytes)}}]}]
            if pid == "MR_AUTO" else
            ([] if (pid == "MR_RELAX" and mc == "26.4.1") else
             [{"id": "vb", "version_number": "1.9", "date_published": "2026-05-01",
               "game_versions": ["26.4"], "loaders": ["fabric"], "version_type": "release",
               "files": [{"primary": True, "filename": "relaxmod-1.9.jar", "url": "https://mr.invalid/relax",
                          "hashes": {"sha1": sha1_bytes(relax_bytes)}}]}]
             if pid == "MR_RELAX" else
             [{"id": "vc", "version_number": "2.0", "date_published": "2026-06-01",
               "game_versions": ["26.4.1"], "loaders": ["fabric"], "version_type": "release",
               "files": [{"primary": True, "filename": "forkmod-up-2.0.jar", "url": "https://mr.invalid/forkup",
                          "hashes": {"sha1": sha1_bytes(fork_up_bytes)}}]}])
        )
        mr._mcmod_search = lambda q: None
        mr._gh_releases = lambda repo: []
        cf.cf_post = lambda *a, **k: None
        cf.cf_search = lambda *a, **k: []
        cf.cf_files = lambda *a, **k: []

        def dl_ba(fi, d, ua=None):
            u = fi["files"][0]["url"]
            p = os.path.join(d, fi["files"][0]["filename"])
            data = auto_bytes if "/auto" in u else (relax_bytes if "/relax" in u else fork_up_bytes)
            open(p, "wb").write(data)
            return p, None

        mr.mr_download_file = dl_ba
        mig.mr_download_file = dl_ba
        mig.mr_lookup_sha1 = lambda s: None

        # (a) Partial approval: verify Pass-1 automod is ALREADY installed on disk BEFORE approve_batch fires!
        dst_part = os.path.join(tmp, "ba_dst_part")
        os.makedirs(dst_part, exist_ok=True)
        seen_before_approval = []
        seen_warnings = []

        def approve_partial(items, warning):
            seen_before_approval.extend(sorted(os.listdir(dst_part)))
            seen_warnings.append(warning)
            return [it for it in items if it.category == "version_mismatch"]

        rep_part = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        cfg_part = mm.RunConfig(skip_deps=True, log=mm.Logger(lambda m, l="info": None),
                                approve_batch=approve_partial)
        mig.migrate_mods(src_ba, dst_part, "26.4.1", "fabric", cfg_part, rep_part)
        ok(seen_before_approval == ["automod-2.0.jar"],
           "VER-01/批量审批: 首轮自动迁移不被待审批项阻塞，进入集中审批前 automod 已落盘")
        ok(seen_warnings == [APPROVAL_WARNING],
           "批量审批携带强制风险警告文案")
        ok(sorted(os.listdir(dst_part)) == ["automod-2.0.jar", "relaxmod-1.9.jar"],
           "批量审批部分选择: 仅安装所选 relaxmod，未选 forkmod 不安装")
        ok(len(rep_part["unprocessed"]) == 1 and rep_part["unprocessed"][0].source_filename == "03_fork.jar"
           and rep_part["unprocessed"][0].category == "fork",
           "未批准项保留在结构化 unprocessed 列表且分类为 fork")

        # (b) Approve all -> both relaxmod and forkmod installed
        dst_all = os.path.join(tmp, "ba_dst_all")
        os.makedirs(dst_all, exist_ok=True)
        rep_all = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        cfg_all = mm.RunConfig(skip_deps=True, log=mm.Logger(lambda m, l="info": None),
                               approve_batch=lambda items, w: list(items))
        mig.migrate_mods(src_ba, dst_all, "26.4.1", "fabric", cfg_all, rep_all)
        ok(sorted(os.listdir(dst_all)) == ["automod-2.0.jar", "forkmod-up-2.0.jar", "relaxmod-1.9.jar"]
           and len(rep_all["unprocessed"]) == 0,
           "批量审批全部选择: 批准后全部安装成功且 unprocessed 清空")

        # (c) Defer all -> only automod installed, both B & C retained in unprocessed
        dst_none = os.path.join(tmp, "ba_dst_none")
        os.makedirs(dst_none, exist_ok=True)
        rep_none = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        cfg_none = mm.RunConfig(skip_deps=True, log=mm.Logger(lambda m, l="info": None),
                                approve_batch=lambda items, w: [])
        mig.migrate_mods(src_ba, dst_none, "26.4.1", "fabric", cfg_none, rep_none)
        ok(sorted(os.listdir(dst_none)) == ["automod-2.0.jar"]
           and sorted(u.source_filename for u in rep_none["unprocessed"]) == ["02_relaxed.jar", "03_fork.jar"],
           "批量审批全部暂缓: 未批准项均保留在 unprocessed 列表")

        # --- 11.2 VER-01b: Fallback candidate CANNOT bypass approval & approved candidate CANNOT bypass SHA1 ---
        src_fb = os.path.join(tmp, "ver01b_src")
        dst_fb = os.path.join(tmp, "ver01b_dst")
        os.makedirs(src_fb, exist_ok=True)
        os.makedirs(dst_fb, exist_ok=True)
        jfb = os.path.join(src_fb, "m_fb.jar")
        make_jar(jfb, {"fabric.mod.json": json.dumps({"id": "relaxmod", "name": "RelaxMod", "version": "1.0"})})
        sha_fb = mm.sha1_of(jfb)
        mr.mr_lookup_sha1 = lambda s: {"project_id": "MR_FB01"} if s == sha_fb else None
        mr.mr_versions = lambda pid, mc=None, ldr=None: [
            {"id": "v_ex", "version_number": "2.0", "date_published": "2026-06-01",
             "game_versions": ["26.4.1"], "loaders": ["fabric"], "version_type": "release",
             "files": [{"primary": True, "filename": "relax-2.0-exact.jar", "url": "https://mr.invalid/exact_503"}]},
            {"id": "v_rl", "version_number": "1.9", "date_published": "2026-05-01",
             "game_versions": ["26.4"], "loaders": ["fabric"], "version_type": "release",
             "files": [{"primary": True, "filename": "relax-1.9-relaxed.jar", "url": "https://mr.invalid/relax_badsha",
                        "hashes": {"sha1": "0" * 40}}]},
        ]
        def dl_ver01b(fi, d, ua=None):
            u = fi["files"][0]["url"]
            if "exact_503" in u:
                return None, "simulated 503"
            p = os.path.join(d, fi["files"][0]["filename"])
            open(p, "wb").write(relax_bytes)
            return p, None
        mr.mr_download_file = dl_ver01b
        mig.mr_download_file = dl_ver01b

        batch_seen = []
        rep_fb = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        # User approves the deferred relaxed candidate -> SHA1 mismatch MUST STILL BLOCK installation!
        cfg_fb = mm.RunConfig(skip_deps=True, log=mm.Logger(lambda m, l="info": None),
                              approve_batch=lambda items, w: (batch_seen.extend(items), list(items))[1])
        mig.migrate_mods(src_fb, dst_fb, "26.4.1", "fabric", cfg_fb, rep_fb)
        ok(len(batch_seen) == 1 and batch_seen[0].artifact.filename == "relax-1.9-relaxed.jar",
           "VER-01: 自动候选失败后备用受限候选不会绕过审批，正确转入集中审批")
        ok(os.listdir(dst_fb) == [] and rep_fb["query_results"]["m_fb.jar"].final_status == MigrationItemStatus.DOWNLOAD_FAILED,
           "VER-01 安全底线: 即使用户批准了该候选，SHA1 哈希校验失败仍强制拦截且不扩展至其他候选")

        # --- 11.3 VER-02: Fallback switches candidate -> updates deps; missing required dep disqualifies mod ---
        src_v2 = os.path.join(tmp, "ver02_src")
        dst_v2 = os.path.join(tmp, "ver02_dst")
        os.makedirs(src_v2, exist_ok=True)
        os.makedirs(dst_v2, exist_ok=True)
        jv2 = os.path.join(src_v2, "m_v2.jar")
        make_jar(jv2, {"fabric.mod.json": json.dumps({"id": "m2", "name": "ModTwo", "version": "1.0", "authors": ["Dev2"]})})
        sha_v2 = mm.sha1_of(jv2)
        dep_a_b = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "dep_a", "name": "DepA", "version": "1.0"}), "a.class": b"1"})
        dep_b_b = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "dep_b", "name": "DepB", "version": "1.0"}), "b.class": b"1"})
        cf_m2_b = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "m2", "name": "ModTwo", "version": "2.0", "depends": {"minecraft": "1.21.4"}}), "m.class": b"1"})

        mr.mr_lookup_sha1 = lambda s: {"project_id": "MR_M2"} if s == sha_v2 else None
        mr.mr_versions = lambda pid, mc=None, ldr=None: (
            [{"id": "vm2", "version_number": "2.0", "date_published": "2026-06-01",
              "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
              "dependencies": [{"dependency_type": "required", "project_id": "MR_DEPA"}],
              "files": [{"primary": True, "filename": "m2-mr.jar", "url": "https://mr.invalid/m2_fail"}]}]
            if pid == "MR_M2" else
            [{"id": "vda", "version_number": "1.0", "date_published": "2026-06-01",
              "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
              "files": [{"primary": True, "filename": "dep_a.jar", "url": "https://mr.invalid/dep_a"}]}]
        )
        cf.cf_search = lambda *a, **k: [{"id": 8800, "slug": "m2", "name": "ModTwo", "authors": [{"name": "Dev2"}]}]
        cf.cf_files = lambda mid, *a, **k: (
            [{"id": 8801, "fileName": "m2-cf.jar", "releaseType": 1, "fileDate": "2026-06-01",
              "downloadUrl": "https://cf.invalid/m2_ok", "gameVersions": ["1.21.4", "Fabric"],
              "dependencies": [{"modId": 8899, "relationType": 3}]}]
            if str(mid) == "8800" else
            [{"id": 88991, "fileName": "dep_b_cf.jar", "releaseType": 1, "fileDate": "2026-06-01",
              "downloadUrl": "https://cf.invalid/dep_b", "gameVersions": ["1.21.4", "Fabric"]}]
        )
        def dl_v2(fi, d, ua=None):
            u = fi["files"][0]["url"]
            if "m2_fail" in u:
                return None, "simulated fail"
            p = os.path.join(d, fi["files"][0]["filename"])
            open(p, "wb").write(dep_a_b if "dep_a" in u else (dep_b_b if "dep_b" in u else cf_m2_b))
            return p, None
        mr.mr_download_file = dl_v2
        mig.mr_download_file = dl_v2
        rep_v2 = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        mig.migrate_mods(src_v2, dst_v2, "1.21.4", "fabric",
                         mm.RunConfig(auto_yes=True, skip_deps=False, log=mm.Logger(lambda m, l="info": None)), rep_v2)
        ok(sorted(os.listdir(dst_v2)) == ["dep_b_cf.jar", "m2-cf.jar"],
           "VER-02: 切换至 CurseForge 候选后正确重新拉取 dep_b_cf.jar，不遗留旧候选 dep_a.jar")

        # VER-02b + VER-05: Required dep fails JAR compatibility check (Forge JAR on Fabric) -> parent NOT marked ok!
        dst_v5 = os.path.join(tmp, "ver05_dst")
        os.makedirs(dst_v5, exist_ok=True)
        forge_dep_b = make_jar_bytes({
            "META-INF/mods.toml": 'modLoader="javafml"\n[[mods]]\nmodId="dep_b"\ndisplayName="DepB"\nversion="1.0"\n',
            "f.class": b"1",
        })
        def dl_v5_baddep(fi, d, ua=None):
            u = fi["files"][0]["url"]
            if "m2_fail" in u:
                return None, "simulated fail"
            p = os.path.join(d, fi["files"][0]["filename"])
            open(p, "wb").write(forge_dep_b if "dep_b" in u else cf_m2_b)
            return p, None
        mr.mr_download_file = dl_v5_baddep
        mig.mr_download_file = dl_v5_baddep
        rep_v5 = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": [], "checked": []}
        mig.migrate_mods(src_v2, dst_v5, "1.21.4", "fabric",
                         mm.RunConfig(auto_yes=True, skip_deps=False, log=mm.Logger(lambda m, l="info": None)), rep_v5)
        ok("dep_b_cf.jar" not in os.listdir(dst_v5)
           and rep_v5["ok"] == []
           and rep_v5["query_results"]["m_v2.jar"].final_status == MigrationItemStatus.DEPENDENCY_MISSING,
           "VER-02b/VER-05: 依赖 JAR 为 Forge 被统一校验拒绝，且主模组不得标记为完整迁移成功（DEPENDENCY_MISSING）")

        # --- 11.4 VER-03 & VER-04: Pure fuzzy name NEVER auto-installs or blocks CF fingerprint ---
        lm_hud = make_local_mod(tmp, "ver04_hud.jar", {
            "fabric.mod.json": json.dumps({"id": "betterhud_local", "name": "Better HUD", "version": "1.0"}),
        })
        mr.mr_lookup_sha1 = lambda s: None
        mr.mr_search = lambda *a, **k: [{"project_id": "MR_FAKEHUD", "slug": "better-huds", "title": "Better HUDs"}]
        mr.mr_versions = lambda pid, mc=None, ldr=None: [{
            "id": "vh1", "version_number": "1.0", "date_published": "2026-06-01",
            "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
            "files": [{"primary": True, "filename": "better-huds.jar", "url": "https://mr.invalid/h"}],
        }]
        cf_fp_hits = []
        cf.cf_post = lambda *a, **k: (cf_fp_hits.append(1), {"data": {"exactMatches": [
            {"file": {"id": 1, "modId": 9999, "fileName": "betterhud-1.0.jar"}}
        ]}})[1]
        cf.cf_project = lambda mid: {"id": 9999, "slug": "betterhud", "name": "Better HUD"}
        cf.cf_files = lambda mid, *a, **k: [{
            "id": 99991, "fileName": "betterhud-2.0-fabric.jar", "releaseType": 1,
            "fileDate": "2026-06-01", "downloadUrl": "https://cf.invalid/bh",
            "gameVersions": ["1.21.4", "Fabric"],
        }]
        ctx_v4 = QueryContext(); ctx_v4.cf_available_override = True
        res_v4 = QueryOrchestrator().query_mod(lm_hud, "1.21.4", "fabric", ctx_v4, stage_dir=tmp)
        ok(len(cf_fp_hits) == 1
           and res_v4.action == DecisionAction.AUTO_ACCEPT
           and res_v4.identity.canonical_key == "curseforge:9999",
           "VER-04: 纯名称高相似度 (0.947) 不得早停，成功穿透至 CurseForge 指纹精确命中")

        # Pure fuzzy match with NO CF/GitHub -> NEED_CONFIRM (never AUTO_ACCEPT!)
        cf.cf_post = lambda *a, **k: None
        cf.cf_search = lambda *a, **k: []
        res_v4b = QueryOrchestrator().query_mod(lm_hud, "1.21.4", "fabric", ctx_v4, stage_dir=tmp)
        ok(res_v4b.action == DecisionAction.NEED_CONFIRM
           and res_v4b.approval_category == "identity_uncertain",
           "VER-04b: 仅有名称启发式匹配无佐证时不得 AUTO_ACCEPT，归入集中审批 identity_uncertain")

        # --- 11.5 VER-06: _pin_dependency_versions & _compatible_versions unified verification ---
        d6 = os.path.join(tmp, "ver06_mods")
        os.makedirs(d6, exist_ok=True)
        p_a = os.path.join(d6, "a.jar")
        p_b = os.path.join(d6, "b-1.0.jar")
        make_jar(p_a, {"fabric.mod.json": json.dumps({"id": "moda", "name": "ModA", "version": "1.0", "depends": {"modb": ">=2.0"}})})
        make_jar(p_b, {"fabric.mod.json": json.dumps({"id": "modb", "name": "ModB", "version": "1.0"})})
        g6 = mm.ModGraph()
        g6.add_mod("moda", "ModA", "1.0", p_a, "modrinth:PA", [("modb", ">=2.0")], [])
        g6.add_mod("modb", "ModB", "1.0", p_b, "modrinth:PB", [], [])
        orig_pin = mig.pick_version_in_range
        mig.pick_version_in_range = lambda pid, mc, ldr, rngs: {
            "id": "v2", "version_number": "2.0", "game_versions": ["1.21.4"], "loaders": ["fabric"],
            "files": [{"primary": True, "filename": "b-2.0-wrongloader.jar", "hashes": {"sha1": "0" * 40}}],
        }
        def dl_v6(v, dest_dir):
            p = os.path.join(dest_dir, "b-2.0-wrongloader.jar")
            make_jar(p, {"META-INF/mods.toml": 'modLoader="javafml"\n[[mods]]\nmodId="modb"\ndisplayName="ModB"\nversion="2.0"\n'})
            return p, None
        mig.mr_download_file = dl_v6
        try:
            rep6 = {"ok": [("ModA", "a.jar"), ("ModB", "b-1.0.jar")]}
            mig._pin_dependency_versions(g6, "1.21.4", "fabric", d6, mm.RunConfig(log=mm.Logger(lambda m, l="info": None)), rep6)
            ok(sorted(os.listdir(d6)) == ["a.jar", "b-1.0.jar"],
               "VER-06: _pin_dependency_versions 拦截 SHA1/加载器违规替换文件，保留原 b-1.0.jar")
        finally:
            mig.pick_version_in_range = orig_pin

        # _compatible_versions strictly ranks COMPATIBLE_EXACT ahead of COMPATIBLE_RELAXED
        orig_mver = mig.mr_versions
        mig.mr_versions = lambda pid, mc=None, ldr=None: (
            [] if mc else [
                {"id": "v_rel", "version_number": "2.0+26.4", "game_versions": ["26.4"], "loaders": ["fabric"]},
                {"id": "v_ex", "version_number": "1.9+26.4.1", "game_versions": ["26.4.1"], "loaders": ["fabric"]},
            ]
        )
        try:
            ordered = mig._compatible_versions("modrinth:PX", "26.4.1", "fabric")
            ok([v["id"] for v in ordered] == ["v_ex", "v_rel"],
               "VER-06b: _compatible_versions 严格按 COMPATIBLE_EXACT 优先于 COMPATIBLE_RELAXED 排序")
        finally:
            mig.mr_versions = orig_mver

        # --- 11.6 VER-07 & VER-07b: Multi-loader Fat JAR per-loader metadata + 3-state malformed expr ---
        fat1 = os.path.join(tmp, "ver07_fat1.jar")
        make_jar(fat1, {
            "fabric.mod.json": json.dumps({"id": "fat", "name": "Fat", "version": "1.0", "depends": {"minecraft": "1.20.1"}}),
            "META-INF/neoforge.mods.toml": (
                'modLoader="javafml"\n[[mods]]\nmodId="fat"\ndisplayName="Fat"\nversion="1.0"\n'
                '[[dependencies.fat]]\nmodId="minecraft"\nmandatory=true\nversionRange="[1.21.4,1.21.5)"\n'
            ),
            "x.class": b"\xca\xfe\xba\xbe",
        })
        st_nf_ok, _, meta_nf = verify_jar_compatibility(fat1, "1.21.4", "neoforge")
        st_fb_no, _, _ = verify_jar_compatibility(fat1, "1.21.4", "fabric")
        ok(st_nf_ok == CompatStatus.COMPATIBLE_RELAXED and meta_nf["kind"] == "neoforge"
           and st_fb_no == CompatStatus.INCOMPATIBLE,
           "VER-07a: 双清单 Fat JAR 按 target_loader 独立选择约束（neoforge 通过，fabric 拒绝）")

        fat2 = os.path.join(tmp, "ver07_fat2.jar")
        make_jar(fat2, {
            "fabric.mod.json": json.dumps({"id": "fat2", "name": "Fat2", "version": "1.0", "depends": {"minecraft": "*"}}),
            "META-INF/neoforge.mods.toml": (
                'modLoader="javafml"\n[[mods]]\nmodId="fat2"\ndisplayName="Fat2"\nversion="1.0"\n'
                '[[dependencies.fat2]]\nmodId="minecraft"\nmandatory=true\nversionRange="[1.20.1]"\n'
            ),
            "x.class": b"\xca\xfe\xba\xbe",
        })
        st_nf_veto, _, _ = verify_jar_compatibility(fat2, "1.21.4", "neoforge", declared_versions=["1.21.4"])
        ok(st_nf_veto == CompatStatus.INCOMPATIBLE,
           "VER-07b: 双清单 Fat JAR 目标 neoforge 准确触发 NeoForge 内部否决，不借用 Fabric '*'")

        ok(mm.version_satisfies_state("1.21.4", ">=invalid_expr") is None
           and mm.version_satisfies_state("1.21.4", "[bad") is None
           and mm.version_satisfies_state("1.21.4", "~foo") is None
           and not mm.version_satisfies("1.21.4", ">=invalid_expr"),
           "VER-07b: 无法解析的版本表达式返回 Unknown (None) 而非 Compatible")
        st_mal, _ = mc_version_compat(["1.21.4"], "1.21.4", jar_mc_ranges=[">=invalid_expr"])
        ok(st_mal == CompatStatus.COMPATIBILITY_UNKNOWN,
           "VER-07b: 畸形 JAR MC 约束经 mc_version_compat 准确映射为 COMPATIBILITY_UNKNOWN")

        # --- 11.7 VER-08: All 5 QueryCompletionState states & Layer 3 expanded failure sync ---
        lm8 = make_local_mod(tmp, "ver08.jar", {"fabric.mod.json": json.dumps({"id": "m8", "name": "M8", "version": "1.0"})})
        mr.mr_lookup_sha1 = lambda s: None
        mr.mr_search = lambda *a, **k: []
        cf.cf_post = lambda *a, **k: None
        cf.cf_search = lambda *a, **k: []
        mr._mcmod_search = lambda q: None
        ctx8_ex = QueryContext(); ctx8_ex.cf_available_override = True
        r_ex = QueryOrchestrator().query_mod(lm8, "1.21.4", "fabric", ctx8_ex, stage_dir=tmp)
        ok(r_ex.completion_state == QueryCompletionState.EXHAUSTED_NOT_FOUND and r_ex.exhausted is True,
           "VER-08: 全部适用渠道完成无结果 -> EXHAUSTED_NOT_FOUND")

        r_unatt = QueryOrchestrator().query_mod(lm8, "1.21.4", "fabric", ctx8_ex, stage_dir=tmp, skip_platforms={"curseforge"})
        ok(r_unatt.completion_state == QueryCompletionState.UNATTEMPTED_CHANNELS and r_unatt.exhausted is False,
           "VER-08: 存在未处理渠道 -> UNATTEMPTED_CHANNELS")

        # Expanded fallback fails on unavailable CF -> exhausted MUST become False & PARTIAL_SOURCE_FAILED!
        mr.mr_lookup_sha1 = lambda s: {"project_id": "MR_M8"}
        mr.mr_versions = lambda *a, **k: [{
            "id": "v8", "version_number": "1.0", "date_published": "2026-06-01",
            "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
            "files": [{"primary": True, "filename": "m8.jar", "url": "https://mr.invalid/fail"}],
        }]
        ctx8_fb = QueryContext()
        ctx8_fb.trip_circuit("curseforge", "CurseForge API Key 无效 (HTTP 403)")
        orch8 = QueryOrchestrator()
        mres8 = orch8.query_mod(lm8, "1.21.4", "fabric", ctx8_fb, stage_dir=tmp)
        ok(mres8.completion_state == QueryCompletionState.COMPLETED_MATCHED,
           "VER-08: 可靠命中早停 -> COMPLETED_MATCHED")
        dl8 = tempfile.mkdtemp(prefix="v08_dl_", dir=tmp)
        download_and_verify_with_fallback(
            lm8, mres8, "1.21.4", "fabric", dl8, ctx8_fb,
            orchestrator=orch8, download_fn=lambda fi, d: (None, "net err"),
        )
        ok("curseforge" in mres8.unavailable_platforms
           and mres8.exhausted is False
           and mres8.completion_state == QueryCompletionState.PARTIAL_SOURCE_FAILED,
           "VER-08: 扩展回退遇到平台不可用时同步 exhausted=False 且 completion_state=PARTIAL_SOURCE_FAILED")
    finally:
        _restore_hooks(saved)


def test_final_cleanup_approval_identity_and_all_paths(tmp):
    print("== 12. 收尾修复回归：--yes 权限边界、同所有者不同仓库、作者交集与全路径审批 ==")
    saved = _save_hooks()
    try:
        # --- 12.1 --yes ONLY auto-approves confirmed-identity version_mismatch (COMPATIBLE_RELAXED) ---
        lm_base = make_local_mod(tmp, "dummy.jar", {"fabric.mod.json": json.dumps({"id": "d", "name": "D", "version": "1.0"})})
        m_dummy = MatchResult(DecisionAction.NEED_CONFIRM, MigrationItemStatus.PENDING_APPROVAL)

        id_confirmed = ProjectIdentity("modrinth", "P1", title="P1", level=IdentityLevel.VERIFIED, confidence=1.0, corroborated=True)
        id_uncorr = ProjectIdentity("modrinth", "P2", title="P2", level=IdentityLevel.PROBABLE, confidence=0.95, corroborated=False)
        id_fork = ProjectIdentity("modrinth", "P3", title="P3", level=IdentityLevel.REJECTED, confidence=0.0, corroborated=False, repo_conflict=True)
        art_rel = ReleaseArtifact("modrinth", "P1", "v1", "1.0", "p1.jar", "https://x/p1", compat_status=CompatStatus.COMPATIBLE_RELAXED)
        art_ex = ReleaseArtifact("modrinth", "P2", "v2", "1.0", "p2.jar", "https://x/p2", compat_status=CompatStatus.COMPATIBLE_EXACT)
        art_unk = ReleaseArtifact("modrinth", "P4", "v4", "1.0", "p4.jar", "https://x/p4", compat_status=CompatStatus.COMPATIBILITY_UNKNOWN)

        items = [
            PendingApprovalItem("ok_relaxed.jar", lm_base, m_dummy, id_confirmed, art_rel, "version_mismatch", "小版本受限兼容"),
            PendingApprovalItem("uncorr_relaxed.jar", lm_base, m_dummy, id_uncorr, art_rel, "version_mismatch", "无佐证小版本"),
            PendingApprovalItem("uncertain.jar", lm_base, m_dummy, id_uncorr, art_ex, "identity_uncertain", "仅名称匹配"),
            PendingApprovalItem("unknown.jar", lm_base, m_dummy, id_confirmed, art_unk, "compatibility_unknown", "兼容性未知"),
            PendingApprovalItem("fork.jar", lm_base, m_dummy, id_fork, art_ex, "fork", "疑似 Fork"),
        ]
        cfg_yes = mm.RunConfig(auto_yes=True, log=mm.Logger(lambda m, l="info": None))
        approved_yes = mig._select_batch_approvals(items, cfg_yes)
        ok([it.source_filename for it in approved_yes] == ["ok_relaxed.jar"],
           "12.1: --yes 仅自动批准已确认身份的受限小版本兼容，拒绝 identity_uncertain/compatibility_unknown/fork/无佐证项: %s"
           % [it.source_filename for it in approved_yes])

        # --- 12.2 Same GitHub owner, DIFFERENT repo MUST NOT be treated as verified rename ---
        lm_same_owner = make_local_mod(tmp, "lithium-1.0.jar", {
            "fabric.mod.json": json.dumps({
                "id": "sodium", "name": "Sodium", "version": "1.0.0",
                "authors": ["jellysquid3"],
                "contact": {"sources": "https://github.com/CaffeineMC/lithium"},
            }),
        })
        cf_fp_called = []
        mr.mr_lookup_sha1 = lambda s: None
        cf.cf_post = lambda *a, **k: None
        cf.cf_search = lambda *a, **k: []
        cf.cf_files = lambda *a, **k: []
        mr.mr_search = lambda q, mc=None, ldr=None, limit=10: [
            {"project_id": "MR_SODIUM", "slug": "sodium", "title": "Sodium", "author": "jellysquid3"}
        ]
        mr.mr_get = lambda path, *a, **k: (
            {"id": "MR_SODIUM", "slug": "sodium", "source_url": "https://github.com/CaffeineMC/sodium"}
            if "MR_SODIUM" in str(path) else None
        )
        mr.mr_versions = lambda pid, mc=None, ldr=None: [{
            "id": "v_sod", "version_number": "0.6.0", "date_published": "2026-06-01",
            "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
            "files": [{"primary": True, "filename": "sodium-0.6.0.jar",
                       "url": "https://mr.invalid/s.jar", "hashes": {"sha1": "b" * 40}}],
        }]
        mr._mcmod_search = lambda q: None
        mr._gh_releases = lambda repo: []
        cf.cf_post = lambda *a, **k: (cf_fp_called.append(1), {"exactMatches": []})[1]
        cf.cf_search = lambda *a, **k: []
        ctx_so = QueryContext(); ctx_so.cf_available_override = True
        res_so = QueryOrchestrator().query_mod(lm_same_owner, "1.21.4", "fabric", ctx_so, stage_dir=tmp)
        ok(res_so.action == DecisionAction.NEED_CONFIRM
           and res_so.approval_category == "identity_uncertain"
           and not res_so.identity.corroborated
           and len(cf_fp_called) == 1,
           "12.2a: 同 GitHub 所有者下不同仓库即便名称与作者均一致也不自动安装，且不早停 CurseForge")

        # 12.2b: Same GitHub owner, different repo WITH verified same-version binary SHA1 -> genuine rename VERIFIED!
        lm_renamed = make_local_mod(tmp, "oldname-1.0.jar", {
            "fabric.mod.json": json.dumps({
                "id": "newname", "name": "NewName", "version": "1.0.0",
                "authors": ["Alice"],
                "contact": {"sources": "https://github.com/Alice/old-repo"},
            }),
        })
        mr.mr_search = lambda q, mc=None, ldr=None, limit=10: [
            {"project_id": "MR_NEW", "slug": "newname", "title": "NewName", "author": "Alice"}
        ]
        mr.mr_get = lambda path, *a, **k: (
            {"id": "MR_NEW", "slug": "newname", "source_url": "https://github.com/Alice/new-repo"}
            if "MR_NEW" in str(path) else None
        )
        mr.mr_versions = lambda pid, mc=None, ldr=None: [
            {"id": "v_old", "version_number": "1.0.0", "date_published": "2025-01-01",
             "game_versions": ["1.20.1"], "loaders": ["fabric"], "version_type": "release",
             "files": [{"primary": True, "filename": "oldname-1.0.jar",
                        "url": "https://mr.invalid/old.jar", "hashes": {"sha1": lm_renamed.sha1}}]},
            {"id": "v_new", "version_number": "2.0.0", "date_published": "2026-06-01",
             "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
             "files": [{"primary": True, "filename": "newname-2.0.jar",
                        "url": "https://mr.invalid/new.jar", "hashes": {"sha1": "c" * 40}}]},
        ]
        res_ren = QueryOrchestrator().query_mod(
            lm_renamed, "1.21.4", "fabric", QueryContext(), src_mc_version="1.20.1", stage_dir=tmp)
        ok(res_ren.action == DecisionAction.AUTO_ACCEPT
           and res_ren.identity.level == IdentityLevel.VERIFIED
           and res_ren.artifact.filename == "newname-2.0.jar",
           "12.2b: 同所有者经同版本 SHA1 实证的仓库重命名仍可正常 VERIFIED 自动迁移")

        # --- 12.3 Rejected Fork without contact.sources MUST NOT harvest rejected upstream GitHub repo ---
        lm_fk_nocontact = make_local_mod(tmp, "fork-nocontact.jar", {
            "fabric.mod.json": json.dumps({
                "id": "upmod", "name": "UpMod", "version": "1.0.0",
                "authors": ["ForkerOnly"],
            }),
        })
        gh_probed_repos = []
        mr.mr_search = lambda q, mc=None, ldr=None, limit=10: [
            {"project_id": "MR_UP", "slug": "upmod", "title": "UpMod", "author": "OriginalOnly"}
        ]
        mr.mr_get = lambda path, *a, **k: (
            {"id": "MR_UP", "slug": "upmod", "source_url": "https://github.com/OriginalOnly/UpMod"}
            if "MR_UP" in str(path) else None
        )
        mr.mr_versions = lambda pid, mc=None, ldr=None: [{
            "id": "v_up", "version_number": "2.0.0", "date_published": "2026-06-01",
            "game_versions": ["1.21.4"], "loaders": ["fabric"], "version_type": "release",
            "files": [{"primary": True, "filename": "upmod-2.0.jar", "url": "https://mr.invalid/up.jar"}],
        }]
        def _dl_up_123(fi, d, **k):
            p = os.path.join(d, "up.jar")
            make_jar(p, {"fabric.mod.json": json.dumps({"id": "upmod", "authors": ["OriginalOnly"]})})
            return p, None
        mr.mr_download_file = _dl_up_123
        mr._gh_releases = lambda repo: (gh_probed_repos.append(repo), [])[1]
        res_fk_nc = QueryOrchestrator().query_mod(lm_fk_nocontact, "1.21.4", "fabric", QueryContext(), stage_dir=tmp)
        ok(res_fk_nc.action == DecisionAction.NEED_CONFIRM
           and res_fk_nc.approval_category == "fork"
           and "OriginalOnly/UpMod" not in gh_probed_repos,
           "12.3: 被拒为 Fork 的上游项目 source_url 不再被误当作 GitHub 强线索自动探测")

        # --- 12.4 Relaxed-only required dependency MUST go through centralized approval ---
        src_dep = tempfile.mkdtemp(prefix="c12_dep_src_", dir=tmp)
        dst_dep_rej = tempfile.mkdtemp(prefix="c12_dep_rej_", dir=tmp)
        dst_dep_ok = tempfile.mkdtemp(prefix="c12_dep_ok_", dir=tmp)
        p_main_src = os.path.join(src_dep, "mainmod.jar")
        make_jar(p_main_src, {
            "fabric.mod.json": json.dumps({"id": "mainmod", "name": "MainMod", "version": "1.0"}),
        })
        main_sha1 = sha1_bytes(open(p_main_src, "rb").read())
        main_target_bytes = make_jar_bytes({
            "fabric.mod.json": json.dumps({"id": "mainmod", "name": "MainMod", "version": "2.0", "depends": {"minecraft": "26.4.1"}})
        })
        dep_relaxed_bytes = make_jar_bytes({
            "fabric.mod.json": json.dumps({"id": "rlib", "name": "RLib", "version": "1.0", "depends": {"minecraft": ">=26.4"}})
        })
        mr.mr_lookup_sha1 = lambda s: {"project_id": "MR_MAIN"} if s == main_sha1 else None
        mr.mr_get = lambda *a, **k: None
        mr.mr_search = lambda *a, **k: []
        mr.mr_versions = lambda pid, mc=None, ldr=None: (
            [{"id": "vm", "version_number": "2.0", "date_published": "2026-06-01",
              "game_versions": ["26.4.1"], "loaders": ["fabric"], "version_type": "release",
              "dependencies": [{"project_id": "MR_RLIB", "dependency_type": "required"}],
              "files": [{"primary": True, "filename": "main-2.0.jar", "url": "https://mr.invalid/main",
                         "hashes": {"sha1": sha1_bytes(main_target_bytes)}}]}]
            if pid == "MR_MAIN" else
            [{"id": "vr", "version_number": "1.0", "date_published": "2026-05-01",
              "game_versions": ["26.4"], "loaders": ["fabric"], "version_type": "release",
              "files": [{"primary": True, "filename": "rlib-1.0.jar", "url": "https://mr.invalid/rlib",
                         "hashes": {"sha1": sha1_bytes(dep_relaxed_bytes)}}]}]
            if pid == "MR_RLIB" and mc is None else []
        )
        def _dl_dep_test(fi, d, **k):
            fn = fi["files"][0]["filename"]
            raw = main_target_bytes if "main" in fn else dep_relaxed_bytes
            outp = os.path.join(d, fn)
            with open(outp, "wb") as f:
                f.write(raw)
            return outp, None
        mr.mr_download_file = _dl_dep_test

        seen_dep_approval = []
        rep_dr = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": []}
        cfg_dr = mm.RunConfig(
            log=mm.Logger(lambda m, l="info": None),
            approve_batch=lambda items, w: (seen_dep_approval.extend([it.source_filename for it in items]), [])[1],
        )
        mig.migrate_mods(src_dep, dst_dep_rej, "26.4.1", "fabric", cfg_dr, rep_dr)
        ok(seen_dep_approval == ["modrinth:MR_RLIB"]
           and "rlib-1.0.jar" not in os.listdir(dst_dep_rej)
           and not rep_dr["ok"]
           and rep_dr["query_results"]["mainmod.jar"].final_status == MigrationItemStatus.DEPENDENCY_MISSING,
           "12.4a: 受限兼容依赖未经审批不得静默安装，拒批后主模组准确降级为 DEPENDENCY_MISSING")

        rep_da = {"ok": [], "manual": [], "deps": [], "skipped": [], "duplicates": []}
        cfg_da = mm.RunConfig(
            log=mm.Logger(lambda m, l="info": None),
            approve_batch=lambda items, w: list(items),
        )
        mig.migrate_mods(src_dep, dst_dep_ok, "26.4.1", "fabric", cfg_da, rep_da)
        ok("rlib-1.0.jar" in os.listdir(dst_dep_ok)
           and any(f == "main-2.0.jar" for _n, f in rep_da["ok"]),
           "12.4b: 受限兼容依赖经集中审批通过后正常安全安装且主模组保持成功")

        # --- 12.5 Relaxed-only dependency pinning MUST NOT silently replace without approval ---
        d_pin = tempfile.mkdtemp(prefix="c12_pin_", dir=tmp)
        pa_pin = os.path.join(d_pin, "a.jar")
        pb_pin = os.path.join(d_pin, "b-1.0.jar")
        make_jar(pa_pin, {"fabric.mod.json": json.dumps({"id": "a", "version": "1.0", "depends": {"b": ">=2.0"}})})
        make_jar(pb_pin, {"fabric.mod.json": json.dumps({"id": "b", "version": "1.0"})})
        b2_bytes = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "b", "version": "2.0", "depends": {"minecraft": ">=26.4"}})})
        g_pin = mm.ModGraph()
        g_pin.add_mod("a", "A", "1.0", pa_pin, "modrinth:PA", [("b", ">=2.0")], [])
        g_pin.add_mod("b", "B", "1.0", pb_pin, "modrinth:PB", [], [])
        orig_pin_fn = mig.pick_version_in_range
        mig.pick_version_in_range = lambda pid, mc, ldr, rngs: {
            "id": "vb2", "version_number": "2.0", "game_versions": ["26.4"], "loaders": ["fabric"],
            "files": [{"primary": True, "filename": "b-2.0.jar", "url": "https://mr.invalid/b2",
                       "hashes": {"sha1": sha1_bytes(b2_bytes)}}],
        }
        mr.mr_download_file = lambda fi, d, **k: (
            (open(os.path.join(d, "b-2.0.jar"), "wb").write(b2_bytes), os.path.join(d, "b-2.0.jar"))[1],
            None,
        )
        try:
            rep_p1 = {"ok": [("B", "b-1.0.jar")], "manual": [], "unprocessed": []}
            pin_asked = []
            cfg_p1 = mm.RunConfig(
                log=mm.Logger(lambda m, l="info": None),
                approve_batch=lambda items, w: (pin_asked.extend(items), [])[1],
            )
            mig._pin_dependency_versions(g_pin, "26.4.1", "fabric", d_pin, cfg_p1, rep_p1)
            ok(len(pin_asked) == 1 and os.path.exists(pb_pin)
               and not os.path.exists(os.path.join(d_pin, "b-2.0.jar"))
               and len(rep_p1["unprocessed"]) == 1,
               "12.5a: 依赖版本固定仅存在受限兼容版本时未经审批不静默替换，保留原文件并记入 unprocessed")

            rep_p2 = {"ok": [("B", "b-1.0.jar")], "manual": [], "unprocessed": []}
            cfg_p2 = mm.RunConfig(
                log=mm.Logger(lambda m, l="info": None),
                approve_batch=lambda items, w: list(items),
            )
            mig._pin_dependency_versions(g_pin, "26.4.1", "fabric", d_pin, cfg_p2, rep_p2)
            ok(os.path.exists(os.path.join(d_pin, "b-2.0.jar")) and not os.path.exists(pb_pin),
               "12.5b: 依赖版本固定受限兼容版本经集中审批后正常原子替换")
        finally:
            mig.pick_version_in_range = orig_pin_fn

        # --- 12.6 Relaxed-only conflict replacement MUST NOT silently replace without approval ---
        d_cf = tempfile.mkdtemp(prefix="c12_conf_", dir=tmp)
        pc_old = os.path.join(d_cf, "c-1.0.jar")
        make_jar(pc_old, {"fabric.mod.json": json.dumps({"id": "c", "name": "C", "version": "1.0"})})
        c2_bytes = make_jar_bytes({"fabric.mod.json": json.dumps({"id": "c", "name": "C", "version": "2.0", "depends": {"minecraft": ">=26.4"}})})
        binfo_c = {"name": "C", "version": "1.0", "file": pc_old, "project_id": "modrinth:PC"}
        relaxed_cand = [{
            "id": "vc2", "version_number": "2.0", "game_versions": ["26.4"], "loaders": ["fabric"],
            "files": [{"primary": True, "filename": "c-2.0.jar", "url": "https://mr.invalid/c2",
                       "hashes": {"sha1": sha1_bytes(c2_bytes)}}],
        }]
        mr.mr_download_file = lambda fi, d, **k: (
            (open(os.path.join(d, "c-2.0.jar"), "wb").write(c2_bytes), os.path.join(d, "c-2.0.jar"))[1],
            None,
        )
        rep_c1 = {"ok": [("C", "c-1.0.jar")], "manual": [], "unprocessed": []}
        conf_asked = []
        cfg_c1 = mm.RunConfig(
            log=mm.Logger(lambda m, l="info": None),
            approve_batch=lambda items, w: (conf_asked.extend(items), [])[1],
        )
        res_c1 = mig._replace_version(binfo_c, relaxed_cand, {"<=1.5"}, d_cf, cfg_c1, "X", rep_c1,
                                      mc_version="26.4.1", loader="fabric")
        ok(res_c1 is False and len(conf_asked) == 1 and os.path.exists(pc_old)
           and not os.path.exists(os.path.join(d_cf, "c-2.0.jar"))
           and len(rep_c1["unprocessed"]) == 1,
           "12.6a: 冲突替换仅存在受限兼容版本时未经审批不静默替换，保留原文件并记入 unprocessed")

        rep_c2 = {"ok": [("C", "c-1.0.jar")], "manual": [], "unprocessed": []}
        cfg_c2 = mm.RunConfig(
            log=mm.Logger(lambda m, l="info": None),
            approve_batch=lambda items, w: list(items),
        )
        res_c2 = mig._replace_version(binfo_c, relaxed_cand, {"<=1.5"}, d_cf, cfg_c2, "X", rep_c2,
                                      mc_version="26.4.1", loader="fabric")
        ok(res_c2 is True and os.path.exists(os.path.join(d_cf, "c-2.0.jar")) and not os.path.exists(pc_old),
           "12.6b: 冲突替换受限兼容版本经集中审批后正常原子替换")
    finally:
        _restore_hooks(saved)


def main():
    tmp = tempfile.mkdtemp(prefix="mcmm_qengine_test_")
    try:
        test_bug15_version_satisfies()
        test_bug16_mc_and_loader_compat(tmp)
        test_t01_t02_t15_multiplatform_reachability_and_early_stop(tmp)
        test_t03_t05_t06_t07_t08_identity_and_bug02(tmp)
        test_bug05_t04_t09_s10_curseforge_threshold_loader_and_crosscheck(tmp)
        test_bug14_t10_s01_s02_s03_s04_github_loader_and_probe_budget(tmp)
        test_s05_s06_layer3_download_and_verify_fallback(tmp)
        test_t13_t14_s08_unavailable_and_incomplete_telemetry(tmp)
        test_t16_s09_cross_platform_identity_and_e2e_file_safety(tmp)
        test_supplementary_verification_boundaries(tmp)
        test_ver01_to_ver08_and_batch_approval(tmp)
        test_final_cleanup_approval_identity_and_all_paths(tmp)
        print("\n查询引擎回归测试全部通过: %d 项断言" % PASS)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
