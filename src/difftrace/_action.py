"""Turn ``difftrace --json`` output into the GitHub Action's outputs.

``action.yml`` runs this file as a script (it uses only the standard library),
and the tests import it, so the logic the action ships is the logic that is
tested.

Usage: ``difftrace --json ... | python _action.py`` prints one ``key=value``
line per output, ready to append to ``$GITHUB_OUTPUT``.
"""

from __future__ import annotations

import json
import sys


def action_outputs(data: dict) -> dict[str, str]:
    """Derive the action outputs from a parsed ``difftrace --json`` result.

    Single-lock results list bare names and produce ``{"package": [...]}``.
    Multi-lock results list ``{"name", "workspace"}`` entries and produce
    ``{"include": [{"package", "workspace"}, ...]}``. An empty result keeps
    the flat shape; consumers gate matrix jobs on ``has_affected``.
    """
    aff = data["affected"]
    if aff and isinstance(aff[0], dict):
        affected = [
            f"{e['workspace']}/{e['name']}" if e["workspace"] else e["name"]
            for e in aff
        ]
        matrix: dict = {
            "include": [
                {"package": e["name"], "workspace": e["workspace"]} for e in aff
            ]
        }
    else:
        affected = list(aff)
        matrix = {"package": affected}
    return {
        "affected": json.dumps(affected),
        "matrix": json.dumps(matrix),
        "has_affected": "true" if affected else "false",
        "test_all": "true" if data["test_all"] else "false",
        "count": str(len(affected)),
    }


def main() -> None:
    outputs = action_outputs(json.load(sys.stdin))
    for key, value in outputs.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
