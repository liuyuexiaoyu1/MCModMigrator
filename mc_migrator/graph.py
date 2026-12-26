import re

DEFAULT_DEPS = {"minecraft", "java", "fabricloader", "fabric", "quilt_loader",
                "quilted_fabric_api", "forge", "neoforge", "fml", "javafml"}


class ModGraph:
    def __init__(self):
        self.mods = {}
        self.dep_reqs = {}
        self.conf_reqs = {}
        self.dependents = {}
        self.conflicting = {}

    def add_mod(self, mod_id, name, version, file_path, project_id, deps, conflicts):
        mod_id = (mod_id or "").strip()
        if not mod_id:
            return
        self.mods[mod_id] = {"name": name or mod_id, "version": version or "",
                             "file": file_path, "project_id": project_id}
        for dep_id, rng in deps or []:
            dep_id = (dep_id or "").strip()
            if not dep_id or dep_id in DEFAULT_DEPS:
                continue
            self.dep_reqs.setdefault(mod_id, {}).setdefault(dep_id, set()).add(rng or "*")
            self.dependents.setdefault(dep_id, set()).add(mod_id)
        for conf_id, rng in conflicts or []:
            conf_id = (conf_id or "").strip()
            if not conf_id or conf_id in DEFAULT_DEPS:
                continue
            self.conf_reqs.setdefault(mod_id, {}).setdefault(conf_id, set()).add(rng or "*")
            self.conflicting.setdefault(conf_id, set()).add(mod_id)

    def requirements_for(self, mod_id):
        ranges = set()
        for reqs in self.dep_reqs.values():
            if mod_id in reqs:
                ranges |= reqs[mod_id]
        return sorted(ranges)

    def mismatches(self):
        out = []
        for a, reqs in self.dep_reqs.items():
            for b, ranges in reqs.items():
                bv = self.mods.get(b, {}).get("version")
                if bv and not any(version_satisfies(bv, r) for r in ranges):
                    out.append((a, b, sorted(ranges), bv))
        return out

    def conflict_report(self):
        merged = {}
        for a, reqs in self.conf_reqs.items():
            for b, ranges in reqs.items():
                if b not in self.mods:
                    continue
                bv = self.mods[b].get("version")
                if not bv or not any(version_satisfies(bv, r) for r in ranges):
                    continue
                item = merged.setdefault(b, {"mod": b,
                                             "name": self.mods[b].get("name") or b,
                                             "file": self.mods[b].get("file"),
                                             "dependents": set(self.dependents.get(b, ())),
                                             "conflicting": set()})
                item["conflicting"].add(a)
        out = []
        for mid in sorted(merged):
            item = merged[mid]
            item["dependents"] = sorted(item["dependents"])
            item["conflicting"] = sorted(item["conflicting"])
            out.append(item)
        return out

    def remove(self, mod_id):
        info = self.mods.pop(mod_id, None)
        self.dep_reqs.pop(mod_id, None)
        self.conf_reqs.pop(mod_id, None)
        self.dependents.pop(mod_id, None)
        self.conflicting.pop(mod_id, None)
        for reqs in self.dep_reqs.values():
            reqs.pop(mod_id, None)
        for reqs in self.conf_reqs.values():
            reqs.pop(mod_id, None)
        for s in self.dependents.values():
            s.discard(mod_id)
        for s in self.conflicting.values():
            s.discard(mod_id)
        return info

    def summary(self):
        return (len(self.mods),
                sum(len(v) for v in self.dep_reqs.values()),
                len(self.conflict_report()))


PRERELEASE_RANK = {"alpha": 1, "beta": 2, "rc": 3}


_MAVEN_RANGE_RE = re.compile(r"[\[\(][^\]\)]*[\]\)]")


def _check_maven_interval_state(version, token):
    """Return True (compatible), False (incompatible), or None (unparseable/unknown)."""
    if len(token) < 2:
        return None
    left, right = token[0], token[-1]
    body = token[1:-1].strip()
    if "," not in body:
        if not body:
            return False
        if left == "[" and right == "]":
            return _version_cmp_state(version, "==" + body)
        return False
    lo, hi = [x.strip() for x in body.split(",", 1)]
    if not lo and not hi:
        return False
    res_lo = True
    res_hi = True
    if lo:
        op_lo = ">=" if left == "[" else ">"
        res_lo = _version_cmp_state(version, op_lo + lo)
        if res_lo is False:
            return False
    if hi:
        op_hi = "<=" if right == "]" else "<"
        res_hi = _version_cmp_state(version, op_hi + hi)
        if res_hi is False:
            return False
    if res_lo is None or res_hi is None:
        return None
    return True


def _check_maven_interval(version, token):
    return _check_maven_interval_state(version, token) is True


def version_satisfies_state(version, constraint):
    """
    Three-state version constraint evaluation (VER-07b):
      True  -> Compatible
      False -> Incompatible
      None  -> Unknown (malformed / unparseable constraint or version)
    """
    constraint = (constraint or "").strip()
    if not constraint or constraint == "*":
        return True
    if not _vkey(version):
        return None
    parts = [p for p in re.split(r"\|\|", constraint) if p.strip()]
    if len(parts) > 1:
        branch_states = [version_satisfies_state(version, p) for p in parts]
        if any(s is True for s in branch_states):
            return True
        if any(s is None for s in branch_states):
            return None
        return False

    # Maven / Forge bracketed version range(s), e.g. "[1.0,2.0)", "[1.0]", "[1.0,2.0),[3.0,4.0)"
    if constraint[0] in "[(" and constraint[-1] in "])":
        tokens = _MAVEN_RANGE_RE.findall(constraint)
        stripped = _MAVEN_RANGE_RE.sub("", constraint).replace(",", "").strip()
        if tokens and not stripped:
            states = [_check_maven_interval_state(version, tok) for tok in tokens]
            if any(s is True for s in states):
                return True
            if any(s is None for s in states):
                return None
            return False
        # Unmatched or malformed bracket range (e.g. "[1.0,2.0)[bad")
        return None
    if constraint[0] in "[(" or constraint[-1] in "])":
        return None

    checks = []
    for c in re.split(r"[,\s]+", constraint):
        if not c:
            continue
        if c.startswith("~") or c.startswith("^"):
            expanded = _expand_tilde_caret(c)
            if expanded is None:
                return None
            checks.extend(expanded)
        else:
            checks.append(c)
    if not checks:
        return False
    saw_unknown = False
    for c in checks:
        st = _version_cmp_state(version, c)
        if st is False:
            return False
        if st is None:
            saw_unknown = True
    return None if saw_unknown else True


def version_satisfies(version, constraint):
    return version_satisfies_state(version, constraint) is True


def _expand_tilde_caret(c):
    op, body = c[0], c[1:]
    nums = _vkey(body)
    if not nums:
        return None
    body_has_dash = body.endswith("-")
    body_core = body[:-1] if body_has_dash else body
    lo = body_core
    if op == "~":
        if len(nums) >= 2:
            hi = "%d.%d.0-" % (nums[0], nums[1] + 1)
        elif len(nums) == 1:
            hi = "%d.0.0-" % (nums[0] + 1)
        else:
            return None
        if not body_has_dash and "-" not in body_core and nums:
            lo = ".".join(str(x) for x in (nums + [0, 0, 0])[:3])
        return [">=" + lo + ("-" if body_has_dash else ""), "<" + hi]
    hi = "%d.0.0-" % (nums[0] + 1)
    return [">=" + lo + ("-" if body_has_dash else ""), "<" + hi]


def _vkey(version):
    core = str(version or "").partition("+")[0].partition("-")[0]
    return [int(x) for x in re.findall(r"\d+", core)]


def _pre_parts(version):
    pre = str(version or "").partition("+")[0].partition("-")[2]
    if not pre:
        return None
    return re.split(r"[.\-_]+", pre)


def _part_key(part):
    if part.isdigit():
        return (1, int(part))
    return (2, part)


def _vcmp(a, b, b_low_pre=False):
    na, nb = _vkey(a), _vkey(b)
    n = max(len(na), len(nb))
    na += [0] * (n - len(na))
    nb += [0] * (n - len(nb))
    if na != nb:
        return (na > nb) - (na < nb)
    if b_low_pre:
        return 1
    pa, pb = _pre_parts(a), _pre_parts(b)
    if pa is None and pb is None:
        return 0
    if pa is None:
        return 1
    if pb is None:
        return -1
    for x, y in zip(pa, pb):
        cx, cy = _part_key(x), _part_key(y)
        if cx != cy:
            return (cx > cy) - (cx < cy)
    return (len(pa) > len(pb)) - (len(pa) < len(pb))


def _is_wildcard_version(c):
    core = c.partition("+")[0].partition("-")[0]
    segs = [s for s in core.split(".") if s != ""]
    return any(s in ("x", "X", "*") for s in segs)


def _version_cmp_state(version, c):
    c = c.strip()
    if not c:
        return False
    head, tail = c[:1], c[-1:]
    if head in "[(" or tail in "])":
        if head in "[(" and tail in "])":
            return _check_maven_interval_state(version, c)
        return None
    m = re.match(r"^(>=|<=|!=|==|=|>|<)?\s*(.+)$", c)
    if not m:
        return None
    op = m.group(1) or "=="
    body = m.group(2).strip()
    if op == "=":
        op = "=="
    if not body:
        return None
    if body == "*":
        return True
    low_pre = False
    if body.endswith("-"):
        body = body[:-1]
        low_pre = True
    if not body:
        return None
    if op in ("==", "!=") and _is_wildcard_version(body):
        core = body.partition("+")[0].partition("-")[0]
        prefix = []
        for seg in core.split("."):
            if seg in ("x", "X", "*"):
                break
            if not seg.isdigit():
                return None
            prefix.append(int(seg))
        if not prefix:
            return True if op == "==" else False
        a = _vkey(version)
        matched = len(a) >= len(prefix) and a[:len(prefix)] == prefix
        return matched if op == "==" else (not matched)
    # Require valid numeric version core (e.g. "1.20.1", "26.4-pre1"); reject garbage like "invalid_expr"
    core = body.partition("+")[0].partition("-")[0]
    if not core or not re.match(r"^\d+(?:\.\d+)*$", core):
        return None
    cmpv = _vcmp(version, body, low_pre)
    return {"==": cmpv == 0, "!=": cmpv != 0, ">": cmpv > 0, ">=": cmpv >= 0,
            "<": cmpv < 0, "<=": cmpv <= 0}[op]


def _version_cmp(version, c):
    return _version_cmp_state(version, c) is True
