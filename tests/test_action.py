"""Tests for the GitHub Action's output derivation.

``action.yml`` pipes ``difftrace --json`` into ``src/difftrace/_action.py``;
these tests exercise that same module, both imported and run as the script
the action invokes.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from difftrace import _action
from difftrace._action import action_outputs

ACTION_YML = Path(__file__).parent.parent / "action.yml"


def _single(affected: list[str], *, test_all: bool = False) -> dict:
    return {"directly_changed": [], "affected": affected, "test_all": test_all}


def _multi(affected: list[dict], *, test_all: bool = False) -> dict:
    return {
        "directly_changed": [],
        "affected": affected,
        "test_all": test_all,
        "workspaces": ["python", "python2"],
    }


class TestSingleLock:
    def test_typical_change(self):
        out = action_outputs(_single(["api", "shared", "worker"]))
        assert json.loads(out["affected"]) == ["api", "shared", "worker"]
        assert json.loads(out["matrix"]) == {"package": ["api", "shared", "worker"]}
        assert out["has_affected"] == "true"
        assert out["test_all"] == "false"
        assert out["count"] == "3"

    def test_no_changes(self):
        out = action_outputs(_single([]))
        assert json.loads(out["affected"]) == []
        assert json.loads(out["matrix"]) == {"package": []}
        assert out["has_affected"] == "false"
        assert out["test_all"] == "false"
        assert out["count"] == "0"

    def test_root_trigger(self):
        out = action_outputs(_single(["api", "shared"], test_all=True))
        assert out["has_affected"] == "true"
        assert out["test_all"] == "true"


class TestMultiLock:
    def test_affected_qualified(self):
        out = action_outputs(
            _multi(
                [
                    {"name": "api", "workspace": "python"},
                    {"name": "worker", "workspace": "python2"},
                ]
            )
        )
        assert json.loads(out["affected"]) == ["python/api", "python2/worker"]

    def test_root_workspace_entries_unqualified(self):
        out = action_outputs(_multi([{"name": "api", "workspace": ""}]))
        assert json.loads(out["affected"]) == ["api"]

    def test_matrix_include_form(self):
        out = action_outputs(
            _multi(
                [
                    {"name": "api", "workspace": "python"},
                    {"name": "api", "workspace": "python2"},
                ]
            )
        )
        assert json.loads(out["matrix"]) == {
            "include": [
                {"package": "api", "workspace": "python"},
                {"package": "api", "workspace": "python2"},
            ]
        }

    def test_empty_keeps_flat_shape_and_has_affected_false(self):
        """GitHub rejects `matrix.include: []`; has_affected=false gates it."""
        out = action_outputs(_multi([]))
        assert json.loads(out["matrix"]) == {"package": []}
        assert out["has_affected"] == "false"


class TestScript:
    def test_runs_as_script(self):
        """The action runs the file directly, not via the installed package."""
        proc = subprocess.run(
            [sys.executable, _action.__file__],
            input=json.dumps(_single(["api"], test_all=True)),
            capture_output=True,
            text=True,
            check=True,
        )
        lines = dict(line.split("=", 1) for line in proc.stdout.splitlines())
        assert lines == {
            "affected": '["api"]',
            "matrix": '{"package": ["api"]}',
            "has_affected": "true",
            "test_all": "true",
            "count": "1",
        }

    def test_action_yml_invokes_this_module(self):
        assert "src/difftrace/_action.py" in ACTION_YML.read_text()


@pytest.mark.parametrize(
    "value",
    ["${{ inputs.", "${{ steps.resolve-base.outputs.base }}"],
)
def test_action_run_blocks_take_inputs_from_env(value):
    """Expressions in `run:` are pasted into the script before bash parses it.

    Every input and step output must reach the scripts through `env:` instead,
    so a value can never be executed as shell code.
    """
    text = ACTION_YML.read_text()
    run_blocks = text.split("run: |")[1:]
    for block in run_blocks:
        body = block.split("\n    - ")[0]
        assert value not in body


def test_action_installs_difftrace_with_a_supported_python():
    """A job-wide UV_PYTHON below 3.11 must not break the install."""
    assert "uv tool install --python '>=3.11'" in ACTION_YML.read_text()


def test_script_entry_point_in_process(monkeypatch, capsys):
    """Run the file as __main__ in-process, as the action does in a subprocess."""
    import io
    import runpy

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_single(["api", "core"]))))
    runpy.run_path(_action.__file__, run_name="__main__")
    lines = capsys.readouterr().out.splitlines()
    assert "has_affected=true" in lines
    assert "count=2" in lines
