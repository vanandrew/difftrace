from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from difftrace.cli import (
    _normalize_lock_arg,
    _parse_triggers,
    _print_human,
    _source_display_path,
    _workspace_label,
    build_parser,
    main,
    run,
)
from difftrace.diff import DEFAULT_DIR_TRIGGERS, DEFAULT_ROOT_TRIGGERS


class TestBuildParser:
    def test_default_base(self):
        parser = build_parser()
        args = parser.parse_args([])
        assert args.base == "origin/main"

    def test_custom_base(self):
        parser = build_parser()
        args = parser.parse_args(["--base", "develop"])
        assert args.base == "develop"

    def test_mutually_exclusive_output(self):
        parser = build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["--json", "--names"])

    def test_default_lock_file(self):
        parser = build_parser()
        args = parser.parse_args([])
        assert args.lock_file is None

    def test_custom_lock_file(self):
        parser = build_parser()
        args = parser.parse_args(["--lock-file", "custom.lock"])
        assert args.lock_file == ["custom.lock"]

    def test_multiple_lock_files(self):
        parser = build_parser()
        args = parser.parse_args(
            ["--lock-file", "python/uv.lock", "--lock-file", "python2/uv.lock"]
        )
        assert args.lock_file == ["python/uv.lock", "python2/uv.lock"]

    def test_root_trigger_append(self):
        parser = build_parser()
        args = parser.parse_args(
            ["--root-trigger", "Dockerfile", "--root-trigger", "Makefile"]
        )
        assert args.root_trigger == ["Dockerfile", "Makefile"]

    def test_exclude_append(self):
        parser = build_parser()
        args = parser.parse_args(["--exclude", "api", "--exclude", "worker"])
        assert args.exclude == ["api", "worker"]

    def test_exclude_ext_append(self):
        parser = build_parser()
        args = parser.parse_args(["--exclude-ext", ".md", "--exclude-ext", "txt"])
        assert args.exclude_ext == [".md", "txt"]

    def test_verbose_flag(self):
        parser = build_parser()
        args = parser.parse_args(["--verbose"])
        assert args.verbose is True

    def test_verbose_short_flag(self):
        parser = build_parser()
        args = parser.parse_args(["-v"])
        assert args.verbose is True

    def test_no_dev_flag(self):
        parser = build_parser()
        args = parser.parse_args(["--no-dev"])
        assert args.no_dev is True

    def test_no_optional_flag(self):
        parser = build_parser()
        args = parser.parse_args(["--no-optional"])
        assert args.no_optional is True

    def test_direct_only_flag(self):
        parser = build_parser()
        args = parser.parse_args(["--direct-only"])
        assert args.direct_only is True

    def test_detailed_flag(self):
        parser = build_parser()
        args = parser.parse_args(["--detailed"])
        assert args.detailed is True

    def test_test_all_flag(self):
        parser = build_parser()
        args = parser.parse_args(["--test-all"])
        assert args.test_all is True

    def test_lock_scope_flag(self):
        parser = build_parser()
        args = parser.parse_args(["--lock-scope"])
        assert args.lock_scope is True

    def test_defaults(self):
        parser = build_parser()
        args = parser.parse_args([])
        assert args.json_output is False
        assert args.names is False
        assert args.paths is False
        assert args.no_dev is False
        assert args.no_optional is False
        assert args.direct_only is False
        assert args.test_all is False
        assert args.lock_scope is False
        assert args.detailed is False
        assert args.verbose is False
        assert args.root_trigger is None
        assert args.exclude is None
        assert args.exclude_ext is None


class TestParseTriggers:
    def test_no_extra(self):
        root, dirs = _parse_triggers(None)
        assert root == DEFAULT_ROOT_TRIGGERS
        assert dirs == DEFAULT_DIR_TRIGGERS

    def test_file_trigger(self):
        root, _dirs = _parse_triggers(["Dockerfile"])
        assert "Dockerfile" in root
        assert root >= DEFAULT_ROOT_TRIGGERS

    def test_dir_trigger(self):
        _root, dirs = _parse_triggers(["docker/"])
        assert "docker/" in dirs
        assert dirs >= DEFAULT_DIR_TRIGGERS

    def test_mixed_triggers(self):
        root, dirs = _parse_triggers(["Dockerfile", "docker/"])
        assert "Dockerfile" in root
        assert "docker/" in dirs


def _sha_result(sha: str):
    """Create a mock subprocess result for _resolve_sha calls."""
    return type("R", (), {"returncode": 0, "stdout": sha + "\n", "stderr": ""})()


SIMPLE_LOCK = """\
version = 1

[manifest]
members = ["api", "shared", "worker"]

[[package]]
name = "api"
version = "0.1.0"
source = { editable = "packages/api" }
dependencies = [
    { name = "shared" },
]

[[package]]
name = "shared"
version = "0.1.0"
source = { editable = "packages/shared" }
dependencies = []

[[package]]
name = "worker"
version = "0.1.0"
source = { editable = "packages/worker" }
dependencies = [
    { name = "shared" },
]
"""


class TestRun:
    def _make_args(self, tmp_path, **overrides):
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(SIMPLE_LOCK)

        parser = build_parser()
        defaults = parser.parse_args([])
        defaults.lock_file = str(lock_file)

        for k, v in overrides.items():
            setattr(defaults, k, v)
        return defaults

    @patch("difftrace.diff.subprocess.run")
    def test_basic_run(self, mock_run, tmp_path):
        # First call: get_git_root
        git_root_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": str(tmp_path) + "\n",
                "stderr": "",
            },
        )()
        # Second call: get_changed_files
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "packages/api/main.py\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        args = self._make_args(tmp_path)
        result = run(args)
        assert "api" in result["affected"]
        assert result["test_all"] is False

    @patch("difftrace.diff.subprocess.run")
    def test_direct_only(self, mock_run, tmp_path):
        git_root_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": str(tmp_path) + "\n",
                "stderr": "",
            },
        )()
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "packages/shared/lib.py\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        args = self._make_args(tmp_path, direct_only=True)
        result = run(args)
        # shared is directly changed; api/worker are transitive but excluded
        assert result["directly_changed"] == ["shared"]
        assert result["affected"] == ["shared"]

    @patch("difftrace.diff.subprocess.run")
    def test_test_all(self, mock_run, tmp_path):
        git_root_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": str(tmp_path) + "\n",
                "stderr": "",
            },
        )()
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "pyproject.toml\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        args = self._make_args(tmp_path)
        result = run(args)
        assert result["test_all"] is True
        assert set(result["affected"]) == {"api", "shared", "worker"}

    @patch("difftrace.diff.subprocess.run")
    def test_detailed_output(self, mock_run, tmp_path):
        git_root_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": str(tmp_path) + "\n",
                "stderr": "",
            },
        )()
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "packages/api/main.py\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        args = self._make_args(tmp_path, detailed=True)
        result = run(args)
        assert "file_mapping" in result
        assert result["file_mapping"]["packages/api/main.py"] == "api"

    @patch("difftrace.diff.subprocess.run")
    def test_exclude(self, mock_run, tmp_path):
        git_root_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": str(tmp_path) + "\n",
                "stderr": "",
            },
        )()
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "packages/shared/lib.py\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        args = self._make_args(tmp_path, exclude=["api"])
        result = run(args)
        # shared changed → api, worker are transitive. api is excluded.
        assert "api" not in result["affected"]
        assert "shared" in result["affected"]
        assert "worker" in result["affected"]

    @patch("difftrace.diff.subprocess.run")
    def test_exclude_ext_skips_root_trigger(self, mock_run, tmp_path):
        """A markdown change at the root should NOT trigger test_all when .md is excluded.

        Without the filter, `.github/foo.md` would match the `.github/` dir
        trigger and set test_all. With --exclude-ext .md it must be ignored
        entirely.
        """
        git_root_result = type(
            "R",
            (),
            {"returncode": 0, "stdout": str(tmp_path) + "\n", "stderr": ""},
        )()
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": ".github/notes.md\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        args = self._make_args(tmp_path, exclude_ext=[".md"])
        result = run(args)
        assert result["test_all"] is False
        assert result["affected"] == []

    @patch("difftrace.diff.subprocess.run")
    def test_exclude_ext_drops_package_files(self, mock_run, tmp_path):
        """Markdown changes inside a package should not mark it changed."""
        git_root_result = type(
            "R",
            (),
            {"returncode": 0, "stdout": str(tmp_path) + "\n", "stderr": ""},
        )()
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "packages/api/README.md\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        args = self._make_args(tmp_path, exclude_ext=["md"])
        result = run(args)
        assert result["affected"] == []
        assert result["directly_changed"] == []

    @patch("difftrace.diff.subprocess.run")
    def test_exclude_ext_keeps_other_changes(self, mock_run, tmp_path):
        """Non-excluded files in the same diff still flow through normally."""
        git_root_result = type(
            "R",
            (),
            {"returncode": 0, "stdout": str(tmp_path) + "\n", "stderr": ""},
        )()
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "packages/api/README.md\x00packages/api/main.py\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        args = self._make_args(tmp_path, exclude_ext=[".md"])
        result = run(args)
        assert "api" in result["affected"]
        assert result["test_all"] is False

    def test_test_all_flag(self, tmp_path):
        """--test-all skips git diff and returns all packages."""
        args = self._make_args(tmp_path, test_all=True)
        result = run(args)
        assert result["test_all"] is True
        assert set(result["affected"]) == {"api", "shared", "worker"}
        # Like a root trigger, --test-all marks every package as direct.
        assert result["directly_changed"] == ["api", "shared", "worker"]
        assert result["changed_files"] == []

    def test_test_all_with_exclude(self, tmp_path):
        """--test-all respects --exclude."""
        args = self._make_args(tmp_path, test_all=True, exclude=["api"])
        result = run(args)
        assert result["test_all"] is True
        assert "api" not in result["affected"]
        assert set(result["affected"]) == {"shared", "worker"}

    def test_test_all_excludes_virtual_roots(self, tmp_path):
        """--test-all excludes virtual root packages."""
        from tests.conftest import VIRTUAL_ROOT_LOCK

        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(VIRTUAL_ROOT_LOCK)
        parser = build_parser()
        defaults = parser.parse_args([])
        defaults.lock_file = str(lock_file)
        defaults.test_all = True
        result = run(defaults)
        assert "myproject" not in result["affected"]
        assert set(result["affected"]) == {"api", "lib"}

    @patch("difftrace.diff.subprocess.run")
    def test_no_dev(self, mock_run, tmp_path):
        git_root_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": str(tmp_path) + "\n",
                "stderr": "",
            },
        )()
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "packages/api/main.py\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        args = self._make_args(tmp_path, no_dev=True)
        result = run(args)
        assert "api" in result["affected"]

    @patch("difftrace.diff.subprocess.run")
    def test_no_optional(self, mock_run, tmp_path):
        git_root_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": str(tmp_path) + "\n",
                "stderr": "",
            },
        )()
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "packages/api/main.py\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        args = self._make_args(tmp_path, no_optional=True)
        result = run(args)
        assert "api" in result["affected"]


LOCKSCOPE_BASE = """\
version = 1
requires-python = ">=3.11"

[manifest]
members = ["api", "worker", "shared"]

[manifest.dependency-groups]
dev = [{ name = "pytest", specifier = ">=8" }]

[[package]]
name = "api"
version = "0.1.0"
source = { editable = "packages/api" }
dependencies = [
    { name = "shared" },
    { name = "requests" },
]

[[package]]
name = "worker"
version = "0.1.0"
source = { editable = "packages/worker" }
dependencies = [
    { name = "shared" },
]

[[package]]
name = "shared"
version = "0.1.0"
source = { editable = "packages/shared" }
dependencies = [
    { name = "numpy" },
]

[[package]]
name = "requests"
version = "2.31.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "numpy"
version = "1.26.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "pytest"
version = "8.0.0"
source = { registry = "https://pypi.org/simple" }
"""


def _result(stdout: str = "", returncode: int = 0, stderr: str = ""):
    return type(
        "R",
        (),
        {"returncode": returncode, "stdout": stdout, "stderr": stderr},
    )()


class TestLockScopeRun:
    """--lock-scope: diff uv.lock and map the change instead of test_all."""

    def _args(self, tmp_path, current_lock: str, *, lock_scope: bool = True):
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(current_lock)
        parser = build_parser()
        argv = ["--lock-file", str(lock_file)]
        if lock_scope:
            argv.append("--lock-scope")
        return parser.parse_args(argv)

    def _mocks(self, mock_run, tmp_path, diff_out: str, base_lock: str | None):
        seq = [
            _result(stdout=str(tmp_path) + "\n"),  # get_git_root
            _sha_result("aaa"),
            _sha_result("bbb"),
            _result(stdout=diff_out.replace("\n", "\0")),  # git diff -z
        ]
        if base_lock is not None:
            seq.append(_result(stdout="ccc\n"))  # git merge-base base HEAD
            seq.append(_result(stdout=base_lock))  # git show <merge-base>:uv.lock
        mock_run.side_effect = seq

    @patch("difftrace.diff.subprocess.run")
    def test_scoped_dependency_bump(self, mock_run, tmp_path):
        """A requests bump reaches only api — not a full rebuild."""
        current = LOCKSCOPE_BASE.replace('version = "2.31.0"', 'version = "2.32.0"')
        self._mocks(mock_run, tmp_path, "uv.lock\n", LOCKSCOPE_BASE)
        result = run(self._args(tmp_path, current))
        assert result["test_all"] is False
        assert set(result["affected"]) == {"api"}
        assert result["directly_changed"] == []
        # The base lock is read at the merge base, matching the base...HEAD diff.
        calls = [c.args[0] for c in mock_run.call_args_list]
        assert ["git", "merge-base", "origin/main", "HEAD"] in calls
        assert calls[-1] == ["git", "show", "ccc:uv.lock"]

    @patch("difftrace.diff.subprocess.run")
    def test_shared_dependency_bump_fans_to_dependents(self, mock_run, tmp_path):
        """numpy → shared → api, worker."""
        current = LOCKSCOPE_BASE.replace('version = "1.26.0"', 'version = "1.26.1"')
        self._mocks(mock_run, tmp_path, "uv.lock\n", LOCKSCOPE_BASE)
        result = run(self._args(tmp_path, current))
        assert result["test_all"] is False
        assert set(result["affected"]) == {"shared", "api", "worker"}

    @patch("difftrace.diff.subprocess.run")
    def test_tooling_bump_falls_back_to_test_all(self, mock_run, tmp_path):
        """A pytest bump reaches no member → full rebuild."""
        current = LOCKSCOPE_BASE.replace('version = "8.0.0"', 'version = "8.1.0"')
        self._mocks(mock_run, tmp_path, "uv.lock\n", LOCKSCOPE_BASE)
        result = run(self._args(tmp_path, current))
        assert result["test_all"] is True
        assert set(result["affected"]) == {"api", "worker", "shared"}

    @patch("difftrace.diff.subprocess.run")
    def test_manifest_member_change_falls_back(self, mock_run, tmp_path):
        current = LOCKSCOPE_BASE.replace(
            'members = ["api", "worker", "shared"]',
            'members = ["api", "worker", "shared", "extra"]',
        )
        self._mocks(mock_run, tmp_path, "uv.lock\n", LOCKSCOPE_BASE)
        result = run(self._args(tmp_path, current))
        assert result["test_all"] is True

    @patch("difftrace.diff.subprocess.run")
    def test_noop_lock_change_affects_nothing(self, mock_run, tmp_path):
        """uv.lock is no longer a blanket trigger: an inert diff rebuilds nothing."""
        self._mocks(mock_run, tmp_path, "uv.lock\n", LOCKSCOPE_BASE)
        result = run(self._args(tmp_path, LOCKSCOPE_BASE))
        assert result["test_all"] is False
        assert result["affected"] == []

    @patch("difftrace.diff.subprocess.run")
    def test_lock_and_file_change_union(self, mock_run, tmp_path):
        """A file change and a lock change union their affected sets."""
        current = LOCKSCOPE_BASE.replace('version = "2.31.0"', 'version = "2.32.0"')
        self._mocks(
            mock_run, tmp_path, "packages/worker/main.py\nuv.lock\n", LOCKSCOPE_BASE
        )
        result = run(self._args(tmp_path, current))
        assert result["test_all"] is False
        # worker from the file change, api from the requests bump.
        assert set(result["affected"]) == {"worker", "api"}

    @patch("difftrace.diff.subprocess.run")
    def test_missing_base_lock_falls_back(self, mock_run, tmp_path):
        """No base revision to diff (git show fails) → full rebuild."""
        self._mocks(mock_run, tmp_path, "uv.lock\n", base_lock=None)
        # git show returns non-zero → read_lock_at_ref yields None.
        mock_run.side_effect = [
            _result(stdout=str(tmp_path) + "\n"),
            _sha_result("aaa"),
            _sha_result("bbb"),
            _result(stdout="uv.lock\x00"),
            _result(stdout="ccc\n"),  # git merge-base
            _result(returncode=128, stderr="does not exist"),
        ]
        result = run(self._args(tmp_path, LOCKSCOPE_BASE))
        assert result["test_all"] is True

    @patch("difftrace.diff.subprocess.run")
    def test_direct_only_omits_lock_derived_members(self, mock_run, tmp_path):
        """Lock-derived members are transitive, so --direct-only skips them."""
        current = LOCKSCOPE_BASE.replace('version = "2.31.0"', 'version = "2.32.0"')
        self._mocks(mock_run, tmp_path, "uv.lock\n", LOCKSCOPE_BASE)
        args = self._args(tmp_path, current)
        args.direct_only = True
        result = run(args)
        assert result["affected"] == []

    @patch("difftrace.diff.subprocess.run")
    def test_without_lock_scope_uv_lock_still_triggers_test_all(
        self, mock_run, tmp_path
    ):
        """Regression guard: default behavior is unchanged when flag is off."""
        # No git show is issued because lock-scope is disabled.
        self._mocks(mock_run, tmp_path, "uv.lock\n", base_lock=None)
        result = run(self._args(tmp_path, LOCKSCOPE_BASE, lock_scope=False))
        assert result["test_all"] is True
        assert set(result["affected"]) == {"api", "worker", "shared"}


class TestMain:
    @patch("difftrace.cli.run")
    def test_json_output(self, mock_run, capsys):
        mock_run.return_value = {
            "directly_changed": ["api"],
            "affected": ["api", "shared"],
            "test_all": False,
            "packages": {},
            "changed_files": [],
            "file_mapping": {},
        }
        with patch("sys.argv", ["difftrace", "--json"]):
            main()
        out = capsys.readouterr().out
        data = json.loads(out)
        assert data["affected"] == ["api", "shared"]
        assert "packages" not in data
        assert "file_mapping" not in data

    @patch("difftrace.cli.run")
    def test_names_output(self, mock_run, capsys):
        mock_run.return_value = {
            "directly_changed": ["api"],
            "affected": ["api", "shared"],
            "test_all": False,
            "packages": {},
            "changed_files": [],
            "file_mapping": {},
        }
        with patch("sys.argv", ["difftrace", "--names"]):
            main()
        out = capsys.readouterr().out
        assert out.strip().splitlines() == ["api", "shared"]

    @patch("difftrace.cli.run")
    @pytest.mark.parametrize(
        ("label", "expected"),
        [("", "packages/api"), ("python", "python/packages/api")],
        ids=["workspace-at-repo-root", "workspace-in-subdir"],
    )
    def test_paths_output(self, mock_run, capsys, label, expected):
        """Single-lock --paths is repo-root-relative, like multi-lock."""
        from pathlib import Path

        from difftrace.graph import DependencyGraph, Workspace, WorkspacePackage

        graph = DependencyGraph()
        graph.packages["api"] = WorkspacePackage(name="api", source_path="packages/api")
        ws = Workspace(lock_path=Path("uv.lock"), workspace_root=Path("."), graph=graph)
        mock_run.return_value = {
            "directly_changed": ["api"],
            "affected": ["api"],
            "test_all": False,
            "packages": graph.packages,
            "changed_files": [],
            "file_mapping": {},
            "_workspaces": [ws],
            "_ws_labels": [label],
            "_is_multi": False,
        }
        with patch("sys.argv", ["difftrace", "--paths"]):
            main()
        out = capsys.readouterr().out
        assert out.strip() == expected

    @patch("difftrace.cli.run")
    def test_human_output(self, mock_run, capsys):
        mock_run.return_value = {
            "directly_changed": ["api"],
            "affected": ["api", "shared"],
            "test_all": False,
            "packages": {},
            "changed_files": [],
            "file_mapping": {},
        }
        with patch("sys.argv", ["difftrace"]):
            main()
        out = capsys.readouterr().out
        assert "Affected packages (2)" in out

    @patch("difftrace.cli.run")
    def test_error_file_not_found(self, mock_run, capsys):
        mock_run.side_effect = FileNotFoundError("uv.lock not found")
        with patch("sys.argv", ["difftrace"]), pytest.raises(SystemExit, match="1"):
            main()
        err = capsys.readouterr().err
        assert "uv.lock not found" in err

    @patch("difftrace.cli.run")
    def test_error_timeout(self, mock_run, capsys):
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="git", timeout=30)
        with patch("sys.argv", ["difftrace"]), pytest.raises(SystemExit, match="1"):
            main()

    @patch("difftrace.cli.run")
    def test_error_called_process_error(self, mock_run, capsys):
        mock_run.side_effect = subprocess.CalledProcessError(returncode=1, cmd="git")
        with patch("sys.argv", ["difftrace"]), pytest.raises(SystemExit, match="1"):
            main()


class TestExcludeCli:
    @patch("difftrace.diff.subprocess.run")
    def test_exclude_single_package(self, mock_run, tmp_path):
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(SIMPLE_LOCK)

        git_root_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": str(tmp_path) + "\n",
                "stderr": "",
            },
        )()
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "packages/shared/lib.py\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(lock_file),
                "--exclude",
                "api",
            ]
        )
        result = run(args)
        assert "api" not in result["affected"]

    @patch("difftrace.diff.subprocess.run")
    def test_exclude_multiple(self, mock_run, tmp_path):
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(SIMPLE_LOCK)

        git_root_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": str(tmp_path) + "\n",
                "stderr": "",
            },
        )()
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "packages/shared/lib.py\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(lock_file),
                "--exclude",
                "api",
                "--exclude",
                "worker",
            ]
        )
        result = run(args)
        assert "api" not in result["affected"]
        assert "worker" not in result["affected"]
        assert "shared" in result["affected"]

    @patch("difftrace.diff.subprocess.run")
    def test_exclude_nonexistent(self, mock_run, tmp_path):
        """Excluding a package that isn't affected doesn't cause an error."""
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(SIMPLE_LOCK)

        git_root_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": str(tmp_path) + "\n",
                "stderr": "",
            },
        )()
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "packages/api/main.py\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(lock_file),
                "--exclude",
                "nonexistent",
            ]
        )
        result = run(args)
        assert "api" in result["affected"]


class TestSingleLockNestedTrigger:
    """Single-lock in a nested directory: workspace-relative triggers still
    set global test_all (legacy behavior required by GitHub Action tests)."""

    @patch("difftrace.diff.subprocess.run")
    def test_nested_workspace_pyproject_triggers_test_all(self, mock_run, tmp_path):
        """A change to <workspace>/pyproject.toml sets test_all=true in single-lock mode."""
        git_root = tmp_path
        ws_root = tmp_path / "nested"
        ws_root.mkdir()
        lock_file = ws_root / "uv.lock"
        lock_file.write_text(SIMPLE_LOCK)

        git_root_result = type(
            "R",
            (),
            {"returncode": 0, "stdout": str(git_root) + "\n", "stderr": ""},
        )()
        diff_result = type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "nested/pyproject.toml\x00",
                "stderr": "",
            },
        )()
        mock_run.side_effect = [
            git_root_result,
            _sha_result("aaa"),
            _sha_result("bbb"),
            diff_result,
        ]

        parser = build_parser()
        args = parser.parse_args(["--lock-file", str(lock_file)])
        result = run(args)
        assert result["test_all"] is True
        assert set(result["affected"]) == {"api", "shared", "worker"}


class TestMultiLockRun:
    """Multi-lock orchestration: two sibling sub-workspaces."""

    def _git_root_result(self, path):
        return type(
            "R",
            (),
            {"returncode": 0, "stdout": str(path) + "\n", "stderr": ""},
        )()

    def _diff_result(self, files: str):
        return type(
            "R",
            (),
            # git diff -z output: NUL-separated paths.
            {"returncode": 0, "stdout": files.replace("\n", "\0"), "stderr": ""},
        )()

    @patch("difftrace.diff.subprocess.run")
    def test_multi_lock_routes_files(self, mock_run, two_workspace_tree):
        """A change in python/ only affects the python workspace."""
        tree = two_workspace_tree
        mock_run.side_effect = [
            self._git_root_result(tree["root"]),
            _sha_result("aaa"),
            _sha_result("bbb"),
            self._diff_result("python/packages/shared/lib.py\n"),
        ]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(tree["py_lock"]),
                "--lock-file",
                str(tree["py2_lock"]),
            ]
        )
        result = run(args)
        assert result["_is_multi"] is True
        assert result["test_all"] is False
        # directly_changed contains only python/shared (not python2/*)
        assert result["directly_changed"] == [{"name": "shared", "workspace": "python"}]
        # affected includes python/shared and python/api (transitive)
        assert result["affected"] == [
            {"name": "api", "workspace": "python"},
            {"name": "shared", "workspace": "python"},
        ]

    @patch("difftrace.diff.subprocess.run")
    def test_multi_lock_name_collision(self, mock_run, two_workspace_tree):
        """'api' exists in both workspaces; qualified output disambiguates."""
        tree = two_workspace_tree
        mock_run.side_effect = [
            self._git_root_result(tree["root"]),
            _sha_result("aaa"),
            _sha_result("bbb"),
            self._diff_result("python/packages/api/x.py\npython2/packages/api/y.py\n"),
        ]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(tree["py_lock"]),
                "--lock-file",
                str(tree["py2_lock"]),
            ]
        )
        result = run(args)
        assert result["directly_changed"] == [
            {"name": "api", "workspace": "python"},
            {"name": "api", "workspace": "python2"},
        ]

    @patch("difftrace.diff.subprocess.run")
    def test_multi_lock_global_test_all_from_root_file(
        self, mock_run, two_workspace_tree
    ):
        """A change to a git-root-level pyproject.toml sets global test_all."""
        tree = two_workspace_tree
        mock_run.side_effect = [
            self._git_root_result(tree["root"]),
            _sha_result("aaa"),
            _sha_result("bbb"),
            self._diff_result("pyproject.toml\n"),
        ]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(tree["py_lock"]),
                "--lock-file",
                str(tree["py2_lock"]),
            ]
        )
        result = run(args)
        assert result["test_all"] is True
        # Every package across both workspaces appears
        names = {(e["workspace"], e["name"]) for e in result["affected"]}
        assert names == {
            ("python", "api"),
            ("python", "shared"),
            ("python2", "api"),
            ("python2", "worker"),
        }

    @patch("difftrace.diff.subprocess.run")
    def test_sub_workspace_lock_change_scopes_to_workspace(
        self, mock_run, two_workspace_tree
    ):
        """A change to python/uv.lock marks all python members directly_changed
        but leaves global test_all=False and python2 untouched."""
        tree = two_workspace_tree
        mock_run.side_effect = [
            self._git_root_result(tree["root"]),
            _sha_result("aaa"),
            _sha_result("bbb"),
            self._diff_result("python/uv.lock\n"),
        ]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(tree["py_lock"]),
                "--lock-file",
                str(tree["py2_lock"]),
            ]
        )
        result = run(args)
        assert result["test_all"] is False
        directly = {(e["workspace"], e["name"]) for e in result["directly_changed"]}
        assert directly == {("python", "api"), ("python", "shared")}
        # python2 packages untouched
        affected = {(e["workspace"], e["name"]) for e in result["affected"]}
        assert ("python2", "api") not in affected
        assert ("python2", "worker") not in affected

    @patch("difftrace.diff.subprocess.run")
    def test_multi_lock_test_all_flag(self, mock_run, two_workspace_tree):
        """--test-all skips git diff and returns all packages across all workspaces."""
        tree = two_workspace_tree
        # test_all=True still needs git_root for multi-lock labels.
        mock_run.side_effect = [self._git_root_result(tree["root"])]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(tree["py_lock"]),
                "--lock-file",
                str(tree["py2_lock"]),
                "--test-all",
            ]
        )
        result = run(args)
        assert result["test_all"] is True
        names = {(e["workspace"], e["name"]) for e in result["affected"]}
        assert names == {
            ("python", "api"),
            ("python", "shared"),
            ("python2", "api"),
            ("python2", "worker"),
        }

    @patch("difftrace.diff.subprocess.run")
    def test_multi_lock_direct_only(self, mock_run, two_workspace_tree):
        """--direct-only skips transitive dependents per workspace."""
        tree = two_workspace_tree
        mock_run.side_effect = [
            self._git_root_result(tree["root"]),
            _sha_result("aaa"),
            _sha_result("bbb"),
            self._diff_result("python/packages/shared/lib.py\n"),
        ]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(tree["py_lock"]),
                "--lock-file",
                str(tree["py2_lock"]),
                "--direct-only",
            ]
        )
        result = run(args)
        # shared is directly changed; api (its dependent) is NOT in affected
        assert result["directly_changed"] == [{"name": "shared", "workspace": "python"}]
        assert result["affected"] == [{"name": "shared", "workspace": "python"}]

    @patch("difftrace.diff.subprocess.run")
    def test_multi_lock_exclude_removes_by_name_across_workspaces(
        self, mock_run, two_workspace_tree
    ):
        """--exclude removes by plain name from every workspace that has it.

        Both workspaces define a package named 'api'. Passing --exclude api
        drops both — callers who want to exclude only one have to use a more
        specific setup (e.g. rename one of the packages).
        """
        tree = two_workspace_tree
        mock_run.side_effect = [
            self._git_root_result(tree["root"]),
            _sha_result("aaa"),
            _sha_result("bbb"),
            self._diff_result("python/packages/api/x.py\npython2/packages/api/y.py\n"),
        ]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(tree["py_lock"]),
                "--lock-file",
                str(tree["py2_lock"]),
                "--exclude",
                "api",
            ]
        )
        result = run(args)
        affected = {(e["workspace"], e["name"]) for e in result["affected"]}
        # Both 'api's removed
        assert ("python", "api") not in affected
        assert ("python2", "api") not in affected
        # Nothing else reached: python/api has no dependents; python2/api
        # depends on worker (not the reverse), so affected is empty.
        assert affected == set()

    @patch("difftrace.diff.subprocess.run")
    def test_multi_lock_virtual_root(self, mock_run, tmp_path):
        """A virtual root inside one sub-workspace is skipped in affected / mapping."""
        # python/ workspace with a virtual root
        py_dir = tmp_path / "python"
        py_dir.mkdir()
        (py_dir / "uv.lock").write_text(
            'version = 1\n\n[manifest]\nmembers = ["myproject", "api", "lib"]\n\n'
            "[[package]]\n"
            'name = "myproject"\nversion = "0.1.0"\n'
            'source = { virtual = "." }\n'
            'dependencies = [{ name = "api" }, { name = "lib" }]\n\n'
            "[[package]]\n"
            'name = "api"\nversion = "0.1.0"\n'
            'source = { directory = "packages/api" }\n'
            'dependencies = [{ name = "lib" }]\n\n'
            "[[package]]\n"
            'name = "lib"\nversion = "0.1.0"\n'
            'source = { directory = "packages/lib" }\ndependencies = []\n'
        )
        # python2/ workspace with no virtual root
        py2_dir = tmp_path / "python2"
        py2_dir.mkdir()
        (py2_dir / "uv.lock").write_text(
            'version = 1\n\n[manifest]\nmembers = ["worker"]\n\n'
            "[[package]]\n"
            'name = "worker"\nversion = "0.1.0"\n'
            'source = { editable = "packages/worker" }\ndependencies = []\n'
        )

        mock_run.side_effect = [
            self._git_root_result(tmp_path),
            _sha_result("aaa"),
            _sha_result("bbb"),
            self._diff_result(
                # Include an unmatched file inside the python workspace so the
                # detailed-mapping loop iterates past every non-virtual package
                # and reaches the virtual-root 'continue' branch.
                "python/packages/lib/core.py\n"
                "python/docs/notes.md\n"
                "python2/packages/worker/main.py\n"
            ),
        ]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(py_dir / "uv.lock"),
                "--lock-file",
                str(py2_dir / "uv.lock"),
                "--detailed",
            ]
        )
        result = run(args)
        affected = {(e["workspace"], e["name"]) for e in result["affected"]}
        # myproject is the virtual root — should NOT appear even though it
        # depends on lib transitively.
        assert ("python", "myproject") not in affected
        assert ("python", "api") in affected  # transitive via lib
        assert ("python", "lib") in affected
        assert ("python2", "worker") in affected

        # --detailed file mapping: no entry should map to 'python/myproject'.
        fm = result["file_mapping"]
        assert all(v != "python/myproject" for v in fm.values())

    @patch("difftrace.diff.subprocess.run")
    def test_multi_lock_root_workspace_plus_nested(self, mock_run, tmp_path):
        """A workspace at the git root plus a nested workspace routes correctly.

        Exercises the `rel == ""` branch of route_files_to_workspaces in a
        multi-lock setting — the asymmetric layout that arises when a
        previously-single-lock repo splits out a sub-project into its own
        workspace (e.g. a Python 2 compat package).
        """
        # Root-level workspace (at tmp_path)
        (tmp_path / "uv.lock").write_text(SIMPLE_LOCK)
        # Nested workspace at tmp_path/legacy/
        legacy_dir = tmp_path / "legacy"
        legacy_dir.mkdir()
        (legacy_dir / "uv.lock").write_text(
            'version = 1\n\n[manifest]\nmembers = ["old"]\n\n'
            "[[package]]\n"
            'name = "old"\nversion = "0.1.0"\n'
            'source = { editable = "packages/old" }\ndependencies = []\n'
        )

        mock_run.side_effect = [
            self._git_root_result(tmp_path),
            _sha_result("aaa"),
            _sha_result("bbb"),
            self._diff_result("packages/api/main.py\nlegacy/packages/old/core.py\n"),
        ]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(tmp_path / "uv.lock"),
                "--lock-file",
                str(legacy_dir / "uv.lock"),
            ]
        )
        result = run(args)
        affected = {(e["workspace"], e["name"]) for e in result["affected"]}
        assert ("", "api") in affected  # root-level workspace has empty label
        assert ("legacy", "old") in affected
        # legacy/old change shouldn't leak into root workspace
        assert ("", "old") not in affected

    @patch("difftrace.diff.subprocess.run")
    def test_multi_lock_custom_root_trigger_scope(self, mock_run, two_workspace_tree):
        """Custom root trigger at git root fires global test_all; the same
        pattern inside a sub-workspace only scopes to that workspace."""
        tree = two_workspace_tree
        mock_run.side_effect = [
            self._git_root_result(tree["root"]),
            _sha_result("aaa"),
            _sha_result("bbb"),
            self._diff_result(
                # Dockerfile at git root — should set global test_all
                # python2/Dockerfile — should only scope to python2
                "Dockerfile\npython2/Dockerfile\n"
            ),
        ]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(tree["py_lock"]),
                "--lock-file",
                str(tree["py2_lock"]),
                "--root-trigger",
                "Dockerfile",
            ]
        )
        result = run(args)
        # Global Dockerfile change → global test_all
        assert result["test_all"] is True
        # And both workspaces' packages appear
        affected = {(e["workspace"], e["name"]) for e in result["affected"]}
        assert affected == {
            ("python", "api"),
            ("python", "shared"),
            ("python2", "api"),
            ("python2", "worker"),
        }

    @patch("difftrace.diff.subprocess.run")
    def test_multi_lock_sub_workspace_custom_trigger_scoped(
        self, mock_run, two_workspace_tree
    ):
        """Sibling test to the above: a custom trigger ONLY inside one
        sub-workspace scopes to that workspace."""
        tree = two_workspace_tree
        mock_run.side_effect = [
            self._git_root_result(tree["root"]),
            _sha_result("aaa"),
            _sha_result("bbb"),
            self._diff_result("python2/Dockerfile\n"),
        ]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(tree["py_lock"]),
                "--lock-file",
                str(tree["py2_lock"]),
                "--root-trigger",
                "Dockerfile",
            ]
        )
        result = run(args)
        # No git-root trigger fired
        assert result["test_all"] is False
        # Only python2 packages are affected
        affected = {(e["workspace"], e["name"]) for e in result["affected"]}
        assert affected == {("python2", "api"), ("python2", "worker")}

    @patch("difftrace.diff.subprocess.run")
    def test_multi_lock_order_independent(self, mock_run, two_workspace_tree):
        """Swapping --lock-file order yields the same affected set."""
        tree = two_workspace_tree

        def setup_mocks():
            mock_run.side_effect = [
                self._git_root_result(tree["root"]),
                _sha_result("aaa"),
                _sha_result("bbb"),
                self._diff_result(
                    "python/packages/shared/lib.py\npython2/packages/worker/main.py\n"
                ),
            ]

        parser = build_parser()

        setup_mocks()
        args_a = parser.parse_args(
            [
                "--lock-file",
                str(tree["py_lock"]),
                "--lock-file",
                str(tree["py2_lock"]),
            ]
        )
        result_a = run(args_a)

        setup_mocks()
        args_b = parser.parse_args(
            [
                "--lock-file",
                str(tree["py2_lock"]),
                "--lock-file",
                str(tree["py_lock"]),
            ]
        )
        result_b = run(args_b)

        assert result_a["affected"] == result_b["affected"]
        assert result_a["directly_changed"] == result_b["directly_changed"]
        assert result_a["test_all"] == result_b["test_all"]

    @patch("difftrace.diff.subprocess.run")
    def test_three_lock_files(self, mock_run, tmp_path):
        """Routing and BFS union across three sibling workspaces."""
        for name in ("a", "b", "c"):
            d = tmp_path / name
            d.mkdir()
            (d / "uv.lock").write_text(
                "version = 1\n\n"
                f'[manifest]\nmembers = ["pkg_{name}"]\n\n'
                "[[package]]\n"
                f'name = "pkg_{name}"\nversion = "0.1.0"\n'
                'source = { editable = "packages/core" }\ndependencies = []\n'
            )

        mock_run.side_effect = [
            self._git_root_result(tmp_path),
            _sha_result("aaa"),
            _sha_result("bbb"),
            self._diff_result(
                "a/packages/core/x.py\nb/packages/core/y.py\nc/packages/core/z.py\n"
            ),
        ]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(tmp_path / "a" / "uv.lock"),
                "--lock-file",
                str(tmp_path / "b" / "uv.lock"),
                "--lock-file",
                str(tmp_path / "c" / "uv.lock"),
            ]
        )
        result = run(args)
        affected = {(e["workspace"], e["name"]) for e in result["affected"]}
        assert affected == {("a", "pkg_a"), ("b", "pkg_b"), ("c", "pkg_c")}

    @patch("difftrace.diff.subprocess.run")
    def test_multi_lock_no_dev_no_optional(self, mock_run, tmp_path):
        """--no-dev and --no-optional apply per workspace in multi-lock."""
        from .conftest import OPTIONAL_DEV_LOCK

        # Both workspaces use a lock with optional + dev deps.
        a = tmp_path / "a"
        a.mkdir()
        (a / "uv.lock").write_text(OPTIONAL_DEV_LOCK)
        b = tmp_path / "b"
        b.mkdir()
        (b / "uv.lock").write_text(OPTIONAL_DEV_LOCK)

        mock_run.side_effect = [
            self._git_root_result(tmp_path),
            _sha_result("aaa"),
            _sha_result("bbb"),
            # Change worker in each workspace. In OPTIONAL_DEV_LOCK, api
            # depends on worker via optional/dev groups. With --no-dev and
            # --no-optional, api should NOT be pulled in transitively.
            self._diff_result("a/packages/worker/x.py\nb/packages/worker/y.py\n"),
        ]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(a / "uv.lock"),
                "--lock-file",
                str(b / "uv.lock"),
                "--no-dev",
                "--no-optional",
            ]
        )
        result = run(args)
        affected = {(e["workspace"], e["name"]) for e in result["affected"]}
        # Only worker in each workspace — api isn't pulled in because the
        # optional/dev edges were excluded from the graph.
        assert affected == {("a", "worker"), ("b", "worker")}


class TestMultiLockMain:
    """Multi-lock output formatting in main()."""

    @patch("difftrace.cli.run")
    def test_json_output_multi(self, mock_run, capsys):
        mock_run.return_value = {
            "directly_changed": [{"name": "api", "workspace": "python"}],
            "affected": [
                {"name": "api", "workspace": "python"},
                {"name": "shared", "workspace": "python"},
            ],
            "test_all": False,
            "workspaces": ["python", "python2"],
            "changed_files": [],
            "file_mapping": {},
            "_workspaces": [],
            "_ws_labels": ["python", "python2"],
            "_is_multi": True,
        }
        with patch("sys.argv", ["difftrace", "--json"]):
            main()
        data = json.loads(capsys.readouterr().out)
        assert data["affected"] == [
            {"name": "api", "workspace": "python"},
            {"name": "shared", "workspace": "python"},
        ]
        assert data["workspaces"] == ["python", "python2"]
        assert "_is_multi" not in data

    @patch("difftrace.cli.run")
    def test_names_output_multi(self, mock_run, capsys):
        mock_run.return_value = {
            "directly_changed": [],
            "affected": [
                {"name": "api", "workspace": "python"},
                {"name": "api", "workspace": "python2"},
            ],
            "test_all": False,
            "workspaces": ["python", "python2"],
            "changed_files": [],
            "file_mapping": {},
            "_workspaces": [],
            "_ws_labels": ["python", "python2"],
            "_is_multi": True,
        }
        with patch("sys.argv", ["difftrace", "--names"]):
            main()
        out = capsys.readouterr().out
        assert out.strip().splitlines() == ["python/api", "python2/api"]

    @patch("difftrace.cli.run")
    def test_paths_output_multi(self, mock_run, capsys):
        from difftrace.graph import DependencyGraph, Workspace, WorkspacePackage

        py_ws = Workspace(
            lock_path=Path("/r/python/uv.lock"),
            workspace_root=Path("/r/python"),
            graph=DependencyGraph(
                packages={
                    "api": WorkspacePackage(name="api", source_path="packages/api"),
                }
            ),
        )
        py2_ws = Workspace(
            lock_path=Path("/r/python2/uv.lock"),
            workspace_root=Path("/r/python2"),
            graph=DependencyGraph(
                packages={
                    "api": WorkspacePackage(name="api", source_path="packages/api"),
                }
            ),
        )
        mock_run.return_value = {
            "directly_changed": [],
            "affected": [
                {"name": "api", "workspace": "python"},
                {"name": "api", "workspace": "python2"},
            ],
            "test_all": False,
            "workspaces": ["python", "python2"],
            "changed_files": [],
            "file_mapping": {},
            "_workspaces": [py_ws, py2_ws],
            "_ws_labels": ["python", "python2"],
            "_is_multi": True,
        }
        with patch("sys.argv", ["difftrace", "--paths"]):
            main()
        out = capsys.readouterr().out
        assert out.strip().splitlines() == [
            "python/packages/api",
            "python2/packages/api",
        ]

    @patch("difftrace.cli.run")
    def test_json_detailed_includes_file_mapping(self, mock_run, capsys):
        """--json --detailed emits file_mapping alongside the normal output."""
        mock_run.return_value = {
            "directly_changed": ["api"],
            "affected": ["api"],
            "test_all": False,
            "packages": {},
            "changed_files": ["packages/api/main.py"],
            "file_mapping": {"packages/api/main.py": "api"},
            "_workspaces": [],
            "_ws_labels": [""],
            "_is_multi": False,
        }
        with patch("sys.argv", ["difftrace", "--json", "--detailed"]):
            main()
        data = json.loads(capsys.readouterr().out)
        assert data["file_mapping"] == {"packages/api/main.py": "api"}

    @patch("difftrace.diff.subprocess.run")
    def test_multi_lock_detailed_file_mapping(self, mock_run, two_workspace_tree):
        """--detailed in multi-lock uses git-root-relative keys and qualified values."""
        tree = two_workspace_tree
        mock_run.side_effect = [
            type(
                "R",
                (),
                {"returncode": 0, "stdout": str(tree["root"]) + "\n", "stderr": ""},
            )(),
            _sha_result("aaa"),
            _sha_result("bbb"),
            type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": (
                        "python/packages/api/main.py\x00"
                        "python2/packages/worker/lib.py\x00"
                        "README.md\x00"
                    ),
                    "stderr": "",
                },
            )(),
        ]
        parser = build_parser()
        args = parser.parse_args(
            [
                "--lock-file",
                str(tree["py_lock"]),
                "--lock-file",
                str(tree["py2_lock"]),
                "--detailed",
            ]
        )
        result = run(args)
        fm = result["file_mapping"]
        assert fm["python/packages/api/main.py"] == "python/api"
        assert fm["python2/packages/worker/lib.py"] == "python2/worker"
        # Root-level file that matched no workspace is reported as unmapped
        assert fm["README.md"] is None

    @patch("difftrace.cli.run")
    def test_human_output_multi(self, mock_run, capsys):
        mock_run.return_value = {
            "directly_changed": [{"name": "shared", "workspace": "python"}],
            "affected": [
                {"name": "api", "workspace": "python"},
                {"name": "shared", "workspace": "python"},
                {"name": "worker", "workspace": "python2"},
            ],
            "test_all": False,
            "workspaces": ["python", "python2"],
            "changed_files": [],
            "file_mapping": {},
            "_workspaces": [],
            "_ws_labels": ["python", "python2"],
            "_is_multi": True,
        }
        with patch("sys.argv", ["difftrace"]):
            main()
        out = capsys.readouterr().out
        assert "Affected packages (3)" in out
        assert "python/shared (direct)" in out
        assert "python/api (transitive)" in out
        assert "python2/worker (transitive)" in out


class TestHelpers:
    """Small helper functions exposed for multi-lock bookkeeping."""

    def test_normalize_lock_arg_default(self):
        assert _normalize_lock_arg(None) == [Path("uv.lock")]
        assert _normalize_lock_arg([]) == [Path("uv.lock")]

    def test_normalize_lock_arg_string(self):
        assert _normalize_lock_arg("foo.lock") == [Path("foo.lock")]

    def test_normalize_lock_arg_list(self):
        assert _normalize_lock_arg(["a.lock", "b.lock"]) == [
            Path("a.lock"),
            Path("b.lock"),
        ]

    def test_workspace_label_no_git_root(self, tmp_path):
        from difftrace.graph import DependencyGraph, Workspace

        ws = Workspace(
            lock_path=tmp_path / "uv.lock",
            workspace_root=tmp_path,
            graph=DependencyGraph(),
        )
        assert _workspace_label(ws, None) == ""

    def test_workspace_label_outside_git_root(self, tmp_path):
        """Workspace root not under git root falls back to the absolute path."""
        from difftrace.graph import DependencyGraph, Workspace

        outside = tmp_path / "outside"
        outside.mkdir()
        git_root = tmp_path / "repo"
        git_root.mkdir()
        ws = Workspace(
            lock_path=outside / "uv.lock",
            workspace_root=outside,
            graph=DependencyGraph(),
        )
        assert _workspace_label(ws, git_root) == str(outside)

    def test_source_display_path_no_label(self):
        assert _source_display_path("", "packages/api") == "packages/api"

    def test_source_display_path_virtual_root(self):
        """Virtual root (source_path='.') displays as just the workspace label."""
        assert _source_display_path("python", ".") == "python"

    def test_source_display_path_qualified(self):
        assert _source_display_path("python", "packages/api") == "python/packages/api"


class TestPrintHuman:
    def test_no_affected(self, capsys):
        result = {
            "directly_changed": [],
            "affected": [],
            "test_all": False,
            "file_mapping": {},
        }
        _print_human(result)
        out = capsys.readouterr().out
        assert "No affected packages" in out

    def test_with_affected(self, capsys):
        result = {
            "directly_changed": ["api"],
            "affected": ["api", "shared"],
            "test_all": False,
            "file_mapping": {},
        }
        _print_human(result)
        out = capsys.readouterr().out
        assert "Affected packages (2)" in out
        assert "api (direct)" in out
        assert "shared (transitive)" in out

    def test_test_all_banner(self, capsys):
        result = {
            "directly_changed": [],
            "affected": ["api"],
            "test_all": True,
            "file_mapping": {},
        }
        _print_human(result)
        out = capsys.readouterr().out
        assert "Testing all packages" in out

    def test_detailed_with_mapping(self, capsys):
        result = {
            "directly_changed": ["api"],
            "affected": ["api"],
            "test_all": False,
            "file_mapping": {
                "packages/api/main.py": "api",
                "README.md": None,
            },
        }
        _print_human(result, detailed=True)
        out = capsys.readouterr().out
        assert "Changed files (2)" in out
        assert "packages/api/main.py" in out
        assert "-> api" in out
        assert "(root/unmatched)" in out

    def test_direct_and_transitive_markers(self, capsys):
        result = {
            "directly_changed": ["shared"],
            "affected": ["api", "shared"],
            "test_all": False,
            "file_mapping": {},
        }
        _print_human(result)
        out = capsys.readouterr().out
        assert "shared (direct)" in out
        assert "api (transitive)" in out
