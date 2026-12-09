from __future__ import annotations

import argparse
import json
import logging
import posixpath
import re
import subprocess
import sys
from pathlib import Path

from difftrace import __version__
from difftrace.diff import (
    DEFAULT_DIR_TRIGGERS,
    DEFAULT_ROOT_TRIGGERS,
    filter_excluded_extensions,
    get_changed_files,
    get_git_root,
    get_merge_base,
    map_files_to_packages,
    match_file_to_package,
    normalize_extensions,
    read_lock_at_ref,
    route_files_to_workspaces,
    sort_packages_for_matching,
)
from difftrace.graph import Workspace, WorkspacePackage, load_workspaces
from difftrace.lockscope import analyze_lock_scope
from difftrace.traverse import find_affected_packages

logger = logging.getLogger(__name__)

_NAME_SEPARATORS = re.compile(r"[-_.]+")

# Keys that should not appear in JSON output.
_INTERNAL_KEYS = {
    "packages",
    "changed_files",
    "file_mapping",
    "_workspaces",
    "_ws_labels",
    "_is_multi",
    "_root_level_files",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="difftrace",
        description="Change detection for uv monorepos",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--base",
        default="origin/main",
        help="Base ref to diff against (default: origin/main)",
    )
    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Output results as JSON",
    )
    output_group.add_argument(
        "--names",
        action="store_true",
        help="Output affected package names, one per line",
    )
    output_group.add_argument(
        "--paths",
        action="store_true",
        help="Output affected package directories relative to the repo root, one per line",
    )
    parser.add_argument(
        "--lock-file",
        action="append",
        default=None,
        help=(
            "Path to a uv.lock file (default: uv.lock). "
            "Repeat for multi-workspace monorepos."
        ),
    )
    parser.add_argument(
        "--no-dev",
        action="store_true",
        help="Exclude dev dependencies from the dependency graph",
    )
    parser.add_argument(
        "--no-optional",
        action="store_true",
        help="Exclude optional dependencies from the dependency graph",
    )
    parser.add_argument(
        "--direct-only",
        action="store_true",
        help="Only output directly changed packages, skip transitive deps",
    )
    parser.add_argument(
        "--test-all",
        action="store_true",
        help="Force testing all packages, skipping git diff entirely",
    )
    parser.add_argument(
        "--lock-scope",
        action="store_true",
        help=(
            "Scope uv.lock changes by dependency graph instead of triggering "
            "test-all. Diffs the lock, reverse-walks each changed dependency to "
            "the members that use it, and falls back to test-all only for "
            "manifest or tooling changes. Without this flag a uv.lock change "
            "triggers test-all."
        ),
    )
    parser.add_argument(
        "--detailed",
        action="store_true",
        help="Show changed files and their package mapping",
    )
    parser.add_argument(
        "--root-trigger",
        action="append",
        metavar="PATTERN",
        help=(
            "Additional file/dir patterns that trigger test_all "
            "(e.g. --root-trigger Dockerfile --root-trigger docker/). "
            "Append a / for directory prefixes. "
            "Built-in triggers: pyproject.toml, uv.lock, uv.toml, .python-version, "
            ".python-versions, .github/"
        ),
    )
    parser.add_argument(
        "--exclude",
        action="append",
        metavar="PACKAGE",
        help=(
            "Exclude a package from the affected set (repeatable). With several "
            "lock files, WORKSPACE/PACKAGE excludes it from one workspace only."
        ),
    )
    parser.add_argument(
        "--exclude-ext",
        action="append",
        metavar="EXT",
        help=(
            "Ignore changed files with this extension (repeatable). "
            "Matched files do not contribute to package mapping or root "
            "triggers. Leading dot optional, case-insensitive "
            "(e.g. --exclude-ext .md --exclude-ext txt)."
        ),
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable verbose/debug logging to stderr",
    )
    return parser


def _parse_triggers(
    extra: list[str] | None,
) -> tuple[set[str], set[str]]:
    """Split extra trigger patterns into file triggers and dir triggers."""
    root_triggers = set(DEFAULT_ROOT_TRIGGERS)
    dir_triggers = set(DEFAULT_DIR_TRIGGERS)
    for pattern in extra or []:
        if pattern.endswith("/"):
            dir_triggers.add(pattern)
        else:
            root_triggers.add(pattern)
    return root_triggers, dir_triggers


def _normalize_lock_arg(raw: str | list[str] | None) -> list[Path]:
    """Normalize --lock-file into a list of Paths.

    Accepts None (default), a single string, or a list of strings.
    """
    if not raw:
        return [Path("uv.lock")]
    if isinstance(raw, str):
        return [Path(raw)]
    return [Path(p) for p in raw]


def _workspace_label(ws: Workspace, git_root: Path | None) -> str:
    """Compute a workspace's git-root-relative label ("" for the root itself)."""
    if git_root is None:
        return ""
    try:
        rel = ws.workspace_root.resolve().relative_to(git_root).as_posix()
    except ValueError:
        return str(ws.workspace_root)
    return "" if rel == "." else rel


def _qualify(label: str, name: str) -> str:
    return f"{label}/{name}" if label else name


def _source_display_path(label: str, source_path: str) -> str:
    """Return a source_path joined with its workspace label for display."""
    if not label:
        return source_path
    if source_path == ".":
        return label
    return f"{label}/{source_path}"


def _normalize_name(name: str) -> str:
    """Normalize a package name the way uv.lock stores it (PEP 503)."""
    return _NAME_SEPARATORS.sub("-", name).lower()


def _parse_excludes(raw: list[str] | None) -> tuple[set[str], set[tuple[str, str]]]:
    """Split --exclude values into bare names and (workspace, name) pairs.

    ``api`` drops ``api`` from every workspace; ``python/api`` drops it from
    the workspace labelled ``python`` only. Package names can't contain ``/``,
    so the last ``/`` always separates the workspace from the name.
    """
    bare: set[str] = set()
    qualified: set[tuple[str, str]] = set()
    for entry in raw or []:
        entry = entry.strip()
        if not entry:
            continue
        if "/" in entry:
            label, _, name = entry.rpartition("/")
            qualified.add((label.strip("/"), _normalize_name(name)))
        else:
            bare.add(_normalize_name(entry))
    return bare, qualified


def _warn_unknown_excludes(
    bare: set[str],
    qualified: set[tuple[str, str]],
    reportable: list[set[str]],
    ws_labels: list[str],
) -> None:
    known = set().union(*reportable)
    for name in sorted(bare - known):
        logger.warning("--exclude %s matches no workspace package", name)
    by_label = dict(zip(ws_labels, reportable, strict=True))
    for label, name in sorted(qualified):
        if name not in by_label.get(label, set()):
            logger.warning(
                "--exclude %s matches no package in that workspace",
                _qualify(label, name),
            )


def _path_dependency_matchers(ws: Workspace, git_root: Path) -> list[WorkspacePackage]:
    """Non-member path dependencies of ``ws``, re-rooted at the git root.

    A path dependency can live anywhere (``../../libs/util``, or inside another
    workspace), so its files are matched against git-root-relative paths
    rather than the files routed to ``ws``. Ones outside the repository are
    dropped: git reports no changes there.
    """
    try:
        ws_rel = ws.workspace_root.resolve().relative_to(git_root).as_posix()
    except ValueError:
        return []
    out: list[WorkspacePackage] = []
    for pkg in ws.graph.packages.values():
        if pkg.is_member:
            continue
        for source_path in (pkg.source_path, *pkg.extra_source_paths):
            rel = posixpath.normpath(posixpath.join(ws_rel, source_path))
            if rel in (".", "..") or rel.startswith("../"):
                continue
            out.append(
                WorkspacePackage(name=pkg.name, source_path=rel, is_member=False)
            )
    return sort_packages_for_matching(out)


def _git_rel(path: Path, git_root: Path) -> str | None:
    """``path`` relative to the git root in git's ``/`` form, or None if outside."""
    try:
        return path.relative_to(git_root).as_posix()
    except ValueError:
        return None


def _lock_rel(ws: Workspace, git_root: Path) -> str | None:
    """The lock file's real path relative to the git root, or None if outside."""
    return _git_rel(ws.lock_path, git_root)


def _link_rel(ws: Workspace, git_root: Path) -> str | None:
    """The lock path as given (the symlink, if it is one) relative to the git
    root, or None if outside."""
    return _git_rel(ws.link_path or ws.workspace_root / "uv.lock", git_root)


def _lock_retargeted(ws: Workspace, git_root: Path, changed: set[str]) -> bool:
    """True if the given lock path is a symlink whose target changed.

    git reports a retarget as a change to the link alone; the old and new
    targets can both be unchanged, or outside the repository.
    """
    link_rel = _link_rel(ws, git_root)
    return (
        link_rel is not None
        and link_rel != _lock_rel(ws, git_root)
        and link_rel in changed
    )


def _members(ws: Workspace) -> dict[str, WorkspacePackage]:
    return {n: p for n, p in ws.graph.packages.items() if p.is_member}


def run(args: argparse.Namespace) -> dict:
    """Orchestrate the full pipeline: parse -> diff -> route -> map -> BFS."""
    lock_paths = _normalize_lock_arg(args.lock_file)
    workspaces = load_workspaces(
        lock_paths,
        include_dev=not args.no_dev,
        include_optional=not args.no_optional,
    )
    is_multi = len(workspaces) > 1
    reportable = [ws.graph.reportable() for ws in workspaces]
    exclude_bare, exclude_qualified = _parse_excludes(args.exclude)

    git_root: Path | None = None
    changed_files: list[str] = []
    ws_files: list[list[str]] = [[] for _ in workspaces]
    root_level_files: list[str] = []
    path_matchers: list[list[WorkspacePackage]] = [[] for _ in workspaces]

    if args.test_all:
        test_all = True
        ws_directly: list[set[str]] = [set(r) for r in reportable]
        ws_affected: list[set[str]] = [set(r) for r in reportable]
    else:
        git_root = get_git_root(cwd=workspaces[0].workspace_root).resolve()
        changed_files, ws_files, root_level_files, test_all, ws_directly = (
            _detect_file_changes(args, workspaces, git_root, is_multi, reportable)
        )
        path_matchers = [_path_dependency_matchers(ws, git_root) for ws in workspaces]

        # Path dependencies that aren't workspace members: a changed file in
        # one seeds the traversal like a changed member would, but the
        # dependency itself is never reported.
        ws_path_hits: list[set[str]] = []
        for i in range(len(workspaces)):
            hits = {
                m
                for f in changed_files
                if (m := match_file_to_package(f, path_matchers[i])) is not None
            }
            ws_path_hits.append(hits)
            # A changed path dependency that only the workspace root needs
            # (e.g. a tool in the root's dev group), or that reaches no
            # reportable package, can't be scoped: affect the whole workspace,
            # as lock-scope does for root-only tooling.
            ws = workspaces[i]
            root_only = ws.graph.root_only_nodes()
            if any(
                h in root_only
                or not (find_affected_packages({h}, ws.graph.reverse) & reportable[i])
                for h in hits
            ):
                ws_directly[i] = set(reportable[i])
                if not is_multi:
                    test_all = True

        ws_lock_hit: list[set[str]] = [set() for _ in workspaces]
        if args.lock_scope and not test_all:
            test_all = _apply_lock_scope(
                args,
                workspaces,
                git_root,
                set(changed_files),
                is_multi,
                reportable,
                ws_directly,
                ws_lock_hit,
            )

        if test_all:
            # A global trigger affects every package directly, whether or not
            # any of its files changed (e.g. a .github/ change when no
            # workspace sits at the repo root).
            ws_directly = [set(r) for r in reportable]

        ws_affected = []
        for i, ws in enumerate(workspaces):
            if test_all:
                aff = set(reportable[i])
            elif args.direct_only:
                aff = ws_directly[i] & reportable[i]
            else:
                aff = (
                    find_affected_packages(
                        ws_directly[i] | ws_path_hits[i], ws.graph.reverse
                    )
                    | ws_lock_hit[i]
                ) & reportable[i]
            ws_affected.append(aff)

    # Labels are needed for qualified output, --paths (always repo-root-
    # relative), and workspace-qualified --exclude values.
    if git_root is None and (is_multi or exclude_qualified or args.paths):
        git_root = get_git_root(cwd=workspaces[0].workspace_root).resolve()
    ws_labels = [_workspace_label(ws, git_root) for ws in workspaces]

    _warn_unknown_excludes(exclude_bare, exclude_qualified, reportable, ws_labels)
    for i in range(len(workspaces)):
        drop = exclude_bare | {n for lbl, n in exclude_qualified if lbl == ws_labels[i]}
        ws_directly[i] = (ws_directly[i] & reportable[i]) - drop
        ws_affected[i] = ws_affected[i] - drop

    if is_multi:
        directly_out: list = sorted(
            [
                {"name": n, "workspace": ws_labels[i]}
                for i, d in enumerate(ws_directly)
                for n in d
            ],
            key=lambda e: (e["workspace"], e["name"]),
        )
        affected_out: list = sorted(
            [
                {"name": n, "workspace": ws_labels[i]}
                for i, a in enumerate(ws_affected)
                for n in a
            ],
            key=lambda e: (e["workspace"], e["name"]),
        )
    else:
        directly_out = sorted(ws_directly[0])
        affected_out = sorted(ws_affected[0])

    file_mapping: dict[str, str | None] = {}
    if args.detailed and not args.test_all:
        file_mapping = _build_file_mapping(
            workspaces, ws_files, root_level_files, ws_labels, path_matchers, is_multi
        )

    result: dict = {
        "directly_changed": directly_out,
        "affected": affected_out,
        "test_all": test_all,
        "changed_files": changed_files,
        "file_mapping": file_mapping,
        "_workspaces": workspaces,
        "_ws_labels": ws_labels,
        "_is_multi": is_multi,
        "_root_level_files": root_level_files,
    }
    if is_multi:
        result["workspaces"] = ws_labels
    else:
        result["packages"] = workspaces[0].graph.packages
    return result


def _detect_file_changes(
    args: argparse.Namespace,
    workspaces: list[Workspace],
    git_root: Path,
    is_multi: bool,
    reportable: list[set[str]],
) -> tuple[list[str], list[list[str]], list[str], bool, list[set[str]]]:
    """Diff, route files to workspaces, and map them to changed members.

    Returns ``(changed_files, ws_files, root_level_files, test_all,
    ws_directly)``.
    """
    changed_files = get_changed_files(args.base, repo_root=git_root)
    excluded_exts = normalize_extensions(args.exclude_ext)
    if excluded_exts:
        before = len(changed_files)
        changed_files = filter_excluded_extensions(changed_files, excluded_exts)
        logger.debug(
            "Filtered %d/%d files by extension (%s)",
            before - len(changed_files),
            before,
            sorted(excluded_exts),
        )
    ws_files, root_level_files = route_files_to_workspaces(
        changed_files, git_root, workspaces
    )

    root_triggers, dir_triggers = _parse_triggers(args.root_trigger)
    if args.lock_scope:
        # uv.lock changes are analyzed by dependency graph rather than
        # forcing a blanket test_all. Drop it from the trigger set so the
        # file-based pass ignores it; the lock diff handles it.
        root_triggers = root_triggers - {"uv.lock"}

    # Global test_all: any changed file at the git root that matches a root
    # trigger.
    _, test_all = map_files_to_packages(
        changed_files,
        {},
        root_triggers=root_triggers,
        dir_triggers=dir_triggers,
    )

    changed_set = set(changed_files)
    ws_directly: list[set[str]] = []
    for i, ws in enumerate(workspaces):
        directly, ws_test_all = map_files_to_packages(
            ws_files[i],
            _members(ws),
            root_triggers=root_triggers,
            dir_triggers=dir_triggers,
        )
        # The lock's real file is a trigger for its workspace even when it
        # isn't at the workspace root (a uv.lock symlinked elsewhere), and so
        # is the symlink itself under whatever name it was given. Under
        # --lock-scope the lock diff handles both instead.
        if not args.lock_scope and (
            _lock_rel(ws, git_root) in changed_set
            or _lock_retargeted(ws, git_root, changed_set)
        ):
            ws_test_all = True
        if ws_test_all:
            directly = set(reportable[i])
            # Single-lock: a workspace-relative trigger (e.g. a nested
            # workspace's own pyproject.toml/uv.lock) also sets the global
            # test_all flag. In multi-lock, this stays workspace-scoped so one
            # sub-workspace's config change doesn't force a full test run
            # across every sibling workspace.
            if not is_multi:
                test_all = True
        ws_directly.append(directly)
    return changed_files, ws_files, root_level_files, test_all, ws_directly


def _apply_lock_scope(
    args: argparse.Namespace,
    workspaces: list[Workspace],
    git_root: Path,
    changed_set: set[str],
    is_multi: bool,
    reportable: list[set[str]],
    ws_directly: list[set[str]],
    ws_lock_hit: list[set[str]],
) -> bool:
    """Diff each changed uv.lock and map it to the members that use it.

    Fills ``ws_lock_hit`` in place, and replaces ``ws_directly[i]`` with every
    package when workspace ``i`` falls back. Returns the new global test_all
    flag (set only by a single-lock fallback).
    """
    test_all = False
    merge_base: str | None = None
    merge_base_looked_up = False
    for i, ws in enumerate(workspaces):
        # Checked before the lock's own location: a symlink retargeted to a
        # file outside the repository has no git path, but the link does.
        if _lock_retargeted(ws, git_root, changed_set):
            # The lock symlink itself changed (pointed at another file):
            # there is no single base revision of "the lock" to diff.
            ws_directly[i] = set(reportable[i])
            if not is_multi:
                test_all = True
            continue
        lock_rel = _lock_rel(ws, git_root)
        if lock_rel is None:
            continue  # outside the git root — can't diff via git
        if lock_rel not in changed_set:
            continue
        if not merge_base_looked_up:
            # Compare against the merge base, the same commit the file diff
            # (base...HEAD) uses: the base branch's tip may carry lock changes
            # this branch never made.
            merge_base = get_merge_base(args.base, repo_root=git_root)
            merge_base_looked_up = True
        base_text = (
            read_lock_at_ref(merge_base, lock_rel, repo_root=git_root)
            if merge_base
            else None
        )
        verdict = analyze_lock_scope(
            base_text,
            ws.lock_path.read_text(encoding="utf-8"),
            include_dev=not args.no_dev,
            include_optional=not args.no_optional,
        )
        if verdict.fall_back:
            ws_directly[i] = set(reportable[i])
            if not is_multi:
                test_all = True
        else:
            ws_lock_hit[i] = verdict.affected_members
    return test_all


def _build_file_mapping(
    workspaces: list[Workspace],
    ws_files: list[list[str]],
    root_level_files: list[str],
    ws_labels: list[str],
    path_matchers: list[list[WorkspacePackage]],
    is_multi: bool,
) -> dict[str, str | None]:
    """Map every changed file (git-root-relative) to the package it belongs to.

    A file maps to the workspace member containing it, else to a non-member
    path dependency containing it, else to None.
    """
    mapping: dict[str, str | None] = {}

    def path_dep_match(git_rel: str) -> str | None:
        for i, matchers in enumerate(path_matchers):
            name = match_file_to_package(git_rel, matchers)
            if name is not None:
                return _qualify(ws_labels[i], name) if is_multi else name
        return None

    for i, ws in enumerate(workspaces):
        label = ws_labels[i]
        members = sort_packages_for_matching(_members(ws))
        for wf in ws_files[i]:
            git_rel = (f"{label}/{wf}" if wf != "." else label) if label else wf
            name = match_file_to_package(wf, members)
            if name is not None:
                mapping[git_rel] = _qualify(label, name) if is_multi else name
            else:
                mapping[git_rel] = path_dep_match(git_rel)
    for f in root_level_files:
        mapping[f] = path_dep_match(f)
    return mapping


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        stream=sys.stderr,
        format="%(name)s: %(message)s",
    )

    try:
        result = run(args)
    except (
        FileNotFoundError,
        ValueError,
        RuntimeError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        OSError,
    ) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if args.json_output:
        out = {k: v for k, v in result.items() if k not in _INTERNAL_KEYS}
        if args.detailed:
            out["file_mapping"] = result["file_mapping"]
        print(json.dumps(out))
    elif args.names:
        _print_names(result)
    elif args.paths:
        _print_paths(result)
    else:
        _print_human(result, detailed=args.detailed)


def _print_names(result: dict) -> None:
    is_multi = result.get("_is_multi", False)
    for entry in result["affected"]:
        if is_multi:
            print(_qualify(entry["workspace"], entry["name"]))
        else:
            print(entry)


def _print_paths(result: dict) -> None:
    """Print each affected package's directory, relative to the repo root.

    The same package prints the same path however many lock files are given,
    so a script consuming --paths keeps working when a workspace is added.
    """
    workspaces: list[Workspace] = result["_workspaces"]
    labels: list[str] = result["_ws_labels"]
    lookup: dict[tuple[str, str], str] = {}
    for i, ws in enumerate(workspaces):
        label = labels[i]
        for name, pkg in ws.graph.packages.items():
            lookup[(label, name)] = _source_display_path(label, pkg.source_path)
    if result.get("_is_multi", False):
        keys = [(e["workspace"], e["name"]) for e in result["affected"]]
    else:
        keys = [(labels[0], name) for name in result["affected"]]
    for key in keys:
        print(lookup[key])


def _print_human(result: dict, *, detailed: bool = False) -> None:
    is_multi = result.get("_is_multi", False)
    affected = result["affected"]
    test_all = result["test_all"]

    if is_multi:
        directly_keys = {
            (e["workspace"], e["name"]) for e in result["directly_changed"]
        }
    else:
        directly_keys = set(result["directly_changed"])

    if test_all:
        print("Testing all packages")
        print()

    if detailed:
        file_mapping = result["file_mapping"]
        print(f"Changed files ({len(file_mapping)}):")
        for filepath, pkg in sorted(file_mapping.items()):
            label = pkg if pkg else "(root/unmatched)"
            print(f"  {filepath}  -> {label}")
        print()

    if not affected:
        print("No affected packages.")
        return

    print(f"Affected packages ({len(affected)}):")
    for entry in affected:
        if is_multi:
            qualified = _qualify(entry["workspace"], entry["name"])
            is_direct = (entry["workspace"], entry["name"]) in directly_keys
        else:
            qualified = entry
            is_direct = entry in directly_keys
        marker = " (direct)" if is_direct else " (transitive)"
        print(f"  - {qualified}{marker}")
