"""
Brand separation for the KnitWell retail vertical (2026-12-03).

KnitWell runs eight brands, and every view must keep them apart: a widget either
splits by ``brand`` or follows the ``$brand`` template variable, or it says that
it is an all-brands / shared view (in its title or its section header). A
monitor groups by ``brand`` unless its source is brand-less by design (the
shared data centers, the cross-brand model eval set) or is a service-wide
ratio. ``retail.app.*`` carries a per-request brand (traces.request_dimensions),
but at ~1 trace per service per tick a per-brand checkout-service error ratio
would flap on single baseline errors, so that monitor stays service-wide; the
incident's errors still land on its brand in APM.

A split by a per-brand IDENTITY counts too (2026-12-07): each brand's site and
registers are their own service (`chicos-storefront-api`, `chicos-cloud-pos`,
`talbots-xstore-pos`, RUM `chicos-storefront` / `chicos-store-pos`) and each
brand's content agent its own LLM Observability app (`knitwell-content-chicos`),
so `by {service}` / `by {ml_app}` over those (or a span/RUM group-by on
`@brand` or `service`) keeps brands apart.

Gaps this caught: Brand Command Center KPIs and live sessions blended all brands
unlabeled, rec_eval_node was stamped brand:ann-taylor by round-robin, and the
store SD-WAN tunnel monitor alerted per hostname without the brand.
"""

import json
import re
from pathlib import Path

import pytest
import yaml

from dd_demo_toolkit.config import ConfigLoader

_ROOT = Path(__file__).resolve().parent.parent
_RETAIL = _ROOT / "verticals" / "retail"
_LABEL = re.compile(r"all brands|all eight brands|shared", re.IGNORECASE)
_SKIP_TYPES = {"note", "image", "free_text", "manage_status"}
# Sources with no brand dimension by design, plus the service-wide retail.app.* ratio.
_BRANDLESS_SOURCES = ("rec_eval_node", "corp_datacenter", "retail.app.")
# Queries whose `service` / `ml_app` values are one per brand.
_PER_BRAND_SOURCE = re.compile(r"knitwell-content-\*|service:\*-(storefront-api|cloud-pos|xstore-pos)|"
                               r"KnitWell Store POS|KnitWell Storefront")
_PER_BRAND_SPLIT = re.compile(r'by \{[^}]*\b(service|ml_app)\b|"facet": "(@brand|service)"')


def _queries(definition):
    out = []
    for req in definition.get("requests") or []:
        for q in req.get("queries") or []:
            out.append(q.get("query") or json.dumps(q))
    return out


def _widgets_with_section(widgets):
    section = ""
    for w in widgets:
        d = w["definition"]
        if d["type"] == "group":
            yield from _widgets_with_section(d["widgets"])
        elif d["type"] == "note":
            section = d.get("content", "").splitlines()[0] if d.get("content") else ""
        else:
            yield d, section


@pytest.mark.parametrize("path", sorted((_RETAIL / "dashboards").glob("*.json")), ids=lambda p: p.stem)
def test_every_widget_keeps_brands_apart_or_says_it_does_not(path):
    dash = json.loads(path.read_text())
    blended = []
    for d, section in _widgets_with_section(dash["widgets"]):
        if d["type"] in _SKIP_TYPES:
            continue
        qs = _queries(d)
        splits = any(re.search(r"by \{[^}]*\bbrand\b", q) or '"facet": "@brand"' in q
                     or (_PER_BRAND_SOURCE.search(q) and _PER_BRAND_SPLIT.search(q)) for q in qs)
        filters = any("$brand" in q for q in qs)
        labeled = bool(_LABEL.search(d.get("title", "")) or _LABEL.search(section))
        if not (splits or filters or labeled):
            blended.append(d.get("title"))
    assert blended == [], f"{path.name}: widgets blend brands without saying so: {blended}"


def test_monitors_group_by_brand_unless_source_is_brandless():
    monitors = yaml.safe_load((_RETAIL / "monitors.yaml").read_text())["monitors"]
    missing = [
        m["name"]
        for m in monitors
        if not re.search(r"by \{[^}]*\bbrand\b", m["query"])
        and not (_PER_BRAND_SOURCE.search(m["query"]) and _PER_BRAND_SPLIT.search(m["query"]))
        and not any(src in m["query"] for src in _BRANDLESS_SOURCES)
    ]
    assert missing == []


def test_brandless_device_types_carry_no_brand():
    config = ConfigLoader(str(_ROOT / "verticals")).load_vertical("retail")
    for cat_name, cat in config["device_categories"].items():
        for dev in cat["devices"]:
            if dev["type"] == "rec_eval_node" or cat_name == "corp_datacenter":
                assert (dev.get("location") or {}).get("brand", "unset") is None, dev["type"]
