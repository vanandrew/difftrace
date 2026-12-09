from __future__ import annotations

import json
import logging
import os
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

SUPPORTED_LOCK_VERSIONS = {1}


@dataclass
class WorkspacePackage:
    name: str
    source_path: str
    dependencies: list[str] = field(default_factory=list)
    optional_dependencies: dict[str, list[str]] = field(default_factory=dict)
    dev_dependencies: dict[str, list[str]] = field(default_factory=dict)
    # False for a local path dependency that isn't a workspace member (e.g.
    # ``util = { path = "../../libs/util" }``). Such a package is tracked so a
    # change to its files reaches the members that use it, but it is never
    # reported itself: it has no place in a per-member CI matrix.
    is_member: bool = True
    # A non-member path dependency can be locked more than once under one name
    # with different sources (one per platform marker). The first lands in
    # ``source_path``, the rest here; a change under any of them counts.
    extra_source_paths: list[str] = field(default_factory=list)


@dataclass
class DependencyGraph:
    packages: dict[str, WorkspacePackage] = field(default_factory=dict)
    forward: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    reverse: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    # Graph nodes the workspace root itself requires: its dependency groups
    # and requirements from [manifest] (present when the root has no
    # [project] table, so there is no root package to hang them on).
    root_requirements: set[str] = field(default_factory=set)

    def reportable(self) -> set[str]:
        """Names that can appear in difftrace's output.

        Excludes non-member path dependencies and any package rooted at the
        workspace root itself (``.``), such as a virtual workspace root.
        """
        return {
            name
            for name, pkg in self.packages.items()
            if pkg.is_member and pkg.source_path != "."
        }

    def root_only_nodes(self) -> set[str]:
        """Nodes the workspace root needs other than through a reportable member.

        These serve the root (typically shared dev tooling) rather than any
        one package, so a change to one of them affects every package.
        """
        reportable = self.reportable()
        roots = {
            n for n, p in self.packages.items() if p.is_member and n not in reportable
        }
        # A reportable member the root requires (directly, or through a
        # third-party tool) is not a starting point: what it depends on is
        # scoped to it, not root-only.
        root_reqs = self.root_requirements - reportable
        return reachable_stopping_at(roots | root_reqs, self.forward, reportable) | (
            root_reqs
        )


@dataclass
class Workspace:
    lock_path: Path
    workspace_root: Path
    graph: DependencyGraph
    # The lock path as given, in the workspace root and with its last
    # component unresolved: when it is a symlink, this is the link itself,
    # whose change (a retarget) git reports under this name, not the target's.
    # None means ``workspace_root / "uv.lock"``.
    link_path: Path | None = None


def _extract_dep_names(deps: list[dict], nodes: set[str]) -> list[str]:
    """Extract dependency names that are nodes of the workspace graph."""
    result = []
    for dep in deps:
        name = dep.get("name", "")
        if name in nodes:
            result.append(name)
    return result


def _get_source_path(source: dict) -> str | None:
    """Extract the local path from a package source entry.

    ``path`` is a local wheel or sdist file; the others are directories.
    """
    for key in ("editable", "directory", "virtual", "path"):
        if key in source:
            return source[key]
    return None


def reachable_stopping_at(
    start: set[str], forward: dict[str, set[str]], stop: set[str]
) -> set[str]:
    """Nodes reachable from ``start`` (exclusive) without entering ``stop``."""
    seen: set[str] = set()
    queue = list(start)
    while queue:
        node = queue.pop()
        for dep in forward.get(node, set()):
            if dep in seen or dep in stop:
                continue
            seen.add(dep)
            queue.append(dep)
    return seen


def _local_reach(
    start: set[str], edges: dict[str, set[str]], nodes: set[str]
) -> set[str]:
    """Nodes in ``start``, or reached from it through non-node packages only.

    The walk stops at each node it finds, so it yields a node's direct local
    dependencies with any third-party packages between them collapsed.
    """
    found: set[str] = set()
    seen: set[str] = set()
    stack = list(start)
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        if name in nodes:
            found.add(name)
        else:
            stack.extend(edges.get(name, ()))
    return found


def _optional_index(packages: list[dict]) -> dict[str, dict[str, list[dict]]]:
    """Package name → extra → dependency entries, over every lock entry."""
    index: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for pkg_data in packages:
        name = pkg_data.get("name")
        if not name:
            continue
        for extra, deps in (pkg_data.get("optional-dependencies") or {}).items():
            index[name][extra].extend(deps)
    return index


def _expand_entries(
    entries: list[dict], optional: dict[str, dict[str, list[dict]]]
) -> set[str]:
    """Names required by dependency entries, extras included.

    ``{ name = "a", extra = ["x"] }`` installs ``a`` *and* everything in a's
    ``x`` extra, so those are dependencies of the dependent too, whether or
    not optional dependencies are otherwise part of the graph.
    """
    names: set[str] = set()
    seen_extras: set[tuple[str, str]] = set()
    stack = list(entries)
    while stack:
        dep = stack.pop()
        name = dep.get("name") if isinstance(dep, dict) else None
        if not name:
            continue
        names.add(name)
        for extra in dep.get("extra") or []:
            if (name, extra) not in seen_extras:
                seen_extras.add((name, extra))
                stack.extend(optional.get(name, {}).get(extra, []))
    return names


def _dependency_names(
    pkg_data: dict,
    optional: dict[str, dict[str, list[dict]]],
    *,
    include_optional: bool,
    include_dev: bool,
) -> set[str]:
    """Every name a package depends on, with requested extras expanded."""
    entries: list[dict] = list(pkg_data.get("dependencies") or [])
    if include_optional:
        for group in (pkg_data.get("optional-dependencies") or {}).values():
            entries.extend(group)
    if include_dev:
        for group in (pkg_data.get("dev-dependencies") or {}).values():
            entries.extend(group)
    return _expand_entries(entries, optional)


def _manifest_root_entries(manifest: dict) -> list[dict]:
    """Dependency entries the workspace root declares in [manifest]."""
    entries: list[dict] = list(manifest.get("requirements") or [])
    for group in (manifest.get("dependency-groups") or {}).values():
        entries.extend(group)
    return [e for e in entries if isinstance(e, dict)]


def parse_lock_file(
    lock_path: Path,
    *,
    include_dev: bool = True,
    include_optional: bool = True,
) -> DependencyGraph:
    """Parse a uv.lock file and build the workspace dependency graph.

    Args:
        lock_path: Path to the uv.lock file.
        include_dev: Whether to include dev dependencies in the graph.
        include_optional: Whether to include optional dependencies in the graph.

    Returns:
        A DependencyGraph with forward and reverse edges for workspace packages.

    Raises:
        FileNotFoundError: If the lock file doesn't exist.
        ValueError: If the lock file has no [manifest] section (not a workspace).
    """
    try:
        data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{lock_path} is not valid TOML: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ValueError(f"{lock_path} is not valid UTF-8: {exc}") from exc
    except FileNotFoundError:
        raise
    except (PermissionError, OSError) as exc:
        raise RuntimeError(f"Cannot read {lock_path}: {exc}") from exc

    lock_version = data.get("version")
    if lock_version not in SUPPORTED_LOCK_VERSIONS:
        logger.warning(
            "uv.lock version %s is not recognized (supported: %s). "
            "Results may be unreliable.",
            lock_version,
            SUPPORTED_LOCK_VERSIONS,
        )

    manifest = data.get("manifest")
    if manifest is None:
        raise ValueError(
            f"{lock_path} has no [manifest] section — is this a uv workspace?"
        )

    raw_members = manifest.get("members", [])
    if not isinstance(raw_members, list):
        member_type = type(raw_members).__name__
        raise ValueError(
            f"{lock_path} [manifest] members must be a list, got {member_type}"
        )
    members = set(raw_members)
    if len(raw_members) != len(members):
        logger.warning(
            "Duplicate members in %s: %s",
            lock_path,
            [m for m in raw_members if raw_members.count(m) > 1],
        )
    if not members:
        raise ValueError(f"{lock_path} has no workspace members in [manifest]")

    graph = DependencyGraph()

    # Graph nodes: every workspace member, plus every other package with a local
    # source (a path dependency). Registry, git and URL packages are left out;
    # their changes show up in uv.lock, not in the diff's file list.
    all_packages: list[dict] = data.get("package", [])
    entries: list[tuple[dict, str]] = []
    for pkg_data in all_packages:
        name = pkg_data.get("name", "")
        source_path = _get_source_path(pkg_data.get("source", {}))
        if name in members:
            if source_path is None:
                logger.warning(
                    "Package %r has no recognized source path — skipping", name
                )
                continue
        elif source_path is None or source_path.rstrip("/") in ("", "."):
            continue
        entries.append((pkg_data, source_path.rstrip("/")))
    nodes = {pkg_data["name"] for pkg_data, _ in entries}
    optional_index = _optional_index(all_packages)
    # Edges over every locked package, so a path that runs through a
    # third-party package (app → requests → a local urllib3) is not lost when
    # the graph is narrowed to local nodes below.
    edges: dict[str, set[str]] = defaultdict(set)
    for pkg_data in all_packages:
        name = pkg_data.get("name")
        if name:
            edges[name] |= _dependency_names(
                pkg_data,
                optional_index,
                include_optional=include_optional,
                include_dev=include_dev,
            )

    for pkg_data, source_path in entries:
        name = pkg_data["name"]
        existing = graph.packages.get(name)
        if existing is not None:
            # A second lock entry for the same path dependency (marker-split
            # sources): keep its directory too.
            if source_path not in (existing.source_path, *existing.extra_source_paths):
                existing.extra_source_paths.append(source_path)
            continue
        raw_deps = pkg_data.get("dependencies", [])
        deps = _extract_dep_names(raw_deps, nodes)

        optional_deps: dict[str, list[str]] = {}
        for group_name, group_deps in pkg_data.get("optional-dependencies", {}).items():
            filtered = _extract_dep_names(group_deps, nodes)
            if filtered:
                optional_deps[group_name] = filtered

        dev_deps: dict[str, list[str]] = {}
        for group_name, group_deps in pkg_data.get("dev-dependencies", {}).items():
            filtered = _extract_dep_names(group_deps, nodes)
            if filtered:
                dev_deps[group_name] = filtered

        package = WorkspacePackage(
            name=name,
            source_path=source_path,
            dependencies=deps,
            optional_dependencies=optional_deps,
            dev_dependencies=dev_deps,
            is_member=name in members,
        )
        graph.packages[name] = package

    # Forward edges come from the raw entries so that extras a dependent asks
    # for (``a[x]``) count even under --no-optional. Non-local packages are
    # collapsed: a node depends on every node it reaches through them.
    for name in nodes:
        for dep in _local_reach(edges[name], edges, nodes):
            if dep != name:
                graph.forward[name].add(dep)
    graph.root_requirements = _local_reach(
        _expand_entries(_manifest_root_entries(manifest), optional_index),
        edges,
        nodes,
    )

    # Build reverse edges from forward
    for name, deps in graph.forward.items():
        for dep in deps:
            graph.reverse[dep].add(name)

    logger.debug(
        "Parsed %d workspace members and %d path dependencies from %s",
        sum(p.is_member for p in graph.packages.values()),
        sum(not p.is_member for p in graph.packages.values()),
        lock_path,
    )
    return graph


@dataclass
class FullLock:
    """Whole-lock view of a uv.lock, used for lock-diffing.

    Unlike the member-only DependencyGraph, this keeps every locked package as
    a graph node — third-party packages (numpy, torch, prefect, …) included —
    so a changed dependency can be reverse-walked to the workspace members that
    transitively depend on it. It also carries the manifest and top-level
    fields that gate the conservative fall-back to a full rebuild.
    """

    members: set[str] = field(default_factory=set)
    # Members whose source is the workspace root itself (``.``), e.g. a root
    # ``[project]`` or virtual root. Their dependencies (typically the shared
    # dev tooling in the root's dependency groups) serve every package's CI.
    root_members: set[str] = field(default_factory=set)
    # Names the root requires through [manifest] (its dependency groups and
    # requirements, when the root has no [project] table), extras expanded.
    root_requirements: set[str] = field(default_factory=set)
    # Package name → the set of fingerprints of every lock entry under that name.
    # A name can appear more than once (e.g. one entry per resolution marker, so
    # ipython 9.10.1 for python < 3.12 and 9.12.0 for >= 3.12 sit side by side).
    # Keying by name alone would let the entries overwrite each other and hide a
    # change to any but the last, so each name holds the whole set and a diff to
    # any single entry flips it.
    fingerprints: dict[str, frozenset[tuple]] = field(default_factory=dict)
    forward: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    reverse: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    dependency_groups: dict = field(default_factory=dict)
    requires_python: str | None = None
    resolution_markers: list[str] = field(default_factory=list)


def _package_fingerprint(pkg_data: dict) -> tuple:
    """Identity of a locked package: version, source, artifact hashes, and
    dependency entries.

    Two entries with the same fingerprint resolve to the same code with the
    same requirements, so a diff that leaves every fingerprint unchanged means
    there is nothing to rebuild. Dependencies are included because an override
    can change what a package pulls in without changing its version.
    """
    source = pkg_data.get("source", {})
    sdist = pkg_data.get("sdist")
    sdist_hash = sdist.get("hash") if isinstance(sdist, dict) else None
    wheels = pkg_data.get("wheels", [])
    if isinstance(wheels, list):
        wheel_hashes = tuple(
            sorted(w.get("hash", "") for w in wheels if isinstance(w, dict))
        )
    else:
        wheel_hashes = ()
    deps = {
        "dependencies": pkg_data.get("dependencies") or [],
        "optional-dependencies": pkg_data.get("optional-dependencies") or {},
        "dev-dependencies": pkg_data.get("dev-dependencies") or {},
    }
    return (
        pkg_data.get("version"),
        json.dumps(source, sort_keys=True),
        sdist_hash,
        wheel_hashes,
        _canonical_json(deps),
    )


def _canonical_json(value: object) -> str:
    """JSON with dict keys sorted and lists of entries sorted, for comparison."""

    def norm(v: object) -> object:
        if isinstance(v, dict):
            return {k: norm(v[k]) for k in sorted(v)}
        if isinstance(v, list):
            return sorted((norm(x) for x in v), key=lambda x: json.dumps(x))
        return v

    return json.dumps(norm(value), sort_keys=True)


def parse_full_lock(
    text: str,
    *,
    include_dev: bool = True,
    include_optional: bool = True,
) -> FullLock:
    """Parse lock text into a whole-lock graph (members + third-party nodes).

    This is the full-package-graph mode: it skips the members-only dependency
    filter that parse_lock_file applies, so third-party packages enter the
    graph as nodes and edges.

    Args:
        text: Raw uv.lock contents.
        include_dev: Whether to include dev-dependency edges.
        include_optional: Whether to include optional-dependency edges.

    Raises:
        ValueError: If the text is not valid TOML.
    """
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"lock content is not valid TOML: {exc}") from exc

    manifest = data.get("manifest") or {}
    full = FullLock(
        members=set(manifest.get("members", [])),
        dependency_groups=manifest.get("dependency-groups", {}),
        requires_python=data.get("requires-python"),
        resolution_markers=data.get("resolution-markers", []),
    )

    all_packages: list[dict] = data.get("package", [])
    optional_index = _optional_index(all_packages)
    full.root_requirements = _expand_entries(
        _manifest_root_entries(manifest), optional_index
    )
    fingerprints: dict[str, set[tuple]] = defaultdict(set)
    for pkg_data in all_packages:
        name = pkg_data.get("name")
        if not name:
            continue
        fingerprints[name].add(_package_fingerprint(pkg_data))
        source = pkg_data.get("source", {})
        if name in full.members and isinstance(source, dict):
            source_path = _get_source_path(source)
            if source_path is not None and source_path.rstrip("/") in ("", "."):
                full.root_members.add(name)
        deps = _dependency_names(
            pkg_data,
            optional_index,
            include_optional=include_optional,
            include_dev=include_dev,
        ) - {name}
        if deps:
            full.forward[name] |= deps
    full.fingerprints = {name: frozenset(fps) for name, fps in fingerprints.items()}

    for name, deps in full.forward.items():
        for dep in deps:
            full.reverse[dep].add(name)

    return full


def _true_case(path: Path) -> Path:
    """Spell each component of an absolute path the way it is on disk.

    On a case-insensitive file system (macOS, Windows) ``Sub/uv.lock`` opens
    ``sub/uv.lock``, and ``Path.resolve()`` keeps the spelling it was given.
    git reports the on-disk spelling, so the workspace root must use it too or
    no changed file will ever match it. On a case-sensitive file system every
    component already matches and the path is returned unchanged.
    """
    out = Path(path.anchor)
    for part in path.parts[1:]:
        try:
            names = os.listdir(out)
        except OSError:
            return path
        if part not in names:
            folded = [n for n in names if n.casefold() == part.casefold()]
            if len(folded) == 1:
                part = folded[0]
        out = out / part
    return out


def load_workspaces(
    lock_paths: list[Path],
    *,
    include_dev: bool = True,
    include_optional: bool = True,
) -> list[Workspace]:
    """Parse multiple lock files into Workspace bundles.

    ``lock_path`` is the lock's real file (symlinks resolved), which is what
    git sees change. ``workspace_root`` is the directory the lock was given
    in: a ``uv.lock`` symlinked to ``locks/uv.lock`` still belongs to the
    workspace next to the symlink. Two workspaces may share one lock through
    symlinks, so a lock is a duplicate only when both its real file and its
    workspace root repeat. The returned list preserves input order.
    """
    workspaces: list[Workspace] = []
    seen: set[tuple[Path, Path]] = set()
    for path in lock_paths:
        abs_path = _true_case(path.resolve())
        workspace_root = _true_case(path.absolute().parent.resolve())
        if (abs_path, workspace_root) in seen:
            logger.warning("Duplicate lock file ignored: %s", abs_path)
            continue
        seen.add((abs_path, workspace_root))
        graph = parse_lock_file(
            abs_path,
            include_dev=include_dev,
            include_optional=include_optional,
        )
        workspaces.append(
            Workspace(
                lock_path=abs_path,
                workspace_root=workspace_root,
                graph=graph,
                link_path=_true_case(workspace_root / path.name),
            )
        )
    return workspaces
