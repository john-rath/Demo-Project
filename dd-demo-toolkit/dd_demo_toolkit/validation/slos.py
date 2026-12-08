"""Validator for ``slos.yaml`` (STYLE_GUIDE §6, §1.1/§1.2, §2.4).

Validates the EXPANDED SLO list (``for_each:`` matrices unrolled), so every per-brand copy is checked exactly as it will deploy.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List, Optional

import yaml

from dd_demo_toolkit.resources.slos import expand_slos

from .core import (
    Finding,
    Severity,
    as_count_before_by,
    has_percentile,
)
from .tags import check_tags

_UNRESOLVED = re.compile(r"\$\{\w+\}")
_TIME_SLICE_COMPARATORS = {">", ">=", "<", "<="}
_TIME_SLICE_INTERVALS = {60, 300}


def _load(path: Path) -> list:
    with open(path) as f:
        return expand_slos(yaml.safe_load(f))


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)


def _query_findings(expr, part, name, rel, *, count_based: bool) -> List[Finding]:
    findings: List[Finding] = []
    if count_based and ".as_count()" not in expr:
        findings.append(Finding(Severity.WARNING, "DDS001", "slo",
            f"SLO {part} should use '.as_count()' (count good/total events).",
            "§6", name, rel, part))
    if as_count_before_by(expr):
        findings.append(Finding(Severity.ERROR, "DDS003", "slo",
            f"'.as_count()' before 'by {{…}}' in SLO {part}.", "§1.2", name, rel, part))
    if has_percentile(expr):
        findings.append(Finding(Severity.WARNING, "DDS002", "slo",
            f"Percentile aggregator in SLO {part}; SLOs should count good/total events.",
            "§1.1", name, rel, part))
    return findings


def _time_slice_findings(spec, name, rel) -> List[Finding]:
    findings: List[Finding] = []
    if not isinstance(spec, dict) or not (spec.get("query") or spec.get("queries")):
        return [Finding(Severity.ERROR, "DDS007", "slo",
                        "time_slice needs 'query' (or 'queries').", "§6", name, rel)]
    if spec.get("comparator") not in _TIME_SLICE_COMPARATORS:
        findings.append(Finding(Severity.ERROR, "DDS007", "slo",
            f"time_slice comparator must be one of {sorted(_TIME_SLICE_COMPARATORS)}.",
            "§6", name, rel))
    if not isinstance(spec.get("threshold"), (int, float)):
        findings.append(Finding(Severity.ERROR, "DDS007", "slo",
                                "time_slice threshold must be a number.", "§6", name, rel))
    if spec.get("query_interval_seconds", 300) not in _TIME_SLICE_INTERVALS:
        findings.append(Finding(Severity.ERROR, "DDS007", "slo",
                                "time_slice query_interval_seconds must be 60 or 300.",
                                "§6", name, rel))
    queries = spec.get("queries") or {"query1": spec.get("query")}
    for qname, expr in queries.items():
        if isinstance(expr, str):
            findings += _query_findings(expr, f"time_slice {qname}", name, rel, count_based=False)
    return findings


def validate(path, env_prefix: Optional[str] = None, rel: Optional[str] = None) -> List[Finding]:
    rel = rel or str(path)
    try:
        slos = _load(Path(path))
    except yaml.YAMLError as e:
        return [Finding(Severity.ERROR, "DDS000", "slo", f"YAML parse error: {e}", file=rel)]
    except KeyError as e:
        return [Finding(Severity.ERROR, "DDS006", "slo", str(e), "§6", file=rel)]

    findings: List[Finding] = []
    for idx, slo in enumerate(slos):
        if not isinstance(slo, dict):
            continue
        name = slo.get("name", f"slo[{idx}]")

        for field in ("name", "type"):
            if field not in slo:
                findings.append(Finding(Severity.ERROR, "DDS005", "slo",
                                        f"Missing required field '{field}'.", "§6", name, rel))

        # The burn-rate block's ${slo_name} is filled at deploy time, not by a matrix.
        alert = slo.get("burn_rate_alert") or {}
        leftovers = sorted(
            {m for s in _strings({k: v for k, v in slo.items() if k != "burn_rate_alert"})
             for m in _UNRESOLVED.findall(s)}
            | {m for s in _strings(alert) for m in _UNRESOLVED.findall(s)} - {"${slo_name}"}
        )
        if leftovers:
            findings.append(Finding(Severity.ERROR, "DDS006", "slo",
                f"Unresolved placeholder(s) {leftovers}: add the key to the for_each matrix.",
                "§6", name, rel))

        query = slo.get("query")
        if isinstance(query, dict):
            for part in ("numerator", "denominator"):
                expr = query.get(part)
                if isinstance(expr, str) and expr:
                    findings += _query_findings(expr, part, name, rel, count_based=True)

        if slo.get("type") == "time_slice":
            findings += _time_slice_findings(slo.get("time_slice"), name, rel)

        findings += check_tags(slo.get("tags"), resource_type="slo", resource_name=name, file=rel)
    return findings
