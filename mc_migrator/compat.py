from dataclasses import dataclass
import re
import zipfile
from typing import Iterable, Optional

from .graph import version_satisfies, version_satisfies_state
from .query_models import CompatStatus

_RELEASE_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?$")
_PRE_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?-pre\d*$", re.IGNORECASE)
_RC_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?-rc\d*$", re.IGNORECASE)
_SNAP_RE = re.compile(r"^(?:\d{2}w\d{2}[a-z]+|\d+\.\d+(?:\.\d+)?-snapshot-\d+)$", re.IGNORECASE)

# Known breaking patch boundaries within a (major, minor) line.
# Used ONLY as conservative inference when neither platform nor JAR declares explicit compatibility.
_BREAKING_PATCH_BOUNDARIES: dict[tuple[int, int], tuple[int, ...]] = {
    (1, 16): (2,),
    (1, 18): (2,),
    (1, 19): (1, 3, 4),
    (1, 20): (2, 3, 5),
    (1, 21): (2, 4, 5, 6, 9, 11),
}

_LOADER_ALIASES = {
    "fabric": "fabric",
    "quilt": "quilt",
    "forge": "forge",
    "forge-legacy": "forge",
    "neoforge": "neoforge",
}

_LOADER_WORDS = (
    ("neoforge", re.compile(r"(?:^|[^a-z0-9])neoforge(?:d)?(?:$|[^a-z0-9])", re.IGNORECASE)),
    ("quilt", re.compile(r"(?:^|[^a-z0-9])quilt(?:$|[^a-z0-9])", re.IGNORECASE)),
    ("fabric", re.compile(r"(?:^|[^a-z0-9])fabric(?:$|[^a-z0-9])", re.IGNORECASE)),
    ("forge", re.compile(r"(?:^|[^a-z0-9])forge(?:$|[^a-z0-9])", re.IGNORECASE)),
)


@dataclass(frozen=True)
class McVersion:
    raw: str
    kind: str  # "release" | "pre" | "rc" | "snapshot" | "unknown"
    major: int = 0
    minor: int = 0
    patch: int = 0


def parse_mc_version(ver: str) -> McVersion:
    s = (ver or "").strip()
    if not s:
        return McVersion(raw="", kind="unknown")
    m = _RELEASE_RE.match(s)
    if m:
        return McVersion(raw=s, kind="release",
                         major=int(m.group(1)), minor=int(m.group(2)),
                         patch=int(m.group(3) or 0))
    if _PRE_RE.match(s):
        m2 = _PRE_RE.match(s)
        return McVersion(raw=s, kind="pre",
                         major=int(m2.group(1)), minor=int(m2.group(2)),
                         patch=int(m2.group(3) or 0))
    if _RC_RE.match(s):
        m2 = _RC_RE.match(s)
        return McVersion(raw=s, kind="rc",
                         major=int(m2.group(1)), minor=int(m2.group(2)),
                         patch=int(m2.group(3) or 0))
    if _SNAP_RE.match(s):
        return McVersion(raw=s, kind="snapshot")
    return McVersion(raw=s, kind="unknown")


def _same_compat_bucket(major: int, minor: int, cand_patch: int, target_patch: int) -> bool:
    """Conservative patch-level compatibility inference: older patch -> newer patch only."""
    if cand_patch >= target_patch:
        return False
    boundaries = _BREAKING_PATCH_BOUNDARIES.get((major, minor))
    if boundaries is not None:
        for b in boundaries:
            if cand_patch < b <= target_patch:
                return False
        return True
    # Unknown/future lines (e.g. 26.4 -> 26.4.1): only allow immediate next patch (delta == 1)
    return (target_patch - cand_patch) <= 1


def normalize_loader(loader: Optional[str]) -> str:
    if not loader:
        return ""
    return _LOADER_ALIASES.get(str(loader).strip().lower(), str(loader).strip().lower())


def extract_loaders_from_filename(filename: str) -> set[str]:
    name = (filename or "").strip()
    if not name:
        return set()
    found = set()
    for ldr, pat in _LOADER_WORDS:
        if pat.search(name):
            found.add(ldr)
    # "neoforge" contains "forge" substring; regex handles boundaries, but guard anyway
    if "neoforge" in found and "forge" in found:
        if not re.search(r"(?:^|[^a-z0-9])forge(?:$|[^a-z0-9])", name.lower().replace("neoforge", "")):
            found.discard("forge")
    return found


def loader_compat(declared_loaders: Iterable[str], target_loader: Optional[str]) -> tuple[CompatStatus, str]:
    target = normalize_loader(target_loader)
    if not target:
        return CompatStatus.COMPATIBLE_EXACT, ""
    norm = {normalize_loader(x) for x in (declared_loaders or []) if normalize_loader(x)}
    if not norm:
        return CompatStatus.COMPATIBILITY_UNKNOWN, "缺少加载器声明"
    if target in norm:
        return CompatStatus.COMPATIBLE_EXACT, ""
    if target == "quilt" and "fabric" in norm:
        return (CompatStatus.COMPATIBLE_RELAXED,
                "目标加载器为 Quilt，候选为 Fabric 版本（受限兼容，需确认）")
    return (CompatStatus.INCOMPATIBLE,
            "加载器不兼容（候选支持 %s，目标需要 %s）" % (",".join(sorted(norm)), target))


def _jar_mc_constraints_check(jar_mc_ranges: Iterable[str], target_mc: str) -> tuple[Optional[object], str]:
    """
    Evaluate JAR internal `depends.minecraft` constraints using 3-state semantics (VER-07b).
    Returns:
      (False, note)     -> explicitly rejects target_mc (VETO!)
      ("unknown", note) -> unparseable / malformed constraint expression (UNKNOWN!)
      (True, note)      -> explicitly constrains and satisfies target_mc (non-wildcard)
      (None, "")        -> no meaningful constraint (absent or '*')
    """
    ranges = [str(r).strip() for r in (jar_mc_ranges or []) if str(r).strip()]
    if not ranges:
        return None, ""
    non_wild = [r for r in ranges if r != "*"]
    saw_unknown = []
    for rng in ranges:
        st = version_satisfies_state(target_mc, rng)
        if st is False:
            return False, "JAR 内部声明 minecraft %s 不兼容目标版本 %s" % (rng, target_mc)
        if st is None:
            saw_unknown.append(rng)
    if saw_unknown:
        return "unknown", "JAR 内部声明了无法解析的 minecraft 版本约束: %s" % ",".join(saw_unknown)
    if non_wild:
        return True, "JAR 内部声明 minecraft %s 满足 %s" % (",".join(non_wild), target_mc)
    return None, ""


def mc_version_compat(declared_versions: Iterable[str], target_mc: str,
                      jar_mc_ranges: Optional[Iterable[str]] = None) -> tuple[CompatStatus, str]:
    target_mc = (target_mc or "").strip()
    if not target_mc:
        return CompatStatus.COMPATIBILITY_UNKNOWN, "未指定目标 Minecraft 版本"

    # 1. JAR internal constraint has veto power if explicitly incompatible,
    # and unparseable JAR constraints MUST NOT be silently treated as compatible (VER-07b).
    jar_ok, jar_note = _jar_mc_constraints_check(jar_mc_ranges or (), target_mc)
    if jar_ok is False:
        return CompatStatus.INCOMPATIBLE, jar_note
    if jar_ok == "unknown":
        return CompatStatus.COMPATIBILITY_UNKNOWN, jar_note

    declared = [str(v).strip() for v in (declared_versions or []) if str(v).strip()]

    # 2. Exact match on platform-declared versions (never overridden by conservative boundary table)
    if target_mc in declared:
        return CompatStatus.COMPATIBLE_EXACT, "明确支持 %s" % target_mc

    # 3. No platform version list (e.g. GitHub release): rely on JAR explicit constraint if present
    if not declared:
        if jar_ok is True:
            # Check if any constraint explicitly names target_mc (exact or narrow bound)
            non_wild = [str(r).strip() for r in (jar_mc_ranges or []) if str(r).strip() not in ("", "*")]
            if any(r in (target_mc, "=" + target_mc, "==" + target_mc, "[" + target_mc + "]")
                   for r in non_wild):
                return CompatStatus.COMPATIBLE_EXACT, jar_note
            return CompatStatus.COMPATIBLE_RELAXED, jar_note
        return CompatStatus.COMPATIBILITY_UNKNOWN, "缺少明确的 Minecraft 版本兼容声明"

    # 4. Conservative patch-level compatibility inference (release versions only)
    t_ver = parse_mc_version(target_mc)
    if t_ver.kind != "release":
        # Snapshots, pre-releases, RCs require exact match
        return CompatStatus.INCOMPATIBLE, "目标版本 %s（%s）无精确匹配版本" % (target_mc, t_ver.kind)

    best_relaxed = None
    for g in declared:
        c_ver = parse_mc_version(g)
        if c_ver.kind != "release":
            continue
        if (c_ver.major, c_ver.minor) != (t_ver.major, t_ver.minor):
            continue
        if _same_compat_bucket(t_ver.major, t_ver.minor, c_ver.patch, t_ver.patch):
            if best_relaxed is None or c_ver.patch > best_relaxed.patch:
                best_relaxed = c_ver

    if best_relaxed is not None:
        return (CompatStatus.COMPATIBLE_RELAXED,
                "未明确支持 %s，存在同系列补丁版本 %s（受限兼容，需确认）" % (target_mc, best_relaxed.raw))

    # 5. If platform metadata did not list target_mc, even if JAR has wide range,
    # platform explicitly scoped this release to other MC versions -> INCOMPATIBLE
    return (CompatStatus.INCOMPATIBLE,
            "发行版本仅声明支持 %s，不适配 %s" % (",".join(declared[:5]), target_mc))


def combine_compat(mc_status: CompatStatus, loader_status: CompatStatus) -> CompatStatus:
    order = (
        CompatStatus.INCOMPATIBLE,
        CompatStatus.COMPATIBILITY_UNKNOWN,
        CompatStatus.COMPATIBLE_RELAXED,
        CompatStatus.COMPATIBLE_EXACT,
    )
    for st in order:
        if mc_status == st or loader_status == st:
            return st
    return CompatStatus.COMPATIBILITY_UNKNOWN


def ver_compatible_conservative(game: str, target: str) -> bool:
    """Drop-in conservative replacement for legacy `ver_compatible(game, target)`."""
    st, _ = mc_version_compat([game], target)
    return st in (CompatStatus.COMPATIBLE_EXACT, CompatStatus.COMPATIBLE_RELAXED)


def verify_jar_compatibility(jar_path: str, target_mc: str, target_loader: Optional[str],
                             *, declared_versions: Optional[Iterable[str]] = None,
                             declared_loaders: Optional[Iterable[str]] = None,
                             parse_jar=None) -> tuple[CompatStatus, str, Optional[dict]]:
    """Inspect a downloaded candidate JAR in a temp workspace to verify true compatibility."""
    try:
        with zipfile.ZipFile(jar_path) as z:
            names = z.namelist()
        if any(n.lower().endswith(".java") for n in names) \
                and not any(n.lower().endswith(".class") for n in names):
            return CompatStatus.INCOMPATIBLE, "候选文件仅包含源码（无 .class 文件）", None
    except Exception as e:
        return CompatStatus.INCOMPATIBLE, "候选文件不是有效的 JAR/ZIP: %s" % e, None

    if parse_jar is None:
        from .mod_parser import parse_mod_jar
        parse_jar = parse_mod_jar

    from .mod_parser import select_loader_meta
    jar_meta = parse_jar(jar_path)
    if not jar_meta:
        return CompatStatus.INCOMPATIBLE, "无法解析候选 JAR 的模组元数据", None

    # VER-07: pick the loader-specific manifest for target_loader (not blindly fabric.mod.json)
    effective_meta = select_loader_meta(jar_meta, target_loader) if target_loader else jar_meta

    jar_kinds = effective_meta.get("kinds") or ([effective_meta["kind"]] if effective_meta.get("kind") else [])
    l_status, l_note = loader_compat(jar_kinds, target_loader)
    if l_status == CompatStatus.INCOMPATIBLE:
        if declared_loaders:
            return (CompatStatus.INCOMPATIBLE,
                    "JAR 内部加载器（%s）与目标/平台声明不一致（目标 %s）"
                    % (",".join(jar_kinds), target_loader), effective_meta)
        return CompatStatus.INCOMPATIBLE, l_note, effective_meta

    jar_mc_ranges = [rng for mid, rng in (effective_meta.get("deps") or []) if mid == "minecraft"]
    m_status, m_note = mc_version_compat(declared_versions or (), target_mc, jar_mc_ranges=jar_mc_ranges)

    final_status = combine_compat(m_status, l_status)
    notes = [n for n in (l_note, m_note) if n]
    return final_status, "；".join(notes), effective_meta
