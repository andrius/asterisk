"""Pure logic for the Alpine sync resolver (plans/003-alpine-apk-images.md section 7).

Turns the live Cloudsmith APKINDEX picture into the set of ``os: alpine``
os_matrix members the build matrix should carry. No network, no file I/O, no
clock: the caller (scripts/alpine-sync.py) fetches the indexes and writes the
YAML; this module only parses index bytes and maps facts.

Responsibilities:
  - parse_apkindex: APKINDEX.tar.gz bytes -> flat package records.
  - resolve_pkgver: our version label -> the exact published pkgver (identity,
    the cert 4-component rule, the git newest-snapshot rule).
  - resolve_alpine_members: the whole mapping, including the desired-subpackage
    intersection, arch resolution, the at-most-one-member-per-(line,tree) dedup
    and one-numbered-tree-per-line invariants (a line is built only on the
    newest Alpine release that carries it, with alpine_role "stable"), and the
    drift report.

The tree/pin/repo URL are NOT emitted here - the generator derives them from
the Alpine version (``lib.template_generator.alpine_tree``). A member carries
only resolved facts: distribution, alpine_tree, alpine_role, apk_version,
apk_packages, architectures.
"""
from __future__ import annotations

import io
import re
import tarfile
from typing import Dict, List, Optional, Tuple

try:
    from .tag_lifecycle import line_key
except ImportError:  # imported flat (scripts insert lib/ on sys.path)
    from tag_lifecycle import line_key

# Runtime-functional subpackages we want on every image, in install order. The
# published superset is larger (dbg/dev/doc/alsa/openrc/sounds-*); we take the
# intersection with what each line actually ships (cert omits ldap/pgsql/...,
# the git snapshot omits opus). sample-config is installed unconditionally by
# the Dockerfile, so it is not listed here.
#
# tds (cdr_tds/cel_tds -> MSSQL via FreeTDS) is intentionally NOT requested:
# niche, and apk-tools cannot reliably select asterisk-tds at a pinned version
# (the "asterisk-tds-22.9.0-r0: breaks world[...]" selection bug). Postgres
# (pgsql) and ODBC (odbc) CDR backends remain. The sibling repo stops building
# asterisk-tds in kind.
DESIRED_SUBPACKAGES = [
    "opus", "srtp", "curl", "speex", "fax",
    "odbc", "ldap", "pgsql", "prometheus", "mobile",
]

# Cloudsmith arch segment -> our matrix arch name -> docker platform.
ARCH_MAP = {
    "x86_64": "amd64",
    "aarch64": "arm64",
    "armv7": "armv7",
    "armhf": "armhf",
}
# Inverse of ARCH_MAP: our matrix arch name -> Cloudsmith arch segment. Used by
# the pre-build availability gate (scripts/check-alpine-apk-availability.py) to
# pick which per-arch APKINDEX to fetch for a matrix leg.
MATRIX_TO_CLOUD = {v: k for k, v in ARCH_MAP.items()}
ARCH_ORDER = ["amd64", "arm64", "armv7", "armhf"]

# The arch segments we probe on every tree (32-bit indexes may be empty).
CANDIDATE_ARCHES = ["x86_64", "aarch64", "armv7", "armhf"]

_CERT_RE = re.compile(r"^(\d+)\.(\d+)-cert(\d+)$")
_RN_RE = re.compile(r"-r\d+$")
# Matrix labels spell pre-releases '24.0.0-rc2'; apk versions cannot carry '-',
# so the sibling publishes them as '24.0.0_rc2' (apk orders _rc below GA).
_LABEL_PRE_RE = re.compile(r"-(alpha|beta|rc)(\d*)$")
_APK_PRE_RE = re.compile(r"_(alpha|beta|pre|rc)(\d*)$")
_APK_PRE_RANK = {"alpha": 0, "beta": 1, "pre": 2, "rc": 3}
_APK_GA_RANK = 4


def _is_git(label: str) -> bool:
    return label == "git" or label.startswith("git")


def _major(label: str) -> int:
    """Leading major version; git sorts highest."""
    if _is_git(label):
        return 99
    m = re.match(r"^(\d+)", label)
    return int(m.group(1)) if m else 0


def _strip_rn(pkgver: str) -> str:
    """Drop the apk pkgrel: 22.10.1-r0 -> 22.10.1."""
    return _RN_RE.sub("", pkgver)


def parse_apkindex(tar_gz_bytes: bytes) -> List[Dict[str, str]]:
    """Parse APKINDEX.tar.gz bytes into flat package records.

    Each record is ``{"name": P, "version": V, "arch": A}``. Records are
    blank-line separated inside the ``APKINDEX`` member of the tarball.
    """
    with tarfile.open(fileobj=io.BytesIO(tar_gz_bytes), mode="r:gz") as tar:
        member = tar.extractfile("APKINDEX")
        if member is None:
            return []
        text = member.read().decode("utf-8", errors="replace")

    records: List[Dict[str, str]] = []
    cur: Dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            if cur.get("name"):
                records.append({
                    "name": cur.get("name", ""),
                    "version": cur.get("version", ""),
                    "arch": cur.get("arch", ""),
                })
            cur = {}
            continue
        key, _, val = line.partition(":")
        if key == "P":
            cur["name"] = val
        elif key == "V":
            cur["version"] = val
        elif key == "A":
            cur["arch"] = val
    if cur.get("name"):
        records.append({
            "name": cur.get("name", ""),
            "version": cur.get("version", ""),
            "arch": cur.get("arch", ""),
        })
    return records


def install_names(apk_packages):
    """The exact apk install list the Alpine Dockerfile pins to ``apk_version``.

    ``asterisk`` (main) and ``asterisk-sample-config`` are always installed;
    each short subpackage name (e.g. ``"tds"``) becomes ``asterisk-tds``. This
    mirrors templates/dockerfile/alpine-apk.dockerfile.j2 and is shared with the
    pre-build availability gate so the two can never drift.
    """
    return ["asterisk", "asterisk-sample-config"] + [
        f"asterisk-{p}" for p in (apk_packages or [])
    ]


def missing_pinned_packages(records, apk_version, names):
    """Return the subset of ``names`` whose exact ``apk_version`` is absent.

    A package is "present for this arch" iff some record in ``records`` (the
    parsed APKINDEX for ONE arch) has ``version == apk_version``. Used by the
    pre-build availability gate to decide whether a matrix arch can be built
    now or must be skipped until the sibling finishes publishing that pkgver's
    full arch+subpackage set (see andrius/asterisk-alpine#39).

    Pure: no I/O. ``records`` comes from :func:`parse_apkindex`.
    """
    present = {r["name"] for r in records if r["version"] == apk_version}
    return [n for n in names if n not in present]


def tree_to_distribution(tree: str) -> str:
    """Cloudsmith tree segment -> matrix distribution token (v3.24 -> 3.24)."""
    return tree[1:] if re.match(r"^v\d", tree) else tree


def distribution_to_tree(distribution: str) -> str:
    """Inverse of tree_to_distribution; mirrors template_generator.alpine_tree."""
    return distribution if distribution == "edge" else f"v{distribution}"


def _pkgver_sort_key(pkgver: str) -> Tuple:
    """Sort key over the numeric components of a stripped pkgver."""
    base = _strip_rn(pkgver)
    nums = re.findall(r"\d+", base)
    return tuple(int(n) for n in nums)


def _pkgver_full_sort_key(pkgver: str) -> Tuple:
    """Sort key over numeric components INCLUDING the ``-rN`` pkgrel revision.

    Unlike :func:`_pkgver_sort_key` (which strips ``-rN``), this distinguishes
    ``1.6.2.24-r0`` from ``1.6.2.24-r1`` so a revision bump resolves to the
    newest rebuild rather than a stale earlier pkgrel.
    """
    m = _RN_RE.search(pkgver)
    rev = int(m.group(0)[2:]) if m else 0
    base = _strip_rn(pkgver)
    return tuple(int(n) for n in re.findall(r"\d+", base)) + (rev,)


def _release_sort_key(pkgver: str) -> Tuple:
    """Like :func:`_pkgver_sort_key`, but a pre-release sorts below its GA.

    ``24.0.0_rc2`` -> (24, 0, 0, rc, 2) and ``24.0.0`` -> (24, 0, 0, GA, 0), so
    GA wins although the plain numeric key would rank the rc higher (its
    ``2`` reads as a fourth component). Used where an RC and its GA compete
    for the same line; ``_git`` snapshots never do (they are their own line).
    """
    base = _strip_rn(pkgver)
    pre = _APK_PRE_RE.search(base)
    if pre:
        base = base[:pre.start()]
        stage = (_APK_PRE_RANK[pre.group(1)], int(pre.group(2) or 0))
    else:
        stage = (_APK_GA_RANK, 0)
    return tuple(int(n) for n in re.findall(r"\d+", base)) + stage


def resolve_pkgver(label: str, pkgvers) -> Optional[str]:
    """Map our matrix label to the exact published pkgver present in ``pkgvers``.

    Rules:
      - git   -> the newest ``*_git*`` snapshot.
      - cert  -> ``NN.M-certK`` maps to the 4-component ``NN.M.0.K``.
      - pre   -> ``24.0.0-rc2`` maps to the apk spelling ``24.0.0_rc2``.
      - else  -> identity on the version part (``-rN`` stripped).
    Returns the full pkgver (with ``-rN``) or None if not published.
    """
    pkgvers = set(pkgvers)
    if _is_git(label):
        snaps = [v for v in pkgvers if "_git" in v]
        return max(snaps, key=_pkgver_sort_key) if snaps else None

    cert = _CERT_RE.match(label)
    if cert:
        target = f"{cert.group(1)}.{cert.group(2)}.0.{cert.group(3)}"
    else:
        target = _LABEL_PRE_RE.sub(r"_\1\2", label)
    matches = [v for v in pkgvers if _strip_rn(v) == target]
    if not matches:
        return None
    # Pick the highest pkgrel revision (-rN). The sibling re-publishes bug-fix
    # rebuilds as -r1, -r2, ... and a stale -r0 can ship a subpackage set the
    # newer revision dropped (e.g. asterisk-tds on legacy 1.6.2.24). Selecting
    # by max() is also deterministic; the old first-match walked a set whose
    # order varied across processes (PYTHONHASHSEED), so the same index could
    # resolve to -r0 or -r1 depending on the run.
    return max(matches, key=_pkgver_full_sort_key)


def _line_token(label: str) -> str:
    """Dedup bucket per Asterisk line; git is its own bucket."""
    return "git" if _is_git(label) else line_key(label)


def _numbered_rank(member: Dict) -> Tuple:
    """Competition rank for a line's numbered-tree member: newest Asterisk
    release first, then the newest Alpine release (minor as a number)."""
    return (_release_sort_key(member["apk_version"]),
            _pkgver_sort_key(member["alpine_tree"]))


def resolve_alpine_members(*, versions, indexes,
                           desired_subpackages=None, drift_major_floor=0):
    """Resolve the ``os: alpine`` members from the live index picture.

    Args:
      versions: ``[{"version": label, "active": bool}, ...]`` - every matrix
        entry that could carry an Alpine member (active or deprecated-surviving).
      indexes: ``{tree: {cloud_arch: [records]}}`` - parsed APKINDEX per probed
        (tree, arch). A tree/arch that 404'd or was empty is absent or ``[]``.
      desired_subpackages: override for DESIRED_SUBPACKAGES (tests).
      drift_major_floor: only report drift for active lines whose major version
        is >= this (0 = all). Suppresses ancient legacy (1.x-15.x) that Alpine
        never carries, keeping the report actionable. Does NOT gate which
        members are built - that is purely index-driven (decision #2).

    Returns ``(members_by_version, drift)``:
      members_by_version: ``{label: [member_dict, ...]}`` - one member on the
        newest numbered Alpine tree that carries the line (role "stable"), plus
        one on edge when published there.
      drift: ``{"no_apk": [active labels with no member, floor-filtered]}``.
    """
    desired = list(DESIRED_SUBPACKAGES if desired_subpackages is None
                   else desired_subpackages)

    # A tree is live only if some arch published >=1 asterisk package.
    live_trees = [
        tree for tree, per_arch in indexes.items()
        if any(any(r["name"] == "asterisk" for r in recs)
               for recs in per_arch.values())
    ]

    # Per (tree, arch): the asterisk main pkgvers and, per pkgver, the set of
    # available subpackage short names.
    main_by_tree: Dict[str, Dict[str, set]] = {}
    subs_by_tree: Dict[str, Dict[str, Dict[str, set]]] = {}
    for tree in live_trees:
        main_by_tree[tree] = {}
        subs_by_tree[tree] = {}
        for arch, recs in indexes[tree].items():
            mains = {r["version"] for r in recs if r["name"] == "asterisk"}
            main_by_tree[tree][arch] = mains
            per_pkgver: Dict[str, set] = {}
            for r in recs:
                if r["name"].startswith("asterisk-"):
                    per_pkgver.setdefault(r["version"], set()).add(r["name"][len("asterisk-"):])
            subs_by_tree[tree][arch] = per_pkgver

    # Build candidate members: one per (label, tree) where the pkgver is live.
    candidates: List[Tuple[str, Dict]] = []  # (label, member)
    for entry in versions:
        label = entry["version"]
        for tree in live_trees:
            if _is_git(label) and tree != "edge":
                continue  # the git snapshot is edge-only
            union = set().union(*main_by_tree[tree].values()) if main_by_tree[tree] else set()
            pkgver = resolve_pkgver(label, union)
            if not pkgver:
                continue
            arches_cloud = [a for a, mains in main_by_tree[tree].items() if pkgver in mains]
            if not arches_cloud:
                continue
            # subpackages available on EVERY target arch (multi-arch build safety)
            avail = None
            for a in arches_cloud:
                have = subs_by_tree[tree][a].get(pkgver, set())
                avail = have if avail is None else (avail & have)
            avail = avail or set()
            packages = [p for p in desired if p in avail]
            arches = sorted(
                {ARCH_MAP[a] for a in arches_cloud if a in ARCH_MAP},
                key=ARCH_ORDER.index,
            )
            member = {
                "os": "alpine",
                "distribution": tree_to_distribution(tree),
                "alpine_tree": tree,
                "alpine_role": "edge" if tree == "edge" else "stable",
                "apk_version": pkgver,
                "apk_packages": packages,
                "architectures": arches,
            }
            candidates.append((label, member))

    # Invariant: at most one member per (line, tree) - the newest pkgver wins,
    # else two builds race the <line>-alpine[-av] tag (plan 003 section 6).
    # A GA release outranks its own release candidates.
    best: Dict[Tuple[str, str], Tuple[str, Dict]] = {}
    for label, member in candidates:
        key = (_line_token(label), member["alpine_tree"])
        incumbent = best.get(key)
        if incumbent is None or _release_sort_key(member["apk_version"]) > \
                _release_sort_key(incumbent[1]["apk_version"]):
            best[key] = (label, member)

    # Invariant: a line is built on the newest Alpine release that carries it,
    # and on no older one - among the numbered trees one member per line
    # survives (the newest Asterisk release first, then the newest Alpine), so
    # a surviving numbered tree always means role "stable". Edge members are
    # exempt: one per line from the dedup above.
    numbered: Dict[str, Tuple[str, Dict]] = {}  # line -> (label, member)
    for (line, tree), (label, member) in best.items():
        if tree == "edge":
            continue
        incumbent = numbered.get(line)
        if incumbent is None or _numbered_rank(member) > _numbered_rank(incumbent[1]):
            numbered[line] = (label, member)

    members_by_version: Dict[str, List[Dict]] = {}
    kept_labels = set()
    for label, member in best.values():
        if member["alpine_tree"] == "edge" or \
                numbered[_line_token(label)][1] == member:
            members_by_version.setdefault(label, []).append(member)
            kept_labels.add(label)
    # Deterministic order: stable numbered tree before edge, then dist.
    _role_rank = {"stable": 0, "edge": 1}
    for label in members_by_version:
        members_by_version[label].sort(
            key=lambda m: (_role_rank.get(m["alpine_role"], 9), m["distribution"]))

    drift = {
        "no_apk": [e["version"] for e in versions
                   if e.get("active") and e["version"] not in kept_labels
                   and _major(e["version"]) >= drift_major_floor],
    }
    return members_by_version, drift
