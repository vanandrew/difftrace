"""Tests for lock-scoping: diffing a uv.lock and mapping the change to members.

The lock fixtures are built with the small helpers below rather than pinned as
giant literals, so each test can express just the delta it cares about (a
version bump, an added edge, a manifest tweak).
"""

from __future__ import annotations

from difftrace.lockscope import analyze_lock_scope


def _pkg(
    name: str,
    *,
    version: str = "1.0.0",
    source: dict[str, str] | None = None,
    deps: list[str] | None = None,
    wheel_hash: str | None = None,
) -> str:
    """Render one `[[package]]` block."""
    source = source or {"registry": "https://pypi.org/simple"}
    src = ", ".join(f'{k} = "{v}"' for k, v in source.items())
    lines = [
        "[[package]]",
        f'name = "{name}"',
        f'version = "{version}"',
        f"source = {{ {src} }}",
    ]
    if deps:
        rendered = ",\n".join(f'    {{ name = "{d}" }}' for d in deps)
        lines.append(f"dependencies = [\n{rendered},\n]")
    if wheel_hash:
        lines.append(f'wheels = [\n    {{ url = "x", hash = "{wheel_hash}" }},\n]')
    return "\n".join(lines)


def _lock(
    members: list[str],
    packages: list[str],
    *,
    dependency_groups: dict[str, list[str]] | None = None,
    requires_python: str = ">=3.11",
    resolution_markers: list[str] | None = None,
) -> str:
    head = ["version = 1", f'requires-python = "{requires_python}"']
    if resolution_markers is not None:
        rendered = ",\n".join(f'    "{m}"' for m in resolution_markers)
        head.append(f"resolution-markers = [\n{rendered},\n]")
    head += ["", "[manifest]"]
    head.append("members = [" + ", ".join(f'"{m}"' for m in members) + "]")
    if dependency_groups:
        head += ["", "[manifest.dependency-groups]"]
        for group, entries in dependency_groups.items():
            head.append(f"{group} = [" + ", ".join(entries) + "]")
    return "\n".join(head) + "\n\n" + "\n\n".join(packages) + "\n"


# A workspace where:
#   api    → shared (member), requests → urllib3
#   worker → shared (member)
#   shared → numpy
#   pytest is locked but no member depends on it (manifest tooling)
MEMBERS = ["api", "worker", "shared"]


def _base_packages() -> list[str]:
    return [
        _pkg("api", source={"editable": "packages/api"}, deps=["shared", "requests"]),
        _pkg("worker", source={"editable": "packages/worker"}, deps=["shared"]),
        _pkg("shared", source={"editable": "packages/shared"}, deps=["numpy"]),
        _pkg("requests", version="2.31.0", deps=["urllib3"], wheel_hash="sha256:r1"),
        _pkg("urllib3", version="2.0.0", wheel_hash="sha256:u1"),
        _pkg("numpy", version="1.26.0", wheel_hash="sha256:n1"),
        _pkg("pytest", version="8.0.0", wheel_hash="sha256:p1"),
    ]


DEV_GROUP = {"dev": ['{ name = "pytest", specifier = ">=8" }']}


def _base_lock() -> str:
    return _lock(MEMBERS, _base_packages(), dependency_groups=DEV_GROUP)


class TestFallBack:
    def test_missing_base_falls_back(self):
        verdict = analyze_lock_scope(None, _base_lock())
        assert verdict.fall_back is True

    def test_unparseable_base_falls_back(self):
        verdict = analyze_lock_scope("this is [not valid toml >>>", _base_lock())
        assert verdict.fall_back is True

    def test_member_added_falls_back(self):
        current = _lock(
            [*MEMBERS, "newpkg"], _base_packages(), dependency_groups=DEV_GROUP
        )
        verdict = analyze_lock_scope(_base_lock(), current)
        assert verdict.fall_back is True

    def test_member_removed_falls_back(self):
        current = _lock(
            ["api", "shared"], _base_packages(), dependency_groups=DEV_GROUP
        )
        verdict = analyze_lock_scope(_base_lock(), current)
        assert verdict.fall_back is True

    def test_dependency_group_change_falls_back(self):
        current = _lock(
            MEMBERS,
            _base_packages(),
            dependency_groups={"dev": ['{ name = "pytest", specifier = ">=8.1" }']},
        )
        verdict = analyze_lock_scope(_base_lock(), current)
        assert verdict.fall_back is True

    def test_requires_python_change_falls_back(self):
        current = _lock(
            MEMBERS,
            _base_packages(),
            dependency_groups=DEV_GROUP,
            requires_python=">=3.12",
        )
        verdict = analyze_lock_scope(_base_lock(), current)
        assert verdict.fall_back is True

    def test_resolution_markers_change_falls_back(self):
        base = _lock(
            MEMBERS,
            _base_packages(),
            dependency_groups=DEV_GROUP,
            resolution_markers=["sys_platform == 'darwin'"],
        )
        current = _lock(
            MEMBERS,
            _base_packages(),
            dependency_groups=DEV_GROUP,
            resolution_markers=["sys_platform == 'linux'"],
        )
        verdict = analyze_lock_scope(base, current)
        assert verdict.fall_back is True

    def test_resolution_markers_reorder_does_not_fall_back(self):
        """Reordering markers alone is not a semantic change."""
        base = _lock(
            MEMBERS,
            _base_packages(),
            dependency_groups=DEV_GROUP,
            resolution_markers=["sys_platform == 'darwin'", "sys_platform == 'linux'"],
        )
        current = _lock(
            MEMBERS,
            _base_packages(),
            dependency_groups=DEV_GROUP,
            resolution_markers=["sys_platform == 'linux'", "sys_platform == 'darwin'"],
        )
        verdict = analyze_lock_scope(base, current)
        assert verdict.fall_back is False
        assert verdict.affected_members == set()

    def test_tooling_dependency_change_falls_back(self):
        """A pytest bump reaches no member, so it must rebuild everything."""
        packages = _base_packages()
        packages[-1] = _pkg("pytest", version="8.1.0", wheel_hash="sha256:p2")
        current = _lock(MEMBERS, packages, dependency_groups=DEV_GROUP)
        verdict = analyze_lock_scope(_base_lock(), current)
        assert verdict.fall_back is True
        assert "pytest" in verdict.changed_packages


class TestScopedToMembers:
    def _current_with(self, replacements: dict[str, str]) -> str:
        packages = _base_packages()
        names = ["api", "worker", "shared", "requests", "urllib3", "numpy", "pytest"]
        for name, block in replacements.items():
            packages[names.index(name)] = block
        return _lock(MEMBERS, packages, dependency_groups=DEV_GROUP)

    def test_no_op_change_hits_nothing(self):
        verdict = analyze_lock_scope(_base_lock(), _base_lock())
        assert verdict.fall_back is False
        assert verdict.affected_members == set()
        assert verdict.changed_packages == set()

    def test_leaf_dep_reaches_one_member(self):
        """urllib3 → requests → api: only api uses it."""
        current = self._current_with(
            {"urllib3": _pkg("urllib3", version="2.1.0", wheel_hash="sha256:u2")}
        )
        verdict = analyze_lock_scope(_base_lock(), current)
        assert verdict.fall_back is False
        assert verdict.affected_members == {"api"}
        assert verdict.changed_packages == {"urllib3"}

    def test_hash_only_change_is_detected(self):
        """Same version, different wheel hash still counts as changed."""
        current = self._current_with(
            {
                "requests": _pkg(
                    "requests",
                    version="2.31.0",
                    deps=["urllib3"],
                    wheel_hash="sha256:rX",
                )
            }
        )
        verdict = analyze_lock_scope(_base_lock(), current)
        assert verdict.affected_members == {"api"}

    def test_shared_dep_reaches_all_dependents(self):
        """numpy → shared → api, worker."""
        current = self._current_with(
            {"numpy": _pkg("numpy", version="1.26.1", wheel_hash="sha256:n2")}
        )
        verdict = analyze_lock_scope(_base_lock(), current)
        assert verdict.affected_members == {"shared", "api", "worker"}

    def test_member_fingerprint_change_hits_itself(self):
        current = self._current_with(
            {
                "api": _pkg(
                    "api",
                    version="0.2.0",
                    source={"editable": "packages/api"},
                    deps=["shared", "requests"],
                )
            }
        )
        verdict = analyze_lock_scope(_base_lock(), current)
        assert verdict.affected_members == {"api"}

    def test_added_dependency_reaches_member(self):
        """shared gains a scipy edge; scipy is a new package in current."""
        packages = _base_packages()
        packages[2] = _pkg(
            "shared", source={"editable": "packages/shared"}, deps=["numpy", "scipy"]
        )
        packages.append(_pkg("scipy", version="1.13.0", wheel_hash="sha256:s1"))
        current = _lock(MEMBERS, packages, dependency_groups=DEV_GROUP)
        verdict = analyze_lock_scope(_base_lock(), current)
        assert verdict.fall_back is False
        # scipy was added and only shared depends on it → shared + dependents.
        assert verdict.affected_members == {"shared", "api", "worker"}
        assert "scipy" in verdict.changed_packages

    def test_removed_dependency_reaches_member(self):
        """api drops requests; requests and urllib3 leave the lock entirely."""
        packages = [
            _pkg("api", source={"editable": "packages/api"}, deps=["shared"]),
            _pkg("worker", source={"editable": "packages/worker"}, deps=["shared"]),
            _pkg("shared", source={"editable": "packages/shared"}, deps=["numpy"]),
            _pkg("numpy", version="1.26.0", wheel_hash="sha256:n1"),
            _pkg("pytest", version="8.0.0", wheel_hash="sha256:p1"),
        ]
        current = _lock(MEMBERS, packages, dependency_groups=DEV_GROUP)
        verdict = analyze_lock_scope(_base_lock(), current)
        assert verdict.fall_back is False
        # requests/urllib3 removal is reverse-walked through the base graph to api.
        assert verdict.affected_members == {"api"}
        assert verdict.changed_packages == {"requests", "urllib3"}


class TestMultiVersionDependency:
    """A transitive dependency locked at two versions (one per resolution marker)
    must still be reverse-walked to the member that uses it. Keying lock entries
    by name alone let the trailing entry overwrite the leading one, so a bump
    confined to the leading entry looked unchanged and the member was skipped.
    """

    # app → ipython, with ipython locked at two versions. The bump touches only
    # the first (9.10.1) entry; the trailing 9.12.0 entry is left untouched.
    def _ipython_lock(self, first_version: str) -> str:
        return _lock(
            ["app"],
            [
                _pkg("app", source={"editable": "packages/app"}, deps=["ipython"]),
                _pkg("ipython", version=first_version, wheel_hash="sha256:ip1"),
                _pkg("ipython", version="9.12.0", wheel_hash="sha256:ip2"),
            ],
        )

    def test_bump_of_non_last_entry_reaches_member(self):
        base = self._ipython_lock("9.10.1")
        current = self._ipython_lock("9.11.0")
        verdict = analyze_lock_scope(base, current)
        assert verdict.fall_back is False
        assert verdict.affected_members == {"app"}
        assert "ipython" in verdict.changed_packages


class TestGraphFlags:
    def test_no_dev_excludes_dev_edges(self):
        """With include_dev=False, a member's dev-only dep doesn't reach it."""
        base_packages = [
            _pkg("api", source={"editable": "packages/api"}),
            _pkg("worker", source={"editable": "packages/worker"}),
        ]
        # api pulls mypy only through a dev-dependency group.
        api_with_dev = (
            _pkg("api", source={"editable": "packages/api"})
            + '\n\n[package.dev-dependencies]\ndev = [\n    { name = "mypy" },\n]'
        )
        base = _lock(
            ["api", "worker"],
            [api_with_dev, base_packages[1], _pkg("mypy", version="1.0.0")],
        )
        current = _lock(
            ["api", "worker"],
            [api_with_dev, base_packages[1], _pkg("mypy", version="1.1.0")],
        )
        # With dev edges, mypy reaches api.
        assert analyze_lock_scope(base, current).affected_members == {"api"}
        # Without dev edges, mypy reaches no member → tooling → fall back.
        assert analyze_lock_scope(base, current, include_dev=False).fall_back is True
