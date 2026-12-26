"""Comprehensive regression tests for unified client instance inspection and target environment binding.

Covers:
1. Multi-source client instance inspection (MC version, loader, loader version, conflicts, vanilla vs unknown)
2. GUI direct ClientProfile binding, multi-instance switching, per-field read-only locking, residual clearing
3. Core run_migration() & CLI non-bypassable target environment consistency enforcement
4. Blank directory download mode, shared non-isolated root, server mode, and source instance detection
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import mc_migrator as mm  # noqa: E402
import mc_migrator.migrator as mig  # noqa: E402
import mc_migrator.gui as gui_mod  # noqa: E402
from mc_migrator.clients import (  # noqa: E402
    FieldStatus,
    TargetConfigError,
    TargetMode,
    inspect_client_instance,
    list_client_profiles,
    resolve_target_environment,
)

PASS = 0
KNOWN_MC = ["26.4.1", "26.4", "26.3", "1.21.5-rc1", "1.21.4", "1.21.1", "1.20.6", "1.20.1"]


def ok(cond, msg):
    global PASS
    if cond:
        PASS += 1
        print("  ✓ %s" % msg)
    else:
        print("  ✗ FAIL: %s" % msg)
        sys.exit(1)


def write_ver(mc_root, folder, jdata, *, jar_mc=None, pcl_ini=None, mmc_pack=None,
              hmcl_cfg=None, make_mods=True, raw_json_text=None):
    vdir = os.path.join(mc_root, "versions", folder)
    os.makedirs(vdir, exist_ok=True)
    if make_mods:
        os.makedirs(os.path.join(vdir, "mods"), exist_ok=True)
    jpath = os.path.join(vdir, folder + ".json")
    if raw_json_text is not None:
        with open(jpath, "w", encoding="utf-8") as f:
            f.write(raw_json_text)
    elif jdata is not None:
        with open(jpath, "w", encoding="utf-8") as f:
            json.dump(jdata, f)
    if jar_mc:
        with zipfile.ZipFile(os.path.join(vdir, folder + ".jar"), "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("version.json", json.dumps({"id": jar_mc, "name": jar_mc}))
    if pcl_ini:
        os.makedirs(os.path.join(vdir, "PCL"), exist_ok=True)
        with open(os.path.join(vdir, "PCL", "Setup.ini"), "w", encoding="utf-8") as f:
            f.write(pcl_ini)
    if mmc_pack is not None:
        with open(os.path.join(vdir, "mmc-pack.json"), "w", encoding="utf-8") as f:
            json.dump(mmc_pack, f)
    if hmcl_cfg is not None:
        with open(os.path.join(vdir, "hmclversion.cfg"), "w", encoding="utf-8") as f:
            json.dump(hmcl_cfg, f)
    return vdir


def test_instance_detection(tmp):
    print("== 1. 客户端实例多源识别与冲突处理 ==")
    mc = os.path.join(tmp, "inst_mc")

    # 1.1 Normal PCL2-style Fabric instance (clientVersion + libraries + mainClass + JAR version.json + PCL ini)
    write_ver(
        mc, "26.4.1-Fabric 0.20.1",
        {
            "id": "26.4.1-Fabric 0.20.1",
            "clientVersion": "26.4.1",
            "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
            "libraries": [
                {"name": "net.fabricmc:sponge-mixin:0.17.5"},
                {"name": "net.fabricmc:fabric-loader:0.20.1"},
            ],
        },
        jar_mc="26.4.1",
        pcl_ini="VersionVanilla:26.4.1\nVersionFabric:0.20.1\n",
    )
    p1 = inspect_client_instance(mc, "26.4.1-Fabric 0.20.1", known_mc_ids=KNOWN_MC)
    ok(p1.mc_confirmed and p1.mc_version == "26.4.1"
       and p1.loader_confirmed and p1.loader == "fabric" and p1.loader_version == "0.20.1"
       and not p1.has_conflict and not p1.is_vanilla,
       "1.1 正常命名 Fabric 实例准确识别 MC 26.4.1 + Fabric 0.20.1")

    # 1.2 Chinese name, random string, custom alias
    for alias in ("我的生电客户端", "xK9pQ2mZ7v", "SurvivalPack"):
        write_ver(
            mc, alias,
            {
                "id": alias,
                "clientVersion": "26.4.1",
                "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
                "libraries": [{"name": "net.fabricmc:fabric-loader:0.20.1"}],
            },
            jar_mc="26.4.1",
        )
        pa = inspect_client_instance(mc, alias, known_mc_ids=KNOWN_MC)
        ok(pa.mc_confirmed and pa.mc_version == "26.4.1"
           and pa.loader_confirmed and pa.loader == "fabric" and pa.loader_version == "0.20.1",
           "1.2 自定义命名「%s」可靠识别 MC 26.4.1 + Fabric 0.20.1" % alias)

    # 1.3 Name intentionally contains WRONG MC version & WRONG loader
    write_ver(
        mc, "1.20.1-Forge-fake",
        {
            "id": "1.20.1-Forge-fake",
            "clientVersion": "26.4.1",
            "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
            "libraries": [{"name": "net.fabricmc:fabric-loader:0.20.1"}],
        },
        jar_mc="26.4.1",
    )
    p_wrong = inspect_client_instance(mc, "1.20.1-Forge-fake", known_mc_ids=KNOWN_MC)
    ok(p_wrong.mc_confirmed and p_wrong.mc_version == "26.4.1"
       and p_wrong.loader_confirmed and p_wrong.loader == "fabric"
       and len(p_wrong.warnings) >= 2,
       "1.3 名称含错误 MC/加载器时以强证据 26.4.1 Fabric 为准并记录警告")

    # 1.4 Forge JSON whose id/folder contains 'fabric-loader' MUST still be identified as Forge!
    write_ver(
        mc, "1.20.1-fabric-loader-trap",
        {
            "id": "1.20.1-fabric-loader-trap",
            "inheritsFrom": "1.20.1",
            "mainClass": "cpw.mods.bootstraplauncher.BootstrapLauncher",
            "libraries": [{"name": "net.minecraftforge:forge:1.20.1-47.2.0"}],
        },
    )
    p_trap = inspect_client_instance(mc, "1.20.1-fabric-loader-trap", known_mc_ids=KNOWN_MC)
    ok(p_trap.mc_confirmed and p_trap.mc_version == "1.20.1"
       and p_trap.loader_confirmed and p_trap.loader == "forge"
       and p_trap.loader_version == "1.20.1-47.2.0",
       "1.4 Forge 实例名含 fabric-loader 字符串不再误判为 Fabric")

    # 1.5 Official installer defaults: Fabric, NeoForge, Forge, Quilt (+ QSL fabric-loader-compat)
    write_ver(mc, "1.21.4", {"id": "1.21.4", "type": "release", "mainClass": "net.minecraft.client.main.Main", "libraries": []})
    write_ver(mc, "fabric-loader-0.16.10-1.21.4", {
        "id": "fabric-loader-0.16.10-1.21.4", "inheritsFrom": "1.21.4",
        "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
        "libraries": [{"name": "net.fabricmc:fabric-loader:0.16.10"}],
    })
    write_ver(mc, "neoforge-21.4.100", {
        "id": "neoforge-21.4.100", "inheritsFrom": "1.21.4",
        "mainClass": "cpw.mods.bootstraplauncher.BootstrapLauncher",
        "arguments": {"game": ["--fml.neoForgeVersion", "21.4.100"]},
        "libraries": [{"name": "net.neoforged.fancymodloader:earlydisplay:6.0.0"}],
    })
    write_ver(mc, "quilt-loader-0.26.0-1.21.4", {
        "id": "quilt-loader-0.26.0-1.21.4", "inheritsFrom": "1.21.4",
        "mainClass": "org.quiltmc.loader.impl.launch.knot.KnotClient",
        "libraries": [
            {"name": "org.quiltmc:quilt-loader:0.26.0"},
            {"name": "org.quiltmc.quilted-fabric-api:fabric-loader-compat:7.4.0"},
            {"name": "net.fabricmc:intermediary:1.21.4"},
            {"name": "net.fabricmc:sponge-mixin:0.15.0"},
        ],
    })
    pf = inspect_client_instance(mc, "fabric-loader-0.16.10-1.21.4", known_mc_ids=KNOWN_MC)
    pnf = inspect_client_instance(mc, "neoforge-21.4.100", known_mc_ids=KNOWN_MC)
    pq = inspect_client_instance(mc, "quilt-loader-0.26.0-1.21.4", known_mc_ids=KNOWN_MC)
    ok(pf.mc_version == "1.21.4" and pf.loader == "fabric" and pf.loader_version == "0.16.10",
       "1.5a 官方 Fabric 安装器命名准确识别 MC 1.21.4 + Fabric 0.16.10")
    ok(pnf.mc_version == "1.21.4" and pnf.loader == "neoforge" and pnf.loader_version == "21.4.100",
       "1.5b 官方 NeoForge 安装器命名准确识别 MC 1.21.4 + NeoForge 21.4.100")
    ok(pq.mc_version == "1.21.4" and pq.loader == "quilt" and pq.loader_version == "0.26.0" and not pq.has_conflict,
       "1.5c Quilt 含 quilted-fabric-api/fabric-loader-compat 准确识别为 Quilt 0.26.0")

    # 1.6 Multi-level inheritance (3 hops: CustomPack -> MidFabric -> 1.21.4)
    write_ver(mc, "MidFabric", {
        "id": "MidFabric", "inheritsFrom": "1.21.4",
        "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
        "libraries": [{"name": "net.fabricmc:fabric-loader:0.16.10"}],
    })
    write_ver(mc, "CustomPack", {"id": "CustomPack", "inheritsFrom": "MidFabric", "libraries": []})
    pmulti = inspect_client_instance(mc, "CustomPack", known_mc_ids=KNOWN_MC)
    ok(pmulti.mc_confirmed and pmulti.mc_version == "1.21.4"
       and pmulti.loader_confirmed and pmulti.loader == "fabric"
       and pmulti.inherit_chain == ["CustomPack", "MidFabric", "1.21.4"],
       "1.6 多层版本继承准确穿透提取根 MC 版本与中间层加载器")

    # 1.7 Circular inheritance & missing parent config
    write_ver(mc, "CycleA", {"id": "CycleA", "inheritsFrom": "CycleB", "libraries": []})
    write_ver(mc, "CycleB", {"id": "CycleB", "inheritsFrom": "CycleA", "libraries": []})
    pcyc = inspect_client_instance(mc, "CycleA", known_mc_ids=KNOWN_MC)
    ok(any("循环继承" in w for w in pcyc.warnings)
       and pcyc.mc_status == FieldStatus.UNKNOWN
       and pcyc.loader_status == FieldStatus.UNKNOWN
       and not pcyc.is_vanilla,
       "1.7a 循环继承安全中止并输出警告，不误判为纯原版")

    write_ver(mc, "OrphanChild", {"id": "OrphanChild", "inheritsFrom": "MissingBase", "libraries": []})
    porp = inspect_client_instance(mc, "OrphanChild", known_mc_ids=KNOWN_MC)
    ok(any("缺失" in w for w in porp.warnings)
       and porp.mc_status == FieldStatus.UNKNOWN
       and porp.loader_status == FieldStatus.UNKNOWN
       and not porp.is_vanilla,
       "1.7b 父版本配置缺失安全降级为未知，不误判为纯原版")

    # 1.8 Missing JSON, corrupted JSON, empty JSON, weak-only id/dir_name NEVER promoted to CONFIRMED
    write_ver(mc, "1.21.4-nojson", None)
    write_ver(mc, "1.21.4-corrupt", None, raw_json_text='{"id":"1.21.4-corrupt","libraries":[{"name":"net.fabricmc:fabric-loader:0.16')
    write_ver(mc, "EmptyJson", {})
    write_ver(mc, "1.20.1-weakonly", {"id": "1.20.1-weakonly", "libraries": [{"name": "net.fabricmc:fabric-loader:0.15.10"}]})
    p_no = inspect_client_instance(mc, "1.21.4-nojson", known_mc_ids=KNOWN_MC)
    p_cor = inspect_client_instance(mc, "1.21.4-corrupt", known_mc_ids=KNOWN_MC)
    p_emp = inspect_client_instance(mc, "EmptyJson", known_mc_ids=KNOWN_MC)
    p_wk = inspect_client_instance(mc, "1.20.1-weakonly", known_mc_ids=KNOWN_MC)
    ok(p_no.mc_status == FieldStatus.UNKNOWN and p_no.loader_status == FieldStatus.UNKNOWN and not p_no.is_vanilla,
       "1.8a JSON 缺失 -> MC 与加载器均为 UNKNOWN（非纯原版）")
    ok(p_cor.mc_status == FieldStatus.UNKNOWN and p_cor.loader_status == FieldStatus.UNKNOWN and not p_cor.json_valid,
       "1.8b JSON 损坏 -> 拒绝裸子串误判，MC 与加载器均为 UNKNOWN")
    ok(p_emp.mc_status == FieldStatus.UNKNOWN and p_emp.loader_status == FieldStatus.UNKNOWN and not p_emp.is_vanilla,
       "1.8c 空 JSON {} -> 均为 UNKNOWN（非纯原版）")
    ok(p_wk.mc_status == FieldStatus.UNKNOWN and p_wk.mc_hint == "1.20.1"
       and p_wk.loader_status == FieldStatus.CONFIRMED and p_wk.loader == "fabric",
       "1.8d 仅目录名/JSON id 含版本号不认定为 MC 可靠确认（保留弱线索，加载器仍确认）")

    # 1.9 Reliable metadata conflicts (MC conflict & Loader conflict)
    write_ver(
        mc, "ConflictMC",
        {
            "id": "ConflictMC", "clientVersion": "1.20.1",
            "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
            "libraries": [{"name": "net.fabricmc:fabric-loader:0.16.0"}],
        },
        jar_mc="26.4.1",
    )
    pcm = inspect_client_instance(mc, "ConflictMC", known_mc_ids=KNOWN_MC)
    ok(pcm.mc_status == FieldStatus.CONFLICT and pcm.has_conflict and pcm.mc_version is None,
       "1.9a 多个可靠 MC 证据冲突 (clientVersion=1.20.1 vs JAR=26.4.1) -> FieldStatus.CONFLICT")

    write_ver(
        mc, "ConflictLoader",
        {
            "id": "ConflictLoader", "clientVersion": "26.4.1",
            "libraries": [{"name": "net.fabricmc:fabric-loader:0.20.1"}],
        },
        pcl_ini="VersionVanilla:26.4.1\nVersionNeoForge:21.4.100\n",
    )
    pcl = inspect_client_instance(mc, "ConflictLoader", known_mc_ids=KNOWN_MC)
    ok(pcl.loader_status == FieldStatus.CONFLICT and pcl.has_conflict and pcl.loader is None,
       "1.9b 多个可靠加载器证据冲突 (libraries=Fabric vs PCL=NeoForge) -> FieldStatus.CONFLICT")

    # 1.10 Confirmed Pure Vanilla vs Unknown/Unsupported Loader (e.g., LiteLoader / OptiFine)
    p_van = inspect_client_instance(mc, "1.21.4", known_mc_ids=KNOWN_MC)
    ok(p_van.mc_confirmed and p_van.mc_version == "1.21.4"
       and p_van.loader_status == FieldStatus.VANILLA and p_van.is_vanilla,
       "1.10a 标准原版清单准确识别为纯原版 (FieldStatus.VANILLA)")

    write_ver(mc, "LiteClient", {
        "id": "LiteClient", "inheritsFrom": "1.21.4",
        "mainClass": "com.mumfrey.liteloader.launch.LiteLoaderTweaker",
        "libraries": [{"name": "com.mumfrey:liteloader:1.21.4"}],
    })
    p_lite = inspect_client_instance(mc, "LiteClient", known_mc_ids=KNOWN_MC)
    ok(p_lite.mc_confirmed and p_lite.mc_version == "1.21.4"
       and p_lite.loader_status == FieldStatus.UNKNOWN and not p_lite.is_vanilla,
       "1.10b 未知/未支持加载器 (LiteLoader) 准确标记为 UNKNOWN，绝不误判为纯原版")

    # 1.11 Launcher configs: MultiMC/Prism mmc-pack.json & PCL2 X.Y vs X.Y.0 equivalence
    write_ver(mc, "PrismCustom", {"id": "PrismCustom"}, mmc_pack={
        "components": [
            {"uid": "net.minecraft", "version": "1.21.4"},
            {"uid": "net.neoforged", "version": "21.4.88"},
        ]
    })
    p_pr = inspect_client_instance(mc, "PrismCustom", known_mc_ids=KNOWN_MC)
    ok(p_pr.mc_confirmed and p_pr.mc_version == "1.21.4"
       and p_pr.loader_confirmed and p_pr.loader == "neoforge" and p_pr.loader_version == "21.4.88",
       "1.11a Prism/MultiMC mmc-pack.json 准确识别 MC 1.21.4 + NeoForge 21.4.88")

    write_ver(
        mc, "26.4-PCL-ZeroPad",
        {
            "id": "26.4-PCL-ZeroPad", "clientVersion": "26.4",
            "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
            "libraries": [{"name": "net.fabricmc:fabric-loader:0.20.1"}],
        },
        jar_mc="26.4",
        pcl_ini="VersionVanilla:26.4.0\nVersionFabric:0.20.1\n",
    )
    p_pad = inspect_client_instance(mc, "26.4-PCL-ZeroPad", known_mc_ids=KNOWN_MC)
    ok(p_pad.mc_confirmed and p_pad.mc_version == "26.4" and not p_pad.has_conflict,
       "1.11b PCL2 补零版本 26.4.0 与 26.4 准确归并等价，不误报冲突")


def test_gui_cli_and_core_target_binding(tmp):
    print("== 2. GUI 多实例切换、只读锁定、无残留与 CLI/核心强一致校验 ==")
    mc = os.path.join(tmp, "bind_mc")
    src_mc = os.path.join(tmp, "src_mc")

    # Source instance with Chinese name (testing unified source inspection too!)
    src_vdir = write_ver(
        src_mc, "我的源生电客户端",
        {
            "id": "我的源生电客户端",
            "clientVersion": "26.4",
            "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
            "libraries": [{"name": "net.fabricmc:fabric-loader:0.20.1"}],
        },
        jar_mc="26.4",
    )
    with zipfile.ZipFile(os.path.join(src_vdir, "mods", "demo.jar"), "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("fabric.mod.json", json.dumps({"id": "demo", "name": "Demo", "version": "1.0"}))

    # Build 7 diverse target instances in same .minecraft root
    write_ver(mc, "1.20.1-forge-47.2.0", {
        "id": "1.20.1-forge-47.2.0", "inheritsFrom": "1.20.1",
        "libraries": [{"name": "net.minecraftforge:forge:1.20.1-47.2.0"}],
    })
    write_ver(mc, "1.20.1-quilt-qsl", {
        "id": "1.20.1-quilt-qsl", "inheritsFrom": "1.20.1",
        "mainClass": "org.quiltmc.loader.impl.launch.knot.KnotClient",
        "libraries": [
            {"name": "org.quiltmc:quilt-loader:0.26.0"},
            {"name": "org.quiltmc.quilted-fabric-api:fabric-loader-compat:7.4.0"},
        ],
    })
    write_ver(mc, "1.21.1-neoforge", {
        "id": "1.21.1-neoforge", "inheritsFrom": "1.21.1",
        "libraries": [{"name": "net.neoforged:neoforge:21.1.72"}],
    })
    write_ver(mc, "1.21.4-vanilla", {
        "id": "1.21.4", "type": "release",
        "mainClass": "net.minecraft.client.main.Main", "libraries": [],
    })
    write_ver(mc, "26.4.1-Fabric 0.20.1", {
        "id": "26.4.1-Fabric 0.20.1", "clientVersion": "26.4.1",
        "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
        "libraries": [{"name": "net.fabricmc:fabric-loader:0.20.1"}],
    }, jar_mc="26.4.1")
    write_ver(mc, "PartialUnknownMC", {
        "id": "PartialUnknownMC",
        "libraries": [{"name": "net.fabricmc:fabric-loader:0.16.0"}],
    })
    write_ver(mc, "PartialUnknownLoader", {
        "id": "PartialUnknownLoader",
        "inheritsFrom": "1.21.4",
        "mainClass": "com.custom.LoaderMain",
        "libraries": [],
    })
    write_ver(mc, "ConflictInst", {
        "id": "ConflictInst", "clientVersion": "1.20.1",
        "libraries": [{"name": "net.fabricmc:fabric-loader:0.20.1"}],
    }, jar_mc="26.4.1")

    # --- 2.1 GUI multi-instance switching, read-only locking & zero residual config ---
    app = gui_mod.QtWidgets.QApplication.instance() or gui_mod.QtWidgets.QApplication([])
    orig_vf = gui_mod.VersionFetcher.run
    gui_mod.VersionFetcher.run = lambda self: self.done.emit(KNOWN_MC, KNOWN_MC)
    win = None
    try:
        win = gui_mod.MainWindow()
        win._on_versions_fetched(KNOWN_MC, KNOWN_MC)
        win.src_root_edit.setText(src_mc)
        win.dst_root_edit.setText(mc)

        def _pick(name):
            for i in range(win.dst_version_combo.count()):
                d = win.dst_version_combo.itemData(i)
                if d is not None and d.display_name == name:
                    win.dst_version_combo.setCurrentIndex(i)
                    return i
            raise AssertionError("not found: " + name)

        # Confirmed Forge
        _pick("1.20.1-forge-47.2.0")
        ok(win.mc_combo.currentText() == "1.20.1" and not win.mc_combo.isEnabled()
           and win.loader_combo.currentData() == "forge" and not win.loader_combo.isEnabled(),
           "2.1a 切换至 Forge 实例 -> 精确锁定 MC 1.20.1 + Forge（只读）")

        # Confirmed Quilt+QSL
        _pick("1.20.1-quilt-qsl")
        ok(win.mc_combo.currentText() == "1.20.1" and not win.mc_combo.isEnabled()
           and win.loader_combo.currentData() == "quilt" and not win.loader_combo.isEnabled(),
           "2.1b 切换至 Quilt+QSL 实例 -> 精确锁定 MC 1.20.1 + Quilt（只读）")

        # Confirmed NeoForge
        _pick("1.21.1-neoforge")
        ok(win.mc_combo.currentText() == "1.21.1" and not win.mc_combo.isEnabled()
           and win.loader_combo.currentData() == "neoforge" and not win.loader_combo.isEnabled(),
           "2.1c 切换至 NeoForge 实例 -> 精确锁定 MC 1.21.1 + NeoForge（只读）")

        # Confirmed Fabric 26.4.1 (last confirmed instance - previously broken by off-by-one!)
        _pick("26.4.1-Fabric 0.20.1")
        ok(win.mc_combo.currentText() == "26.4.1" and not win.mc_combo.isEnabled()
           and win.loader_combo.currentData() == "fabric" and not win.loader_combo.isEnabled()
           and "0.20.1" in win.dst_env_label.text(),
           "2.1d 切换至 26.4.1 Fabric -> 精确锁定 MC 26.4.1 + Fabric 并展示加载器版本 0.20.1")

        # Switch to PartialUnknownMC -> MC cleared (NO residual 26.4.1!) & unlocked; loader stays locked Fabric!
        _pick("PartialUnknownMC")
        ok(win.mc_combo.currentText() == "" and win.mc_combo.isEnabled()
           and win.loader_combo.currentData() == "fabric" and not win.loader_combo.isEnabled(),
           "2.1e 切换至仅 MC 未知实例 -> 清除旧 MC 残余并仅解锁 MC，加载器保持锁定")

        # Switch to PartialUnknownLoader -> MC locked 1.21.4; loader cleared (-1, NO residual fabric!) & unlocked!
        _pick("PartialUnknownLoader")
        ok(win.mc_combo.currentText() == "1.21.4" and not win.mc_combo.isEnabled()
           and win.loader_combo.currentIndex() == -1 and win.loader_combo.isEnabled(),
           "2.1f 切换至仅加载器未知实例 -> 清除旧加载器残余并仅解锁加载器，MC 保持锁定")

        # Pure Vanilla -> both locked & _start() blocked with modal warning
        _pick("1.21.4-vanilla")
        ok(not win.mc_combo.isEnabled() and not win.loader_combo.isEnabled()
           and "纯原版" in win.dst_env_label.text(),
           "2.1g 纯原版目标实例 -> 锁定控件并展示纯原版禁止迁移提示")
        modals = []
        orig_warn = gui_mod.QtWidgets.QMessageBox.warning
        gui_mod.QtWidgets.QMessageBox.warning = lambda *a, **k: (modals.append(a[2]), None)[1]
        try:
            win.src_version_combo.setCurrentIndex(1)
            win.start_btn.click()
            ok(win.worker is None and any("纯原版" in m for m in modals),
               "2.1h GUI 点击开始迁移纯原版实例被直接拦截，不启动后台任务")
            modals.clear()
            _pick("ConflictInst")
            ok(not win.mc_combo.isEnabled() and not win.loader_combo.isEnabled()
               and "冲突" in win.dst_env_label.text(),
               "2.1i 可靠证据冲突实例 -> 锁定控件并展示冲突提示")
            win.start_btn.click()
            ok(win.worker is None and any("冲突" in m for m in modals),
               "2.1j GUI 点击开始迁移冲突实例被直接拦截，不启动后台任务")
        finally:
            gui_mod.QtWidgets.QMessageBox.warning = orig_warn

        # Blank directory -> unlocked for manual MC & loader
        empty_dir = os.path.join(tmp, "blank_target")
        os.makedirs(empty_dir, exist_ok=True)
        win.dst_root_edit.setText(empty_dir)
        ok(win.mc_combo.isEnabled() and win.loader_combo.isEnabled()
           and "空白目录" in win.dst_env_label.text(),
           "2.1k 空白目标目录 -> 解锁手动选择 MC 与加载器并清晰提示空白目录下载模式")
    finally:
        if win is not None:
            win.close()
        gui_mod.VersionFetcher.run = orig_vf

    # --- 2.2 Core run_migration() non-bypassable consistency enforcement (ZERO wrong file writes!) ---
    orig_mig_mods = mig.migrate_mods
    called = []
    def _stub_mig(sm, tm, mc_ver, ldr, cfg, rep, *a, **k):
        called.append((tm, mc_ver, ldr, k.get("src_mc_version"), k.get("src_loader")))
        with open(os.path.join(tm, "ok-%s-%s.jar" % (mc_ver, ldr)), "wb") as f:
            f.write(b"ok")
        rep["ok"].append(("Demo", "ok-%s-%s.jar" % (mc_ver, ldr)))
    mig.migrate_mods = _stub_mig
    try:
        # 2.2a Conflict matrix against 26.4.1-Fabric 0.20.1: (26.3, fabric), (26.4.1, neoforge), (26.3, neoforge) MUST FAIL!
        fab_mods_dir = os.path.join(mc, "versions", "26.4.1-Fabric 0.20.1", "mods")
        for bad_mc, bad_ldr in (("26.3", "fabric"), ("26.4.1", "neoforge"), ("26.3", "neoforge")):
            called.clear()
            err_caught = None
            try:
                mig.run_migration({
                    "src_root": src_mc, "src_version": "我的源生电客户端",
                    "target_root": mc, "target_version": "26.4.1-Fabric 0.20.1",
                    "src_force_isolated": False, "src_is_server": False,
                    "target_force_isolated": False,
                    "target_loader": bad_ldr, "target_mc": bad_mc, "stop_event": None,
                }, mm.RunConfig(choices={k: False for k in mm.CHOICE_KEYS}, log=mm.Logger(lambda m, l="info": None)))
            except TargetConfigError as e:
                err_caught = str(e)
            ok(err_caught is not None and not called and os.listdir(fab_mods_dir) == [],
               "2.2a 核心拦截目标配置冲突 (%s/%s vs 26.4.1/fabric)，零文件写入: %s"
               % (bad_mc, bad_ldr, err_caught[:40] if err_caught else ""))

        # 2.2b Pure Vanilla & Reliable Conflict blocked in core run_migration() with zero writes
        for target_v, label in (("1.21.4-vanilla", "纯原版"), ("ConflictInst", "元数据冲突")):
            called.clear()
            err_caught = None
            try:
                mig.run_migration({
                    "src_root": src_mc, "src_version": "我的源生电客户端",
                    "target_root": mc, "target_version": target_v,
                    "src_force_isolated": False, "src_is_server": False,
                    "target_force_isolated": False,
                    "target_loader": "fabric", "target_mc": "1.21.4", "stop_event": None,
                }, mm.RunConfig(choices={k: False for k in mm.CHOICE_KEYS}, log=mm.Logger(lambda m, l="info": None)))
            except TargetConfigError as e:
                err_caught = str(e)
            ok(err_caught is not None and not called
               and os.listdir(os.path.join(mc, "versions", target_v, "mods")) == [],
               "2.2b 核心拦截%s目标实例，零文件写入" % label)

        # 2.2c Matching 26.4.1 Fabric succeeds AND unified source inspection passes src_mc_version='26.4', src_loader='fabric'
        called.clear()
        rep_ok, _, _, _ = mig.run_migration({
            "src_root": src_mc, "src_version": "我的源生电客户端",
            "target_root": mc, "target_version": "26.4.1-Fabric 0.20.1",
            "src_force_isolated": False, "src_is_server": False,
            "target_force_isolated": False,
            "target_loader": "fabric", "target_mc": "26.4.1", "stop_event": None,
        }, mm.RunConfig(choices={k: False for k in mm.CHOICE_KEYS}, log=mm.Logger(lambda m, l="info": None)))
        ok(len(called) == 1 and called[0][1:] == ("26.4.1", "fabric", "26.4", "fabric")
           and rep_ok["target_env"]["mc_origin"] == "auto"
           and rep_ok["target_env"]["loader_origin"] == "auto"
           and rep_ok["target_env"]["loader_version"] == "0.20.1",
           "2.2c 一致目标迁移成功，源中文名实例识别为 26.4/fabric，报告记录 target_env 证据与加载器版本")

        # 2.2d Blank directory download mode & Shared non-isolated root mode both work cleanly
        blank2 = os.path.join(tmp, "blank_run")
        os.makedirs(blank2, exist_ok=True)
        called.clear()
        rep_bl, _, _, _ = mig.run_migration({
            "src_root": src_mc, "src_version": "我的源生电客户端",
            "target_root": blank2, "target_version": None,
            "src_force_isolated": False, "src_is_server": False,
            "target_force_isolated": False,
            "target_loader": "neoforge", "target_mc": "26.3", "stop_event": None,
        }, mm.RunConfig(choices={k: False for k in mm.CHOICE_KEYS}, log=mm.Logger(lambda m, l="info": None)))
        ok(rep_bl["target_env"]["mode"] == TargetMode.EMPTY_DIR.value
           and rep_bl["target_env"]["mc_origin"] == "user"
           and os.path.isfile(os.path.join(blank2, "mods", "ok-26.3-neoforge.jar")),
           "2.2d 空白目录下载模式正常工作并标记用户指定")

        called.clear()
        rep_sh, _, _, _ = mig.run_migration({
            "src_root": src_mc, "src_version": "我的源生电客户端",
            "target_root": mc, "target_version": None,
            "src_force_isolated": False, "src_is_server": False,
            "target_force_isolated": False,
            "target_loader": "fabric", "target_mc": "26.4.1", "stop_event": None,
        }, mm.RunConfig(choices={k: False for k in mm.CHOICE_KEYS}, log=mm.Logger(lambda m, l="info": None)))
        ok(rep_sh["target_env"]["mode"] == TargetMode.SHARED_ROOT.value
           and any("共享" in w for w in rep_sh["target_env"]["warnings"]),
           "2.2e 非版本隔离共享根目录正常执行并记录共享 mods/ 风险提示")

        # 2.2f Server migration retains manual config and warns on sniffed loader mismatch
        srv_src = os.path.join(tmp, "srv_src")
        srv_dst = os.path.join(tmp, "srv_dst")
        os.makedirs(os.path.join(srv_src, "mods"), exist_ok=True)
        os.makedirs(os.path.join(srv_dst, "mods"), exist_ok=True)
        open(os.path.join(srv_src, "server.properties"), "w").close()
        open(os.path.join(srv_dst, "server.properties"), "w").close()
        with zipfile.ZipFile(os.path.join(srv_dst, "mods", "existing.jar"), "w") as z:
            z.writestr("fabric.mod.json", json.dumps({"id": "ex", "name": "Ex", "version": "1.0"}))
        rep_sv, _, _, _ = mig.run_migration({
            "src_root": srv_src, "src_version": None,
            "target_root": srv_dst, "target_version": None,
            "src_force_isolated": False, "src_is_server": True,
            "target_force_isolated": False,
            "target_loader": "neoforge", "target_mc": "26.4.1", "stop_event": None,
        }, mm.RunConfig(choices={k: False for k in mm.CHOICE_KEYS}, log=mm.Logger(lambda m, l="info": None)))
        ok(rep_sv["target_env"]["mode"] == TargetMode.SERVER_DIR.value
           and any("嗅探到的加载器" in w for w in rep_sv["target_env"]["warnings"]),
           "2.2f 服务端模式保留手动配置并输出嗅探加载器不一致告警")
    finally:
        mig.migrate_mods = orig_mig_mods

    # --- 2.3 CLI subprocess conflict & vanilla rejection (NO bypass flag!) ---
    py = sys.executable
    for args_extra, expect_kw, label in [
        (["--target-version", "26.4.1-Fabric 0.20.1", "--target-mc", "26.3", "--target-loader", "fabric"],
         "目标配置冲突", "CLI 冲突 MC 版本被中止"),
        (["--target-version", "26.4.1-Fabric 0.20.1", "--target-mc", "26.4.1", "--target-loader", "neoforge"],
         "目标配置冲突", "CLI 冲突加载器被中止"),
        (["--target-version", "1.21.4-vanilla", "--target-mc", "1.21.4", "--target-loader", "fabric"],
         "纯原版", "CLI 纯原版目标被中止"),
        (["--target-version", "ConflictInst", "--target-mc", "26.4.1", "--target-loader", "fabric"],
         "冲突", "CLI 可靠证据冲突目标被中止"),
    ]:
        res = subprocess.run(
            [py, os.path.join(ROOT, "mod_migrator.py"), "--cli", "--yes", "--skip-data",
             "--src-root", src_mc, "--src-version", "我的源生电客户端",
             "--target-root", mc] + args_extra,
            capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=ROOT, timeout=60,
        )
        out = res.stdout + "\n" + res.stderr
        ok(res.returncode != 0 and expect_kw in out,
           "2.3 %s (rc=%d)" % (label, res.returncode))


def main():
    tmp = tempfile.mkdtemp(prefix="mcmm_client_bind_")
    try:
        test_instance_detection(tmp)
        test_gui_cli_and_core_target_binding(tmp)
        print("\n客户端实例识别与目标绑定回归测试全部通过: %d 项断言" % PASS)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
