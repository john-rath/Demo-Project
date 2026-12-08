"""
Monitor Summary (manage_status) widgets query the Manage Monitors search, whose
bare ``key:value`` terms must be built-in monitor facets. A monitor TAG has to
be wrapped as ``tag:"key:value"``.

Regression (2026-12-08): the KnitWell omnichannel journey's eight per-brand
"checkout synthetics" widgets used ``... brand:loft`` and every one rendered
"Invalid Query: 'brand' wasn't recognized as a facet". The fix is
``tag:"brand:loft"``.
"""

import json
import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_DASHBOARDS = sorted(_ROOT.glob("verticals/**/dashboards/*.json"))
# Built-in Manage Monitors search facets (anything else is a tag: tag:"key:value").
_FACETS = {
    "creator", "env", "group", "id", "metric", "multi", "muted", "notification",
    "priority", "scope", "service", "status", "tag", "team", "title", "type",
}
# Strip tag:"..." / tag:(...) / tag:key:value first, then every remaining key: is bare.
_TAG_TERM = re.compile(r'tag:(?:"[^"]*"|\([^)]*\)|\S+)')
_BARE_KEY = re.compile(r"(?<![\w.@-])([A-Za-z_][\w.-]*):")


def _manage_status_queries(node):
    if isinstance(node, dict):
        if node.get("type") == "manage_status" and "query" in node:
            yield node.get("title", ""), node["query"]
        for value in node.values():
            yield from _manage_status_queries(value)
    elif isinstance(node, list):
        for value in node:
            yield from _manage_status_queries(value)


def _bare_keys(query):
    return set(_BARE_KEY.findall(_TAG_TERM.sub(" ", query)))


def test_bare_brand_key_is_flagged_and_tag_form_is_not():
    assert _bare_keys("type:synthetics service:knitwell-storefront brand:loft") == {
        "type", "service", "brand"}
    assert _bare_keys('type:synthetics service:knitwell-storefront tag:"brand:loft"') == {
        "type", "service"}
    assert _bare_keys("tag:(vertical:retail AND incident_domain:fraud-security)") == set()
    assert _bare_keys("tag:signal_chain:1-root-cause tag:vertical:finance") == set()


@pytest.mark.parametrize("path", _DASHBOARDS, ids=lambda p: str(p.relative_to(_ROOT)))
def test_manage_status_queries_use_only_monitor_facets(path):
    dashboard = json.loads(path.read_text())
    for title, query in _manage_status_queries(dashboard):
        unknown = _bare_keys(query) - _FACETS
        assert not unknown, f"{title!r}: wrap {sorted(unknown)} as tag:\"key:value\" in {query!r}"
