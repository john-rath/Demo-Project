"""Vercel Log Drain for the KnitWell storefronts (the Datadog Vercel integration's data path).

KnitWell's brand sites are Next.js apps on Vercel (one Vercel project per brand,
`<brand>-storefront`), calling Fabric. Datadog's Vercel integration (installed
from the Vercel Marketplace) gets their data through Vercel's own drains: a
**Log Drain** (static/CDN, lambda = Vercel Functions, edge = Edge Middleware,
build, firewall) and a **Trace Drain**. There is no Agent on Vercel.

The storefront here plays those Vercel projects, so this module turns every
real request it serves into the Log Drain records Vercel would send for it, in
Vercel's Log Drain schema, and posts them to the Datadog logs intake with
`ddsource=vercel`, exactly as the drain does:

- page loads: the ISR/prerendered HTML plus its `/_next/static` and
  `/_next/image` assets (static source, `proxy.vercelCache` HIT/MISS/STALE),
  and the Edge Middleware invocation (edge source);
- API routes: the Function's stdout lines and its `REPORT` line (duration,
  billed duration, memory), with `traceId`/`spanId` of the real ddtrace span,
  so a drain log opens its APM trace;
- deployments: build logs per project on a rotation, a new deployment id
  each time (the `version` on every request after it), and a cache-hit dip
  while the new deployment's edge cache fills;
- Vercel Firewall `log`-mode hits on the card-testing bot's checkouts.

Regions are Vercel's own: the edge PoP (`proxy.region`) is stable per RUM
session; Functions run in iad1, cle1 and sfo1 (`executionRegion`, nearest to
the PoP).

The `vercel-region` incident (`/_demo` or `make incident NAME=vercel-region`):
Chico's ships a deployment whose checkout route reads promo rules from Edge
Config; reads from cle1 slow to ~2-3s, so Chico's checkouts executed in cle1
(about 4% of all KnitWell checkouts) go slow. RUM sees the slow checkout, APM
the `edge-config.get` span, the drain the Function duration by region; Instant
Rollback to the previous deployment ends it.

Off under pytest, without DD_API_KEY, or with RETAIL_VERCEL_DRAIN=false.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import random
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

SITE = os.getenv("DD_SITE", "datadoghq.com")
INTAKE = os.getenv("VERCEL_DRAIN_INTAKE", f"https://http-intake.logs.{SITE}/api/v2/logs")
TEAM_SLUG = "knitwell"
ENVIRONMENT = "production"

# Edge PoPs KnitWell's (mostly US, some cross-border via ESW) shoppers hit, with
# share, and the Function region each routes to (functions: iad1, cle1, sfo1).
EDGE_REGIONS = (("iad1", 44, "iad1"), ("cle1", 22, "cle1"), ("sfo1", 14, "sfo1"),
                ("pdx1", 10, "sfo1"), ("yul1", 6, "iad1"), ("lhr1", 4, "iad1"))
FUNCTION_REGION = {pop: fn for pop, _, fn in EDGE_REGIONS}
_POP_WEIGHTS = [w for _, w, _ in EDGE_REGIONS]
_POPS = [p for p, _, _ in EDGE_REGIONS]

INCIDENT_BRAND = "chicos"
INCIDENT_REGION = "cle1"
INCIDENT_MINUTES = float(os.getenv("RETAIL_VERCEL_INCIDENT_MINUTES", "15"))
STATE_FILE = "retail-edge.json"
TRIGGER = "trigger-vercel-region"

DEPLOY_EVERY_MIN = (40, 90)       # each project ships a new deployment this often
CACHE_WARM_SEC = 180              # edge cache fills this long after a deployment
BUILD_FAIL_SHARE = 0.06           # builds that fail (the live deployment stays)
COMMITS = ("fix(pdp): size chart modal focus trap", "feat(search): typo tolerance on brand terms",
           "chore(deps): bump next to 15.5.4", "feat(cart): show BOPIS store hours",
           "fix(checkout): keep promo code across sign-in", "perf(images): AVIF for hero banners",
           "feat(recs): complete-the-look carousel copy", "fix(a11y): color contrast on sale badges")
INCIDENT_COMMIT = "feat(checkout): read promo rules from Edge Config"


def enabled() -> bool:
    return (os.getenv("RETAIL_VERCEL_DRAIN", "true").lower() not in ("0", "false", "no")
            and bool(os.getenv("DD_API_KEY")) and "pytest" not in sys.modules)


def project(brand: str) -> str:
    """The brand's Vercel project; also the `service` the integration tags logs with."""
    return f"{brand}-storefront"


def _project_id(brand: str) -> str:
    return "prj_" + hashlib.sha1(f"knitwell/{brand}".encode()).hexdigest()[:24]


# During the incident Chico's runs a Midwest email promo: its shoppers come in
# through cle1 about half the time (still stable per session).
_PROMO_WEIGHTS = [w * 4 if p == INCIDENT_REGION else w for p, w, _ in EDGE_REGIONS]


def edge_region(key: str | None, rnd=random, promo: bool = False) -> str:
    """The edge PoP for a shopper: stable per key (RUM session), weighted by share."""
    weights = _PROMO_WEIGHTS if promo else _POP_WEIGHTS
    if not key:
        return rnd.choices(_POPS, weights=weights)[0]
    point = int(hashlib.sha1(key.encode()).hexdigest()[:8], 16) % sum(weights)
    for pop, weight in zip(_POPS, weights):
        if point < weight:
            return pop
        point -= weight
    return _POPS[0]


def session_key(cookies: dict, client_ip: str = "", user_agent: str = "") -> str:
    """RUM's `_dd_s` cookie carries the session id. Plain API clients (one
    container, one IP) get "" and so a weighted PoP per request: keying them by
    IP would put a brand's whole API load on one PoP."""
    for part in (cookies.get("_dd_s") or "").split("&"):
        if part.startswith("id="):
            return part[3:]
    return ""


class Deployment:
    def __init__(self, brand: str, commit: str, now: float, rnd=random):
        self.brand = brand
        self.id = "dpl_" + "".join(rnd.choice("ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789")
                                   for _ in range(24))
        self.sha = "%07x" % rnd.getrandbits(28)
        self.commit = commit
        self.url = f"{project(brand)}-{self.id[4:13].lower()}-{TEAM_SLUG}.vercel.app"
        self.created = now
        self.max_memory_mb = rnd.randint(92, 168)


class Drain:
    """Builds Vercel Log Drain records and ships them to the Datadog logs intake."""

    def __init__(self, brands, state_dir: Path, send: bool | None = None, rnd=None, clock=time.time):
        self.brands = tuple(brands)
        self.state_dir = Path(state_dir)
        self.rnd = rnd or random.Random()
        self.clock = clock
        self.send = enabled() if send is None else send
        self.q: queue.Queue = queue.Queue(maxsize=20000)
        self.sent = 0
        now = clock()
        self.live = {b: Deployment(b, self.rnd.choice(COMMITS), now - self.rnd.uniform(600, 3600), self.rnd)
                     for b in self.brands}
        self.previous: dict = {}
        self.next_deploy = {b: now + self.rnd.uniform(5, DEPLOY_EVERY_MIN[1]) * 60 for b in self.brands}
        self.incident_until = 0.0
        self._last_tick = 0.0
        self._resume()
        if self.send:
            threading.Thread(target=self._sender, name="vercel-drain", daemon=True).start()

    # -- incident ---------------------------------------------------------------

    def incident_active(self) -> bool:
        return self.clock() < self.incident_until

    def edge_config_delay(self, brand: str, fn_region: str):
        """Seconds the checkout route's Edge Config read takes, or None when the
        live deployment doesn't read Edge Config (only the incident's does)."""
        dep = self.live.get(brand)
        if dep is None or dep.commit != INCIDENT_COMMIT:
            return None
        if self.incident_active() and brand == INCIDENT_BRAND and fn_region == INCIDENT_REGION:
            return self.rnd.uniform(1.8, 3.4)
        return self.rnd.uniform(0.003, 0.012)

    def tick(self) -> None:
        """Deployment rotation, the incident's trigger file and its state file."""
        now = self.clock()
        if now - self._last_tick < 2:
            return
        self._last_tick = now
        trigger = self.state_dir / TRIGGER
        try:
            if trigger.exists():
                trigger.unlink()
                self.start_incident()
        except OSError:
            pass
        if self.incident_until and now >= self.incident_until:
            self.incident_until = 0.0
            self._rollback(INCIDENT_BRAND)
            self._write_state()
        for brand in self.brands:
            if now >= self.next_deploy[brand] and not (self.incident_active() and brand == INCIDENT_BRAND):
                self.deploy(brand, self.rnd.choice(COMMITS))

    def _resume(self) -> None:
        """A restart mid-incident picks it back up (or clears a stale state file)."""
        try:
            state = json.loads((self.state_dir / STATE_FILE).read_text())
        except (OSError, ValueError):
            return
        if state.get("phase") == "degraded" and (state.get("ends_at") or 0) > self.clock():
            self.deploy(INCIDENT_BRAND, INCIDENT_COMMIT, force_ok=True)
            self.incident_until = float(state["ends_at"])
        self._write_state()

    def start_incident(self) -> None:
        if not self.incident_active():   # a second trigger only extends it
            self.deploy(INCIDENT_BRAND, INCIDENT_COMMIT, force_ok=True)
        self.incident_until = self.clock() + INCIDENT_MINUTES * 60
        self._write_state()

    def _write_state(self) -> None:
        active = self.incident_active()
        dep = self.live[INCIDENT_BRAND]
        state = {"phase": "degraded" if active else "normal", "brand": INCIDENT_BRAND,
                 "region": INCIDENT_REGION, "deployment_id": dep.id if active else None,
                 "commit": dep.commit if active else None,
                 "ends_at": int(self.incident_until) if active else None}
        try:
            (self.state_dir / STATE_FILE).write_text(json.dumps(state))
        except OSError:
            pass

    # -- deployments --------------------------------------------------------------

    def deploy(self, brand: str, commit: str, force_ok: bool = False) -> Deployment:
        """A build on Vercel: build logs, then (unless it fails) the new live deployment."""
        now = self.clock()
        self.next_deploy[brand] = now + self.rnd.uniform(*DEPLOY_EVERY_MIN) * 60
        dep = Deployment(brand, commit, now, self.rnd)
        failed = not force_ok and self.rnd.random() < BUILD_FAIL_SHARE
        build_s = self.rnd.randint(38, 74)
        lines = [("info", f"Cloning github.com/knitwell-group/{project(brand)} (Branch: main, Commit: {dep.sha})"),
                 ("info", f"Commit: {dep.sha} {commit}"),
                 ("info", "Running \"vercel build\""),
                 ("info", "Detected Next.js version: 15.5.4"),
                 ("info", "Running \"next build\"")]
        if failed:
            lines += [("error", "Type error: Property 'storeHours' does not exist on type 'PickupStore'."),
                      ("error", "Error: Command \"next build\" exited with 1")]
        else:
            lines += [("info", f"Compiled successfully in {build_s - 12}s"),
                      ("info", f"Build Completed in /vercel/output [{build_s}s]"),
                      ("info", "Deploying outputs..."),
                      ("info", "Deployment completed")]
        for i, (level, message) in enumerate(lines):
            self._put(brand, {"source": "build", "type": "stderr" if level == "error" else "stdout",
                              "level": level, "message": message, "deploymentId": dep.id, "host": dep.url,
                              "buildId": "bld_" + dep.id[4:16], "timestamp": int((now - len(lines) + i) * 1000)})
        if not failed:
            self.previous[brand] = self.live[brand]
            self.live[brand] = dep
        return dep

    def _rollback(self, brand: str) -> None:
        """Vercel Instant Rollback: the previous deployment goes live again, no build."""
        prev = self.previous.get(brand)
        if prev is not None:
            bad = self.live[brand]
            self.live[brand], self.previous[brand] = prev, bad
            self._put(brand, {"source": "build", "type": "stdout", "level": "info", "deploymentId": prev.id,
                              "host": prev.url, "message": f"Instant Rollback: {prev.id} promoted to production, "
                                                           f"replacing {bad.id} ({bad.commit})"})

    # -- requests -----------------------------------------------------------------

    def _cache(self, brand: str, warm_hit: float) -> str:
        age = self.clock() - self.live[brand].created
        hit = warm_hit if age > CACHE_WARM_SEC else warm_hit * 0.35
        r = self.rnd.random()
        return "HIT" if r < hit else ("STALE" if r < hit + (1 - hit) * 0.4 else "MISS")

    def _proxy(self, brand, pop, method, path, status, size, ua, referer, client_ip, path_type, cache):
        dep = self.live[brand]
        return {"timestamp": int(self.clock() * 1000), "method": method, "host": f"www.{brand}.com",
                "path": path, "userAgent": [ua] if ua else [], "referer": referer or "", "region": pop,
                "statusCode": status, "clientIp": client_ip or "", "scheme": "https", "responseByteSize": size,
                "cacheId": f"{pop}::{uuid.uuid4().hex[:5]}-{int(self.clock() * 1000)}",
                "pathType": path_type, "vercelId": f"{pop}::{FUNCTION_REGION[pop]}::{uuid.uuid4().hex[:12]}",
                "vercelCache": cache, "lambdaRegion": FUNCTION_REGION[pop],
                **({"deploymentUrl": dep.url} if path_type == "func" else {})}

    def page(self, brand, pop, path, ua="", referer="", client_ip="") -> None:
        """A page load: Edge Middleware, the prerendered HTML and its assets."""
        dep = self.live[brand]
        rid = str(uuid.uuid4())
        mw_ms = self.rnd.randint(4, 18)
        self._put(brand, {"source": "edge", "type": "middleware-invocation", "edgeType": "middleware",
                          "level": "info", "path": path, "requestId": rid, "host": dep.url,
                          "deploymentId": dep.id, "executionRegion": pop,
                          "message": f"[middleware] geo personalization, locale en-US, {brand} segment in {mw_ms}ms",
                          "proxy": self._proxy(brand, pop, "GET", path, 200, 0, ua, referer, client_ip,
                                               "edge", "MISS")})
        assets = [(path, "prerender", self.rnd.randint(18000, 42000), 0.8),
                  (f"/_next/static/chunks/app/{brand}/page-{dep.sha}.js", "static", self.rnd.randint(80000, 220000), 0.97),
                  (f"/_next/static/css/{dep.sha}.css", "static", self.rnd.randint(14000, 30000), 0.97),
                  (f"/_next/image?url=%2Fproducts%2F{brand}-hero.jpg&w=1080&q=75", "image",
                   self.rnd.randint(40000, 140000), 0.92),
                  (f"/_next/image?url=%2Fproducts%2F{brand}-grid.jpg&w=640&q=75", "image",
                   self.rnd.randint(20000, 70000), 0.92)]
        for asset_path, path_type, size, warm_hit in assets:
            self._put(brand, {"source": "static", "level": "info", "path": asset_path, "requestId": rid,
                              "host": dep.url, "deploymentId": dep.id, "message": "",
                              "proxy": self._proxy(brand, pop, "GET", asset_path, 200, size, ua,
                                                   referer, client_ip, path_type, self._cache(brand, warm_hit))})

    def function(self, brand, pop, method, path, status, duration_ms, size, ua="", referer="", client_ip="",
                 trace_id="", span_id="", lines=()) -> None:
        """An API route: the Function's own log lines, then its REPORT line."""
        dep = self.live[brand]
        rid = str(uuid.uuid4())
        fn_region = FUNCTION_REGION[pop]
        base = {"source": "lambda", "path": path, "requestId": rid, "host": dep.url, "deploymentId": dep.id,
                "entrypoint": f"app{path}/route.js", "executionRegion": fn_region, "statusCode": status,
                "proxy": self._proxy(brand, pop, method, path, status, size, ua, referer, client_ip,
                                     "func", "MISS")}
        if trace_id:
            base.update({"traceId": trace_id, "spanId": span_id, "trace.id": trace_id, "span.id": span_id})
        lines = list(lines)
        if status >= 500 and not any(level == "error" for level, _ in lines):
            lines.append(("error", f"Error: POST {path} failed with {status} (upstream payment-orchestrator)\n"
                                   f"    at POST (/var/task/.next/server/app{path}/route.js:1:4182)\n"
                                   "    at async handleRequest (/var/task/node_modules/next/dist/server/"
                                   "base-server.js:1:16523)"))
        for level, message in lines:
            self._put(brand, {**base, "type": "stderr" if level == "error" else "stdout",
                              "level": level, "message": message})
        billed = int(duration_ms) + 1
        mem = min(1024, dep.max_memory_mb + self.rnd.randint(-6, 14))
        self._put(brand, {**base, "type": "stdout", "level": "info",
                          "message": f"REPORT RequestId: {rid} Duration: {duration_ms:.2f} ms Billed Duration: "
                                     f"{billed} ms Memory Size: 1024 MB Max Memory Used: {mem} MB"})

    def firewall(self, brand, pop, path, ua="", client_ip="") -> None:
        """Vercel Firewall custom rule in log mode on guest-card checkout bursts."""
        dep = self.live[brand]
        self._put(brand, {"source": "firewall", "level": "warning", "path": path, "host": dep.url,
                          "deploymentId": dep.id, "requestId": str(uuid.uuid4()),
                          "message": "Firewall rule matched: guest-card checkout velocity (log)",
                          "proxy": {**self._proxy(brand, pop, "POST", path, 200, 0, ua, "", client_ip,
                                                  "func", "MISS"),
                                    "wafAction": "log", "wafRuleId": "rule_guest_card_velocity"}})

    # -- transport ----------------------------------------------------------------

    def _put(self, brand: str, record: dict) -> None:
        record.setdefault("id", uuid.uuid4().hex)
        record.setdefault("timestamp", int(self.clock() * 1000))
        record.update({"projectId": _project_id(brand), "projectName": project(brand),
                       "environment": ENVIRONMENT, "branch": "main",
                       "ddsource": "vercel", "service": project(brand),
                       "ddtags": f"env:demo,brand:{brand},team:dd-demo-retail"})
        try:
            self.q.put_nowait(record)
        except queue.Full:
            pass

    def drain(self) -> list:
        out = []
        while True:
            try:
                out.append(self.q.get_nowait())
            except queue.Empty:
                return out

    def _sender(self) -> None:
        headers = {"DD-API-KEY": os.getenv("DD_API_KEY", ""), "Content-Type": "application/json"}
        while True:
            time.sleep(3)
            batch = self.drain()
            for i in range(0, len(batch), 500):
                chunk = batch[i:i + 500]
                req = urllib.request.Request(INTAKE, data=json.dumps(chunk).encode(), headers=headers, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=10):
                        self.sent += len(chunk)
                except Exception as exc:
                    print(f"[vercel-drain] intake post failed ({len(chunk)} records): {exc}", flush=True)
