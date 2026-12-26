import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import mc_migrator.modrinth as _mr
from mc_migrator.compat import verify_jar_compatibility
from mc_migrator.mod_parser import parse_mod_jar
from mc_migrator.query_models import CompatStatus

CASES = [
    ("BiliXWhite/litematica-printer", "https://github.com/BiliXWhite/litematica-printer", "26.2", "fabric"),
    ("MoRanpcy/quickshulker", "https://github.com/MoRanpcy/quickshulker", "26.2", "neoforge"),
    ("liuyuexiaoyu1/Carpet-Igny-Addition",
     "https://github.com/liuyuexiaoyu1/Carpet-Igny-Addition", "1.20.1", "fabric"),
]

tmp = tempfile.mkdtemp(prefix="gh_repos_")
cdir = os.path.join(tmp, "cmp")
os.makedirs(cdir, exist_ok=True)
failed = 0
try:
    for repo, url, mc, loader in CASES:
        meta = {"id": "probe", "name": "probe", "contact": {"sources": url}}
        try:
            res = _mr.resolve_via_github(meta, mc, None, cdir, loader=loader)
        except Exception as e:
            print("  ✗ %s @%s (%s) 异常: %s" % (repo, mc, loader, e))
            failed += 1
            continue
        if res:
            _r, fname, why, dest = res
            size = os.path.getsize(dest) if os.path.exists(dest) else 0
            st, note, _cm = verify_jar_compatibility(
                dest, mc, loader, declared_versions=[mc], parse_jar=parse_mod_jar)
            if st not in (CompatStatus.COMPATIBLE_EXACT, CompatStatus.COMPATIBLE_RELAXED):
                print("  ✗ %s @%s (%s) 兼容性复检未通过 (%s: %s) -> %s"
                      % (repo, mc, loader, st.value, note, fname))
                failed += 1
                continue
            print("  ✓ %s @%s (%s) -> %s (%d KB) [%s]\n      %s"
                  % (repo, mc, loader, fname, size // 1024, st.value, why))
        else:
            print("  ✗ %s @%s (%s) 未能通过 GitHub 兜底解析" % (repo, mc, loader))
            failed += 1
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print("真实仓库 GitHub 兜底测试失败 %d 项" % failed)
sys.exit(1 if failed else 0)
