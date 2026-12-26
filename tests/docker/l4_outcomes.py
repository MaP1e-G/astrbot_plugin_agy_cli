"""Private L4 pytest plugin. Export fixed labels only, never tracebacks or captured output."""

import json
from pathlib import Path

CASES = {
    "test_real_warm_policy_boundaries": "policy",
    "test_agent_mcp_compatibility[bridge-only]": "bridge",
}


def pytest_runtest_logreport(report):
    name = CASES.get(report.nodeid.split("::")[-1])
    if name and (report.when == "call" or not report.passed):
        with Path("l4-media.jsonl").open("a", encoding="utf8") as output:
            print(json.dumps(dict(case=name, outcome=report.outcome)), file=output)
