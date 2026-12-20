"""Run the workflow's real polling loop with a synthetic runner queue."""
from pathlib import Path
from types import SimpleNamespace
import textwrap

import pytest
import yaml


@pytest.mark.parametrize("outcome", ["success", "failure", "cancelled", "missing", "stuck"])
def test_entrypoint_waits_for_queued_shards_without_waiving_results(outcome):
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/ci-entrypoint.yml"
    job = yaml.safe_load(workflow.read_text())["jobs"]["required"]
    body = job["steps"][-1]["run"]
    source = textwrap.dedent(body[body.index("DEADLINE = "):].rsplit("\nPY", 1)[0])
    now = 0

    def advance(seconds):
        nonlocal now
        now += seconds
        assert now < (job["timeout-minutes"] - 2) * 60

    def checks(_url):
        complete = now >= 65 * 60 and outcome != "stuck"
        return [{"check_runs": [] if outcome == "missing" else [{
            "name": "shard", "status": "completed" if complete else "in_progress",
            "conclusion": outcome if complete else None,
        }]}]

    import sys
    scope = dict(time=SimpleNamespace(time=lambda: now, sleep=advance), gh_json=checks,
                 expected={"shard": "suite.yml"}, SELF="CI Entrypoint", REPO="r", SHA="s", sys=sys)
    if outcome == "success":
        exec(source, scope)
    else:
        with pytest.raises(SystemExit) as error:
            exec(source, scope)
        assert error.value.code
    assert now >= 65 * 60
