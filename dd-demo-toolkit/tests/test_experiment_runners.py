"""
Regression tests for the LLM Obs experiment runners (compose + KnitWell matrix).

Bug (2026-12-03): ``llm-experiment`` and ``retail-recs-experiment`` ran ddtrace
without DD_SERVICE, so ddtrace inferred ``service:app`` from the /app workdir
and their experiment spans showed up in APM as a stray ``app`` service with
``env:none`` (confirmed in AOP: entrypoint.name risk_eval_experiment and
product_recommender_experiment). The KnitWell runner also looped every 5
minutes and had 4 candidates instead of the planned 3 models x 2 prompts.
"""

import ast
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parent.parent


def _env(service):
    compose = yaml.safe_load((_ROOT / "docker-compose.yaml").read_text())
    env = compose["services"][service]["environment"]
    return dict(item.split("=", 1) for item in env)


def test_experiment_runners_set_unified_service_tags():
    expected = {
        "llm-experiment": "ey-risk-eval-experiment",
        "retail-recs-experiment": "knitwell-recs-experiment",
    }
    for service, dd_service in expected.items():
        env = _env(service)
        assert env.get("DD_SERVICE") == dd_service, service
        assert env.get("DD_ENV") == "demo", service
        assert env.get("DD_VERSION"), service


def test_knitwell_experiment_runs_hourly():
    assert _env("retail-recs-experiment")["EXPERIMENT_INTERVAL_SEC"] == "3600"
    src = (_ROOT / "data_obs/llm_experiments/product_recommender_experiment.py").read_text()
    assert 'os.environ.get("EXPERIMENT_INTERVAL_SEC", "3600")' in src


def test_knitwell_candidates_are_three_models_by_two_prompts():
    src = (_ROOT / "data_obs/llm_experiments/product_recommender_experiment.py").read_text()
    node = next(
        n
        for n in ast.parse(src).body
        if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", None) == "CANDIDATES"
    )
    candidates = ast.literal_eval(node.value)
    pairs = {(c["model"], c["prompt"]) for c in candidates.values()}
    models = {"claude-sonnet-4-5", "gpt-4o", "gpt-4o-mini"}
    assert pairs == {(m, p) for m in models for p in ("1.0.0", "2.1.0")}
    for name, c in candidates.items():
        assert name == f"{c['model']}__prompt-v{c['prompt'].rsplit('.', 1)[0]}"
