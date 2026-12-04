"""
KnitWell shopper traffic (docker/knitwell_storefront/shopper.py): incident
focus (including the Chico's card-testing state), brand mix during incidents,
assistant usage rates, and the card-testing bot's request shape. Hermetic: no
browser, no network; state files live in tmp_path.
"""

import collections
import importlib.util
import ipaddress
import json
import random
import re
from pathlib import Path

import pytest

DIR = Path(__file__).parent.parent / "docker" / "knitwell_storefront"


@pytest.fixture()
def shopper(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("knitwell_shopper_under_test", DIR / "shopper.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "STATE_DIR", tmp_path)
    return module


def _write(tmp_path, name, **state):
    (tmp_path / name).write_text(json.dumps(state))


def test_no_focus_without_a_live_incident(shopper, tmp_path):
    assert shopper._focus() == (None, 0.0)
    _write(tmp_path, "retail-security.json", phase="normal", brand="chicos")
    assert shopper._focus() == (None, 0.0)


def test_card_testing_incident_shifts_traffic_to_chicos(shopper, tmp_path):
    _write(tmp_path, "retail-security.json", phase="attack", brand="chicos")
    brand, bias = shopper._focus()
    assert brand == "chicos" and 0 < bias < 1


def test_express_pay_incident_takes_precedence(shopper, tmp_path):
    _write(tmp_path, "retail-security.json", phase="attack", brand="chicos")
    _write(tmp_path, "retail-checkout.json", phase="revenue_impact", brand="loft")
    assert shopper._focus()[0] == "loft"


def test_every_brand_keeps_shopping_during_an_incident(shopper):
    random.seed(7)
    counts = collections.Counter(shopper._pick_brand("loft") for _ in range(20000))
    assert set(counts) == set(shopper.BRAND_WEIGHTS)
    assert counts["loft"] / 20000 < 0.5
    # WHBM and Chico's keep a real share, so their checkouts keep completing.
    assert counts["whbm"] / 20000 > 0.05 and counts["chicos"] / 20000 > 0.06


def test_assistant_and_jailbreak_rates(shopper):
    random.seed(11)
    plans = [shopper._assistant_plan() for _ in range(100000)]
    used = [p for p in plans if p]
    assert 0.13 < len(used) / len(plans) < 0.17
    jail = [p for p in used if p[2]]
    assert 0.01 < len(jail) / len(used) < 0.03
    assert {p[0] for p in used} == {"home", "product"}
    assert all(p[1] in shopper.JAILBREAK_PROMPTS for p in jail)


def test_card_test_bursts_look_like_a_rotating_botnet(shopper):
    random.seed(3)
    bursts = [shopper._card_test_burst(random.choice(list(shopper.CARD_TEST_RATE))) for _ in range(200)]
    ips = set()
    for burst in bursts:
        burst_ips = {h["X-Forwarded-For"] for h, _q, _b in burst}
        assert len(burst_ips) == 1  # one IP per burst...
        assert 5 <= len(burst) <= 9  # ...with more than 3 declines in AAP's 5-minute window
        ip = burst_ips.pop()
        assert ipaddress.ip_address(ip).is_global, ip  # ddtrace ignores non-global client IPs
        ips.add(ip)
        for _h, _q, body in burst:
            assert body["brand"] == "chicos" and body["total"] <= 5
            assert body["card"]["bin"] in shopper.TESTED_BINS
    assert len(ips) > 150  # ...and the IPs rotate
    queries = [q for burst in bursts for _h, q, _b in burst if q]
    assert queries and set(queries) <= set(shopper.ATTACK_QUERIES)


def test_bot_bins_match_the_storefront_issuer():
    text = (DIR / "storefront.py").read_text()
    bins = re.search(r"TESTED_BINS = (\(.*?\))", text).group(1)
    shopper_text = (DIR / "shopper.py").read_text()
    assert f"TESTED_BINS = {bins}" in shopper_text


def test_card_tester_covers_every_incident_phase(shopper):
    from verticals.retail.plugins.card_testing_attack import CardTestingAttack

    plugin = CardTestingAttack()
    phases = set()
    for tick in range(plugin.EVENT_TICKS):
        plugin._active_tick = tick
        phases.add(plugin._current_phase()[0])
    assert set(shopper.CARD_TEST_RATE) == phases


def test_scanner_user_agents_match_the_in_app_waf_rules(shopper):
    ddtrace = pytest.importorskip("ddtrace")
    rules = json.loads((Path(ddtrace.__file__).parent / "appsec" / "rules.json").read_text())["rules"]
    patterns = []
    for rule in rules:
        if rule["id"].startswith("ua0-"):
            for cond in rule["conditions"]:
                regex = cond["parameters"].get("regex")
                if regex:
                    patterns.append(re.compile(regex.replace("(?i)", ""), re.IGNORECASE))
    for ua in shopper.SCANNER_AGENTS:
        assert any(p.search(ua) for p in patterns), ua


def test_attack_payloads_are_sent_url_encoded(shopper, monkeypatch):
    """Raw payloads (spaces, quotes) made urllib raise InvalidURL, so they never left the bot."""
    import http.client
    import urllib.parse

    sent = []

    class Resp:
        status = 402

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=None):
        sent.append(req.full_url)
        return Resp()

    monkeypatch.setattr(shopper.urllib.request, "urlopen", fake_urlopen)
    for query in shopper.ATTACK_QUERIES:
        assert shopper._send({"User-Agent": "sqlmap/1.7.11"}, query, {"brand": "chicos"}) == 402
    for url, query in zip(sent, shopper.ATTACK_QUERIES):
        http.client.HTTPConnection("x")._validate_path(urllib.parse.urlsplit(url).path + "?" + urllib.parse.urlsplit(url).query)
        key, _, value = query.partition("=")
        assert urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)[key] == [value]


def test_card_test_requests_come_from_the_chicos_checkout_page(shopper):
    for headers, _q, _b in shopper._card_test_burst("attack"):
        assert headers["Referer"].endswith("/chicos/checkout")


def test_flush_leaves_the_page_so_rum_sends_its_buffer(shopper):
    """Regression (2026-12-03): the RUM SDK ignores script-dispatched
    visibilitychange/pagehide events, so the old fake flush lost each session's
    last ~30s of events (checkout, order_completed, confirmation): about 1 in 10
    shopper orders reached RUM. A real navigation away fires trusted exit events."""
    calls = []

    class _Page:
        def goto(self, url, **kw):
            calls.append(("goto", url))

        def wait_for_timeout(self, ms):
            calls.append(("wait", ms))

        def evaluate(self, script, *a):
            calls.append(("evaluate", script))

    shopper._flush(_Page())
    assert calls[0] == ("goto", "about:blank")
    assert any(c[0] == "wait" and c[1] >= 1000 for c in calls), "give the beacon time to go out"
    assert not any(c[0] == "evaluate" for c in calls), "synthetic events are ignored by the SDK"
