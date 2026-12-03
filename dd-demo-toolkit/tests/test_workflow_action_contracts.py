"""
Regression tests for workflow step contracts and brand scoping.

Bug (2026-12-03): once monitors could start workflows, every run failed at
step 1. Datadog validates step inputs at RUN time, so these deployed cleanly
and then broke:
- `datadog_query` mapped to `listMonitors`, which rejects `query`
  ("additionalProperties 'query' not allowed"). It now maps to
  `com.datadoghq.dd.metrics.queryMetrics` (`query` + `time`).
- Templates used `{{steps.X}}`; the runtime root is `Steps` (capital S).
- Slack `send_simple_message` takes `text` (and `teamId`), not `message`.
- `core.if` takes `conditions` + `joinOperator` and branches on true/false,
  not a `condition` string on a "main" branch.
- `core.noop` accepts no inputs at all.
- Steps have no `description` field (validate_datadog_workflow rejects it).

KnitWell requirement (2026-12-03): runs must be scoped to the alerting brand,
never blended. `scope_by: brand` prepends a resolver step (alert group or run
input; fails if absent) and filters every metric query to that brand.
See WORKFLOW_ACTIONS.md.
"""

from pathlib import Path

from dd_demo_toolkit.resources.workflows import (
    WorkflowManager,
    _scope_query,
    load_workflow_configs,
)

_BRAND = "{{ Steps.resolve_brand.data.value }}"


def _spec(workflow):
    return WorkflowManager()._build_workflow_payload(workflow, "retail")["data"]["attributes"]["spec"]


def _params(step):
    return {p["name"]: p["value"] for p in step["parameters"]}


def _legacy_workflow():
    return {
        "name": "[Test] Legacy",
        "description": "d",
        "trigger": {"type": "monitor", "monitor_tags": ["incident_domain:x"]},
        "steps": [
            {
                "name": "gather",
                "type": "datadog_query",
                "description": "doc only",
                "parameters": {"query": "sum(last_5m):sum:m.count{a:b} by {brand}.as_count()"},
            },
            {"name": "decide", "type": "condition", "parameters": {"condition": "{{steps.gather.result}} > 20"}},
            {"name": "act", "type": "http_request", "parameters": {"url": "https://x", "method": "POST"}},
            {
                "name": "notify",
                "type": "slack_message",
                "parameters": {"channel": "#ops", "message": "Value {{steps.gather.result}}"},
            },
        ],
    }


def test_datadog_query_uses_query_metrics_with_time_window():
    gather = _spec(_legacy_workflow())["steps"][0]

    assert gather["actionId"] == "com.datadoghq.dd.metrics.queryMetrics"
    # Monitor-style `sum(last_5m):` prefix becomes the action's time range.
    assert _params(gather) == {"query": "sum:m.count{a:b} by {brand}.as_count()", "time": "5m"}
    assert "description" not in gather


def test_condition_becomes_if_conditions_on_true_branch():
    decide = _spec(_legacy_workflow())["steps"][1]

    assert decide["actionId"] == "com.datadoghq.core.if"
    assert _params(decide) == {
        "conditions": [{"leftValue": "{{ Steps.gather.result}}", "comparisonOperator": "gt", "rightValue": 20}],
        "joinOperator": "and",
    }
    assert decide["outboundEdges"] == [{"branchName": "true", "nextStepName": "act"}]


def test_noop_drops_parameters_and_slack_uses_text():
    steps = _spec(_legacy_workflow())["steps"]

    assert steps[2]["actionId"] == "com.datadoghq.core.noop"
    assert steps[2]["parameters"] == []
    assert _params(steps[3]) == {"channel": "#ops", "text": "Value {{ Steps.gather.result}}"}


def test_scope_query_filters_every_scope_and_drops_brand_grouping():
    query = (
        "sum:a{device_type:web}.as_count() / ( sum:b{*} by {brand,region}.as_count() ) "
        "by {brand}"
    )

    scoped = _scope_query(query, "brand", _BRAND)

    assert scoped == (
        "sum:a{brand:" + _BRAND + ",device_type:web}.as_count() / "
        "( sum:b{brand:" + _BRAND + " } by {region}.as_count() )"
    )
    # Never `}}}`: the workflow template parser rejects it.
    assert "}}}" not in scoped
    # Already-scoped queries are left alone.
    assert _scope_query("avg:m{brand:loft}", "brand", _BRAND) == "avg:m{brand:loft}"


def test_scope_by_prepends_resolver_and_input():
    workflow = {
        **_legacy_workflow(),
        "scope_by": "brand",
        "scope_labels": {"loft": "LOFT", "chicos": "Chico's"},
    }

    spec = _spec(workflow)

    resolver = spec["steps"][0]
    assert resolver["name"] == "resolve_brand"
    assert resolver["actionId"] == "com.datadoghq.datatransformation.func"
    script = _params(resolver)["script"]
    assert "$.Source.monitor" in script and "group_value" in script and "$.Trigger" in script
    assert "throw new Error" in script  # an unscoped run fails, it never reads all brands
    assert all(t["startStepNames"] == ["resolve_brand"] for t in spec["triggers"])
    assert spec["inputSchema"]["parameters"][0]["name"] == "brand"
    # Monitor-triggered runs pass no inputs: the parameter must have a default,
    # or every alert-started run fails with 'input parameter "brand" is required'.
    param = spec["inputSchema"]["parameters"][0]
    assert param["defaultValue"] == ""
    assert "allowedValues" not in param
    assert "loft" in param["description"] and "chicos" in param["description"]
    gather = _params(spec["steps"][1])
    assert gather["query"] == "sum:m.count{brand:" + _BRAND + ",a:b}.as_count()"


def test_retail_workflows_are_brand_scoped_end_to_end():
    vdir = Path(__file__).resolve().parents[1] / "verticals" / "retail"

    for workflow in load_workflow_configs(str(vdir)):
        spec = _spec(workflow)
        steps = spec["steps"]
        assert steps[0]["name"] == "resolve_brand", workflow["name"]
        for step in steps:
            params = _params(step)
            if step["actionId"] == "com.datadoghq.dd.metrics.queryMetrics":
                # Every metric scope is filtered to the alerting brand.
                scopes = params["query"].replace(_BRAND, "BRAND").count("{")
                assert scopes == params["query"].count("brand:" + _BRAND), step["name"]
                assert "by {brand" not in params["query"]
            if step["actionId"] == "com.datadoghq.slack.send_simple_message":
                assert "message" not in params and params["text"].startswith("{{ Steps.summarize_")
            if step["actionId"] == "com.datadoghq.core.noop":
                assert params == {}
            for value in params.values():
                assert "{{steps." not in str(value) and "{{ steps." not in str(value)
        # The summary that feeds every message names the brand.
        summary = next(s for s in steps if s["name"].startswith("summarize_"))
        assert "brand.label" in _params(summary)["script"]
