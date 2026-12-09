"""Compatibility across uv.lock revisions.

The two lock files in ``tests/fixtures/lock-revisions/`` are real uv output for
the same workspace (``tests/fixtures/lock-revisions/workspace/``):

- ``uv-rev3.lock``: ``uv@0.12.0 lock``
- ``uv-rev5.lock``: ``uv@0.13.13 lock --preview-features lock-without-metadata``

Revision 5 adds ``default-groups`` to member packages, and the metadata-free
preview drops every ``[package.metadata]`` table and adds a top-level
``requires-preview-features``. None of that changes the dependency graph, so
difftrace must read both revisions identically, and a re-lock that only bumps
the revision must not register as a change under ``--lock-scope``.

To regenerate, run both commands from the workspace directory with
``--exclude-newer 2026-12-01`` and rename the resulting ``uv.lock``.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from difftrace.graph import parse_full_lock, parse_lock_file
from difftrace.lockscope import analyze_lock_scope

FIXTURES = Path(__file__).parent / "fixtures" / "lock-revisions"
REV3 = FIXTURES / "uv-rev3.lock"
REV5 = FIXTURES / "uv-rev5.lock"


def _member_graph(lock_path: Path) -> tuple[dict, dict]:
    graph = parse_lock_file(lock_path)
    packages = {
        name: (
            pkg.source_path,
            sorted(pkg.dependencies),
            pkg.optional_dependencies,
            pkg.dev_dependencies,
        )
        for name, pkg in graph.packages.items()
    }
    forward = {name: sorted(deps) for name, deps in graph.forward.items() if deps}
    return packages, forward


class TestFixtures:
    """Guard against the fixtures being regenerated into something weaker."""

    def test_rev3_header(self):
        data = tomllib.loads(REV3.read_text())
        assert data["version"] == 1
        assert data["revision"] == 3
        assert any("metadata" in pkg for pkg in data["package"])

    def test_rev5_exercises_new_fields(self):
        data = tomllib.loads(REV5.read_text())
        assert data["version"] == 1
        assert data["revision"] == 5
        assert data["requires-preview-features"] == ["lock-without-metadata"]
        assert not any("metadata" in pkg for pkg in data["package"])
        assert any("default-groups" in pkg for pkg in data["package"])


@pytest.mark.parametrize("lock_path", [REV3, REV5], ids=["rev3", "rev5"])
class TestParseEachRevision:
    def test_members_and_sources(self, lock_path):
        graph = parse_lock_file(lock_path)
        assert {n: p.source_path for n, p in graph.packages.items()} == {
            "app": "packages/app",
            "core": "packages/core",
            "helper": "packages/helper",
            "workspace-root": ".",
        }

    def test_edges_include_extras_and_groups(self, lock_path):
        graph = parse_lock_file(lock_path)
        # app -> core comes through an extra; app -> helper through a
        # dependency group; the virtual root -> helper through its dev group.
        assert graph.forward["app"] == {"core", "helper"}
        assert graph.forward["workspace-root"] == {"helper"}
        assert graph.reverse["helper"] == {"app", "workspace-root"}
        assert graph.reverse["core"] == {"app"}

    def test_full_lock_third_party_node(self, lock_path):
        full = parse_full_lock(lock_path.read_text())
        assert "idna" in full.fingerprints
        assert full.forward["core"] == {"idna"}


class TestRevisionsEquivalent:
    def test_member_graph_identical(self):
        assert _member_graph(REV5) == _member_graph(REV3)

    def test_full_lock_identical(self):
        base = parse_full_lock(REV3.read_text())
        current = parse_full_lock(REV5.read_text())
        assert current.members == base.members
        assert current.fingerprints == base.fingerprints
        assert current.forward == base.forward
        assert current.dependency_groups == base.dependency_groups
        assert current.requires_python == base.requires_python
        assert current.resolution_markers == base.resolution_markers

    @pytest.mark.parametrize(
        ("base", "current"), [(REV3, REV5), (REV5, REV3)], ids=["upgrade", "downgrade"]
    )
    def test_relock_across_revisions_is_not_a_change(self, base, current):
        verdict = analyze_lock_scope(base.read_text(), current.read_text())
        assert not verdict.fall_back
        assert verdict.changed_packages == set()
        assert verdict.affected_members == set()
