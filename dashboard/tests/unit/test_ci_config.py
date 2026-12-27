"""CI workflow and lint configuration."""
import re

import yaml

from tests.unit.test_web_tier_isolation import REPO, _template

WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
PLATFORM_TEMPLATES = (
    "01-networking.yaml", "02-ecr.yaml", "04-service.yaml",
    "06-notifications.yaml", "08-artifacts.yaml", "10-monitoring.yaml",
)


def _workflow():
    return yaml.safe_load(WORKFLOW.read_text())


def test_workflow_has_the_six_jobs():
    assert set(_workflow()["jobs"]) == {
        "test", "js-tests", "cfn-lint", "checkov", "bandit", "shellcheck"}


def test_js_tests_job_runs_node_test_from_dashboard():
    steps = _workflow()["jobs"]["js-tests"]["steps"]
    uses = [step["uses"] for step in steps if "uses" in step]
    assert any(ref.startswith("actions/setup-node@") for ref in uses)
    runs = [step for step in steps if "run" in step]
    assert any(step["run"].strip() == "node --test tests/js/"
               and step.get("working-directory") == "dashboard" for step in runs)


def test_workflow_token_is_read_only():
    wf = _workflow()
    assert wf["permissions"] == {"contents": "read"}
    for job in wf["jobs"].values():
        assert "permissions" not in job


def test_workflow_triggers_and_concurrency():
    wf = _workflow()
    # PyYAML reads the bare key `on` as True.
    # Push runs only for main, so a push to a PR branch does not start a
    # second run next to the pull_request run.
    assert wf.get("on", wf.get(True)) == {
        "push": {"branches": ["main"]},
        "pull_request": {"branches": ["main"]},
    }
    assert "group" in wf["concurrency"]


def test_every_action_is_pinned_to_a_commit_sha():
    uses = [step["uses"] for job in _workflow()["jobs"].values()
            for step in job["steps"] if "uses" in step]
    assert uses
    for ref in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), ref


def test_workflow_uses_no_secrets():
    assert "secrets." not in WORKFLOW.read_text()


def test_lint_tool_versions_are_pinned():
    text = WORKFLOW.read_text()
    assert "cfn-lint==1.60.1" in text
    assert "checkov==3.4.5" in text
    assert "bandit==1.9.4" in text
    assert "dashboard/requirements-dev.txt" in text


def test_lint_configs_have_no_global_skips():
    cfn = yaml.safe_load((REPO / ".cfnlintrc").read_text())
    assert "ignore_checks" not in cfn
    assert "deploy/cloudformation/templates/*.yaml" in cfn["templates"]
    ck = yaml.safe_load((REPO / ".checkov.yaml").read_text())
    assert "skip-check" not in ck
    assert set(ck["framework"]) == {"cloudformation", "github_actions"}


def test_every_inline_checkov_skip_has_a_reason():
    found = 0
    for name in PLATFORM_TEMPLATES:
        for logical_id, res in _template(name)["Resources"].items():
            for skip in (res.get("Metadata") or {}).get("checkov", {}).get("skip", []):
                found += 1
                assert re.fullmatch(r"CKV2?_AWS_\d+", skip["id"]), (name, logical_id)
                assert str(skip.get("comment", "")).strip(), (name, logical_id, skip["id"])
    assert found
