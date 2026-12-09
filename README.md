[![CI](https://github.com/vanandrew/difftrace/actions/workflows/ci.yml/badge.svg)](https://github.com/vanandrew/difftrace/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/vanandrew/difftrace/graph/badge.svg?token=OukcZItBZo)](https://codecov.io/gh/vanandrew/difftrace)
[![PyPI - Version](https://img.shields.io/pypi/v/difftrace?style=flat)](https://pypi.org/project/difftrace/)
[![PyPI - Python Version](https://img.shields.io/pypi/pyversions/difftrace?style=flat)](https://pypi.org/project/difftrace/)
[![PyPI - License](https://img.shields.io/pypi/l/difftrace?style=flat)](https://pypi.org/project/difftrace/)

# difftrace

Change detection for [uv](https://docs.astral.sh/uv/) monorepos: given a `git diff`, difftrace tells you which workspace packages are affected, so CI only tests, builds, and deploys those.

It reads the workspace dependency graph from `uv.lock`, maps each changed file to the package that contains it, and then adds every package that depends on a changed one, directly or transitively.

```
packages/shared/lib.py changed
        │
        ▼
   ┌─────────┐
   │ shared  │  ← directly changed
   └─────────┘
    ▲        ▲
    │        │
┌──────┐ ┌────────┐
│  api │ │ worker │  ← transitively affected
└──────┘ └────────┘
```

**Zero runtime dependencies** (standard library only). Python 3.11+.

## Contents

- [What counts as a change](#what-counts-as-a-change)
- [GitHub Action](#github-action)
- [Command line](#command-line)
- [Lock scoping](#lock-scoping)
- [How it works](#how-it-works)
- [Compatibility](#compatibility)

## What counts as a change

| Changed file | Result |
|---|---|
| A file inside a package (e.g. `packages/api/src/app.py`, `packages/api/pyproject.toml`) | That package, plus every package that depends on it |
| A file inside a local [path dependency](#path-dependencies) that isn't a workspace member (e.g. `libs/util/util.py`) | Every package that depends on it (the dependency itself isn't reported) |
| A root trigger: the workspace's top-level `pyproject.toml`, `uv.lock`, `uv.toml` or `.python-version`, or anything under `.github/` | Every package (`test_all`) |
| Anything else (e.g. `README.md`, `scripts/`) | Nothing |

A file moved from one package to another counts as a change to both.

You can add your own root triggers (e.g. `Dockerfile` or `docker/`), ignore files by extension (e.g. `.md`), and, with [lock scoping](#lock-scoping), make a `uv.lock` change affect only the packages that use the changed dependencies instead of everything.

## GitHub Action

difftrace ships as a composite action. It installs uv and difftrace, picks the right base ref for the event, and turns the result into a job matrix.

### Quick start

```yaml
jobs:
  detect:
    runs-on: ubuntu-latest
    outputs:
      matrix: ${{ steps.diff.outputs.matrix }}
      has_affected: ${{ steps.diff.outputs.has_affected }}
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0  # required: difftrace needs history to diff against
      - uses: vanandrew/difftrace@v1.6.0
        id: diff

  test:
    needs: detect
    if: needs.detect.outputs.has_affected == 'true'
    runs-on: ubuntu-latest
    strategy:
      matrix: ${{ fromJson(needs.detect.outputs.matrix) }}
      fail-fast: false
    steps:
      - uses: actions/checkout@v7
      - uses: astral-sh/setup-uv@v10.4.2
      # Assumes each package lives at packages/<package name>.
      - run: uv run --directory packages/${{ matrix.package }} pytest
```

`matrix.package` works for any per-package job: tests, linting, image builds, deploys. Later jobs can reuse the same matrix:

```yaml
  build:
    needs: [detect, test]
    if: needs.detect.outputs.has_affected == 'true'
    runs-on: ubuntu-latest
    strategy:
      matrix: ${{ fromJson(needs.detect.outputs.matrix) }}
    steps:
      - uses: actions/checkout@v7
      - run: docker build -f packages/${{ matrix.package }}/Dockerfile -t ${{ matrix.package }}:${{ github.sha }} .

  deploy:
    needs: [detect, build]
    if: github.ref == 'refs/heads/main' && needs.detect.outputs.has_affected == 'true'
    runs-on: ubuntu-latest
    strategy:
      matrix: ${{ fromJson(needs.detect.outputs.matrix) }}
    steps:
      - uses: actions/checkout@v7
      - run: echo "Deploying ${{ matrix.package }}"
```

`needs: test` waits for the **whole** test matrix, so one failing package blocks `build` for every package. If you want each package to move through its own pipeline independently, put its test, build, and deploy steps in a single matrix job.

When a root trigger fires, `matrix` already lists every package, so you don't need a separate code path for `test_all`.

> **Important:** check out with `fetch-depth: 0`. A shallow clone doesn't contain the base commit, so difftrace can't compute the diff and fails.

### Base ref

If you don't set `base`, the action chooses one from the triggering event:

| Event | Base ref |
|---|---|
| `pull_request`, `pull_request_target` | `origin/<PR target branch>` |
| `merge_group` | The merge queue's base commit (`github.event.merge_group.base_sha`) |
| `push` | `github.event.before` (the commit before the push) |
| `push`, first push of a new branch | `origin/<default branch>` |
| `push` after a force-push (the previous commit is gone, or isn't an ancestor of the pushed commit) | `origin/<default branch>` |
| Anything else (`schedule`, `workflow_dispatch`, …) | `origin/<default branch>` |

The `push` case matters for push-to-main workflows: by the time the job runs, `origin/main` already points at the pushed commit, so diffing against it would find nothing.

For the same reason, when the action has to fall back to `origin/<default branch>` and that is the commit being tested (a force-push or scheduled run on the default branch), it reports every package instead of an empty diff, and logs a warning.

To override it:

```yaml
- uses: vanandrew/difftrace@v1.6.0
  with:
    base: origin/develop
```

### Inputs

All inputs are optional. List inputs are comma- or newline-separated.

| Input | Default | Description |
|---|---|---|
| `base` | auto-detected | Git ref to diff against (see [Base ref](#base-ref)) |
| `lock-file` | `uv.lock` | Path to `uv.lock`. Give several (newline- or comma-separated) for a [multi-workspace repo](#multi-workspace-repos) |
| `exclude-packages` | | Package names to drop from the result. Names are compared the way uv normalizes them (`My_Pkg` matches `my-pkg`), and an unknown name logs a warning. In a multi-workspace repo, a bare name is dropped from every workspace; `workspace/name` (e.g. `python2/api`) drops it from one |
| `exclude-extensions` | | File extensions to ignore, e.g. `.md,.txt`. Ignored files don't map to packages or fire root triggers. Leading dot optional, case-insensitive |
| `root-triggers` | | Extra root triggers, e.g. `Dockerfile,docker/`. End with `/` for a directory; `*`, `?`, and `[...]` work as globs, in directory triggers too (`conf*/`) |
| `lock-scope` | `false` | Map `uv.lock` changes to the packages that use the changed dependencies instead of firing `test_all` (see [Lock scoping](#lock-scoping)) |
| `direct-only` | `false` | Report only directly changed packages, not their dependents |
| `test-all` | `false` | Skip the diff and report every package |
| `no-dev` | `false` | Leave dev dependencies out of the dependency graph |
| `no-optional` | `false` | Leave optional dependencies out of the dependency graph. An extra that a dependency asks for (`a[x]`) still counts, since it is always installed |
| `verbose` | `false` | Write debug logs to stderr |

### Outputs

| Output | Description |
|---|---|
| `matrix` | JSON for `strategy.matrix`. One lock file: `{"package": [...]}`. Several: `{"include": [{"package": ..., "workspace": ...}, ...]}` |
| `affected` | JSON array of affected package names. With several lock files, names are `workspace/name` |
| `has_affected` | `"true"` if any package is affected, otherwise `"false"`. Use it to skip matrix jobs, which fail on an empty matrix |
| `test_all` | `"true"` if a root trigger fired or `test-all` was set (see [Root triggers](#root-triggers) for how this works with several lock files) |

The action also writes these values to the job summary.

### Multi-workspace repos

If parts of your repo need incompatible dependencies or different Python versions, each part has its own `uv.lock`. Pass all of them:

```yaml
jobs:
  detect:
    runs-on: ubuntu-latest
    outputs:
      matrix: ${{ steps.diff.outputs.matrix }}
      has_affected: ${{ steps.diff.outputs.has_affected }}
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
      - uses: vanandrew/difftrace@v1.6.0
        id: diff
        with:
          lock-file: |
            python/uv.lock
            python2/uv.lock

  test:
    needs: detect
    if: needs.detect.outputs.has_affected == 'true'
    runs-on: ubuntu-latest
    strategy:
      matrix: ${{ fromJson(needs.detect.outputs.matrix) }}
      fail-fast: false
    steps:
      - uses: actions/checkout@v7
      - uses: astral-sh/setup-uv@v10.4.2
      # Assumes each package lives at <workspace>/packages/<package name>.
      # A workspace at the repo root has workspace "", hence the '.' default.
      - run: uv run --directory "${{ matrix.workspace || '.' }}" pytest packages/${{ matrix.package }}
```

Each changed file belongs to the workspace with the longest matching root directory, and each workspace is analyzed separately. Each matrix entry carries its `workspace` (the lock file's directory, relative to the repo root), so two workspaces can both have a package called `api`.

A change to a workspace's own `pyproject.toml` or `uv.lock` affects every package in that workspace only. A root trigger at the repo root affects every workspace.

## Command line

### Install

```bash
pip install difftrace       # or: uv add --dev difftrace
uvx difftrace --help        # or run it without installing
```

### Usage

```bash
difftrace                                   # diff against origin/main, human-readable
difftrace --base origin/develop             # diff against another ref
difftrace --json                            # JSON for scripts and CI
difftrace --names                           # affected package names, one per line
difftrace --paths                           # affected package directories (from the repo root), one per line
difftrace --detailed                        # also show which package each file mapped to

difftrace --direct-only                     # skip dependents
difftrace --test-all                        # skip the diff, report everything
difftrace --lock-scope                      # scope uv.lock changes (see Lock scoping)

difftrace --lock-file path/to/uv.lock       # lock file elsewhere
difftrace --lock-file python/uv.lock --lock-file python2/uv.lock

difftrace --exclude docs --exclude examples           # drop packages from the result
difftrace --exclude-ext .md --exclude-ext .rst        # ignore docs-only changes
difftrace --root-trigger Dockerfile --root-trigger docker/
difftrace --no-dev --no-optional                      # smaller dependency graph
```

### Output

Package lists are sorted by name.

**Default:**

```
Affected packages (3):
  - api (transitive)
  - shared (direct)
  - worker (transitive)
```

When a root trigger fires (or with `--test-all`), the list starts with `Testing all packages` and every package is marked `(direct)`; in JSON, `directly_changed` lists every package.

**`--detailed`** adds the file-to-package mapping for every changed file, with paths relative to the repo root. Files that match no package show `(root/unmatched)`:

```
Changed files (2):
  README.md  -> (root/unmatched)
  packages/shared/lib.py  -> shared

Affected packages (3):
  - api (transitive)
  - shared (direct)
  - worker (transitive)
```

**`--json`:**

```json
{
  "directly_changed": ["shared"],
  "affected": ["api", "shared", "worker"],
  "test_all": false
}
```

With `--detailed`, the JSON also has a `file_mapping` object (file → package name, or `null`).

**`--json` with several lock files.** Entries are qualified by workspace, and the workspaces are listed:

```json
{
  "directly_changed": [{"name": "shared", "workspace": "python"}],
  "affected": [
    {"name": "api", "workspace": "python"},
    {"name": "shared", "workspace": "python"},
    {"name": "worker", "workspace": "python2"}
  ],
  "test_all": false,
  "workspaces": ["python", "python2"]
}
```

**`--names`** and **`--paths`** print one entry per line. With several lock files, names are `workspace/name`. Paths always start at the repo root, however many lock files you pass.

> **Changed in 1.6.0 (breaking):** with a single lock file in a subdirectory (e.g. `python/uv.lock`), `--paths` used to print paths relative to that workspace (`packages/api`). It now prints them relative to the repo root (`python/packages/api`), the same as with several lock files. Workspaces at the repo root are unaffected.

```
$ difftrace --names        $ difftrace --paths
api                        packages/api
shared                     packages/shared
worker                     packages/worker
```

### Flags

| Flag | Default | Description |
|---|---|---|
| `--base REF` | `origin/main` | Git ref to diff against |
| `--lock-file PATH` | `uv.lock` | Path to `uv.lock`. Repeat for a multi-workspace repo |
| `--json` | | Print JSON |
| `--names` | | Print affected package names, one per line |
| `--paths` | | Print affected package directories, one per line |
| `--detailed` | | Also show which package each changed file mapped to |
| `--direct-only` | | Report only directly changed packages |
| `--test-all` | | Skip the diff and report every package |
| `--lock-scope` | | Map `uv.lock` changes to the packages that use them (see [Lock scoping](#lock-scoping)) |
| `--exclude PACKAGE` | | Drop a package from the result. With several lock files, `WORKSPACE/PACKAGE` drops it from one workspace only. Repeatable |
| `--exclude-ext EXT` | | Ignore changed files with this extension. Leading dot optional, case-insensitive. Repeatable |
| `--root-trigger PATTERN` | | Add a root trigger. End with `/` for a directory; globs work. Repeatable |
| `--no-dev` | | Leave dev dependencies out of the graph |
| `--no-optional` | | Leave optional dependencies out of the graph. Extras a dependency asks for (`a[x]`) still count |
| `-v`, `--verbose` | | Write debug logs to stderr |
| `--version` | | Print the version and exit |

`--json`, `--names`, and `--paths` can't be combined. Without any of them, output is human-readable.

## Lock scoping

By default, any `uv.lock` change is a root trigger: bump one dependency and every package rebuilds. In a large monorepo, most bumps only matter to a few packages.

With `--lock-scope` (action input `lock-scope: true`), difftrace looks at what actually changed in the lock instead:

1. **Diff the lock.** It reads the lock at the merge base of the base ref and `HEAD` (the same commit the file diff compares against, so lock changes made on the base branch since you branched don't count) and compares it to the current one. A locked package counts as changed if it was added or removed, or its version, source, file hashes, or dependency list changed. A re-lock that changes nothing else (for example, only the lock's `revision` number after a uv upgrade) affects nothing.
2. **Walk back to your packages.** It builds a graph of every locked package, third-party ones included, and follows each changed package back to the workspace packages that depend on it, directly or transitively. Those are added to the result.
3. **Fall back when it can't be sure.** It reports every package if:
   - the lock is new, or its base version can't be read;
   - the workspace member list, the manifest's `dependency-groups`, or the top-level `requires-python` or `resolution-markers` changed;
   - a changed package isn't reachable from any workspace package. That's typically shared tooling (pytest, coverage, linters) that every package's CI uses;
   - a changed package is a dependency of the workspace root's own project (a root `[project]` or virtual root, e.g. its `dev` dependency group), other than through a workspace package. The root isn't reported itself, and its dependencies are usually the tooling every package's CI runs.

difftrace leans toward building too much, never too little:

- It follows dependencies by name and ignores environment markers, so a platform-specific dependency can pull in a package that doesn't use it on your platform.
- Build-backend requirements (`[build-system] requires`) aren't recorded in `uv.lock`. Changing them means editing a package's `pyproject.toml`, which the file rules already catch.

Lock scoping is opt-in and works with the other options. `--no-dev` and `--no-optional` shrink its graph the same way. Under `--direct-only`, packages reached through the lock are left out, because they count as transitive. With several lock files, a fallback affects only that lock's workspace.

## How it works

1. **Parse** each `uv.lock` for the workspace members and the dependencies between them.
2. **Diff:** run `git diff --name-only --no-renames -z <base>...HEAD` to list changed files. The three dots compare against the merge base, so commits made on the base branch since you branched don't count. `--no-renames` lists a moved file at both its old and new path, and `-z` keeps unusual file names (non-ASCII, spaces) intact.
3. **Route** each file to the workspace with the longest matching root directory (with one lock file, everything goes to that workspace).
4. **Map** each file to the package with the longest matching source directory, so `packages/api-extra/foo.py` maps to `api-extra`, not `api`. Files are also matched against [path dependencies](#path-dependencies).
5. **Traverse** the reverse dependency graph breadth-first to collect every dependent, then combine the results across workspaces.

### Root triggers

Root triggers are files whose changes are broad enough to affect every package. The defaults are `pyproject.toml`, `uv.lock`, `uv.toml`, `.python-version` and `.python-versions` at the workspace root, plus anything under `.github/`. (`uv.toml` and `.python-version` configure uv and pick the interpreter for every package, and changing them need not touch `uv.lock`.) Triggers match paths relative to the repo root or workspace root, so a package's own `packages/api/pyproject.toml` is an ordinary change to `api`, not a trigger. Glob triggers are matched case-sensitively against the whole relative path, and `*` also matches `/`, so `*.cfg` fires for a `.cfg` file anywhere in the repo.

With one lock file, a trigger at either the repo root or the workspace root sets `test_all`. With several lock files, only triggers at the repo root set `test_all`. A trigger inside one workspace (its own `pyproject.toml` or `uv.lock`) marks that workspace's packages as directly changed and leaves the other workspaces alone.

### Edge cases

- **Workspace not at the repo root:** paths are converted between the repo root and the workspace root automatically.
- **Submodules:** a package (or path dependency) that is a git submodule changes when its commit is bumped; git reports that as the directory itself, which maps to the package.
- **Symlinked lock file:** a lock file that is a symlink belongs to the workspace next to the symlink, and a change to the file it points to counts as a change to that workspace's lock. Pointing the symlink at a different file reports every package, whatever the symlink is named and even if the new file is outside the repository, since there is no single earlier lock to compare against. Two workspaces can share one lock through symlinks; each is analyzed separately.
- **Root package:** a package whose source is the workspace root itself (`.`), such as a virtual workspace root, is never matched to files, since it would otherwise match every file in the repo. It's also left out of the result.
- **Dependency cycles:** the traversal tracks visited packages, so cycles terminate.

### Path dependencies

A workspace member can depend on a local package that isn't a workspace member, through a path source:

```toml
[tool.uv.sources]
util = { path = "../../libs/util", editable = true }
```

uv records such packages in `uv.lock` with their directory, and difftrace treats them as part of the graph: a change to a file under `libs/util/` affects every member that depends on `util`, directly or transitively, including through third-party packages (a member that uses `requests`, which uses a local `urllib3`, depends on `urllib3`). The path dependency itself is never reported, since it isn't a workspace member and has no place in a per-member matrix. It counts as a dependency, not a direct change, so `--direct-only` leaves its dependents out.

This also covers a local wheel or sdist file (`{ path = "vendor/pkg-1.0-py3-none-any.whl" }`), and a dependency with a different path per platform (several sources with `marker`s): a change under any of its paths counts.

A path dependency that only the workspace root uses, such as a tool in the root's `dev` dependency group, can't be scoped to any package. A change to it reports every package, as [lock scoping](#lock-scoping) does for root tooling.

The path can point anywhere in the repository, including into another workspace's directory. Paths outside the repository are ignored, since git reports no changes there.

## Compatibility

| | Supported |
|---|---|
| Python | 3.11+ (CI tests 3.11–3.15) |
| `uv.lock` | format version 1, from uv 0.4.30 through current releases |

CI runs the tests against uv 0.4.30, 0.6.14, and the latest release.

## License

MIT
