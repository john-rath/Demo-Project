"""Turns the real App & API Protection blocking rule on and off with the
Chico's card-testing incident.

The incident's story is "detected, then blocked in the app": so while the
plugin's phase (/cascade-state/retail-security.json) is `blocked`, this sets the
AAP in-app WAF custom rule named RULE_NAME to blocking, and back to monitoring in
every other phase. The storefront's tracer gets the change over Remote
Configuration within a minute, so the bot's checkout requests really come back
403 with `@appsec.blocked:true` on their traces, and the rule's history in AAP
shows each switch.

The rule itself (ip_match on the botnet's ranges, /api/checkout, scoped to the
storefront's tracer service in env demo) is created once by hand or by the
coordinator, as monitoring. Without it this controller just waits and says so.
It stands in for the act step of the "[Retail] Block Card-Testing Attack" workflow.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

SITE = os.getenv("DD_SITE", "datadoghq.com")
API = f"https://api.{SITE}/api/v2/remote_config/products/asm/waf/custom_rules"
RULE_NAME = os.getenv("AAP_BLOCK_RULE_NAME", "KnitWell: block card-testing botnet on checkout")
STATE = Path(os.getenv("CASCADE_STATE_DIR", "/cascade-state")) / "retail-security.json"
POLL_SEC = 10


def _req(method: str, url: str, body=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"DD-API-KEY": os.environ["DD_API_KEY"],
                                          "DD-APPLICATION-KEY": os.environ["DD_APP_KEY"],
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else {}


def find_rule():
    for rule in _req("GET", API).get("data", []):
        if rule.get("attributes", {}).get("name") == RULE_NAME:
            return rule
    return None


def set_blocking(rule: dict, blocking: bool) -> None:
    attrs = dict(rule["attributes"])
    for key in ("metadata", "id"):
        attrs.pop(key, None)
    attrs["enabled"] = True
    attrs["blocking"] = blocking
    _req("PUT", f"{API}/{rule['id']}", {"data": {"id": rule["id"], "type": rule.get("type", "custom_rule"),
                                                 "attributes": attrs}})


def phase() -> str:
    try:
        return json.loads(STATE.read_text()).get("phase", "normal")
    except (OSError, ValueError):
        return "normal"


def main() -> None:
    print(f"[aap-controller] following {STATE.name}; rule '{RULE_NAME}'", flush=True)
    last, warned = None, False
    while True:
        want = phase() == "blocked"
        if want != last:
            try:
                rule = find_rule()
                if rule is None:
                    if not warned:
                        print("[aap-controller] rule not found; create it (monitoring) to enable real blocking",
                              flush=True)
                        warned = True
                else:
                    if bool(rule["attributes"].get("blocking")) != want or not rule["attributes"].get("enabled"):
                        set_blocking(rule, want)
                    print(f"[aap-controller] {'BLOCKING' if want else 'monitoring'} ({phase()} phase)", flush=True)
                    last, warned = want, False
            except (urllib.error.URLError, KeyError, ValueError) as exc:
                print(f"[aap-controller] API error, will retry: {exc}", flush=True)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
