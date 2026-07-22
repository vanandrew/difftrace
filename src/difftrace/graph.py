from __future__ import annotations

import json
import logging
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


@dataclass
class DependencyGraph:
    packages: dict[str, WorkspacePackage] = field(default_factory=dict)
    forward: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    reverse: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))


@dataclass
class Workspace:
    lock_path: Path
    workspace_root: Path
    graph: DependencyGraph


def _extract_dep_names(deps: list[dict], members: set[str]) -> list[str]:
    """Extract dependency names that are workspace members."""
    result = []
    for dep in deps:
        name = dep.get("name", "")
        if name in members:
            result.append(name)
    return result


def _get_source_path(source: dict) -> str | None:
    """Extract source path from a package source entry."""
    for key in ("editable", "directory", "virtual"):
        if key in source:
            return source[key]
    return None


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
        data = tomllib.loads(lock_path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{lock_path} is not valid TOML: {exc}") from exc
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

    for pkg_data in data.get("package", []):
        name = pkg_data.get("name", "")
        if name not in members:
            continue

        source = pkg_data.get("source", {})
        source_path = _get_source_path(source)
        if source_path is None:
            logger.warning("Package %r has no recognized source path — skipping", name)
            continue
        source_path = source_path.rstrip("/")

        raw_deps = pkg_data.get("dependencies", [])
        deps = _extract_dep_names(raw_deps, members)

        optional_deps: dict[str, list[str]] = {}
        for group_name, group_deps in pkg_data.get("optional-dependencies", {}).items():
            filtered = _extract_dep_names(group_deps, members)
            if filtered:
                optional_deps[group_name] = filtered

        dev_deps: dict[str, list[str]] = {}
        for group_name, group_deps in pkg_data.get("dev-dependencies", {}).items():
            filtered = _extract_dep_names(group_deps, members)
            if filtered:
                dev_deps[group_name] = filtered

        package = WorkspacePackage(
            name=name,
            source_path=source_path,
            dependencies=deps,
            optional_dependencies=optional_deps,
            dev_dependencies=dev_deps,
        )
        graph.packages[name] = package

    # Build forward and reverse edges
    for name, pkg in graph.packages.items():
        for dep in pkg.dependencies:
            graph.forward[name].add(dep)

        if include_optional:
            for group_deps in pkg.optional_dependencies.values():
                for dep in group_deps:
                    graph.forward[name].add(dep)

        if include_dev:
            for group_deps in pkg.dev_dependencies.values():
                for dep in group_deps:
                    graph.forward[name].add(dep)

    # Build reverse edges from forward
    for name, deps in graph.forward.items():
        for dep in deps:
            graph.reverse[dep].add(name)

    logger.debug("Parsed %d workspace members from %s", len(graph.packages), lock_path)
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
    """Identity of a locked package: version, source, and artifact hashes.

    Two entries with the same fingerprint resolve to the same code, so a diff
    that leaves every fingerprint unchanged means there is nothing to rebuild.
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
    return (
        pkg_data.get("version"),
        json.dumps(source, sort_keys=True),
        sdist_hash,
        wheel_hashes,
    )


def _all_dependency_names(
    pkg_data: dict, *, include_optional: bool, include_dev: bool
) -> set[str]:
    """Every dependency name of a package, unfiltered by workspace membership."""
    names: set[str] = set()
    for dep in pkg_data.get("dependencies", []):
        name = dep.get("name")
        if name:
            names.add(name)
    if include_optional:
        for group in pkg_data.get("optional-dependencies", {}).values():
            for dep in group:
                name = dep.get("name")
                if name:
                    names.add(name)
    if include_dev:
        for group in pkg_data.get("dev-dependencies", {}).values():
            for dep in group:
                name = dep.get("name")
                if name:
                    names.add(name)
    return names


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

    fingerprints: dict[str, set[tuple]] = defaultdict(set)
    for pkg_data in data.get("package", []):
        name = pkg_data.get("name")
        if not name:
            continue
        fingerprints[name].add(_package_fingerprint(pkg_data))
        deps = _all_dependency_names(
            pkg_data, include_optional=include_optional, include_dev=include_dev
        )
        if deps:
            full.forward[name] |= deps
    full.fingerprints = {name: frozenset(fps) for name, fps in fingerprints.items()}

    for name, deps in full.forward.items():
        for dep in deps:
            full.reverse[dep].add(name)

    return full


def load_workspaces(
    lock_paths: list[Path],
    *,
    include_dev: bool = True,
    include_optional: bool = True,
) -> list[Workspace]:
    """Parse multiple lock files into Workspace bundles.

    Paths are resolved to absolute paths. The returned list preserves input order.
    """
    workspaces: list[Workspace] = []
    seen: set[Path] = set()
    for path in lock_paths:
        abs_path = path.resolve()
        if abs_path in seen:
            logger.warning("Duplicate lock file ignored: %s", abs_path)
            continue
        seen.add(abs_path)
        graph = parse_lock_file(
            abs_path,
            include_dev=include_dev,
            include_optional=include_optional,
        )
        workspaces.append(
            Workspace(
                lock_path=abs_path,
                workspace_root=abs_path.parent,
                graph=graph,
            )
        )
    return workspaces
