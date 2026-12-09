from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field

from difftrace.graph import FullLock, parse_full_lock, reachable_stopping_at
from difftrace.traverse import find_affected_packages

logger = logging.getLogger(__name__)


@dataclass
class LockScopeVerdict:
    """Outcome of diffing one uv.lock against its base revision.

    Either the change falls back to the full matrix (``fall_back``) or it maps
    to a specific set of workspace members (``affected_members``).
    """

    fall_back: bool = False
    affected_members: set[str] = field(default_factory=set)
    changed_packages: set[str] = field(default_factory=set)


def _manifest_or_toplevel_differs(base: FullLock, current: FullLock) -> bool:
    """True if a change lands somewhere a package-graph walk can't map.

    The workspace members list, the manifest dependency-groups, and the
    top-level requires-python / resolution-markers all shape resolution
    globally, so any change to them forces the full matrix. Members are
    compared as sets and resolution-markers order-insensitively so a reorder
    alone doesn't trigger a needless rebuild.
    """
    return (
        base.members != current.members
        or base.dependency_groups != current.dependency_groups
        or base.requires_python != current.requires_python
        or sorted(base.resolution_markers) != sorted(current.resolution_markers)
    )


def _changed_packages(base: FullLock, current: FullLock) -> set[str]:
    """Package names whose fingerprint was added, removed, or changed."""
    changed: set[str] = set()
    for name in set(base.fingerprints) | set(current.fingerprints):
        if base.fingerprints.get(name) != current.fingerprints.get(name):
            changed.add(name)
    return changed


def _merge_edges(a: dict[str, set[str]], b: dict[str, set[str]]) -> dict[str, set[str]]:
    """Union two adjacency maps.

    A changed package may be added on one side and removed on the other, so
    walking the union of the base and current graphs is what lets a single
    reverse-walk reach members through both. The union over-approximates
    (never misses a dependent), which is the safe direction.
    """
    merged: dict[str, set[str]] = defaultdict(set)
    for src, dsts in a.items():
        merged[src] |= dsts
    for src, dsts in b.items():
        merged[src] |= dsts
    return merged


def analyze_lock_scope(
    base_text: str | None,
    current_text: str,
    *,
    include_dev: bool = True,
    include_optional: bool = True,
) -> LockScopeVerdict:
    """Diff a uv.lock against its base revision and map the change to members.

    The verdict falls back to the full matrix when the change can't be mapped
    safely — an unreadable base, a manifest or top-level change, or a changed
    tooling dependency that no member reaches — and otherwise names the members
    reached by the changed packages.
    """
    if base_text is None:
        # No base to diff against (newly added lock, or an unresolvable ref).
        return LockScopeVerdict(fall_back=True)

    try:
        base = parse_full_lock(
            base_text, include_dev=include_dev, include_optional=include_optional
        )
        current = parse_full_lock(
            current_text, include_dev=include_dev, include_optional=include_optional
        )
    except ValueError:
        logger.warning("Could not parse a uv.lock revision for diffing; rebuilding all")
        return LockScopeVerdict(fall_back=True)

    if _manifest_or_toplevel_differs(base, current):
        return LockScopeVerdict(fall_back=True)

    changed = _changed_packages(base, current)
    if not changed:
        # A no-op lock change (e.g. only the top-level revision counter moved).
        return LockScopeVerdict()

    members = current.members  # equal to base.members past the manifest check
    forward = _merge_edges(base.forward, current.forward)
    reverse = _merge_edges(base.reverse, current.reverse)

    # Packages some member depends on, transitively (find_affected_packages is
    # a generic BFS — walking forward edges from the members yields their whole
    # dependency universe). A changed package outside this set is manifest-only
    # tooling (pytest, dvc, coverage, …) that every package's build runs, so
    # scoping it would under-build — fall back to the full matrix.
    member_reachable = find_affected_packages(members, forward)
    if changed - member_reachable:
        return LockScopeVerdict(fall_back=True, changed_packages=changed)

    # A root package (a root [project] or virtual root, source ".") is never
    # reported, so a change only it reaches would map to nothing. Its own
    # dependencies, e.g. pytest in the root's dev group, are the tooling every
    # package's CI runs: fall back. Walking stops at other members, so a root
    # that merely depends on members doesn't swallow their dependencies.
    # The root's [manifest] dependency groups / requirements (a root without
    # a [project] table) are the same kind of root-only tooling. So is a
    # change to a root's own entry: dropping pytest from its dev group while a
    # member still uses pytest changes only the root's fingerprint.
    roots = base.root_members | current.root_members
    root_reqs = (base.root_requirements | current.root_requirements) - members
    if roots or root_reqs:
        root_only = (
            roots
            | root_reqs
            | reachable_stopping_at(roots | root_reqs, forward, members - roots)
        )
        if changed & root_only:
            return LockScopeVerdict(fall_back=True, changed_packages=changed)

    reached = find_affected_packages(changed, reverse)
    return LockScopeVerdict(
        affected_members=reached & members,
        changed_packages=changed,
    )
