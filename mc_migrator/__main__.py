import argparse
import os
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests

from mc_migrator.core import CHOICE_KEYS, LOADERS
from mc_migrator.cli import run_cli


def parse_args():
    p = argparse.ArgumentParser(description="MCModMigrator")
    p.add_argument("--cli", action="store_true", help="使用命令行模式")
    p.add_argument("--src-root", help="源 .minecraft 根目录或服务端根目录")
    p.add_argument("--src-version", default=None,
                   help="源客户端版本名（显式传空字符串 \"\" 表示非版本隔离共享根目录）")
    p.add_argument("--target-root", help="目标 .minecraft 根目录或服务端根目录")
    p.add_argument("--target-version", default=None,
                   help="目标客户端版本名（显式传空字符串 \"\" 表示非版本隔离共享根目录）")
    p.add_argument("--target-loader", choices=LOADERS, help="目标加载器")
    p.add_argument("--target-mc", help="目标 Minecraft 版本")
    p.add_argument("--yes", action="store_true",
                   help="无人值守模式：自动确认已确认身份的受限小版本兼容候选（不自动批准 Fork/身份不明/未知兼容，默认暂缓 >5GB 大目录）")
    p.add_argument("--migrate-big-folders", action="store_true",
                   help="显式授权迁移超过 5GB 的大目录（在 --yes 或非交互模式下默认暂缓）")
    p.add_argument("--threads", type=int, default=4, help="并发下载线程数 (1-16，默认 4)")
    p.add_argument("--analysis-threads", type=int, default=8,
                   help="并发分析线程数 (1-16，默认 8)")
    p.add_argument("--github-probe-limit", type=int, default=3,
                   help="GitHub 单个 Release 最大候选 JAR 探测数 (1-20，默认 3)")
    p.add_argument("--no-system-proxy", action="store_true", help="不使用系统代理")
    p.add_argument("--no-failures", action="store_true",
                   help="不打印匹配失败清单")
    p.add_argument("--ignore-fork", action="store_true",
                   help="高置信度忽略 fork 防护直接下载")
    p.add_argument("--skip-deps", action="store_true", help="不自动安装依赖")
    p.add_argument("--skip-data", action="store_true", help="不迁移任何数据目录")
    p.add_argument("--no-mods", action="store_true", help="不迁移模组（只迁移数据）")
    p.add_argument("--migrate", help="仅迁移指定数据类别，逗号分隔: " + ",".join(CHOICE_KEYS))
    p.add_argument("--overwrite", action="store_true",
                   help="服务端覆盖模式：直接在源服务端目录更新 mods")
    return p.parse_args()


def main():
    args = parse_args()
    if args.cli:
        run_cli(args)
        return
    try:
        from mc_migrator.gui import HAVE_QT, run_gui
    except ImportError:
        HAVE_QT = False
    if HAVE_QT:
        run_gui(args)
    else:
        print("未安装 PySide6，请先执行:  pip install PySide6")
        print("或使用命令行模式:  python mod_migrator.py --cli ...")
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已由用户取消。")
        sys.exit(130)
    except requests.RequestException as e:
        print("\n网络错误: %s" % e)
        sys.exit(1)
