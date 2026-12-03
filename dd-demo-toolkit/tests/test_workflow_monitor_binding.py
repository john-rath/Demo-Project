"""
Regression tests for monitor-triggered workflow binding.

Bug (2026-12-03): no toolkit workflow had ever run. YAML
``trigger: {type: monitor, monitor_tags: [...]}`` was sent as
``{"monitorTrigger": {"monitor_tags": [...]}}``, but Datadog's
``monitorTrigger`` only accepts ``rateLimit`` and does not select monitors by
tag. A monitor starts a workflow by mentioning ``@workflow-<handle>`` in its
message, and the generated spec had no ``handle`` and no monitor message had
the mention. The fix gives every workflow a handle (YAML ``handle:`` or a slug
of its name), strips unsupported trigger fields, and appends the mention to
every monitor carrying all of a workflow's ``monitor_tags`` at deploy time.
See WORKFLOW_ACTIONS.md and STYLE_GUIDE.md §7.3.
"""

from pathlib import Path

import yaml

from dd_demo_toolkit.resources.monitors import MonitorManager, add_workflow_mentions
from dd_demo_toolkit.resources.workflows import WorkflowManager, workflow_handle

_WORKFLOW = {
    "name": "[Retail] Block Card-Testing Attack at the Edge",
    "description": "Block the attack.",
    "trigger": {
        "type": "monitor",
        "monitor_tags": ["incident_domain:fraud-security", "signal_chain:1-root-cause"],
        "conditions": [{"metric": "retail.security.card_testing_attempts_total"}],
    },
    "steps": [{"name": "gather", "type": "noop"}, {"name": "notify", "type": "noop"}],
}

_MONITORS = [
    {
        "name": "[Retail] Card-Testing Attack on Checkout",
        "type": "query alert",
        "query": "sum(last_5m):sum:retail.security.card_testing_attempts_total{*}.as_count() > 1500",
        "message": "Card-testing attack on checkout.",
        "tags": ["incident_domain:fraud-security", "signal_chain:1-root-cause"],
    },
    {
        # Same domain, different chain position: must NOT be bound.
        "name": "[Retail] Payment Decline Rate Spiking",
        "type": "query alert",
        "query": "avg(last_5m):avg:retail.security.payment_decline_pct{*} > 8",
        "message": "Declines spiking.",
        "tags": ["incident_domain:fraud-security", "signal_chain:3-symptom"],
    },
]


class _FakeAPI:
    def __init__(self):
        self.monitors = []
        self.workflows = []

    def create_monitor(self, payload):
        self.monitors.append(payload)
        return {"id": len(self.monitors), "name": payload["name"]}

    def create_workflow(self, payload):
        self.workflows.append(payload)
        return {"data": {"id": f"wf-{len(self.workflows)}", "attributes": payload["data"]["attributes"]}}


def _write_vertical(tmp_path: Path, workflows, monitors) -> Path:
    vdir = tmp_path / "retail"
    vdir.mkdir()
    (vdir / "workflows.yaml").write_text(yaml.safe_dump({"workflows": workflows}))
    (vdir / "monitors.yaml").write_text(yaml.safe_dump({"monitors": monitors}))
    return vdir


def test_handle_is_slug_of_name_or_explicit():
    assert workflow_handle(_WORKFLOW) == "retail-block-card-testing-attack-at-the-edge"
    assert workflow_handle({**_WORKFLOW, "handle": "block-card-testing"}) == "block-card-testing"


def test_spec_carries_handle_and_only_supported_trigger_fields(tmp_path):
    api = _FakeAPI()
    vdir = _write_vertical(tmp_path, [_WORKFLOW], [])

    res = WorkflowManager().deploy(str(vdir), api)

    assert res["total_errors"] == 0
    spec = api.workflows[0]["data"]["attributes"]["spec"]
    assert spec["handle"] == "retail-block-card-testing-attack-at-the-edge"
    monitor_trigger = next(t for t in spec["triggers"] if "monitorTrigger" in t)
    # monitor_tags / conditions are toolkit metadata, not API fields.
    assert monitor_trigger["monitorTrigger"] == {}
    assert monitor_trigger["startStepNames"] == ["gather"]
    # Agent trigger so the workflow can be started on demand.
    agent_trigger = next(t for t in spec["triggers"] if "agentTrigger" in t)
    assert agent_trigger["startStepNames"] == ["gather"]


def test_rate_limit_is_kept_on_monitor_trigger():
    wf = {**_WORKFLOW, "trigger": {**_WORKFLOW["trigger"], "rate_limit": {"count": 1, "interval": "3600s"}}}

    payload = WorkflowManager()._build_workflow_payload(wf, "retail")

    triggers = payload["data"]["attributes"]["spec"]["triggers"]
    monitor_trigger = next(t for t in triggers if "monitorTrigger" in t)
    assert monitor_trigger["monitorTrigger"] == {"rateLimit": {"count": 1, "interval": "3600s"}}


def test_prebuilt_spec_gets_handle_unless_it_has_one():
    wf = {**_WORKFLOW, "spec": {"triggers": [], "steps": []}}
    spec = WorkflowManager()._build_workflow_payload(wf, "retail")["data"]["attributes"]["spec"]
    assert spec["handle"] == "retail-block-card-testing-attack-at-the-edge"

    wf["spec"] = {"handle": "ui-exported", "triggers": [], "steps": []}
    spec = WorkflowManager()._build_workflow_payload(wf, "retail")["data"]["attributes"]["spec"]
    assert spec["handle"] == "ui-exported"


def test_matching_monitors_get_exactly_one_mention(tmp_path):
    api = _FakeAPI()
    vdir = _write_vertical(tmp_path, [_WORKFLOW], _MONITORS)

    res = MonitorManager().deploy(str(vdir), api)

    assert res["total_errors"] == 0
    by_name = {m["name"]: m["message"] for m in api.monitors}
    mention = "@workflow-retail-block-card-testing-attack-at-the-edge"
    assert by_name["[Retail] Card-Testing Attack on Checkout"].count(mention) == 1
    assert by_name["[Retail] Card-Testing Attack on Checkout"].startswith("Card-testing attack on checkout.")
    assert "@workflow-" not in by_name["[Retail] Payment Decline Rate Spiking"]


def test_mention_is_idempotent():
    bindings = [{"handle": "retail-block", "monitor_tags": ["incident_domain:fraud-security"]}]
    tags = ["incident_domain:fraud-security", "vertical:retail"]

    once = add_workflow_mentions("Attack.", tags, bindings)
    twice = add_workflow_mentions(once, tags, bindings)

    assert once == twice
    assert once.count("@workflow-retail-block") == 1
    # A longer handle sharing the prefix is a different workflow.
    longer = add_workflow_mentions("Attack. @workflow-retail-block-v2", tags, bindings)
    assert longer.count("@workflow-retail-block") == 2


def test_retail_vertical_binds_each_workflow_to_its_p1_monitor():
    vdir = Path(__file__).resolve().parents[1] / "verticals" / "retail"
    api = _FakeAPI()

    MonitorManager().deploy(str(vdir), api, dry_run=False)

    mentioned = {
        m["name"]: [w for w in m["message"].split() if w.startswith("@workflow-")]
        for m in api.monitors
        if "@workflow-" in m["message"]
    }
    assert mentioned == {
        "[Retail] Checkout Failure Rate Elevated": [
            "@workflow-retail-express-pay-canary-regression-evidence-notify"
        ],
        "[Retail] Recommendations Grounded on Out-of-Stock Inventory": [
            "@workflow-retail-recommender-fallback-on-stale-inventory-feed"
        ],
        "[Retail] Card-Testing Attack on Checkout": [
            "@workflow-retail-block-card-testing-attack-at-the-edge"
        ],
    }
