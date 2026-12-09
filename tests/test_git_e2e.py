"""End-to-end tests against real git repositories.

The rest of the suite mostly mocks ``subprocess.run``; these build a small
repository in ``tmp_path`` and run the real pipeline, so they catch behavior
that only real git output exhibits (rename detection, path quoting, merge
bases).
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import pytest

from difftrace.cli import build_parser, run

TWO_PKG_LOCK = """\
version = 1

[manifest]
members = ["api", "core"]

[[package]]
name = "api"
version = "0.1.0"
source = { editable = "packages/api" }
dependencies = [{ name = "core" }]

[[package]]
name = "core"
version = "0.1.0"
source = { editable = "packages/core" }
"""

WORKER_LOCK = """\
version = 1

[manifest]
members = ["worker"]

[[package]]
name = "worker"
version = "0.1.0"
source = { editable = "packages/worker" }
"""

PATH_DEP_LOCK = """\
version = 1

[manifest]
members = ["app", "root"]

[[package]]
name = "app"
version = "0.1"
source = { editable = "packages/app" }
dependencies = [{ name = "util" }]

[[package]]
name = "root"
version = "0"
source = { virtual = "." }

[[package]]
name = "util"
version = "0.1"
source = { editable = "libs/util" }
"""

LOCKSCOPE_LOCK = """\
version = 1
requires-python = ">=3.11"

[manifest]
members = ["api", "core"]

[[package]]
name = "api"
version = "0.1.0"
source = { editable = "packages/api" }
dependencies = [{ name = "requests" }]

[[package]]
name = "core"
version = "0.1.0"
source = { editable = "packages/core" }
dependencies = [{ name = "numpy" }]

[[package]]
name = "numpy"
version = "1.26.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "requests"
version = "2.31.0"
source = { registry = "https://pypi.org/simple" }
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def write(repo: Path, rel: str, text: str = "x\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def commit(repo: Path, msg: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    return root


def difftrace(repo: Path, *argv: str) -> dict:
    args = build_parser().parse_args(["--base", "base", *argv])
    return run(args)


def lock_args(repo: Path, *locks: str) -> list[str]:
    out: list[str] = []
    for lock in locks:
        out += ["--lock-file", str(repo / lock)]
    return out


class TestDiffParsing:
    def test_moved_file_marks_both_packages(self, repo):
        """A rename is a delete in the old package and an add in the new one."""
        write(repo, "uv.lock", TWO_PKG_LOCK)
        write(repo, "packages/core/util.py", "def f():\n    return 1\n")
        write(repo, "packages/api/__init__.py")
        commit(repo, "base")
        git(repo, "branch", "base")
        git(repo, "mv", "packages/core/util.py", "packages/api/util.py")
        commit(repo, "move")

        result = difftrace(repo, *lock_args(repo, "uv.lock"), "--direct-only")
        assert result["directly_changed"] == ["api", "core"]

    def test_non_ascii_path_is_matched(self, repo):
        write(repo, "uv.lock", TWO_PKG_LOCK)
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "packages/core/café.py")
        commit(repo, "unicode")

        result = difftrace(repo, *lock_args(repo, "uv.lock"))
        assert result["directly_changed"] == ["core"]
        assert result["changed_files"] == ["packages/core/café.py"]

    def test_base_starting_with_dash_is_rejected(self, repo):
        write(repo, "uv.lock", TWO_PKG_LOCK)
        commit(repo, "base")
        args = build_parser().parse_args(
            ["--base=--output=pwned", *lock_args(repo, "uv.lock")]
        )
        with pytest.raises(ValueError, match="must not start with '-'"):
            run(args)
        assert not (repo / "pwned").exists()


class TestGlobalTriggerWithoutRootWorkspace:
    """A repo-root trigger when no workspace sits at the repo root."""

    def test_multi_lock_direct_only_reports_everything(self, repo):
        write(repo, "python/uv.lock", TWO_PKG_LOCK)
        write(repo, "python2/uv.lock", WORKER_LOCK)
        write(repo, ".github/ci.yml")
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, ".github/ci.yml", "changed\n")
        commit(repo, "ci")

        result = difftrace(
            repo,
            *lock_args(repo, "python/uv.lock", "python2/uv.lock"),
            "--direct-only",
        )
        assert result["test_all"] is True
        expected = [
            {"name": "api", "workspace": "python"},
            {"name": "core", "workspace": "python"},
            {"name": "worker", "workspace": "python2"},
        ]
        assert result["affected"] == expected
        assert result["directly_changed"] == expected

    def test_single_subdir_lock_marks_all_direct_and_lists_root_file(self, repo):
        write(repo, "python/uv.lock", TWO_PKG_LOCK)
        write(repo, ".github/ci.yml")
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, ".github/ci.yml", "changed\n")
        write(repo, "python/packages/core/x.py")
        commit(repo, "ci")

        result = difftrace(repo, *lock_args(repo, "python/uv.lock"), "--detailed")
        assert result["test_all"] is True
        assert result["directly_changed"] == ["api", "core"]
        # Keys are git-root-relative, and files outside the workspace are listed.
        assert result["file_mapping"] == {
            ".github/ci.yml": None,
            "python/packages/core/x.py": "core",
        }


class TestPathDependencies:
    def test_change_in_path_dependency_reaches_dependents(self, repo):
        write(repo, "uv.lock", PATH_DEP_LOCK)
        write(repo, "libs/util/src/util/__init__.py")
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "libs/util/src/util/__init__.py", "changed\n")
        commit(repo, "util")

        result = difftrace(repo, *lock_args(repo, "uv.lock"), "--detailed")
        assert result["affected"] == ["app"]
        # util isn't a workspace member, so it is never reported itself.
        assert result["directly_changed"] == []
        assert result["file_mapping"] == {"libs/util/src/util/__init__.py": "util"}

    def test_direct_only_skips_path_dependency_dependents(self, repo):
        write(repo, "uv.lock", PATH_DEP_LOCK)
        write(repo, "libs/util/a.py")
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "libs/util/a.py", "changed\n")
        commit(repo, "util")

        result = difftrace(repo, *lock_args(repo, "uv.lock"), "--direct-only")
        assert result["affected"] == []

    def test_path_dependency_outside_workspace_root(self, repo):
        """python2's worker depends on a library that lives under python/."""
        lock = WORKER_LOCK.replace(
            'source = { editable = "packages/worker" }',
            'source = { editable = "packages/worker" }\n'
            'dependencies = [{ name = "shared-lib" }]',
        )
        lock += (
            "\n[[package]]\n"
            'name = "shared-lib"\n'
            'version = "0.1.0"\n'
            'source = { directory = "../python/libs/shared-lib" }\n'
        )
        write(repo, "python/uv.lock", TWO_PKG_LOCK)
        write(repo, "python2/uv.lock", lock)
        write(repo, "python/libs/shared-lib/mod.py")
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "python/libs/shared-lib/mod.py", "changed\n")
        commit(repo, "lib")

        result = difftrace(
            repo,
            *lock_args(repo, "python/uv.lock", "python2/uv.lock"),
            "--detailed",
        )
        assert result["affected"] == [{"name": "worker", "workspace": "python2"}]
        assert result["file_mapping"] == {
            "python/libs/shared-lib/mod.py": "python2/shared-lib"
        }


class TestLockScopeMergeBase:
    def test_base_branch_lock_changes_after_fork_are_ignored(self, repo):
        """Only the branch's own lock change counts, not main's since the fork."""
        write(repo, "uv.lock", LOCKSCOPE_LOCK)
        commit(repo, "base")
        git(repo, "branch", "feature")

        # main moves on: numpy bump (would affect core).
        write(
            repo,
            "uv.lock",
            LOCKSCOPE_LOCK.replace('version = "1.26.0"', 'version = "1.26.4"'),
        )
        commit(repo, "main bumps numpy")
        git(repo, "branch", "base")

        # feature bumps requests only (affects api).
        git(repo, "checkout", "-q", "feature")
        write(
            repo,
            "uv.lock",
            LOCKSCOPE_LOCK.replace('version = "2.31.0"', 'version = "2.32.0"'),
        )
        commit(repo, "feature bumps requests")

        result = difftrace(repo, *lock_args(repo, "uv.lock"), "--lock-scope")
        assert result["test_all"] is False
        assert result["affected"] == ["api"]


class TestExclude:
    def _two_workspaces(self, repo: Path) -> None:
        write(repo, "python/uv.lock", TWO_PKG_LOCK)
        write(repo, "python2/uv.lock", TWO_PKG_LOCK)
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "python/packages/core/x.py")
        write(repo, "python2/packages/core/x.py")
        commit(repo, "change")

    def test_names_are_normalized(self, repo):
        self._two_workspaces(repo)
        result = difftrace(
            repo,
            *lock_args(repo, "python/uv.lock", "python2/uv.lock"),
            "--exclude",
            "API",
        )
        assert {e["name"] for e in result["affected"]} == {"core"}

    def test_workspace_qualified_exclude(self, repo):
        self._two_workspaces(repo)
        result = difftrace(
            repo,
            *lock_args(repo, "python/uv.lock", "python2/uv.lock"),
            "--exclude",
            "python2/api",
        )
        assert result["affected"] == [
            {"name": "api", "workspace": "python"},
            {"name": "core", "workspace": "python"},
            {"name": "core", "workspace": "python2"},
        ]

    def test_unknown_exclude_warns(self, repo, caplog):
        self._two_workspaces(repo)
        with caplog.at_level(logging.WARNING, logger="difftrace.cli"):
            difftrace(
                repo,
                *lock_args(repo, "python/uv.lock", "python2/uv.lock"),
                "--exclude",
                "nope",
                "--exclude",
                "python3/api",
            )
        assert "--exclude nope matches no workspace package" in caplog.text
        assert "--exclude python3/api matches no package" in caplog.text


class TestPathDependencyEdgeCases:
    def test_path_dependency_outside_repo_is_ignored(self, repo):
        """A path outside the repository never matches a changed file."""
        lock = PATH_DEP_LOCK.replace(
            'source = { editable = "libs/util" }',
            'source = { editable = "../../elsewhere/util" }',
        )
        write(repo, "uv.lock", lock)
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "elsewhere/util/x.py")
        commit(repo, "unrelated dir with a similar name")

        result = difftrace(repo, *lock_args(repo, "uv.lock"), "--detailed")
        assert result["affected"] == []
        assert result["file_mapping"] == {"elsewhere/util/x.py": None}

    def test_blank_exclude_is_ignored(self, repo):
        write(repo, "uv.lock", TWO_PKG_LOCK)
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "packages/core/x.py")
        commit(repo, "change")

        result = difftrace(repo, *lock_args(repo, "uv.lock"), "--exclude", " ")
        assert result["affected"] == ["api", "core"]


class TestSecondPassRegressions:
    def test_submodule_bump_maps_to_its_package(self, repo, tmp_path):
        """git reports a submodule bump as the bare directory path."""
        sub = tmp_path / "ext-src"
        sub.mkdir()
        git(sub, "init", "-q", "-b", "main")
        write(sub, "x.py")
        commit(sub, "one")
        lock = TWO_PKG_LOCK.replace('"packages/core"', '"packages/ext"').replace(
            '"core"', '"ext"'
        )
        write(repo, "uv.lock", lock)
        git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
            str(sub), "packages/ext")  # fmt: skip
        commit(repo, "base")
        git(repo, "branch", "base")
        write(sub, "x.py", "two\n")
        commit(sub, "two")
        git(repo / "packages/ext", "pull", "-q", "origin", "main")
        commit(repo, "bump submodule")

        result = difftrace(repo, *lock_args(repo, "uv.lock"), "--detailed")
        assert result["directly_changed"] == ["ext"]
        assert result["affected"] == ["api", "ext"]
        assert result["file_mapping"] == {"packages/ext": "ext"}

    def test_unreachable_base_has_clear_error(self, repo):
        write(repo, "uv.lock", TWO_PKG_LOCK)
        commit(repo, "base")
        args = build_parser().parse_args(
            [
                "--base",
                "1234567890abcdef1234567890abcdef12345678",
                *lock_args(repo, "uv.lock"),
            ]
        )
        with pytest.raises(ValueError, match="Could not resolve ref"):
            run(args)

    def _symlinked_lock_repo(self, repo: Path) -> None:
        write(repo, "locks/uv.lock", TWO_PKG_LOCK)
        (repo / "uv.lock").symlink_to("locks/uv.lock")
        commit(repo, "base")
        git(repo, "branch", "base")

    def test_symlinked_lock_maps_files_from_symlink_dir(self, repo):
        self._symlinked_lock_repo(repo)
        write(repo, "packages/core/x.py")
        commit(repo, "change")
        result = difftrace(repo, *lock_args(repo, "uv.lock"))
        assert result["directly_changed"] == ["core"]
        assert result["affected"] == ["api", "core"]

    def test_symlinked_lock_target_change_is_a_lock_change(self, repo):
        self._symlinked_lock_repo(repo)
        write(repo, "locks/uv.lock", TWO_PKG_LOCK + "# relocked\n")
        commit(repo, "relock")
        assert difftrace(repo, *lock_args(repo, "uv.lock"))["test_all"] is True
        # Under --lock-scope the target is diffed instead; a comment is inert.
        scoped = difftrace(repo, *lock_args(repo, "uv.lock"), "--lock-scope")
        assert scoped["test_all"] is False
        assert scoped["affected"] == []

    def test_glob_directory_trigger(self, repo):
        write(repo, "uv.lock", TWO_PKG_LOCK)
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "config/x.yml")
        commit(repo, "config")
        result = difftrace(
            repo, *lock_args(repo, "uv.lock"), "--root-trigger", "conf*/"
        )
        assert result["test_all"] is True

    def test_lock_file_given_in_wrong_case(self, repo):
        probe = repo / "CaseProbe"
        probe.touch()
        if not (repo / "caseprobe").exists():
            pytest.skip("case-sensitive file system")
        probe.unlink()
        write(repo, "sub/uv.lock", TWO_PKG_LOCK)
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "sub/packages/core/x.py")
        commit(repo, "change")
        result = difftrace(repo, "--lock-file", str(repo / "Sub" / "uv.lock"))
        assert result["affected"] == ["api", "core"]


class TestPathsOutput:
    def test_paths_are_repo_relative_with_one_or_two_locks(self, repo, capsys):
        from difftrace.cli import _print_paths

        write(repo, "python/uv.lock", TWO_PKG_LOCK)
        write(repo, "python2/uv.lock", WORKER_LOCK)
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "python/packages/core/x.py")
        commit(repo, "change")

        _print_paths(difftrace(repo, *lock_args(repo, "python/uv.lock"), "--paths"))
        single = capsys.readouterr().out.split()
        _print_paths(
            difftrace(
                repo,
                *lock_args(repo, "python/uv.lock", "python2/uv.lock"),
                "--paths",
            )
        )
        multi = capsys.readouterr().out.split()
        assert single == multi == ["python/packages/api", "python/packages/core"]

    def test_paths_with_test_all_flag(self, repo, capsys):
        from difftrace.cli import _print_paths

        write(repo, "python/uv.lock", TWO_PKG_LOCK)
        commit(repo, "base")
        _print_paths(
            difftrace(repo, *lock_args(repo, "python/uv.lock"), "--paths", "--test-all")
        )
        assert capsys.readouterr().out.split() == [
            "python/packages/api",
            "python/packages/core",
        ]


MARKER_SPLIT_LOCK = """\
version = 1

[manifest]
members = ["api"]

[[package]]
name = "api"
version = "0.1"
source = { editable = "packages/api" }
dependencies = [
    { name = "util", marker = "sys_platform == 'linux'" },
    { name = "util", marker = "sys_platform != 'linux'" },
]

[[package]]
name = "util"
version = "0.1.0"
source = { directory = "libs/util-linux" }

[[package]]
name = "util"
version = "0.1.0"
source = { directory = "libs/util-other" }
"""


class TestThirdPassRegressions:
    @pytest.mark.parametrize("variant", ["util-linux", "util-other"])
    def test_every_marker_split_source_is_tracked(self, repo, variant):
        write(repo, "uv.lock", MARKER_SPLIT_LOCK)
        write(repo, f"libs/{variant}/m.py")
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, f"libs/{variant}/m.py", "changed\n")
        commit(repo, "change")
        assert difftrace(repo, *lock_args(repo, "uv.lock"))["affected"] == ["api"]

    def test_local_wheel_change_reaches_dependents(self, repo):
        lock = MARKER_SPLIT_LOCK.split('[[package]]\nname = "util"')[0].replace(
            '{ name = "util", marker = "sys_platform == \'linux\'" },\n'
            '    { name = "util", marker = "sys_platform != \'linux\'" },',
            '{ name = "vend" },',
        )
        lock += (
            '[[package]]\nname = "vend"\nversion = "0.1.0"\n'
            'source = { path = "vendor/vend-0.1.0-py3-none-any.whl" }\n'
        )
        write(repo, "uv.lock", lock)
        write(repo, "vendor/vend-0.1.0-py3-none-any.whl", "v1")
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "vendor/vend-0.1.0-py3-none-any.whl", "v2")
        commit(repo, "rebuild wheel")
        assert difftrace(repo, *lock_args(repo, "uv.lock"))["affected"] == ["api"]

    def test_root_only_path_dependency_affects_everything(self, repo):
        write(
            repo,
            "uv.lock",
            TWO_PKG_LOCK.replace(
                '[[package]]\nname = "api"',
                "[manifest.dependency-groups]\n"
                'dev = [{ name = "mytool", editable = "tools/mytool" }]\n\n'
                '[[package]]\nname = "mytool"\nversion = "0.1"\n'
                'source = { editable = "tools/mytool" }\n\n'
                '[[package]]\nname = "api"',
            ),
        )
        write(repo, "tools/mytool/t.py")
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "tools/mytool/t.py", "changed\n")
        commit(repo, "tool")
        result = difftrace(repo, *lock_args(repo, "uv.lock"))
        assert result["test_all"] is True
        assert result["affected"] == ["api", "core"]

    def test_symlinked_lock_retarget_under_lock_scope_falls_back(self, repo):
        write(repo, "locks/a.lock", TWO_PKG_LOCK)
        write(repo, "locks/b.lock", TWO_PKG_LOCK)
        (repo / "uv.lock").symlink_to("locks/a.lock")
        commit(repo, "base")
        git(repo, "branch", "base")
        (repo / "uv.lock").unlink()
        (repo / "uv.lock").symlink_to("locks/b.lock")
        commit(repo, "retarget")
        result = difftrace(repo, *lock_args(repo, "uv.lock"), "--lock-scope")
        assert result["test_all"] is True

    @pytest.mark.parametrize("trigger", [".python-version", "uv.toml"])
    def test_python_version_and_uv_toml_are_root_triggers(self, repo, trigger):
        write(repo, "uv.lock", TWO_PKG_LOCK)
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, trigger, "3.12\n")
        commit(repo, "env")
        assert difftrace(repo, *lock_args(repo, "uv.lock"))["test_all"] is True


class TestLockOutsideRepo:
    def test_lock_outside_repo_is_skipped_safely(self, repo, tmp_path):
        """A second lock outside the repository can't be diffed; it is ignored.

        Also covers --lock-scope with one changed and one unchanged lock in the
        repo: only the changed one is diffed.
        """
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        (outside / "uv.lock").write_text(PATH_DEP_LOCK, encoding="utf-8")
        write(repo, "python/uv.lock", TWO_PKG_LOCK)
        write(repo, "python2/uv.lock", WORKER_LOCK)
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "python/uv.lock", TWO_PKG_LOCK + "# relocked\n")
        commit(repo, "relock")

        result = difftrace(
            repo,
            *lock_args(repo, "python/uv.lock", "python2/uv.lock"),
            "--lock-file",
            str(outside / "uv.lock"),
            "--lock-scope",
        )
        assert result["test_all"] is False
        assert result["affected"] == []


THROUGH_REGISTRY_LOCK = """\
version = 1

[manifest]
members = ["app", "worker"]

[[package]]
name = "app"
version = "0.1"
source = { editable = "packages/app" }
dependencies = [{ name = "requests" }]

[[package]]
name = "worker"
version = "0.1"
source = { editable = "packages/worker" }
dependencies = [{ name = "urllib3" }]

[[package]]
name = "requests"
version = "2.31.0"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "urllib3" }]

[[package]]
name = "urllib3"
version = "2.0.0"
source = { editable = "libs/urllib3" }
"""


class TestCopilotReviewRegressions:
    """Follow-ups to the review of #17: each of these reported too little."""

    @pytest.mark.parametrize("scoped", [False, True])
    def test_custom_named_lock_symlink_retarget_affects_everything(self, repo, scoped):
        write(repo, "locks/a.lock", TWO_PKG_LOCK)
        write(repo, "locks/b.lock", TWO_PKG_LOCK)
        (repo / "custom.lock").symlink_to("locks/a.lock")
        commit(repo, "base")
        git(repo, "branch", "base")
        (repo / "custom.lock").unlink()
        (repo / "custom.lock").symlink_to("locks/b.lock")
        commit(repo, "retarget")
        extra = ["--lock-scope"] if scoped else []
        result = difftrace(repo, *lock_args(repo, "custom.lock"), *extra)
        assert result["test_all"] is True
        assert result["affected"] == ["api", "core"]

    def test_lock_symlink_retargeted_outside_repo_under_lock_scope(
        self, repo, tmp_path
    ):
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        (outside / "uv.lock").write_text(TWO_PKG_LOCK, encoding="utf-8")
        write(repo, "locks/uv.lock", TWO_PKG_LOCK)
        (repo / "uv.lock").symlink_to("locks/uv.lock")
        commit(repo, "base")
        git(repo, "branch", "base")
        (repo / "uv.lock").unlink()
        (repo / "uv.lock").symlink_to(outside / "uv.lock")
        commit(repo, "retarget outside")
        result = difftrace(repo, *lock_args(repo, "uv.lock"), "--lock-scope")
        assert result["test_all"] is True
        assert result["affected"] == ["api", "core"]

    def test_path_dependency_reached_through_registry_package(self, repo):
        """app → requests → local urllib3 still reaches app."""
        write(repo, "uv.lock", THROUGH_REGISTRY_LOCK)
        write(repo, "libs/urllib3/connection.py")
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "libs/urllib3/connection.py", "changed\n")
        commit(repo, "urllib3")
        result = difftrace(repo, *lock_args(repo, "uv.lock"))
        assert result["test_all"] is False
        assert result["affected"] == ["app", "worker"]

    def test_workspaces_sharing_one_lock_through_symlinks(self, repo):
        write(repo, "locks/uv.lock", TWO_PKG_LOCK)
        for ws in ("python", "python2"):
            (repo / ws).mkdir()
            (repo / ws / "uv.lock").symlink_to("../locks/uv.lock")
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "python2/packages/core/x.py")
        commit(repo, "change")
        result = difftrace(repo, *lock_args(repo, "python/uv.lock", "python2/uv.lock"))
        assert result["workspaces"] == ["python", "python2"]
        assert result["affected"] == [
            {"name": "api", "workspace": "python2"},
            {"name": "core", "workspace": "python2"},
        ]

    def test_member_required_by_root_tooling_keeps_its_deps_scoped(self, repo):
        """Root dev tool → registry package → member app → local util.

        app being reachable from the root must not make util root-only.
        """
        write(
            repo,
            "uv.lock",
            'version = 1\n\n[manifest]\nmembers = ["app", "worker"]\n'
            'dependency-groups = { dev = [{ name = "pkgtool" }] }\n\n'
            '[[package]]\nname = "app"\nversion = "0.1"\n'
            'source = { editable = "packages/app" }\n'
            'dependencies = [{ name = "util" }]\n\n'
            '[[package]]\nname = "worker"\nversion = "0.1"\n'
            'source = { editable = "packages/worker" }\n\n'
            '[[package]]\nname = "pkgtool"\nversion = "1.0"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
            'dependencies = [{ name = "app" }]\n\n'
            '[[package]]\nname = "util"\nversion = "0.1"\n'
            'source = { editable = "libs/util" }\n',
        )
        write(repo, "libs/util/u.py")
        commit(repo, "base")
        git(repo, "branch", "base")
        write(repo, "libs/util/u.py", "changed\n")
        commit(repo, "util")
        result = difftrace(repo, *lock_args(repo, "uv.lock"))
        assert result["test_all"] is False
        assert result["affected"] == ["app"]
