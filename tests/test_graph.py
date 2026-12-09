import logging
import sys

import pytest

from difftrace.graph import (
    Workspace,
    load_workspaces,
    parse_full_lock,
    parse_lock_file,
)


class TestParseLockFile:
    def test_simple_workspace_packages(self, simple_lock):
        graph = parse_lock_file(simple_lock)
        assert set(graph.packages.keys()) == {"api", "shared", "worker"}

    def test_simple_source_paths(self, simple_lock):
        graph = parse_lock_file(simple_lock)
        assert graph.packages["api"].source_path == "packages/api"
        assert graph.packages["shared"].source_path == "packages/shared"
        assert graph.packages["worker"].source_path == "packages/worker"

    def test_external_deps_excluded(self, simple_lock):
        graph = parse_lock_file(simple_lock)
        # "requests" is not a workspace member and should not appear
        assert "requests" not in graph.packages
        assert "requests" not in graph.forward.get("api", set())

    def test_forward_edges(self, simple_lock):
        graph = parse_lock_file(simple_lock)
        assert graph.forward["api"] == {"shared"}
        assert graph.forward["worker"] == {"shared"}
        assert graph.forward.get("shared", set()) == set()

    def test_reverse_edges(self, simple_lock):
        graph = parse_lock_file(simple_lock)
        assert graph.reverse["shared"] == {"api", "worker"}
        assert graph.reverse.get("api", set()) == set()

    def test_diamond_dependencies(self, diamond_lock):
        graph = parse_lock_file(diamond_lock)
        assert graph.forward["app"] == {"api", "worker"}
        assert graph.forward["api"] == {"shared"}
        assert graph.forward["worker"] == {"shared"}
        assert graph.reverse["shared"] == {"api", "worker"}
        assert graph.reverse["api"] == {"app"}
        assert graph.reverse["worker"] == {"app"}

    def test_virtual_root(self, virtual_root_lock):
        graph = parse_lock_file(virtual_root_lock)
        assert graph.packages["myproject"].source_path == "."
        assert graph.forward["myproject"] == {"api", "lib"}

    def test_optional_deps_included(self, optional_dev_lock):
        graph = parse_lock_file(optional_dev_lock, include_optional=True)
        assert "worker" in graph.forward["api"]

    def test_optional_deps_excluded(self, optional_dev_lock):
        graph = parse_lock_file(
            optional_dev_lock, include_dev=False, include_optional=False
        )
        assert graph.forward["api"] == {"shared"}

    def test_dev_deps_included(self, optional_dev_lock):
        graph = parse_lock_file(optional_dev_lock, include_dev=True)
        assert "worker" in graph.forward["api"]

    def test_dev_deps_excluded(self, optional_dev_lock):
        graph = parse_lock_file(
            optional_dev_lock, include_dev=False, include_optional=False
        )
        assert "worker" not in graph.forward.get("api", set())

    def test_missing_file(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            parse_lock_file(tmp_path / "nonexistent.lock")

    def test_no_manifest(self, tmp_path):
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(
            'version = 1\n\n[[package]]\nname = "foo"\nversion = "1.0"\n'
        )
        with pytest.raises(ValueError, match="no \\[manifest\\] section"):
            parse_lock_file(lock_file)

    def test_empty_members(self, tmp_path):
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text("version = 1\n\n[manifest]\nmembers = []\n")
        with pytest.raises(ValueError, match="no workspace members"):
            parse_lock_file(lock_file)

    def test_malformed_toml(self, tmp_path):
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text("this is not [valid toml >>>")
        with pytest.raises(ValueError, match="not valid TOML"):
            parse_lock_file(lock_file)

    def test_members_not_a_list(self, tmp_path):
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text('version = 1\n\n[manifest]\nmembers = "bad"\n')
        with pytest.raises(ValueError, match="members must be a list"):
            parse_lock_file(lock_file)

    def test_unknown_lock_version_warns(self, tmp_path, caplog):
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text("version = 99\n\n[manifest]\nmembers = []\n")
        with (
            caplog.at_level(logging.WARNING, logger="difftrace.graph"),
            pytest.raises(ValueError),
        ):
            parse_lock_file(lock_file)
        assert "version 99" in caplog.text
        assert "not recognized" in caplog.text

    @pytest.mark.skipif(sys.platform == "win32", reason="chmod not reliable on Windows")
    def test_permission_denied(self, tmp_path):
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text("version = 1\n")
        lock_file.chmod(0o000)
        try:
            with pytest.raises(RuntimeError, match="Cannot read"):
                parse_lock_file(lock_file)
        finally:
            lock_file.chmod(0o644)

    def test_source_path_trailing_slash_normalized(self, tmp_path):
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(
            'version = 1\n\n[manifest]\nmembers = ["api"]\n\n'
            "[[package]]\n"
            'name = "api"\nversion = "0.1.0"\n'
            'source = { editable = "packages/api/" }\n'
            "dependencies = []\n"
        )
        graph = parse_lock_file(lock_file)
        assert graph.packages["api"].source_path == "packages/api"

    def test_duplicate_members_warns(self, tmp_path, caplog):
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(
            'version = 1\n\n[manifest]\nmembers = ["api", "api", "shared"]\n\n'
            "[[package]]\n"
            'name = "api"\nversion = "0.1.0"\n'
            'source = { editable = "packages/api" }\n'
            "dependencies = []\n\n"
            "[[package]]\n"
            'name = "shared"\nversion = "0.1.0"\n'
            'source = { editable = "packages/shared" }\n'
            "dependencies = []\n"
        )
        with caplog.at_level(logging.WARNING, logger="difftrace.graph"):
            parse_lock_file(lock_file)
        assert "Duplicate members" in caplog.text

    def test_no_source_path_warns(self, tmp_path, caplog):
        lock_file = tmp_path / "uv.lock"
        lock_file.write_text(
            'version = 1\n\n[manifest]\nmembers = ["api", "nosource"]\n\n'
            "[[package]]\n"
            'name = "api"\nversion = "0.1.0"\n'
            'source = { editable = "packages/api" }\n'
            "dependencies = []\n\n"
            "[[package]]\n"
            'name = "nosource"\nversion = "0.1.0"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
            "dependencies = []\n"
        )
        with caplog.at_level(logging.WARNING, logger="difftrace.graph"):
            parse_lock_file(lock_file)
        assert "no recognized source path" in caplog.text


MULTI_VERSION_LOCK = """\
version = 1
requires-python = ">=3.11"

[manifest]
members = ["app"]

[[package]]
name = "app"
version = "0.1.0"
source = { editable = "packages/app" }
dependencies = [
    { name = "ipython" },
]

[[package]]
name = "ipython"
version = "9.10.1"
source = { registry = "https://pypi.org/simple" }
wheels = [
    { url = "https://example/ipython-9.10.1.whl", hash = "sha256:ip1" },
]

[[package]]
name = "ipython"
version = "9.12.0"
source = { registry = "https://pypi.org/simple" }
wheels = [
    { url = "https://example/ipython-9.12.0.whl", hash = "sha256:ip2" },
]
"""


FULL_LOCK = """\
version = 1
requires-python = ">=3.11"

[manifest]
members = ["api", "shared"]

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
wheels = [
    { url = "https://example/requests.whl", hash = "sha256:req" },
]

[[package]]
name = "numpy"
version = "1.26.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "pytest"
version = "8.0.0"
source = { registry = "https://pypi.org/simple" }
"""


PATH_DEP_LOCK = """\
version = 1

[manifest]
members = ["app", "root"]

[[package]]
name = "app"
version = "0.1"
source = { editable = "packages/app" }
dependencies = [{ name = "util" }, { name = "requests" }, { name = "vendored" }]

[[package]]
name = "root"
version = "0"
source = { virtual = "." }

[[package]]
name = "util"
version = "0.1"
source = { editable = "libs/util/" }

[[package]]
name = "vendored"
version = "0.1"
source = { directory = "../outside/vendored" }

[[package]]
name = "requests"
version = "2.31.0"
source = { registry = "https://pypi.org/simple" }
"""


class TestPathDependencies:
    def test_local_non_members_are_graph_nodes(self, tmp_path):
        lock = tmp_path / "uv.lock"
        lock.write_text(PATH_DEP_LOCK)
        graph = parse_lock_file(lock)
        assert set(graph.packages) == {"app", "root", "util", "vendored"}
        assert graph.packages["util"].is_member is False
        assert graph.packages["util"].source_path == "libs/util"
        assert graph.packages["vendored"].source_path == "../outside/vendored"
        assert graph.packages["app"].is_member is True
        # Registry packages stay out of the member graph.
        assert graph.forward["app"] == {"util", "vendored"}
        assert graph.reverse["util"] == {"app"}

    def test_reportable_excludes_path_deps_and_root(self, tmp_path):
        lock = tmp_path / "uv.lock"
        lock.write_text(PATH_DEP_LOCK)
        assert parse_lock_file(lock).reportable() == {"app"}

    def test_non_utf8_lock_raises_value_error(self, tmp_path):
        lock = tmp_path / "uv.lock"
        lock.write_bytes(b"version = 1\n# \xff\n")
        with pytest.raises(ValueError, match="not valid UTF-8"):
            parse_lock_file(lock)


class TestParseFullLock:
    def test_includes_third_party_nodes(self):
        full = parse_full_lock(FULL_LOCK)
        # Unlike the member-only graph, third-party packages are nodes.
        assert set(full.fingerprints) == {
            "api",
            "shared",
            "requests",
            "numpy",
            "pytest",
        }

    def test_members(self):
        full = parse_full_lock(FULL_LOCK)
        assert full.members == {"api", "shared"}

    def test_forward_edges_unfiltered(self):
        full = parse_full_lock(FULL_LOCK)
        assert full.forward["api"] == {"shared", "requests"}
        assert full.forward["shared"] == {"numpy"}

    def test_reverse_edges_reach_third_party(self):
        full = parse_full_lock(FULL_LOCK)
        assert full.reverse["numpy"] == {"shared"}
        assert full.reverse["requests"] == {"api"}
        assert full.reverse["shared"] == {"api"}

    def test_manifest_and_toplevel_captured(self):
        full = parse_full_lock(FULL_LOCK)
        assert full.requires_python == ">=3.11"
        assert "dev" in full.dependency_groups

    def test_fingerprint_tracks_version(self):
        full = parse_full_lock(FULL_LOCK)
        bumped = FULL_LOCK.replace('version = "1.26.0"', 'version = "1.26.1"')
        after = parse_full_lock(bumped)
        assert full.fingerprints["numpy"] != after.fingerprints["numpy"]
        assert full.fingerprints["api"] == after.fingerprints["api"]

    def test_fingerprint_tracks_wheel_hash(self):
        full = parse_full_lock(FULL_LOCK)
        rehashed = FULL_LOCK.replace("sha256:req", "sha256:req2")
        after = parse_full_lock(rehashed)
        assert full.fingerprints["requests"] != after.fingerprints["requests"]

    def test_multi_version_entries_are_all_kept(self):
        """A name locked at two versions keeps both fingerprints, not just one."""
        full = parse_full_lock(MULTI_VERSION_LOCK)
        assert len(full.fingerprints["ipython"]) == 2

    def test_multi_version_change_to_non_last_entry_is_detected(self):
        """Bumping the first of two same-name entries still flips the name.

        Keying fingerprints by name alone would let the trailing 9.12.0 entry
        overwrite the leading 9.10.1 one, so a bump confined to 9.10.1 would
        look unchanged. The per-name set makes the diff visible.
        """
        full = parse_full_lock(MULTI_VERSION_LOCK)
        bumped = MULTI_VERSION_LOCK.replace('version = "9.10.1"', 'version = "9.11.0"')
        after = parse_full_lock(bumped)
        assert full.fingerprints["ipython"] != after.fingerprints["ipython"]

    def test_invalid_toml_raises(self):
        with pytest.raises(ValueError, match="not valid TOML"):
            parse_full_lock("this is [not valid >>>")

    def test_no_manifest_yields_empty_members(self):
        """A lock without a manifest parses to zero members (caller falls back)."""
        full = parse_full_lock(
            'version = 1\n\n[[package]]\nname = "foo"\nversion = "1.0"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
        )
        assert full.members == set()
        assert "foo" in full.fingerprints

    def test_no_dev_excludes_dev_edges(self):
        lock = (
            'version = 1\n\n[manifest]\nmembers = ["api"]\n\n'
            "[[package]]\n"
            'name = "api"\nversion = "0.1.0"\n'
            'source = { editable = "packages/api" }\n'
            "[package.dev-dependencies]\n"
            'dev = [{ name = "mypy" }]\n\n'
            "[[package]]\n"
            'name = "mypy"\nversion = "1.0.0"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
        )
        assert "mypy" in parse_full_lock(lock).forward["api"]
        assert "api" not in parse_full_lock(lock, include_dev=False).forward


class TestLoadWorkspaces:
    def test_single_workspace(self, simple_lock):
        workspaces = load_workspaces([simple_lock])
        assert len(workspaces) == 1
        ws = workspaces[0]
        assert isinstance(ws, Workspace)
        assert ws.lock_path == simple_lock.resolve()
        assert ws.workspace_root == simple_lock.parent.resolve()
        assert set(ws.graph.packages.keys()) == {"api", "shared", "worker"}

    def test_multi_workspace(self, two_workspace_tree):
        tree = two_workspace_tree
        workspaces = load_workspaces([tree["py_lock"], tree["py2_lock"]])
        assert len(workspaces) == 2
        assert workspaces[0].workspace_root.name == "python"
        assert workspaces[1].workspace_root.name == "python2"
        assert set(workspaces[0].graph.packages.keys()) == {"api", "shared"}
        assert set(workspaces[1].graph.packages.keys()) == {"api", "worker"}

    def test_duplicate_path_ignored(self, simple_lock, caplog):
        with caplog.at_level(logging.WARNING, logger="difftrace.graph"):
            workspaces = load_workspaces([simple_lock, simple_lock])
        assert len(workspaces) == 1
        assert "Duplicate lock file" in caplog.text

    def test_preserves_order(self, two_workspace_tree):
        tree = two_workspace_tree
        workspaces = load_workspaces([tree["py2_lock"], tree["py_lock"]])
        assert workspaces[0].workspace_root.name == "python2"
        assert workspaces[1].workspace_root.name == "python"


class TestThirdPassGraph:
    def test_extra_requested_by_dependent_is_an_edge_under_no_optional(self, tmp_path):
        lock = tmp_path / "uv.lock"
        lock.write_text("""\
version = 1

[manifest]
members = ["a", "b", "c"]

[[package]]
name = "a"
version = "0.1"
source = { editable = "packages/a" }

[package.optional-dependencies]
x = [{ name = "c" }]

[[package]]
name = "b"
version = "0.1"
source = { editable = "packages/b" }
dependencies = [{ name = "a", extra = ["x"] }]

[[package]]
name = "c"
version = "0.1"
source = { editable = "packages/c" }
""")
        graph = parse_lock_file(lock, include_optional=False)
        assert graph.forward["b"] == {"a", "c"}
        assert "c" not in graph.forward.get("a", set())

    def test_marker_split_path_dependency_keeps_every_source(self, tmp_path):
        lock = tmp_path / "uv.lock"
        lock.write_text("""\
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
""")
        util = parse_lock_file(lock).packages["util"]
        assert {util.source_path, *util.extra_source_paths} == {
            "libs/util-linux",
            "libs/util-other",
        }

    def test_local_wheel_path_source_is_a_node(self, tmp_path):
        lock = tmp_path / "uv.lock"
        lock.write_text("""\
version = 1

[manifest]
members = ["api"]

[[package]]
name = "api"
version = "0.1"
source = { editable = "packages/api" }
dependencies = [{ name = "vend" }]

[[package]]
name = "vend"
version = "0.1.0"
source = { path = "vendor/vend-0.1.0-py3-none-any.whl" }
""")
        graph = parse_lock_file(lock)
        assert (
            graph.packages["vend"].source_path == "vendor/vend-0.1.0-py3-none-any.whl"
        )
        assert graph.reverse["vend"] == {"api"}

    def test_root_only_nodes_from_manifest_dev_group(self, tmp_path):
        lock = tmp_path / "uv.lock"
        lock.write_text("""\
version = 1

[manifest]
members = ["api"]

[manifest.dependency-groups]
dev = [{ name = "mytool", editable = "tools/mytool" }]

[[package]]
name = "api"
version = "0.1"
source = { editable = "packages/api" }

[[package]]
name = "mytool"
version = "0.1"
source = { editable = "tools/mytool" }
""")
        graph = parse_lock_file(lock)
        assert graph.root_requirements == {"mytool"}
        assert graph.root_only_nodes() == {"mytool"}


class TestMalformedEntries:
    """Entries uv never writes, but that must not crash parsing."""

    LOCK = """\
version = 1

[manifest]
members = ["api"]

[[package]]
name = "api"
version = "0.1"
source = { editable = "packages/api" }
dependencies = [{ name = "requests" }, { marker = "python_version < '3'" }]

[[package]]
version = "9.9"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "requests"
version = "2.31.0"
source = { registry = "https://pypi.org/simple" }
wheels = { url = "not-a-list" }
"""

    def test_nameless_entries_are_skipped(self, tmp_path):
        lock = tmp_path / "uv.lock"
        lock.write_text(self.LOCK)
        assert set(parse_lock_file(lock).packages) == {"api"}
        full = parse_full_lock(self.LOCK)
        assert set(full.fingerprints) == {"api", "requests"}
        assert full.forward["api"] == {"requests"}


def test_true_case_returns_unreadable_paths_unchanged():
    from pathlib import Path

    from difftrace.graph import _true_case

    missing = Path("/difftrace-no-such-dir/a/b")
    assert _true_case(missing) == missing


class TestCopilotReviewRegressions:
    def test_edges_through_non_local_packages_are_collapsed(self, tmp_path):
        lock = tmp_path / "uv.lock"
        lock.write_text(
            'version = 1\n\n[manifest]\nmembers = ["app"]\n'
            'dependency-groups = { dev = [{ name = "pytest" }] }\n\n'
            '[[package]]\nname = "app"\nversion = "0.1"\n'
            'source = { editable = "packages/app" }\n'
            'dependencies = [{ name = "requests" }]\n\n'
            '[[package]]\nname = "requests"\nversion = "2.31.0"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
            'dependencies = [{ name = "urllib3" }]\n\n'
            '[[package]]\nname = "pytest"\nversion = "8.0"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
            'dependencies = [{ name = "plugin" }]\n\n'
            '[[package]]\nname = "plugin"\nversion = "0.1"\n'
            'source = { editable = "tools/plugin" }\n\n'
            '[[package]]\nname = "urllib3"\nversion = "2.0"\n'
            'source = { editable = "libs/urllib3" }\n'
        )
        graph = parse_lock_file(lock)
        assert set(graph.packages) == {"app", "plugin", "urllib3"}
        assert graph.forward["app"] == {"urllib3"}
        assert graph.reverse["urllib3"] == {"app"}
        assert graph.root_requirements == {"plugin"}

    def test_workspaces_sharing_a_symlinked_lock_are_both_kept(self, tmp_path):
        shared = tmp_path / "locks" / "uv.lock"
        shared.parent.mkdir()
        shared.write_text(
            'version = 1\n\n[manifest]\nmembers = ["a"]\n\n'
            '[[package]]\nname = "a"\nversion = "0.1"\n'
            'source = { editable = "packages/a" }\n'
        )
        links = []
        for ws in ("python", "python2"):
            (tmp_path / ws).mkdir()
            link = tmp_path / ws / "uv.lock"
            link.symlink_to(shared)
            links.append(link)
        workspaces = load_workspaces([*links, links[0]])
        assert [w.workspace_root.name for w in workspaces] == ["python", "python2"]
        assert workspaces[0].lock_path == workspaces[1].lock_path
        assert workspaces[1].link_path == links[1].parent.resolve() / "uv.lock"

    def test_cycle_among_non_local_packages_terminates(self, tmp_path):
        """sphinx ↔ sphinxcontrib cycle (as in real locks), reached twice."""
        lock = tmp_path / "uv.lock"
        lock.write_text(
            'version = 1\n\n[manifest]\nmembers = ["app"]\n\n'
            '[[package]]\nname = "app"\nversion = "0.1"\n'
            'source = { editable = "packages/app" }\n'
            'dependencies = [{ name = "sphinx" }, { name = "sphinxcontrib" }]\n\n'
            '[[package]]\nname = "sphinx"\nversion = "7.0"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
            'dependencies = [{ name = "sphinxcontrib" }, { name = "theme" }]\n\n'
            '[[package]]\nname = "sphinxcontrib"\nversion = "1.0"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
            'dependencies = [{ name = "sphinx" }]\n\n'
            '[[package]]\nname = "theme"\nversion = "0.1"\n'
            'source = { editable = "libs/theme" }\n'
        )
        assert parse_lock_file(lock).forward["app"] == {"theme"}
