import hashlib
import io
import json
import os
import re
import zipfile
from collections import Counter

WRAPPER_SUFFIX = re.compile(r"(?:^|[_-])wrapper$", re.IGNORECASE)
_JAR_VERSION_SUFFIX = re.compile(r"(?:[-_](?:mc)?\d[\w.+\-]*)+$")
_META_INF_PREFIX = "meta-inf/"


def parse_mods_toml(text):
    entries = []
    cur = None
    section = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^\[\[(.+?)\]\]$", line)
        if m:
            section = m.group(1)
            cur = {}
            entries.append((section, cur))
            continue
        m = re.match(r"^\[(.+?)\]$", line)
        if m:
            section = m.group(1)
            cur = None
            continue
        if cur is None or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        if k in ("modId", "displayName", "version", "library", "authors",
                 "mandatory", "versionRange"):
            cur[k] = v.strip().strip('"').strip("'")
    return entries


def _loads_tolerant(text):
    return json.loads(text, strict=False)


def _extract_authors(data):
    if not isinstance(data, dict):
        return []
    authors = data.get("authors")
    out = []
    if isinstance(authors, str):
        out = [authors]
    elif isinstance(authors, list):
        for a in authors:
            if isinstance(a, str):
                out.append(a)
            elif isinstance(a, dict):
                nm = a.get("name")
                if nm:
                    out.append(str(nm))
    return [str(x).strip() for x in out if str(x).strip()]


def _extract_contact(data):
    contact = {}
    if not isinstance(data, dict):
        return contact
    raw_contact = data.get("contact")
    if not isinstance(raw_contact, dict):
        return contact
    for k in ("sources", "issues", "homepage"):
        v = raw_contact.get(k)
        if isinstance(v, list):
            vals = [str(x).strip() for x in v if isinstance(x, (str, int, float)) and str(x).strip()]
        elif isinstance(v, (str, int, float)):
            s = str(v).strip()
            vals = [s] if s else []
        else:
            vals = []
        if vals:
            contact[k] = vals[0]
    return contact


def _rel_value(val):
    if isinstance(val, dict):
        return val.get("version") or "*"
    if isinstance(val, list):
        return " || ".join(str(x) for x in val if x is not None and str(x).strip())
    return val


def _extract_relations(data):
    deps, conflicts = [], []
    if not isinstance(data, dict):
        return deps, conflicts
    for key, out in (("depends", deps), ("conflicts", conflicts), ("breaks", conflicts)):
        rel = data.get(key)
        if isinstance(rel, dict):
            for mid, val in rel.items():
                if mid is None or not str(mid).strip():
                    continue
                out.append((str(mid), str(_rel_value(val) or "*")))
    return deps, conflicts


def _detect_all_kinds(names, primary_kind):
    kinds = []
    if primary_kind:
        kinds.append(primary_kind)
    checks = (
        ("fabric.mod.json", "fabric"),
        ("quilt.mod.json", "quilt"),
        ("META-INF/neoforge.mods.toml", "neoforge"),
        ("META-INF/mods.toml", "forge"),
        ("mcmod.info", "forge-legacy"),
    )
    for fname, kind in checks:
        if fname in names and kind not in kinds:
            kinds.append(kind)
    return kinds


def _parse_single_manifest(z, names, kind):
    if kind == "fabric" and "fabric.mod.json" in names:
        try:
            data = _loads_tolerant(z.read("fabric.mod.json"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        mid = str(data.get("id") or "").strip()
        if not mid:
            return None
        deps, conflicts = _extract_relations(data)
        raw_name = data.get("name")
        name_str = str(raw_name).strip() if isinstance(raw_name, (str, int, float)) and str(raw_name).strip() else mid
        raw_ver = data.get("version")
        ver_str = str(raw_ver).strip() if isinstance(raw_ver, (str, int, float)) else ""
        return {"id": mid,
                "name": name_str,
                "version": ver_str,
                "kind": "fabric",
                "library": False,
                "entrypoints": bool(data.get("entrypoints")),
                "authors": _extract_authors(data),
                "contact": _extract_contact(data),
                "deps": deps, "conflicts": conflicts}

    if kind == "quilt" and "quilt.mod.json" in names:
        try:
            data = _loads_tolerant(z.read("quilt.mod.json"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        mid = str(data.get("id") or "").strip()
        if not mid:
            return None
        deps, conflicts = _extract_relations(data)
        raw_name = data.get("name")
        name_str = str(raw_name).strip() if isinstance(raw_name, (str, int, float)) and str(raw_name).strip() else mid
        raw_ver = data.get("version")
        ver_str = str(raw_ver).strip() if isinstance(raw_ver, (str, int, float)) else ""
        return {"id": mid,
                "name": name_str,
                "version": ver_str,
                "kind": "quilt",
                "library": False,
                "entrypoints": bool(data.get("entrypoints")),
                "authors": _extract_authors(data),
                "contact": _extract_contact(data),
                "deps": deps, "conflicts": conflicts}

    if kind in ("neoforge", "forge"):
        toml_name = "META-INF/neoforge.mods.toml" if kind == "neoforge" else "META-INF/mods.toml"
        if toml_name not in names:
            return None
        try:
            toml_entries = parse_mods_toml(z.read(toml_name).decode("utf-8", "replace"))
        except Exception:
            return None
        for section, e in toml_entries:
            if section != "mods" or not e.get("modId"):
                continue
            authors = [a.strip() for a in str(e.get("authors") or "").split(",") if a.strip()]
            deps = [(d.get("modId"), d.get("versionRange") or "*")
                    for s2, d in toml_entries
                    if s2.startswith("dependencies.") and d.get("modId")
                    and d.get("mandatory", "true").lower() != "false"]
            return {"id": e["modId"],
                    "name": e.get("displayName") or e["modId"],
                    "version": e.get("version") or "",
                    "kind": kind,
                    "library": (e.get("library") or "").lower() == "true",
                    "entrypoints": False,
                    "authors": authors,
                    "contact": {},
                    "deps": deps, "conflicts": []}
        return None

    if kind == "forge-legacy" and "mcmod.info" in names:
        try:
            data = _loads_tolerant(z.read("mcmod.info").decode("utf-8", "replace"))
            if isinstance(data, list):
                rows = data
            elif isinstance(data, dict):
                rows = data.get("modlist") or data.get("modList") or []
            else:
                rows = []
            if not isinstance(rows, list):
                rows = []
            for e in rows:
                if not isinstance(e, dict) or not e.get("modid"):
                    continue
                al = e.get("authorList")
                al_list = al if isinstance(al, list) else ([al] if isinstance(al, str) else [])
                authors = [str(x).strip() for x in al_list if x is not None and str(x).strip()]
                req = e.get("requiredMods")
                req_list = req if isinstance(req, list) else []
                deps = [(str(x), "*") for x in req_list if x is not None and str(x).strip()]
                conf = e.get("conflicts")
                conf_list = conf if isinstance(conf, list) else []
                conflicts = [(str(x), "*") for x in conf_list if x is not None and str(x).strip()]
                return {"id": str(e["modid"]).strip(),
                        "name": str(e.get("name") or e["modid"]).strip(),
                        "version": str(e.get("version") or "").strip(),
                        "kind": "forge-legacy",
                        "library": False,
                        "entrypoints": False,
                        "authors": authors,
                        "contact": {},
                        "deps": deps, "conflicts": conflicts}
        except (ValueError, TypeError, KeyError, AttributeError):
            pass
    return None


def select_loader_meta(meta, preferred_loader=None):
    """Select the manifest metadata matching `preferred_loader` from a multi-loader JAR."""
    if not meta or not isinstance(meta, dict):
        return meta
    by_loader = meta.get("by_loader")
    if not by_loader or not preferred_loader:
        return meta
    ldr = str(preferred_loader).strip().lower()
    if ldr == "forge-legacy":
        ldr = "forge"
    chosen = by_loader.get(ldr)
    if chosen is None and ldr == "forge":
        chosen = by_loader.get("forge-legacy")
    if chosen is None and ldr == "quilt":
        # Quilt can run Fabric manifests if no quilt.mod.json is present
        chosen = by_loader.get("fabric")
    if chosen is None:
        return meta
    merged = dict(chosen)
    merged["kinds"] = list(meta.get("kinds") or [chosen.get("kind")])
    merged["by_loader"] = by_loader
    if "nested" in meta:
        merged["nested"] = meta["nested"]
    if "wrapper" in meta:
        merged["wrapper"] = meta["wrapper"]
    return merged


def _parse_from_zip(z, preferred_loader=None):
    names = set(z.namelist())
    order = ("fabric", "quilt", "neoforge", "forge", "forge-legacy")
    by_loader = {}
    for k in order:
        parsed = _parse_single_manifest(z, names, k)
        if parsed is not None:
            by_loader[k] = parsed
    if not by_loader:
        return None

    kinds = list(by_loader.keys())
    primary_kind = kinds[0]
    base = dict(by_loader[primary_kind])
    base["kinds"] = kinds
    if len(by_loader) > 1:
        base["by_loader"] = by_loader
    if preferred_loader:
        base_with_map = dict(base)
        base_with_map["by_loader"] = by_loader
        selected = select_loader_meta(base_with_map, preferred_loader)
        if len(by_loader) <= 1:
            selected.pop("by_loader", None)
        return selected
    return base


def _jar_stem(name):
    base = os.path.basename(name)
    if base.lower().endswith(".jar"):
        base = base[:-4]
    return _JAR_VERSION_SUFFIX.sub("", base).lower()


def _stem_groups(nested):
    groups = []
    for m in nested:
        s = _jar_stem(m.get("nested_path") or "")
        for g in groups:
            if len(os.path.commonprefix([g[0], s])) >= 6:
                g[1].append(m)
                break
        else:
            groups.append([s, [m]])
    return groups


def _similar_nested_count(nested):
    return max((len(g[1]) for g in _stem_groups(nested)), default=0)


def _representative_nested(nested):
    if not nested:
        return None
    return max(_stem_groups(nested), key=lambda g: len(g[1]))[1][0]


def _collect_nested_metas(z):
    out = []
    for n in sorted(z.namelist()):
        if not n.lower().startswith(_META_INF_PREFIX):
            continue
        if not n.lower().endswith(".jar"):
            continue
        try:
            info = z.getinfo(n)
            if info.file_size > 64 * 1024 * 1024:
                continue
            raw = z.read(n)
            inner = zipfile.ZipFile(io.BytesIO(raw))
            m = _parse_from_zip(inner)
        except Exception:
            continue
        if not m:
            continue
        m["nested_path"] = n
        m["sha1"] = hashlib.sha1(raw).hexdigest()
        out.append(m)
    return out


def _dedup_nested(nested):
    seen, out = set(), []
    for m in nested:
        key = (m.get("id"), m.get("name"))
        if key in seen:
            continue
        seen.add(key)
        out.append(m)
    return out


_KNOWN_MANIFEST_FILES = (
    "fabric.mod.json",
    "quilt.mod.json",
    "META-INF/neoforge.mods.toml",
    "META-INF/mods.toml",
    "mcmod.info",
)


def parse_mod_jar_detailed(path, preferred_loader=None):
    """Parse a mod JAR and return `(meta, error_code, detail)` preserving diagnostic cause (FI-01).

    error_code values when meta is None:
      - "permission_denied": OS refused read permission
      - "corrupt_zip": not a valid ZIP / truncated archive
      - "io_error": other OSError reading file
      - "no_manifest": valid JAR/ZIP without any recognized mod manifest
      - "invalid_manifest": manifest file present but malformed or missing required `id`
      - "parse_error": unexpected internal parser exception
    """
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            meta = _parse_from_zip(z, preferred_loader=preferred_loader)
            nested = _collect_nested_metas(z)
            if meta is None:
                if nested:
                    return nested[0], None, None
                has_manifest = any(mf in names for mf in _KNOWN_MANIFEST_FILES)
                if has_manifest:
                    return None, "invalid_manifest", "模组元数据格式无效或缺少必要字段 (id)"
                return None, "no_manifest", "jar 中未发现受支持的模组元数据（可能不是模组或为纯库文件）"
            if nested:
                meta["nested"] = _dedup_nested(nested)
            meta["wrapper"] = (not meta.get("entrypoints")) and _similar_nested_count(nested) >= 2
            if meta["wrapper"]:
                rep = _representative_nested(nested)
                meta["nested"] = [rep] if rep else []
            return meta, None, None
    except PermissionError as e:
        return None, "permission_denied", "无权限读取该 jar: %s" % e
    except zipfile.BadZipFile as e:
        return None, "corrupt_zip", "jar 文件损坏或不是有效的 ZIP 归档: %s" % e
    except OSError as e:
        return None, "io_error", "读取 jar 文件失败: %s" % e
    except Exception as e:
        return None, "parse_error", "解析 jar 元数据时发生内部异常: %s: %s" % (type(e).__name__, e)


def parse_mod_jar(path, preferred_loader=None):
    meta, _code, _detail = parse_mod_jar_detailed(path, preferred_loader=preferred_loader)
    return meta


def is_wrapper_meta(meta):
    return bool(meta and meta.get("wrapper"))


def wrapper_base_id(meta):
    mid = meta.get("id") or ""
    m = WRAPPER_SUFFIX.search(mid)
    return mid[:m.start()] if m else mid


def sha1_of(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()
