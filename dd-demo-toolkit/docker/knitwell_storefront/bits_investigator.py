"""Bits investigator: starts a Bits AI investigation on every P1 retail alert.

Datadog's per-monitor "Auto-Investigate" toggle can't be set through the API
or Terraform, and `dd-demo setup --clean` recreates every monitor, which wipes
a toggle set by hand. So this watcher does the same thing through Datadog's
native trigger API: it polls monitor alert events for the vertical and, for
each P1 monitor that transitions to Alert, calls
POST /api/v2/bits-ai/investigations with a `monitor_alert_trigger` for that
exact alert event. The investigation is attached to the alert, exactly as if
Auto-Investigate were on.

Scoped to priority 1, as Datadog recommends: one investigation per incident's
opening alert, not one per symptom. Handled event IDs are persisted to
/cascade-state so a restart never re-triggers. Keys come from `op run` at
`make up`; BITS_AUTO_INVESTIGATE=false turns it off.
"""

from __future__ import annotations

import calendar
import json
import logging
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s bits-investigator %(message)s")
log = logging.getLogger("bits-investigator")

SITE = os.getenv("DD_SITE", "datadoghq.com")
API = f"https://api.{SITE}/api/v2"
HEADERS = {
    "DD-API-KEY": os.getenv("DD_API_KEY", ""),
    "DD-APPLICATION-KEY": os.getenv("DD_APP_KEY", ""),
    "Content-Type": "application/json",
}
VERTICAL = os.getenv("BITS_VERTICAL", "retail")
PRIORITY = int(os.getenv("BITS_PRIORITY", "1"))
ENABLED = os.getenv("BITS_AUTO_INVESTIGATE", "true").lower() == "true"
POLL_SEC = float(os.getenv("BITS_POLL_SEC", "30"))
LOOKBACK = os.getenv("BITS_LOOKBACK", "now-15m")
SEEN_FILE = Path(os.getenv("CASCADE_STATE_DIR", "/cascade-state")) / f"{VERTICAL}-bits-investigated.json"


class NetworkError(RuntimeError):
    """Datadog unreachable (DNS, refused connection, timeout): retry on the next poll."""


def _call(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(API + path, method=method, headers=HEADERS,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {path} → {e.code}: {e.read().decode()[:400]}") from None
    except OSError as e:
        # URLError, socket.gaierror, ConnectionRefusedError and timeouts are all
        # OSError. They used to escape and crash the watcher (31 restarts in a day
        # after a laptop wake), so a blip during an incident delayed its investigation.
        raise NetworkError(f"{method} {path} → {e}") from None


def _epoch_ms(ts: str) -> int:
    """'2026-12-03T15:47:51Z' (optionally with fractional seconds) → Unix ms, in UTC."""
    base, _, frac = ts.rstrip("Z").partition(".")
    secs = calendar.timegm(time.strptime(base, "%Y-%m-%dT%H:%M:%S"))
    return secs * 1000 + (int(frac[:3].ljust(3, "0")) if frac else 0)


def alert_transitions() -> list[dict]:
    """P1 monitor alert transitions (OK/warn → Alert) for this vertical, oldest first."""
    body = {"filter": {"from": LOOKBACK, "to": "now", "query": f"source:alert vertical:{VERTICAL}"},
            "page": {"limit": 100}, "sort": "timestamp"}
    out = []
    for e in _call("POST", "/events/search", body).get("data", []):
        attrs = e.get("attributes", {})
        inner = attrs.get("attributes", {})
        mon = inner.get("monitor") or {}
        transition = mon.get("transition") or {}
        if transition.get("transition_type") != "alert" or mon.get("priority") != PRIORITY:
            continue
        event_id = (inner.get("evt") or {}).get("id")
        if not event_id or not mon.get("id") or not attrs.get("timestamp"):
            continue
        out.append({"event_id": str(event_id), "event_ts": _epoch_ms(attrs["timestamp"]),
                    "monitor_id": int(mon["id"]), "name": mon.get("name", ""),
                    "groups": mon.get("groups") or []})
    return out


def trigger(alert: dict) -> str:
    body = {"data": {"type": "trigger_investigation_request", "attributes": {"trigger": {
        "type": "monitor_alert_trigger",
        "monitor_alert_trigger": {"event_id": alert["event_id"], "event_ts": alert["event_ts"],
                                  "monitor_id": alert["monitor_id"]}}}}}
    return _call("POST", "/bits-ai/investigations", body)["data"]["attributes"]["investigation_id"]


def _load_seen() -> set:
    try:
        return set(json.loads(SEEN_FILE.read_text()))
    except (OSError, ValueError):
        return set()


def _save_seen(seen: set) -> None:
    SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEEN_FILE.write_text(json.dumps(sorted(seen)[-500:]))


def poll_once(seen: set) -> list[str]:
    """Trigger an investigation for every not-yet-handled P1 alert; return the new investigation IDs."""
    started = []
    for alert in alert_transitions():
        if alert["event_id"] in seen:
            continue
        seen.add(alert["event_id"])  # mark first: a failed trigger is logged, never retried in a loop
        try:
            inv = trigger(alert)
        except NetworkError as e:
            # Datadog never answered, so this alert still needs its investigation.
            seen.discard(alert["event_id"])
            log.warning("network error starting investigation for %s %s, retrying next poll: %s",
                        alert["name"], alert["groups"], e)
            break
        except RuntimeError as e:
            log.warning("could not start investigation for %s %s: %s", alert["name"], alert["groups"], e)
            continue
        started.append(inv)
        log.info("Bits investigation started for %s %s → https://app.%s/bits-ai/investigations/%s",
                 alert["name"], alert["groups"], SITE, inv)
    return started


def main() -> None:
    if not ENABLED:
        log.info("BITS_AUTO_INVESTIGATE=false; idle")
        while True:
            time.sleep(3600)
    seen = _load_seen()
    if not seen:
        # First start: alerts that fired before we were watching are history, not new incidents.
        seen = _initial_scan()
        _save_seen(seen)
    log.info("watching P%d alerts for vertical:%s (every %ss)", PRIORITY, VERTICAL, POLL_SEC)
    while True:
        before = set(seen)
        try:
            poll_once(seen)
        except RuntimeError as e:
            log.warning("poll failed: %s", e)
        except Exception:  # never let one bad response stop the watcher
            log.exception("poll failed unexpectedly")
        if seen != before:
            _save_seen(seen)
        time.sleep(POLL_SEC)


def _initial_scan() -> set:
    """Event IDs already alerting at first start. Retried while Datadog is unreachable,
    so a network blip at startup doesn't turn old alerts into new investigations."""
    while True:
        try:
            return {a["event_id"] for a in alert_transitions()}
        except NetworkError as e:
            log.warning("initial scan failed, retrying: %s", e)
            time.sleep(POLL_SEC)
        except RuntimeError as e:
            log.warning("initial scan failed: %s", e)
            return set()


if __name__ == "__main__":
    main()
