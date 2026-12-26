import os
import re
import signal
import sys
import threading

from .cancellation import CancellationToken
from .core import (CHOICE_KEYS, CHOICE_LABELS, LOADERS, LOADER_LABEL,
                   default_mc_root, redact_secrets)
from .clients import (FieldStatus, TargetConfigError, detect_loader,
                      inspect_client_instance, is_server_root,
                      list_client_profiles, list_clients,
                      resolve_target_environment, resolve_version_dir,
                      sniff_server_loader)
from .migrator import RunConfig, print_summary, run_migration, write_report_file
from .versions import fetch_mc_versions


def die(msg):
    print("错误: " + redact_secrets(str(msg)))
    sys.exit(1)


def _is_stdin_tty():
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except Exception:
        return False


def _is_noninteractive(args):
    return bool(getattr(args, "yes", False) or not _is_stdin_tty())


def _safe_input(prompt=""):
    try:
        return input(prompt)
    except EOFError:
        die("检测到输入流已结束 (EOF)，非交互环境下请通过命令行参数显式指定所需选项")


def ask(prompt, default=None):
    d = " [%s]" % default if default is not None else ""
    while True:
        v = _safe_input("%s%s: " % (prompt, d)).strip().strip('"')
        if v:
            return v
        if default is not None:
            return default


def ask_yes_no(prompt, default=True):
    hint = "Y/n" if default else "y/N"
    while True:
        raw = _safe_input("%s [%s] " % (prompt, hint)).strip().lower()
        if not raw:
            return default
        if raw in ("y", "yes", "是", "好的", "确定"):
            return True
        if raw in ("n", "no", "否", "取消"):
            return False


def pick_from_list(title, items, default_index=None):
    print(title)
    for i, it in enumerate(items, 1):
        print("  [%d] %s" % (i, it))
    suffix = " (回车默认 %d)" % (default_index + 1) if default_index is not None else ""
    while True:
        raw = _safe_input("  请输入编号 1-%d%s: " % (len(items), suffix)).strip()
        if not raw and default_index is not None:
            return default_index
        if raw.isdigit() and 1 <= int(raw) <= len(items):
            return int(raw) - 1
        print("  输入无效，请重试")


def choose_loader(prompt, default=None):
    labels = [LOADER_LABEL[l] for l in LOADERS]
    d = LOADERS.index(default) if default in LOADERS else None
    return LOADERS[pick_from_list(prompt, labels, d)]


def ask_path(prompt, default):
    print("%s [%s]:" % (prompt, default), end=" ")
    raw = _safe_input().strip().strip('"')
    return raw or default


def make_cli_log():
    ansi = False
    try:
        if sys.stdout.isatty():
            if os.name == "nt":
                import ctypes
                kernel32 = ctypes.windll.kernel32
                h = kernel32.GetStdHandle(-11)
                mode = ctypes.c_uint32()
                if kernel32.GetConsoleMode(h, ctypes.byref(mode)):
                    kernel32.SetConsoleMode(h, mode.value | 0x0004)
            ansi = True
    except Exception:
        ansi = False

    def sink(msg, level="info"):
        if ansi:
            code = {"error": "31", "warn": "33"}.get(level)
            print(("\033[%sm%s\033[0m" % (code, msg)) if code else msg)
        else:
            print(msg)

    return sink


def cli_pick_mc_version():
    try:
        releases, all_ids = fetch_mc_versions()
    except Exception:
        print("无法联网加载 Mojang 版本列表，请手动输入")
        return ask("目标 MC 版本（如 1.20.1）")
    ids = releases or all_ids
    print("已从 Mojang 加载 %d 个正式版（输入 all 可查看含快照的全部版本）" % len(ids))
    for i, v in enumerate(ids[:80], 1):
        print("  [%d] %s" % (i, v))
    while True:
        raw = _safe_input("选择目标 MC 版本（编号 / 输入版本号 / all）: ").strip()
        if raw.lower() == "all":
            print("全部版本（含快照）：")
            for i, v in enumerate(all_ids, 1):
                print("  [%d] %s" % (i, v))
            continue
        if raw.isdigit() and 1 <= int(raw) <= len(ids):
            return ids[int(raw) - 1]
        if re.match(r"^\d+\.\d+", raw):
            return raw.split("-")[0]
        print("输入无效，请重试")


_APPROVAL_CAT_LABEL = {
    "fork": "Fork 模组",
    "version_mismatch": "版本不完全匹配",
    "identity_uncertain": "身份待确认",
    "compatibility_unknown": "兼容性未知",
}


def cli_approve_batch(pending_items, warning):
    print("\n" + "!" * 60)
    print("警告: " + warning)
    print("!" * 60)
    print("以下 %d 个模组需要集中批示（首轮自动迁移已完成）：" % len(pending_items))
    for i, item in enumerate(pending_items, 1):
        cat_label = _APPROVAL_CAT_LABEL.get(item.category, item.category)
        name = item.local_mod.meta.get("name") or item.local_mod.meta.get("id") or item.source_filename
        print("  [%d] [%s] %s (%s)" % (i, cat_label, name, item.source_filename))
        print("      候选: %s -> %s" % (item.identity.canonical_key, item.artifact.filename))
        print("      原因: %s" % item.reason)
    while True:
        raw = input("请输入要批量批准安装的编号（如 1,3 / all=全部批准 / 回车或 none=全部暂缓）: ").strip().lower()
        if not raw or raw in ("none", "n", "skip", "0", "暂缓"):
            return []
        if raw in ("all", "a", "yes", "y", "全部"):
            return list(pending_items)
        parts = [p.strip() for p in re.split(r"[,，\s]+", raw) if p.strip()]
        chosen = []
        valid = True
        seen_idx = set()
        for p in parts:
            if not p.isdigit():
                valid = False
                break
            idx = int(p)
            if not (1 <= idx <= len(pending_items)):
                valid = False
                break
            if idx not in seen_idx:
                seen_idx.add(idx)
                chosen.append(pending_items[idx - 1])
        if valid and chosen:
            return chosen
        print("  输入无效，请输入编号（1-%d）、all 或直接回车暂缓" % len(pending_items))


def run_cli(args):
    from .core import Logger
    log = Logger(make_cli_log())
    non_interactive = _is_noninteractive(args)
    confirm = lambda p: ask_yes_no(p, default=True)

    if args.src_root:
        mc_root = args.src_root
    elif non_interactive:
        die("非交互模式下缺少必要参数: --src-root")
    else:
        mc_root = ask_path("源目录（.minecraft 根目录 / versions 下版本隔离目录 / 服务端根目录）",
                           default_mc_root())
    if not os.path.isdir(mc_root):
        die("源目录不存在: %s" % mc_root)

    src_ver_arg = getattr(args, "src_version", None)
    vd = resolve_version_dir(mc_root) if src_ver_arg is None else None
    src_force_isolated = False
    src_profile = None
    if vd:
        mc_root, src_version = vd
        src_force_isolated = True
        src_is_server = False
        src_profile = inspect_client_instance(mc_root, src_version, force_isolated=True)
        src_loader = src_profile.loader if src_profile.loader_confirmed else None
        print("检测到版本隔离目录，自动使用客户端: %s" % src_version)
    elif is_server_root(mc_root):
        src_is_server = True
        src_version = None
        src_loader = sniff_server_loader(mc_root)
        print("检测到服务端根目录")
    else:
        src_is_server = False
        profiles = list_client_profiles(mc_root)
        if not profiles:
            die("未在 %s 下找到任何版本客户端，也未检测到服务端结构" % mc_root)
        if src_ver_arg is not None:
            src_version = src_ver_arg or None
        elif non_interactive:
            die("非交互模式下缺少必要参数: --src-version（如需非版本隔离共享根目录，请显式传入 --src-version \"\"）")
        else:
            items = [p.combo_label() for p in profiles]
            items.insert(0, "非版本隔离（共享根目录 mods/）")
            idx = pick_from_list("选择源客户端（已装加载器）:", items)
            src_version = profiles[idx - 1].display_name if idx > 0 else None
        if src_version:
            src_profile = inspect_client_instance(mc_root, src_version)
            src_loader = src_profile.loader if src_profile.loader_confirmed else None
        else:
            src_loader = None

    # Select target directory & target client version BEFORE resolving target loader / MC!
    t_force_isolated = False
    t_ver_arg = getattr(args, "target_version", None)
    if args.overwrite:
        if not src_is_server:
            die("--overwrite 仅用于服务端（源目录需含 server.properties / eula.txt）")
        t_root, t_version, t_is_server = mc_root, None, True
        print("覆盖模式：直接在源服务端目录更新 mods")
    else:
        if args.target_root:
            t_root = args.target_root
        elif non_interactive:
            die("非交互模式下缺少必要参数: --target-root")
        else:
            t_root = ask_path("目标目录（.minecraft 根目录 / versions 版本隔离目录 / 空白下载目录 / 服务端根目录）", mc_root)
        t_vd = resolve_version_dir(t_root) if t_ver_arg is None else None
        if t_vd:
            t_root, t_version = t_vd
            t_force_isolated = True
            t_is_server = False
            print("检测到目标版本隔离目录，自动使用客户端: %s" % t_version)
        elif is_server_root(t_root):
            t_is_server = True
            t_version = None
            print("检测到目标为服务端根目录")
        else:
            t_is_server = False
            if t_ver_arg is not None:
                # Explicitly specified: non-empty = named client instance; "" = non-isolated shared root
                t_version = t_ver_arg or None
                if t_version is None:
                    print("已显式选择目标非版本隔离模式（共享根目录 mods/）")
            else:
                t_profiles = list_client_profiles(t_root) if os.path.isdir(t_root) else []
                if t_profiles:
                    if non_interactive:
                        die("非交互模式下缺少必要参数: --target-version（如需非版本隔离共享根目录，请显式传入 --target-version \"\"）")
                    items = [p.combo_label() for p in t_profiles]
                    items.insert(0, "非版本隔离（共享根目录 mods/）")
                    idx = pick_from_list("选择目标客户端版本:", items)
                    t_version = t_profiles[idx - 1].display_name if idx > 0 else None
                else:
                    t_version = None
                    print("目标目录下没有发现客户端版本，将按空白目录下载模式处理（仅下载模组到 mods/）")

    if src_is_server != t_is_server:
        die("仅支持同类型迁移：服务端→服务端 或 客户端→客户端，"
            "源与目标类型不一致")

    # Inspect target client instance (if selected) and enforce unified target binding
    t_profile = None
    if t_version and not t_is_server:
        t_profile = inspect_client_instance(t_root, t_version, force_isolated=t_force_isolated)
        if t_profile.has_conflict:
            die("目标客户端实例「%s」的可靠元数据存在冲突，已阻止迁移：%s"
                % (t_version, "；".join(t_profile.conflicts)))
        if t_profile.is_vanilla:
            die("目标客户端实例「%s」已确认为纯原版 Minecraft %s（未安装模组加载器），禁止直接迁移模组。"
                "请先在启动器中安装加载器，或改用空白目录下载模式。"
                % (t_version, t_profile.mc_version or ""))

    # Resolve target loader: auto-bind if reliably confirmed; conflict with --target-loader aborts
    if t_profile and t_profile.loader_confirmed:
        if args.target_loader and args.target_loader != t_profile.loader:
            die("目标配置冲突：实例「%s」已可靠识别为 %s（来源：%s），与 --target-loader %s 不一致"
                % (t_version, t_profile.loader_display(), t_profile.loader_source,
                   LOADER_LABEL.get(args.target_loader, args.target_loader)))
        t_loader = t_profile.loader
        print("已自动读取目标加载器: %s（来源: %s）" % (t_profile.loader_display(), t_profile.loader_source))
    elif args.target_loader:
        t_loader = args.target_loader
    elif non_interactive:
        die("非交互模式下无法可靠自动识别目标加载器，缺少必要参数: --target-loader")
    else:
        default_ldr = (sniff_server_loader(t_root) if t_is_server else None) or src_loader or "fabric"
        t_loader = choose_loader("目标加载器（回车默认）:", default_ldr)

    # Resolve target MC version: auto-bind if reliably confirmed; conflict with --target-mc aborts
    if t_profile and t_profile.mc_confirmed:
        if args.target_mc:
            norm_arg_mc = args.target_mc.strip()
            if norm_arg_mc != t_profile.mc_version:
                die("目标配置冲突：实例「%s」已可靠识别为 Minecraft %s（来源：%s），与 --target-mc %s 不一致"
                    % (t_version, t_profile.mc_version, t_profile.mc_source, norm_arg_mc))
        t_mc = t_profile.mc_version
        print("已自动读取目标版本: %s（来源: %s）" % (t_mc, t_profile.mc_source))
    elif args.target_mc:
        t_mc = args.target_mc
    elif non_interactive:
        die("非交互模式下无法可靠自动识别目标 Minecraft 版本，缺少必要参数: --target-mc")
    elif args.overwrite:
        print("覆盖模式需手动选择目标 MC 版本")
        t_mc = cli_pick_mc_version()
    else:
        if t_profile and t_profile.mc_hint:
            print("未能可靠识别目标实例的 MC 版本（仅发现弱线索 %s），请手动确认：" % t_profile.mc_hint)
        t_mc = cli_pick_mc_version()

    try:
        target_env = resolve_target_environment(
            t_root, t_version,
            user_mc=t_mc, user_loader=t_loader,
            is_server=t_is_server, force_isolated=t_force_isolated,
        )
    except TargetConfigError as e:
        die(str(e))
    t_mc = target_env.mc_version
    t_loader = target_env.loader

    if args.overwrite:
        choices = {k: False for k in CHOICE_KEYS}
        print("覆盖模式：仅更新 mods，不迁移 config/saves/杂项目录等任何数据")
    elif args.migrate:
        keys = {k.strip() for k in args.migrate.split(",") if k.strip() in CHOICE_KEYS}
        choices = {k: (k in keys) for k in CHOICE_KEYS}
    elif args.skip_data:
        choices = {k: False for k in CHOICE_KEYS}
    elif args.yes:
        choices = {
            k: (False if (k == "server" and not src_is_server) or (k == "options" and src_is_server) else True)
            for k in CHOICE_KEYS
        }
    elif non_interactive:
        die("非交互模式下缺少数据迁移选项，请通过 --migrate、--skip-data 或 --yes 显式指定")
    else:
        choices = {}
        for k in CHOICE_KEYS:
            if k == "server" and not src_is_server:
                choices[k] = False
                continue
            if k == "options" and src_is_server:
                choices[k] = False
                continue
            label = CHOICE_LABELS[k]
            if k == "saves" and src_is_server:
                label = "world 存档目录（服务端）"
            if k == "optional":
                label += "（资源包/光影/服务器列表）"
            choices[k] = ask_yes_no("是否迁移 %s？" % label, default=(k != "optional"))

    cancel_token = CancellationToken()

    def _safe_confirm(prompt):
        if cancel_token.is_cancelled() or args.yes:
            return False
        try:
            ans = confirm(prompt)
        except EOFError:
            log.warn("输入流已结束 (EOF)，跳过确认询问（默认拒绝）")
            return False
        except KeyboardInterrupt:
            cancel_token.cancel("用户按下 Ctrl+C")
            return False
        return False if cancel_token.is_cancelled() else ans

    def _safe_approve_batch(pending_items, warning):
        if cancel_token.is_cancelled():
            return []
        try:
            chosen = cli_approve_batch(pending_items, warning)
        except EOFError:
            log.warn("输入流已结束 (EOF)，跳过 %d 个待审批模组（保留在未处理列表）" % len(pending_items))
            return []
        except KeyboardInterrupt:
            cancel_token.cancel("用户按下 Ctrl+C")
            return []
        return [] if cancel_token.is_cancelled() else chosen

    def on_conflicts(conflicts):
        if cancel_token.is_cancelled() or args.yes:
            return "skip"
        for item in conflicts:
            print("模组 %s：被 %s 依赖；与 %s 冲突" % (
                item.get("name") or item.get("mod"),
                "、".join(item.get("dependents", [])),
                "、".join(item.get("conflicting", []))))
        print("1) 删除模组及依赖它的模组  2) 删除冲突的模组  3) 忽略")
        while True:
            if cancel_token.is_cancelled():
                return "skip"
            try:
                raw = input("请选择 (1/2/3): ").strip()
            except EOFError:
                log.warn("输入流已结束 (EOF)，冲突处理默认选择忽略")
                return "skip"
            except KeyboardInterrupt:
                cancel_token.cancel("用户按下 Ctrl+C")
                return "skip"
            if raw in ("1", "2", "3"):
                return {"1": "delete_c", "2": "delete_conflicts", "3": "skip"}[raw]

    cfg = RunConfig(auto_yes=args.yes, skip_deps=args.skip_deps,
                    choices=choices,
                    migrate_mods=not args.no_mods,
                    use_system_proxy=not args.no_system_proxy,
                    download_threads=args.threads,
                    analysis_threads=args.analysis_threads,
                    print_failures=not args.no_failures,
                    ignore_fork=args.ignore_fork,
                    github_probe_limit=getattr(args, "github_probe_limit", 3),
                    allow_big_folders=getattr(args, "migrate_big_folders", False),
                    log=log, confirm=_safe_confirm,
                    approve_batch=(None if args.yes else _safe_approve_batch),
                    cancel_token=cancel_token)
    cfg.on_conflicts = on_conflicts
    params = {"src_root": mc_root, "src_version": src_version,
              "target_root": t_root, "target_version": t_version,
              "src_force_isolated": src_force_isolated,
              "src_is_server": src_is_server,
              "target_force_isolated": t_force_isolated,
              "target_loader": t_loader, "target_mc": t_mc,
              "stop_event": cancel_token.event,
              "cancel_token": cancel_token}

    prev_sigint = None
    installed_sigint = False
    if threading.current_thread() is threading.main_thread():
        def _handle_sigint(_signum, _frame):
            if not cancel_token.is_cancelled():
                print("\n收到中断信号 (Ctrl+C)，正在安全停止当前迁移任务……", flush=True)
                cancel_token.cancel("用户按下 Ctrl+C")
            else:
                print("\n正在完成安全收尾与临时文件清理，请稍候……", flush=True)
        try:
            prev_sigint = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, _handle_sigint)
            installed_sigint = True
        except Exception:
            installed_sigint = False

    try:
        report, same_client, src_desc, dst_desc = run_migration(params, cfg)
    except KeyboardInterrupt:
        print("\n已由用户取消。")
        sys.exit(130)
    except Exception as e:
        partial = getattr(e, "partial_report", None)
        if partial:
            p_report, p_same, p_src, p_dst = partial
            print_summary(p_report, p_same)
            try:
                f = write_report_file(p_report, p_src, p_dst)
                print("部分迁移报告已保存: %s" % f)
            except OSError as rep_err:
                print("部分迁移报告保存失败: %s" % rep_err)
        die("迁移异常中止: %s" % e)
    finally:
        if installed_sigint and prev_sigint is not None:
            try:
                signal.signal(signal.SIGINT, prev_sigint)
            except Exception:
                pass

    print_summary(report, same_client)
    try:
        f = write_report_file(report, src_desc, dst_desc)
        print("报告已保存: %s" % f)
    except OSError as e:
        print("报告保存失败: %s" % e)
    if report.get("cancelled") or cancel_token.is_cancelled():
        print("任务已由用户取消，退出码 130。")
        sys.exit(130)
