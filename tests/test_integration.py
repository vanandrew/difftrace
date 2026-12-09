"""End-to-end integration tests using fixture lock content."""

from difftrace.diff import (
    map_files_to_packages,
    route_files_to_workspaces,
)
from difftrace.graph import load_workspaces, parse_lock_file
from difftrace.traverse import find_affected_packages

from .conftest import DIAMOND_LOCK, SIMPLE_LOCK, VIRTUAL_ROOT_LOCK


class TestFullPipeline:
    def test_simple_leaf_change(self, tmp_path):
        """Change in api only affects api."""
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(SIMPLE_LOCK)
        graph = parse_lock_file(lock_file)

        changed_files = ["packages/api/src/handler.py"]
        directly_changed, test_all = map_files_to_packages(
            changed_files, graph.packages
        )
        affected = find_affected_packages(directly_changed, graph.reverse)

        assert directly_changed == {"api"}
        assert affected == {"api"}
        assert test_all is False

    def test_simple_shared_change(self, tmp_path):
        """Change in shared affects api and worker transitively."""
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(SIMPLE_LOCK)
        graph = parse_lock_file(lock_file)

        changed_files = ["packages/shared/models.py"]
        directly_changed, _test_all = map_files_to_packages(
            changed_files, graph.packages
        )
        affected = find_affected_packages(directly_changed, graph.reverse)

        assert directly_changed == {"shared"}
        assert affected == {"shared", "api", "worker"}

    def test_diamond_transitive(self, tmp_path):
        """Change in shared propagates through diamond to app."""
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(DIAMOND_LOCK)
        graph = parse_lock_file(lock_file)

        changed_files = ["packages/shared/core.py"]
        directly_changed, _test_all = map_files_to_packages(
            changed_files, graph.packages
        )
        affected = find_affected_packages(directly_changed, graph.reverse)

        assert directly_changed == {"shared"}
        assert affected == {"shared", "api", "worker", "app"}

    def test_root_trigger_tests_all(self, tmp_path):
        """Root pyproject.toml change triggers all packages."""
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(SIMPLE_LOCK)
        graph = parse_lock_file(lock_file)

        changed_files = ["pyproject.toml"]
        _directly_changed, test_all = map_files_to_packages(
            changed_files, graph.packages
        )

        assert test_all is True
        # When test_all, all packages should be tested
        all_packages = set(graph.packages.keys())
        assert all_packages == {"api", "shared", "worker"}

    def test_no_changes(self, tmp_path):
        """No changed files means no affected packages."""
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(SIMPLE_LOCK)
        graph = parse_lock_file(lock_file)

        directly_changed, test_all = map_files_to_packages([], graph.packages)
        affected = find_affected_packages(directly_changed, graph.reverse)

        assert directly_changed == set()
        assert affected == set()
        assert test_all is False

    def test_virtual_root_not_matched(self, tmp_path):
        """Virtual root package should not match file changes."""
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(VIRTUAL_ROOT_LOCK)
        graph = parse_lock_file(lock_file)

        changed_files = ["packages/api/main.py"]
        directly_changed, _test_all = map_files_to_packages(
            changed_files, graph.packages
        )
        affected = find_affected_packages(directly_changed, graph.reverse)

        assert directly_changed == {"api"}
        assert "myproject" in affected  # myproject depends on api

    def test_nested_workspace(self, tmp_path):
        """Workspace nested inside a git repo — paths are relativized correctly."""
        git_root = tmp_path / "repo"
        workspace_root = git_root / "python"
        workspace_root.mkdir(parents=True)
        lock_file = workspace_root / "uv.lock"
        lock_file.write_text(SIMPLE_LOCK)
        workspaces = load_workspaces([lock_file])
        graph = workspaces[0].graph

        # Files as returned by git diff (relative to git root)
        git_files = [
            "python/packages/api/main.py",
            "python/packages/shared/lib.py",
            "docs/readme.md",
        ]
        per_ws, root_level = route_files_to_workspaces(git_files, git_root, workspaces)
        assert per_ws[0] == ["packages/api/main.py", "packages/shared/lib.py"]
        assert root_level == ["docs/readme.md"]

        directly_changed, _test_all = map_files_to_packages(per_ws[0], graph.packages)
        affected = find_affected_packages(directly_changed, graph.reverse)

        assert directly_changed == {"api", "shared"}
        assert affected == {"api", "shared", "worker"}


class TestMultiWorkspacePipeline:
    def test_two_workspaces_independent(self, two_workspace_tree):
        """A change in python/shared propagates within python; python2 untouched."""
        tree = two_workspace_tree
        workspaces = load_workspaces([tree["py_lock"], tree["py2_lock"]])

        git_files = ["python/packages/shared/lib.py"]
        per_ws, leftover = route_files_to_workspaces(
            git_files, tree["root"], workspaces
        )
        assert per_ws[0] == ["packages/shared/lib.py"]
        assert per_ws[1] == []
        assert leftover == []

        # python workspace
        py_direct, _ = map_files_to_packages(per_ws[0], workspaces[0].graph.packages)
        py_affected = find_affected_packages(py_direct, workspaces[0].graph.reverse)
        assert py_direct == {"shared"}
        assert py_affected == {"shared", "api"}

        # python2 workspace — no direct changes
        py2_direct, _ = map_files_to_packages(per_ws[1], workspaces[1].graph.packages)
        assert py2_direct == set()

    def test_cross_workspace_name_collision(self, two_workspace_tree):
        """Both workspaces have a package named 'api' — BFS stays isolated per lock."""
        tree = two_workspace_tree
        workspaces = load_workspaces([tree["py_lock"], tree["py2_lock"]])

        # Change only in python2/packages/api
        git_files = ["python2/packages/api/handler.py"]
        per_ws, _ = route_files_to_workspaces(git_files, tree["root"], workspaces)

        py_direct, _ = map_files_to_packages(per_ws[0], workspaces[0].graph.packages)
        py2_direct, _ = map_files_to_packages(per_ws[1], workspaces[1].graph.packages)

        assert py_direct == set()
        assert py2_direct == {"api"}

        # python's api dependents should NOT be affected by python2's api change
        py_affected = find_affected_packages(py_direct, workspaces[0].graph.reverse)
        assert py_affected == set()
