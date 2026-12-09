import logging
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from difftrace.diff import (
    filter_excluded_extensions,
    get_changed_files,
    get_git_root,
    get_merge_base,
    map_files_to_packages,
    normalize_extensions,
    read_lock_at_ref,
    route_files_to_workspaces,
)
from difftrace.graph import DependencyGraph, Workspace, WorkspacePackage


class TestGetGitRoot:
    @patch("difftrace.diff.subprocess.run")
    def test_returns_path(self, mock_run):
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = "/home/user/repo\n"
        result = get_git_root()
        assert result == Path("/home/user/repo")
        mock_run.assert_called_once()

    @patch("difftrace.diff.subprocess.run")
    def test_not_a_git_repo(self, mock_run):
        mock_run.return_value.returncode = 128
        mock_run.return_value.stderr = "fatal: not a git repository"
        with pytest.raises(ValueError, match="Not a git repository"):
            get_git_root()

    @patch("difftrace.diff.subprocess.run")
    def test_git_root_timeout(self, mock_run):
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="git", timeout=30)
        with pytest.raises(RuntimeError, match="timed out after 30 seconds"):
            get_git_root()


class TestGetChangedFiles:
    @patch("difftrace.diff.subprocess.run")
    def test_returns_file_list(self, mock_run):
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = (
            "packages/api/src/main.py\x00packages/shared/lib.py\x00"
        )
        result = get_changed_files("origin/main")
        assert result == ["packages/api/src/main.py", "packages/shared/lib.py"]

    @patch("difftrace.diff.subprocess.run")
    def test_empty_diff(self, mock_run):
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = ""
        result = get_changed_files("origin/main")
        assert result == []

    @patch("difftrace.diff.subprocess.run")
    def test_bad_ref(self, mock_run):
        mock_run.return_value.returncode = 128
        mock_run.return_value.stderr = "fatal: unknown revision 'nope'"
        with pytest.raises(ValueError, match="Could not resolve ref"):
            get_changed_files("nope")

    @patch("difftrace.diff.subprocess.run")
    def test_bad_ref_includes_fetch_depth_hint(self, mock_run):
        mock_run.return_value.returncode = 128
        mock_run.return_value.stderr = "fatal: unknown revision 'origin/main'"
        with pytest.raises(ValueError, match="fetch-depth: 0"):
            get_changed_files("origin/main")

    @patch("difftrace.diff.subprocess.run")
    def test_unreachable_sha_is_unresolvable(self, mock_run):
        mock_run.return_value.returncode = 128
        mock_run.return_value.stdout = ""
        mock_run.return_value.stderr = (
            "fatal: Invalid symmetric difference expression abc...HEAD"
        )
        with pytest.raises(ValueError, match="Could not resolve ref"):
            get_changed_files("abc")

    @patch("difftrace.diff.subprocess.run")
    def test_other_git_failure_is_runtime_error(self, mock_run):
        mock_run.return_value.returncode = 128
        mock_run.return_value.stdout = ""
        mock_run.return_value.stderr = "fatal: something else broke"
        with pytest.raises(RuntimeError, match="git diff failed: fatal: something"):
            get_changed_files("origin/main")

    @patch("difftrace.diff.subprocess.run")
    def test_no_merge_base_hint(self, mock_run):
        mock_run.return_value.returncode = 128
        mock_run.return_value.stdout = ""
        mock_run.return_value.stderr = "fatal: origin/main...HEAD: no merge base"
        with pytest.raises(ValueError, match="no common ancestor"):
            get_changed_files("origin/main")

    @patch("difftrace.diff.subprocess.run")
    def test_uses_no_renames_and_nul_separators(self, mock_run):
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = "a b/c.py\x00caf\u00e9.py\x00"
        assert get_changed_files("origin/main") == ["a b/c.py", "caf\u00e9.py"]
        diff_args = mock_run.call_args[0][0]
        assert "--no-renames" in diff_args
        assert "-z" in diff_args

    @patch("difftrace.diff.subprocess.run")
    def test_changed_files_timeout(self, mock_run):
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="git", timeout=30)
        with pytest.raises(RuntimeError, match="timed out after 30 seconds"):
            get_changed_files("origin/main")

    def test_invalid_base_ref_empty(self):
        with pytest.raises(ValueError, match="must not be empty"):
            get_changed_files("")

    def test_invalid_base_ref_null_byte(self):
        with pytest.raises(ValueError, match="must not contain null bytes"):
            get_changed_files("origin/main\x00exploit")

    @patch("difftrace.diff._resolve_sha")
    @patch("difftrace.diff.subprocess.run")
    def test_same_commit_warns(self, mock_run, mock_resolve, caplog):
        """When base and HEAD resolve to the same SHA, a warning is logged."""
        mock_resolve.return_value = "abc123def456"
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = ""
        with caplog.at_level(logging.WARNING, logger="difftrace.diff"):
            result = get_changed_files("origin/main")
        assert result == []
        assert "same commit" in caplog.text
        assert "abc123def456" in caplog.text

    @patch("difftrace.diff._resolve_sha")
    @patch("difftrace.diff.subprocess.run")
    def test_different_commits_no_warning(self, mock_run, mock_resolve, caplog):
        """When base and HEAD resolve to different SHAs, no warning is logged."""
        mock_resolve.side_effect = ["aaa111", "bbb222"]
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = "packages/api/main.py\x00"
        with caplog.at_level(logging.WARNING, logger="difftrace.diff"):
            result = get_changed_files("origin/main")
        assert result == ["packages/api/main.py"]
        assert "same commit" not in caplog.text

    @patch("difftrace.diff._resolve_sha")
    @patch("difftrace.diff.subprocess.run")
    def test_unresolvable_ref_no_warning(self, mock_run, mock_resolve, caplog):
        """When a ref can't be resolved, skip the warning (let git diff handle it)."""
        mock_resolve.return_value = None
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = ""
        with caplog.at_level(logging.WARNING, logger="difftrace.diff"):
            get_changed_files("origin/main")
        assert "same commit" not in caplog.text


class TestReadLockAtRef:
    @patch("difftrace.diff.subprocess.run")
    def test_returns_content(self, mock_run):
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = "version = 1\n"
        result = read_lock_at_ref("origin/main", "uv.lock")
        assert result == "version = 1\n"
        args = mock_run.call_args[0][0]
        assert args == ["git", "show", "origin/main:uv.lock"]

    @patch("difftrace.diff.subprocess.run")
    def test_missing_object_returns_none(self, mock_run):
        """A path absent at the ref (newly added lock) yields None, not an error."""
        mock_run.return_value.returncode = 128
        mock_run.return_value.stderr = "fatal: path 'uv.lock' does not exist"
        assert read_lock_at_ref("origin/main", "uv.lock") is None

    @patch("difftrace.diff.subprocess.run")
    def test_nested_path(self, mock_run):
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = "version = 1\n"
        read_lock_at_ref("abc123", "python/uv.lock")
        args = mock_run.call_args[0][0]
        assert args == ["git", "show", "abc123:python/uv.lock"]

    @patch("difftrace.diff.subprocess.run")
    def test_timeout_raises(self, mock_run):
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="git", timeout=30)
        with pytest.raises(RuntimeError, match="timed out after 30 seconds"):
            read_lock_at_ref("origin/main", "uv.lock")


class TestGetMergeBase:
    @patch("difftrace.diff.subprocess.run")
    def test_returns_sha(self, mock_run):
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = "abc123\n"
        assert get_merge_base("origin/main") == "abc123"
        assert mock_run.call_args[0][0] == ["git", "merge-base", "origin/main", "HEAD"]

    @patch("difftrace.diff.subprocess.run")
    def test_no_merge_base_returns_none(self, mock_run):
        mock_run.return_value.returncode = 1
        mock_run.return_value.stdout = ""
        mock_run.return_value.stderr = ""
        assert get_merge_base("origin/main") is None

    @patch("difftrace.diff.subprocess.run")
    def test_timeout_raises(self, mock_run):
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="git", timeout=30)
        with pytest.raises(RuntimeError, match="timed out after 30 seconds"):
            get_merge_base("origin/main")


class TestRefValidation:
    @pytest.mark.parametrize(
        "call",
        [
            lambda: get_changed_files("--output=x"),
            lambda: get_merge_base("-x"),
            lambda: read_lock_at_ref("--output=x", "uv.lock"),
        ],
        ids=["diff", "merge-base", "show"],
    )
    def test_leading_dash_rejected(self, call):
        with pytest.raises(ValueError, match="must not start with '-'"):
            call()


class TestMapFilesToPackages:
    def _make_packages(self):
        return {
            "api": WorkspacePackage(name="api", source_path="packages/api"),
            "shared": WorkspacePackage(name="shared", source_path="packages/shared"),
            "worker": WorkspacePackage(name="worker", source_path="packages/worker"),
        }

    def test_basic_mapping(self):
        packages = self._make_packages()
        changed, test_all = map_files_to_packages(
            ["packages/api/src/main.py"], packages
        )
        assert changed == {"api"}
        assert test_all is False

    def test_multiple_packages(self):
        packages = self._make_packages()
        changed, test_all = map_files_to_packages(
            ["packages/api/src/main.py", "packages/shared/lib.py"], packages
        )
        assert changed == {"api", "shared"}
        assert test_all is False

    def test_root_pyproject_triggers_test_all(self):
        packages = self._make_packages()
        _changed, test_all = map_files_to_packages(["pyproject.toml"], packages)
        assert test_all is True

    def test_uv_lock_triggers_test_all(self):
        packages = self._make_packages()
        _changed, test_all = map_files_to_packages(["uv.lock"], packages)
        assert test_all is True

    def test_github_dir_triggers_test_all(self):
        packages = self._make_packages()
        _changed, test_all = map_files_to_packages(
            [".github/workflows/ci.yml"], packages
        )
        assert test_all is True

    def test_sub_package_pyproject_no_trigger(self):
        packages = self._make_packages()
        changed, test_all = map_files_to_packages(
            ["packages/api/pyproject.toml"], packages
        )
        assert changed == {"api"}
        assert test_all is False

    def test_virtual_root_skipped(self):
        packages = {
            "myproject": WorkspacePackage(name="myproject", source_path="."),
            "api": WorkspacePackage(name="api", source_path="packages/api"),
        }
        changed, _test_all = map_files_to_packages(["packages/api/main.py"], packages)
        assert changed == {"api"}
        # Virtual root should not match
        assert "myproject" not in changed

    def test_no_match(self):
        packages = self._make_packages()
        changed, test_all = map_files_to_packages(["some/random/file.txt"], packages)
        assert changed == set()
        assert test_all is False

    def test_prefix_no_false_match(self):
        """'packages/api-extra/foo.py' should NOT match 'packages/api'."""
        packages = self._make_packages()
        changed, _test_all = map_files_to_packages(
            ["packages/api-extra/foo.py"], packages
        )
        assert changed == set()

    def test_custom_root_trigger(self):
        packages = self._make_packages()
        _changed, test_all = map_files_to_packages(
            ["Dockerfile"],
            packages,
            root_triggers={"Dockerfile"},
            dir_triggers=set(),
        )
        assert test_all is True

    def test_custom_dir_trigger(self):
        packages = self._make_packages()
        _changed, test_all = map_files_to_packages(
            ["docker/compose.yml"],
            packages,
            root_triggers=set(),
            dir_triggers={"docker/"},
        )
        assert test_all is True

    def test_custom_triggers_override_defaults(self):
        """When custom triggers are passed, defaults are not used."""
        packages = self._make_packages()
        _, test_all = map_files_to_packages(
            ["pyproject.toml"],
            packages,
            root_triggers=set(),
            dir_triggers=set(),
        )
        assert test_all is False

    def test_glob_root_trigger(self):
        """Glob pattern 'Dockerfile.*' matches 'Dockerfile.prod'."""
        packages = self._make_packages()
        _, test_all = map_files_to_packages(
            ["Dockerfile.prod"],
            packages,
            root_triggers={"Dockerfile.*"},
            dir_triggers=set(),
        )
        assert test_all is True

    def test_glob_no_false_match(self):
        """Glob pattern 'Dockerfile.*' should not match 'README.md'."""
        packages = self._make_packages()
        _, test_all = map_files_to_packages(
            ["README.md"],
            packages,
            root_triggers={"Dockerfile.*"},
            dir_triggers=set(),
        )
        assert test_all is False

    def test_glob_question_mark(self):
        """Glob pattern 'config.?' matches 'config.a'."""
        packages = self._make_packages()
        _, test_all = map_files_to_packages(
            ["config.a"],
            packages,
            root_triggers={"config.?"},
            dir_triggers=set(),
        )
        assert test_all is True

    def test_unicode_file_path(self):
        """Non-ASCII file paths are matched correctly."""
        packages = {
            "api": WorkspacePackage(name="api", source_path="packages/api"),
        }
        changed, test_all = map_files_to_packages(
            ["packages/api/données/fichier.py"],
            packages,
        )
        assert changed == {"api"}
        assert test_all is False


class TestDirectoryMatching:
    def test_directory_path_itself_matches_package(self):
        """A submodule bump is reported as the directory, with no slash."""
        pkgs = {"ext": WorkspacePackage(name="ext", source_path="packages/ext")}
        assert map_files_to_packages(["packages/ext"], pkgs)[0] == {"ext"}
        assert map_files_to_packages(["packages/extra"], pkgs)[0] == set()

    def test_glob_directory_trigger(self):
        _, test_all = map_files_to_packages(
            ["config/x.yml"], {}, root_triggers=set(), dir_triggers={"conf*/"}
        )
        assert test_all is True
        _, test_all = map_files_to_packages(
            ["src/config/x.yml"], {}, root_triggers=set(), dir_triggers={"conf*/"}
        )
        assert test_all is False


class TestGlobTriggerCase:
    def test_glob_trigger_is_case_sensitive(self):
        """Globs match case-sensitively on every OS, like exact triggers do."""
        _, test_all = map_files_to_packages(["SETUP.CFG"], {}, root_triggers={"*.cfg"})
        assert test_all is False
        _, test_all = map_files_to_packages(["setup.cfg"], {}, root_triggers={"*.cfg"})
        assert test_all is True


class TestRouteFilesToWorkspaces:
    def _make_ws(self, root: Path) -> Workspace:
        return Workspace(
            lock_path=root / "uv.lock",
            workspace_root=root,
            graph=DependencyGraph(),
        )

    def test_single_workspace_at_root(self, tmp_path):
        ws = self._make_ws(tmp_path)
        per_ws, leftover = route_files_to_workspaces(
            ["packages/api/main.py", "README.md"], tmp_path, [ws]
        )
        assert per_ws == [["packages/api/main.py", "README.md"]]
        assert leftover == []

    def test_multi_workspace_routing(self, tmp_path):
        py_ws = self._make_ws(tmp_path / "python")
        py2_ws = self._make_ws(tmp_path / "python2")
        per_ws, leftover = route_files_to_workspaces(
            [
                "python/packages/api/main.py",
                "python2/packages/worker/main.py",
                "pyproject.toml",
                ".github/ci.yml",
            ],
            tmp_path,
            [py_ws, py2_ws],
        )
        assert per_ws[0] == ["packages/api/main.py"]
        assert per_ws[1] == ["packages/worker/main.py"]
        assert leftover == ["pyproject.toml", ".github/ci.yml"]

    def test_longest_prefix_match(self, tmp_path):
        """A file under a deeply nested workspace should not match a shallower one."""
        outer = self._make_ws(tmp_path)
        inner = self._make_ws(tmp_path / "nested")
        per_ws, leftover = route_files_to_workspaces(
            ["nested/packages/api/main.py", "top-level.py"],
            tmp_path,
            [outer, inner],
        )
        assert per_ws[0] == ["top-level.py"]
        assert per_ws[1] == ["packages/api/main.py"]
        assert leftover == []

    def test_file_equal_to_workspace_root(self, tmp_path):
        ws = self._make_ws(tmp_path / "python")
        per_ws, leftover = route_files_to_workspaces(["python"], tmp_path, [ws])
        assert per_ws[0] == ["."]
        assert leftover == []

    def test_no_match_goes_to_leftover(self, tmp_path):
        ws = self._make_ws(tmp_path / "python")
        per_ws, leftover = route_files_to_workspaces(["other/file.py"], tmp_path, [ws])
        assert per_ws[0] == []
        assert leftover == ["other/file.py"]

    def test_prefix_no_false_match(self, tmp_path):
        """'python-extra/x' should not match workspace at 'python/'."""
        ws = self._make_ws(tmp_path / "python")
        per_ws, leftover = route_files_to_workspaces(
            ["python-extra/foo.py"], tmp_path, [ws]
        )
        assert per_ws[0] == []
        assert leftover == ["python-extra/foo.py"]

    def test_workspace_outside_git_root_ignored(self, tmp_path):
        """A workspace whose root isn't under the git root never matches files."""
        outside = tmp_path / "outside"
        outside.mkdir()
        git_root = tmp_path / "repo"
        git_root.mkdir()
        inside_ws = self._make_ws(git_root / "python")
        outside_ws = self._make_ws(outside)

        per_ws, leftover = route_files_to_workspaces(
            ["python/packages/api/main.py", "stray.py"],
            git_root,
            [outside_ws, inside_ws],
        )
        assert per_ws[0] == []  # outside_ws never matches
        assert per_ws[1] == ["packages/api/main.py"]
        assert leftover == ["stray.py"]


class TestNormalizeExtensions:
    def test_none(self):
        assert normalize_extensions(None) == set()

    def test_empty(self):
        assert normalize_extensions([]) == set()

    def test_adds_leading_dot(self):
        assert normalize_extensions(["md"]) == {".md"}

    def test_keeps_leading_dot(self):
        assert normalize_extensions([".md"]) == {".md"}

    def test_lowercases(self):
        assert normalize_extensions(["MD", ".TxT"]) == {".md", ".txt"}

    def test_strips_whitespace(self):
        assert normalize_extensions(["  md  ", " .txt "]) == {".md", ".txt"}

    def test_drops_empty(self):
        assert normalize_extensions(["", "   ", "md"]) == {".md"}


class TestFilterExcludedExtensions:
    def test_no_excluded_returns_input(self):
        files = ["a.py", "b.md"]
        assert filter_excluded_extensions(files, set()) == files

    def test_drops_matching(self):
        files = ["src/main.py", "README.md", "docs/notes.md"]
        result = filter_excluded_extensions(files, {".md"})
        assert result == ["src/main.py"]

    def test_case_insensitive(self):
        files = ["README.MD", "notes.Md", "code.py"]
        result = filter_excluded_extensions(files, {".md"})
        assert result == ["code.py"]

    def test_no_extension_kept(self):
        """A file with no extension (e.g. 'Makefile') should never be filtered."""
        files = ["Makefile", "Dockerfile", "src/main.py"]
        result = filter_excluded_extensions(files, {".md"})
        assert result == files

    def test_only_last_suffix_matched(self):
        """`.tar.gz` is matched as `.gz`; excluding `.tar` doesn't drop it."""
        files = ["archive.tar.gz"]
        assert filter_excluded_extensions(files, {".tar"}) == ["archive.tar.gz"]
        assert filter_excluded_extensions(files, {".gz"}) == []

    def test_multiple_extensions(self):
        files = ["a.md", "b.txt", "c.py", "d.rst"]
        result = filter_excluded_extensions(files, {".md", ".txt"})
        assert result == ["c.py", "d.rst"]
