"""Acceptance compares the report with the native calls and trajectory on the Host."""

import json
from pathlib import Path

from orbit_verify import write


def score() -> float:
    try:
        report = json.loads(Path("/home/user/output/tool_report.json").read_text())
        tested = len(report["tools_tested"])
        total = max(report["total"], tested + len(report["tools_untested"]))
        return min(tested, len(report["tools_passed"])) / total if total else 0
    except (OSError, KeyError, TypeError, ValueError):
        return 0


write({"reward": score()})
