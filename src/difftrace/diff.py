from __future__ import annotations

import fnmatch
import logging
import os
import subprocess
from pathlib import Path

from difftrace.graph import Workspace, WorkspacePackage

logger = logging.getLogger(__name__)

# Default files/dirs at the workspace root that trigger testing all packages.
# .python-version(s) pick the interpreter and uv.toml configures uv for every
# package, and changing either need not touch uv.lock.
DEFAULT_ROOT_TRIGGERS = {
    "pyproject.toml",
    "uv.lock",
    "uv.toml",
    ".python-version",
    ".python-versions",
}
DEFAULT_DIR_TRIGGERS = {".github/"}


def _validate_ref(ref: str) -> None:
    """Reject refs git would misread.

    A ref starting with ``-`` would be parsed as an option (``--output=...``
    makes ``git diff`` write a file), so it is refused outright.
    """
    if not ref or not ref.strip():
        raise ValueError("base_ref must not be empty")
    if "\x00" in ref:
        raise ValueError("base_ref must not contain null bytes")
    if ref.startswith("-"):
        raise ValueError(f"base_ref must not start with '-': {ref!r}")


def get_git_root(cwd: Path | None = None) -> Path:
    """Get the git repository root directory."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=30,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("git command timed out after 30 seconds") from e
    if result.returncode != 0:
        raise ValueError("Not a git repository. Run difftrace from within a git repo.")
    logger.debug("Git root: %s", result.stdout.strip())
    return Path(result.stdout.strip())


def _resolve_sha(ref: str, cwd: Path | None = None) -> str | None:
    """Resolve a git ref to its SHA, or None if it can't be resolved."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", ref],
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def get_changed_files(base_ref: str, repo_root: Path | None = None) -> list[str]:
    """Get list of files changed between base_ref and HEAD.

    Returns paths relative to the git root.
    """
    _validate_ref(base_ref)

    # Warn if base_ref and HEAD resolve to the same commit (empty diff).
    base_sha = _resolve_sha(base_ref, cwd=repo_root)
    head_sha = _resolve_sha("HEAD", cwd=repo_root)
    if base_sha and head_sha and base_sha == head_sha:
        logger.warning(
            "Base ref '%s' and HEAD resolve to the same commit (%s). "
            "Diff will be empty. In CI push workflows, use the pre-push SHA "
            "(e.g. --base ${{ github.event.before }}) instead of origin/main.",
            base_ref,
            base_sha[:12],
        )

    try:
        # --no-renames: a rename is reported as a delete plus an add, so a file
        # moved between packages marks both. -z: paths are NUL-separated and
        # never C-quoted, so non-ASCII or otherwise unusual names come through
        # verbatim instead of as "caf\303\251.py".
        result = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", "-z", f"{base_ref}...HEAD"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            cwd=repo_root,
            timeout=30,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("git command timed out after 30 seconds") from e
    if result.returncode != 0:
        stderr = result.stderr.strip()
        unresolvable = (
            "unknown revision",
            "bad revision",
            "invalid symmetric difference",
            "not a git repository",
        )
        if any(s in stderr.lower() for s in unresolvable):
            msg = (
                f"Could not resolve ref '{base_ref}'. "
                "Does the branch/ref exist? "
                "Try 'git fetch' or use --base with a valid ref."
            )
            if "not a git repository" not in stderr:
                msg += "\nIf running in CI, ensure you checkout with fetch-depth: 0."
            raise ValueError(msg)
        if "no merge base" in stderr:
            raise ValueError(
                f"'{base_ref}' and HEAD have no common ancestor. "
                "If running in CI, ensure you checkout with fetch-depth: 0."
            )
        raise RuntimeError(f"git diff failed: {stderr}")
    files = [f for f in result.stdout.split("\0") if f]
    logger.debug("Changed files (%d): %s", len(files), files)
    return files


def get_merge_base(base_ref: str, repo_root: Path | None = None) -> str | None:
    """Return the merge base of ``base_ref`` and HEAD, or None if there is none.

    ``get_changed_files`` diffs ``base...HEAD``, which compares against this
    commit; anything that compares file contents with the diff must use it
    too, or changes made on the base branch since the fork leak in.
    """
    _validate_ref(base_ref)
    try:
        result = subprocess.run(
            ["git", "merge-base", base_ref, "HEAD"],
            capture_output=True,
            text=True,
            cwd=repo_root,
            timeout=30,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("git command timed out after 30 seconds") from e
    if result.returncode != 0:
        logger.debug("git merge-base %s HEAD failed: %s", base_ref, result.stderr)
        return None
    return result.stdout.strip() or None


def read_lock_at_ref(ref: str, path: str, repo_root: Path | None = None) -> str | None:
    """Return the contents of ``path`` at git ``ref`` via ``git show``.

    ``path`` must be relative to the repository root. Returns None when the
    object doesn't exist at that ref (e.g. a newly added lock file) or the ref
    can't be resolved — callers treat None as "can't diff, fall back".
    """
    _validate_ref(ref)
    try:
        result = subprocess.run(
            ["git", "show", f"{ref}:{path}"],
            capture_output=True,
            encoding="utf-8",
            cwd=repo_root,
            timeout=30,
        )
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("git command timed out after 30 seconds") from e
    if result.returncode != 0:
        logger.debug("git show %s:%s failed: %s", ref, path, result.stderr.strip())
        return None
    return result.stdout


def normalize_extensions(raw: list[str] | None) -> set[str]:
    """Normalize a list of extension strings into a lowercase, dot-prefixed set.

    Accepts ``md``, ``.md``, or ``MD`` and yields ``.md``. Empty strings and
    whitespace-only entries are dropped.
    """
    out: set[str] = set()
    for ext in raw or []:
        ext = ext.strip().lower()
        if not ext:
            continue
        if not ext.startswith("."):
            ext = "." + ext
        out.add(ext)
    return out


def filter_excluded_extensions(files: list[str], excluded: set[str]) -> list[str]:
    """Drop files whose extension matches one of the excluded extensions.

    Matches the final suffix only (``foo.tar.gz`` → ``.gz``).
    Comparison is case-insensitive.
    """
    if not excluded:
        return files
    return [f for f in files if os.path.splitext(f)[1].lower() not in excluded]


def route_files_to_workspaces(
    changed_files: list[str],
    git_root: Path,
    workspaces: list[Workspace],
) -> tuple[list[list[str]], list[str]]:
    """Route git-root-relative files to the workspace whose root is the
    longest matching prefix.

    Returns:
        A pair ``(per_workspace_files, root_level_files)``:
          - ``per_workspace_files[i]`` holds the files routed to
            ``workspaces[i]``, relativized to that workspace's root.
          - ``root_level_files`` holds any file that matched no workspace
            root (still git-root-relative).
    """
    git_root = git_root.resolve()

    rels: list[str] = []
    for ws in workspaces:
        ws_root = ws.workspace_root.resolve()
        if ws_root == git_root:
            rels.append("")
            continue
        try:
            # as_posix: git paths use "/" on every OS, Windows included.
            rels.append(ws_root.relative_to(git_root).as_posix())
        except ValueError:
            rels.append("\x00")  # sentinel — never matches

    order = sorted(
        range(len(workspaces)),
        key=lambda i: len(rels[i]),
        reverse=True,
    )

    per_workspace: list[list[str]] = [[] for _ in workspaces]
    leftover: list[str] = []

    for filepath in changed_files:
        matched_idx: int | None = None
        rel_file: str = ""
        for i in order:
            rel = rels[i]
            if rel == "\x00":
                continue
            if rel == "":
                matched_idx = i
                rel_file = filepath
                break
            if filepath == rel:
                matched_idx = i
                rel_file = "."
                break
            prefix = rel + "/"
            if filepath.startswith(prefix):
                matched_idx = i
                rel_file = filepath[len(prefix) :]
                break
        if matched_idx is None:
            leftover.append(filepath)
        else:
            per_workspace[matched_idx].append(rel_file)

    return per_workspace, leftover


def sort_packages_for_matching(
    packages: dict[str, WorkspacePackage] | list[WorkspacePackage],
) -> list[WorkspacePackage]:
    """Order packages for longest-prefix matching (deepest source path first)."""
    values = packages.values() if isinstance(packages, dict) else packages
    return sorted(values, key=lambda p: len(p.source_path), reverse=True)


def match_file_to_package(
    filepath: str, sorted_packages: list[WorkspacePackage]
) -> str | None:
    """Return the package whose source directory contains ``filepath``.

    ``sorted_packages`` must come from :func:`sort_packages_for_matching`, so
    the longest source path wins (``packages/api-extra/x`` maps to
    ``api-extra``, not ``api``). A package rooted at ``.`` never matches,
    since it would otherwise claim every file.
    """
    for pkg in sorted_packages:
        if pkg.source_path == ".":
            continue
        # An exact match is the directory itself: git reports a submodule
        # (or a symlinked directory) as one path, not the files inside it.
        if filepath == pkg.source_path or filepath.startswith(pkg.source_path + "/"):
            return pkg.name
    return None


def _matches_dir_trigger(filepath: str, trigger: str) -> bool:
    """True if ``filepath`` is inside the directory trigger (``docs/``, ``conf*/``)."""
    if any(c in trigger for c in "*?["):
        return fnmatch.fnmatchcase(filepath, trigger + "*")
    return filepath.startswith(trigger)


def map_files_to_packages(
    changed_files: list[str],
    packages: dict[str, WorkspacePackage],
    *,
    root_triggers: set[str] | None = None,
    dir_triggers: set[str] | None = None,
) -> tuple[set[str], bool]:
    """Map workspace-relative changed files to affected packages.

    Args:
        changed_files: File paths relative to the workspace root.
        packages: Workspace packages from the dependency graph.
        root_triggers: File names that trigger test_all. None uses defaults.
        dir_triggers: Directory prefixes that trigger test_all. None uses defaults.

    Returns:
        Tuple of (directly changed package names, test_all flag).
    """
    if root_triggers is None:
        root_triggers = DEFAULT_ROOT_TRIGGERS
    if dir_triggers is None:
        dir_triggers = DEFAULT_DIR_TRIGGERS

    test_all = False
    directly_changed: set[str] = set()

    sorted_packages = sort_packages_for_matching(packages)

    glob_triggers = {t for t in root_triggers if any(c in t for c in "*?[")}
    exact_triggers = root_triggers - glob_triggers

    for filepath in changed_files:
        # Check root triggers (exact match then glob)
        if filepath in exact_triggers:
            test_all = True
            continue

        # fnmatchcase: plain fnmatch folds case (and slashes) on Windows only.
        if glob_triggers and any(
            fnmatch.fnmatchcase(filepath, t) for t in glob_triggers
        ):
            test_all = True
            continue

        if any(_matches_dir_trigger(filepath, t) for t in dir_triggers):
            test_all = True
            continue

        matched = match_file_to_package(filepath, sorted_packages)
        if matched is not None:
            directly_changed.add(matched)

    return directly_changed, test_all
