"""Generate snmpsim walks, the agent's snmp.d/conf.yaml and snmpsim's endpoint
list from roster.py.

    python walkgen.py walks --profiles <agent default_profiles> --out <data dir>
    python walkgen.py check --profiles <dir>     # curated OIDs vs profiles
    python walkgen.py agent-conf                 # print snmp.d/conf.yaml
    python walkgen.py endpoints                  # print snmpsim args, one per line

Each walk is built in three layers, later layers never overwrite earlier ones:
standard MIB-II / IF-MIB / ENTITY / LLDP rows from the roster, the curated
vendor OIDs in roster.py, then every remaining scalar (and every column of a
curated or opted-in table) the device's Datadog profile polls, with a value
picked from the column's name, type and value mapping.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from typing import Dict, List, Optional, Tuple

from profiles import Column, Profile, load_profile
from roster import (
    IPAM_RANGE,
    NAMESPACE,
    CONTACT,
    Device,
    Iface,
    agent_tags,
    build_estate,
)

Record = Tuple[str, str, str]  # oid, tag, value
COLLECTION_INTERVAL = 60

# OID subtrees the roster owns outright (autofill never adds rows under them).
OWNED = (
    "1.3.6.1.2.1.1.",
    "1.3.6.1.2.1.2.",
    "1.3.6.1.2.1.31.1.1.",
    "1.3.6.1.2.1.47.1.1.1.",
    "1.3.6.1.2.1.4.20.",
    "1.0.8802.1.1.2.",
)


def oid_key(oid: str) -> Tuple[int, ...]:
    return tuple(int(x) for x in oid.split("."))


# ---------------------------------------------------------------------------
# Standard MIB rows from the roster
# ---------------------------------------------------------------------------


def _mac_hex(mac: str, offset: int = 0) -> str:
    n = (int(mac, 16) + offset) % 2**48
    return f"{n:012x}"


def _iface_rows(dev: Device) -> Dict[str, Tuple[str, str]]:
    o: Dict[str, Tuple[str, str]] = {}
    o["1.3.6.1.2.1.2.1.0"] = ("2", str(len(dev.interfaces)))
    for i in dev.interfaces:
        x = i.index
        up = i.admin_up and i.oper_up
        in_bps = (i.in_bps or 0.0) if up else 0.0
        out_bps = (i.out_bps or 0.0) if up else 0.0
        in_pps = in_bps / 8 / 700
        out_pps = out_bps / 8 / 800
        t = "1.3.6.1.2.1.2.2.1"
        o[f"{t}.1.{x}"] = ("2", str(x))
        o[f"{t}.2.{x}"] = ("4", i.descr or i.name)
        o[f"{t}.3.{x}"] = ("2", str(i.if_type))
        o[f"{t}.4.{x}"] = ("2", "9216" if i.speed_mbps >= 10000 else "1500")
        o[f"{t}.5.{x}"] = ("66", str(min(i.speed_mbps * 1_000_000, 4_294_967_295)))
        o[f"{t}.6.{x}"] = ("4x", _mac_hex(dev.chassis_mac, x))
        o[f"{t}.7.{x}"] = ("2", "1" if i.admin_up else "2")
        o[f"{t}.8.{x}"] = ("2", "1" if up else "2")
        o[f"{t}.9.{x}"] = ("67", str(dev.rng(f"lc{x}").randint(1000, 90000)))
        o[f"{t}.10.{x}"] = dev.counter(in_bps / 8, bits=32, salt=f"in{x}")
        o[f"{t}.11.{x}"] = dev.counter(in_pps, bits=32, salt=f"inp{x}")
        o[f"{t}.13.{x}"] = dev.counter(in_pps * 2e-6 if i.errors else 0, bits=32, salt=f"ind{x}")
        o[f"{t}.14.{x}"] = dev.counter(in_pps * 1e-5 if i.errors else 0, bits=32, salt=f"ine{x}")
        o[f"{t}.16.{x}"] = dev.counter(out_bps / 8, bits=32, salt=f"out{x}")
        o[f"{t}.17.{x}"] = dev.counter(out_pps, bits=32, salt=f"outp{x}")
        o[f"{t}.19.{x}"] = dev.counter(out_pps * 1e-6 if i.errors else 0, bits=32, salt=f"outd{x}")
        o[f"{t}.20.{x}"] = ("65", "0")
        x_t = "1.3.6.1.2.1.31.1.1.1"
        o[f"{x_t}.1.{x}"] = ("4", i.name)
        o[f"{x_t}.2.{x}"] = dev.counter(in_pps * 0.01, bits=32, salt=f"inm{x}")
        o[f"{x_t}.3.{x}"] = dev.counter(in_pps * 0.005, bits=32, salt=f"inb{x}")
        o[f"{x_t}.4.{x}"] = dev.counter(out_pps * 0.01, bits=32, salt=f"outm{x}")
        o[f"{x_t}.5.{x}"] = dev.counter(out_pps * 0.005, bits=32, salt=f"outb{x}")
        o[f"{x_t}.6.{x}"] = dev.counter(in_bps / 8, salt=f"in{x}")
        o[f"{x_t}.7.{x}"] = dev.counter(in_pps, salt=f"inp{x}")
        o[f"{x_t}.8.{x}"] = dev.counter(in_pps * 0.01, salt=f"inm{x}")
        o[f"{x_t}.9.{x}"] = dev.counter(in_pps * 0.005, salt=f"inb{x}")
        o[f"{x_t}.10.{x}"] = dev.counter(out_bps / 8, salt=f"out{x}")
        o[f"{x_t}.11.{x}"] = dev.counter(out_pps, salt=f"outp{x}")
        o[f"{x_t}.12.{x}"] = dev.counter(out_pps * 0.01, salt=f"outm{x}")
        o[f"{x_t}.13.{x}"] = dev.counter(out_pps * 0.005, salt=f"outb{x}")
        o[f"{x_t}.15.{x}"] = ("66", str(i.speed_mbps))
        o[f"{x_t}.18.{x}"] = ("4", i.alias)
    mgmt = next((i for i in dev.interfaces if i.name == dev.mgmt_ifname), None)
    if mgmt is not None:
        a = "1.3.6.1.2.1.4.20.1"
        o[f"{a}.1.{dev.ip}"] = ("64", dev.ip)
        o[f"{a}.2.{dev.ip}"] = ("2", str(mgmt.index))
        o[f"{a}.3.{dev.ip}"] = ("64", "255.255.255.0")
    return o


def _entity_rows(dev: Device) -> Dict[str, Tuple[str, str]]:
    e = "1.3.6.1.2.1.47.1.1.1.1"
    return {
        f"{e}.2.1": ("4", f"{dev.model} chassis"),
        f"{e}.5.1": ("2", "3"),  # chassis
        f"{e}.7.1": ("4", f"{dev.model.replace('_', '-')} {dev.sw_version}".strip()),
        f"{e}.8.1": ("4", "A0"),
        f"{e}.9.1": ("4", ""),
        f"{e}.10.1": ("4", dev.sw_version),
        f"{e}.11.1": ("4", dev.serial),
        f"{e}.12.1": ("4", dev.vendor_name or dev.profile.split("-")[0].split("_")[0].title()),
        f"{e}.13.1": ("4", dev.model),
    }


def _system_rows(dev: Device) -> Dict[str, Tuple[str, str]]:
    return {
        "1.3.6.1.2.1.1.1.0": ("4", dev.sys_descr),
        "1.3.6.1.2.1.1.2.0": ("6", dev.sys_object_id),
        "1.3.6.1.2.1.1.3.0": ("67:netsim", f"kind=uptime,boot={dev.boot}"),
        "1.3.6.1.2.1.1.4.0": ("4", CONTACT),
        "1.3.6.1.2.1.1.5.0": ("4", dev.hostname),
        "1.3.6.1.2.1.1.6.0": ("4", dev.location),
        "1.3.6.1.2.1.1.7.0": ("2", "78"),
    }


def _lldp_rows(dev: Device) -> Dict[str, Tuple[str, str]]:
    if not dev.lldp:
        return {}
    o: Dict[str, Tuple[str, str]] = {
        "1.0.8802.1.1.2.1.3.1.0": ("2", "4"),  # chassis id subtype: macAddress
        "1.0.8802.1.1.2.1.3.2.0": ("4x", dev.chassis_mac),
        "1.0.8802.1.1.2.1.3.3.0": ("4", dev.hostname),
        "1.0.8802.1.1.2.1.3.4.0": ("4", dev.sys_descr),
    }
    for i in dev.interfaces:
        if i.if_type in (6, 161, 71):
            p = "1.0.8802.1.1.2.1.3.7.1"
            o[f"{p}.2.{i.index}"] = ("2", "5")  # interfaceName
            o[f"{p}.3.{i.index}"] = ("4", i.name)
            o[f"{p}.4.{i.index}"] = ("4", i.alias)
    for local_if, peer, peer_if in dev.neighbors:
        li = dev.iface(local_if)
        pi = peer.iface(peer_if)
        idx = f"0.{li.index}.1"
        r = "1.0.8802.1.1.2.1.4.1.1"
        o[f"{r}.4.{idx}"] = ("2", "4")
        o[f"{r}.5.{idx}"] = ("4x", peer.chassis_mac)
        o[f"{r}.6.{idx}"] = ("2", "5")
        o[f"{r}.7.{idx}"] = ("4", pi.name)
        o[f"{r}.8.{idx}"] = ("4", pi.alias)
        o[f"{r}.9.{idx}"] = ("4", peer.hostname)
        o[f"{r}.10.{idx}"] = ("4", peer.sys_descr)
        o[f"1.0.8802.1.1.2.1.4.2.1.3.{idx}.1.4.{peer.ip}"] = ("2", "2")  # ifIndex
    return o


# ---------------------------------------------------------------------------
# Profile autofill
# ---------------------------------------------------------------------------

GOOD = {
    "up", "ok", "normal", "green", "available", "working", "established", "connected", "running",
    "enabled", "online", "active", "master", "good", "true", "ready", "present", "on", "success",
    "nominal", "healthy", "operational", "start", "noerror", "pass", "passed", "line", "mirrored",
}
BAD = {
    "battery", "bypass", "off", "down", "fail", "failed", "failure", "critical", "warning", "warn",
    "low", "high", "bad", "error", "alarm", "fault", "overload", "not", "no", "unknown", "idle",
    "disabled", "red", "yellow", "inactive", "shutdown", "testing", "standby", "backup", "offline",
    "none", "absent", "missing", "degraded", "major", "minor", "invalid", "other", "stop", "stopped",
}


def _tokens(text: str) -> List[str]:
    return [t.lower() for t in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", str(text))]


def good_mapping_key(mapping: Dict) -> Optional[int]:
    """Pick the raw value whose mapped label reads healthy."""
    best = None
    for raw, label in mapping.items():
        toks = set(_tokens(label))
        if toks & GOOD and not toks & BAD:
            try:
                return int(raw)
            except (TypeError, ValueError):
                continue
        if best is None and not toks & BAD:
            try:
                best = int(raw)
            except (TypeError, ValueError):
                pass
    if best is None:
        try:
            best = int(next(iter(mapping)))
        except (StopIteration, TypeError, ValueError):
            return None
    return best


COUNTER_RE = re.compile(
    r"(Octets|Pkts|Packets|Bytes|Count$|Counter|Errors|Errs|Discards|Drops|Dropped|Fails?$|Failures|"
    r"Success|Requests|Updates|Messages|Opens|Resets|Segs|Datagrams|Accepts|Connects|Hits|Misses|"
    r"Referral|NxDomain|NxRRset|Recursion|RunHr|Energy|Transitions|TotConns|Serviced|Raw)",
)
GAUGE_HINT_RE = re.compile(r"(Cur|Curr|Active|Current|Rate|Ratio|Util|Number|Num|Usage|Percent|Pct|Load|Limit|Max)")
ERRORISH_RE = re.compile(r"(Err|Fail|Discard|Drop|Reject|NxDomain|NxRRset|Bad|Timeout|Evicted|Killed|Exceeded|NoNodes|Abort)", re.I)


def _is_counter(col: Column) -> bool:
    if col.metric_type in ("monotonic_count", "monotonic_count_and_rate", "rate"):
        return True
    if col.metric_type in ("gauge", "percent"):
        return False
    return bool(COUNTER_RE.search(col.name)) and not GAUGE_HINT_RE.search(col.name)


def _gauge_for(col: Column, dev: Device) -> Tuple[str, str]:
    n = col.name.lower()
    scale = float(col.scale_factor or 1)

    def g(base, amp=0.0, noise=0.0, lo=0, hi=None, tag="66"):
        b, a, nz = base / scale, amp / scale, noise / scale
        return dev.gauge(round(b, 3), round(a, 3), round(nz, 3), lo, None if hi is None else hi / scale, tag=tag)

    if any(k in n for k in ("status", "state", "health", "alarm", "condition", "mode", "enabled", "admin", "oper")):
        return ("2", "1")
    if "queue" in n:
        return g(2, 1, 1)
    if "users" in n:
        return g(1)
    if "maxprocesses" in n:
        return ("2", "0")
    if "processes" in n:
        return g(180, 20, 5)
    if "max" in n:
        return g(5000)
    if "degf" in n:
        return g(76, 1, 0.5)
    if "temp" in n:
        return g(31, 2, 1)
    if "humid" in n:
        return g(45, 2, 1)
    if "volt" in n:
        return g(120, 0, 1)
    if "freq" in n:
        return g(60)
    if "fan" in n or "rpm" in n or "speed" in n:
        return g(5200, 0, 120)
    if "runtime" in n or "remaining" in n:
        return ("67", "180000")
    if "capacity" in n and ("batt" in n or "charge" in n):
        return g(100)
    if any(k in n for k in ("cpu", "util", "usage", "load", "percent", "pct", "ratio")):
        return g(18, 8, 3, 0, 100)
    if any(k in n for k in ("mem", "size", "total", "free", "avail", "capacity", "disk", "swap", "kbytes", "bytes")):
        return g(4_000_000, 0, 20_000)
    if any(k in n for k in ("current", "amp")):
        return g(6, 1, 0.3)
    if any(k in n for k in ("power", "watt")):
        return g(420, 40, 10)
    if any(k in n for k in ("count", "num", "sessions", "conns", "entries", "clients", "users", "processes", "tunnels")):
        return g(40, 15, 4)
    return g(10, 2, 1)


def synth(col: Column, dev: Device, idx: str) -> Optional[Tuple[str, str]]:
    if col.extract_value or col.match_pattern:
        return None  # free-form string a regex parses; only curated values make sense
    if col.mapping:
        key = good_mapping_key(col.mapping)
        return None if key is None else ("2", str(key))
    if col.role in ("tag", "metadata"):
        label = re.sub(r"^[a-z]+(?=[A-Z])", "", col.name.split(".")[-1]) or col.name
        return ("4", f"{label}-{idx}" if idx else label)
    if _is_counter(col):
        if ERRORISH_RE.search(col.name):
            return ("65", "0")
        n = col.name.lower()
        bits = 64 if "hc" in n or "high" in n or "64" in n else 32
        if "octet" in n or "bytes" in n:
            rate = 150_000.0
        elif "runhr" in n:
            rate = 1 / 3600
        elif "energy" in n:
            rate = 0.05
        elif "transition" in n:
            return ("65", "1")
        else:
            rate = 40.0
        return dev.counter(rate, bits=bits, salt=f"{col.oid}.{idx}")
    return _gauge_for(col, dev)


def _autofill(dev: Device, prof: Profile, rows: Dict[str, Tuple[str, str]]) -> None:
    def owned(oid: str) -> bool:
        return oid.startswith(OWNED)

    for col in prof.scalars():
        if col.oid in rows or owned(col.oid + ".") or not col.oid.endswith(".0"):
            continue
        val = synth(col, dev, "")
        if val:
            rows[col.oid] = val
    for t_oid, cols in prof.tables().items():
        if owned(t_oid + "."):
            continue
        name = cols[0].table_name or ""
        prefixes = [c.oid + "." for c in cols]
        indices = sorted(
            {oid[len(p):] for oid in rows for p in prefixes if oid.startswith(p)},
            key=lambda s: oid_key(s) if s else (),
        )
        if not indices and dev.tables.get(name, 0) > 0:
            indices = [str(n) for n in range(1, dev.tables[name] + 1)]
        for idx in indices:
            for col in cols:
                oid = f"{col.oid}.{idx}"
                if oid not in rows:
                    val = synth(col, dev, idx)
                    if val:
                        rows[oid] = val


def build_rows(dev: Device, prof: Optional[Profile]) -> Dict[str, Tuple[str, str]]:
    # Curated values win over the standard layers, and ("skip", "") drops an OID the
    # autofill would otherwise invent.
    rows: Dict[str, Tuple[str, str]] = dict(dev.oids)
    for layer in (_system_rows(dev), _iface_rows(dev) if dev.interfaces else {}, _entity_rows(dev), _lldp_rows(dev)):
        for oid, val in layer.items():
            rows.setdefault(oid, val)
    if prof is not None:
        _autofill(dev, prof, rows)
    return {oid: val for oid, val in rows.items() if val[0] != "skip"}


def render_snmprec(rows: Dict[str, Tuple[str, str]]) -> str:
    lines = []
    for oid in sorted(rows, key=oid_key):
        tag, value = rows[oid]
        if "|" in value or "\n" in value:
            raise ValueError(f"{oid}: snmprec values cannot contain '|' or newlines: {value!r}")
        lines.append(f"{oid}|{tag}|{value}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Validation against the agent's profiles.
# ---------------------------------------------------------------------------


def check_device(dev: Device, prof: Profile) -> List[str]:
    """sysObjectID must select this profile; curated values on mapped columns must be valid keys."""
    problems = []
    known_cols = {c.oid: c for c in prof.columns}
    patterns = [p.replace(".", r"\.").replace("*", ".*") + "$" for p in prof.sysobjectids]
    if patterns and not any(re.match(p, dev.sys_object_id) for p in patterns):
        problems.append(f"sysObjectID {dev.sys_object_id} does not match {prof.name} {prof.sysobjectids}")
    for oid, (tag, value) in dev.oids.items():
        if oid.startswith(OWNED) or oid.startswith(("1.3.6.1.2.1.15.", "1.3.6.1.2.1.25.")):
            continue
        col = known_cols.get(oid)
        if col is None:
            col = next((c for o, c in known_cols.items() if oid.startswith(o + ".")), None)
        if col is None:
            continue  # a real MIB column this profile just doesn't poll
        if col.mapping and not tag.endswith(":netsim"):
            keys = {str(k) for k in col.mapping}
            if value not in keys:
                problems.append(f"{oid} ({col.name}) = {value}, not in mapping {sorted(keys)}")
    return problems


# ---------------------------------------------------------------------------
# Agent + snmpsim config
# ---------------------------------------------------------------------------


def render_agent_conf(devices: List[Device]) -> str:
    out = [
        "# GENERATED by docker/retail_network/walkgen.py from roster.py. Do not edit by hand:",
        "#   cd docker/retail_network && python walkgen.py agent-conf > ../datadog/retail-network/snmp.yaml",
        "# One instance per simulated KnitWell device (stores + DC1 + DC2). The agent picks",
        "# each device's native profile from its sysObjectID.",
        "init_config:",
        "  loader: core",
        "instances:",
    ]
    for d in devices:
        out += [
            f"  - ip_address: {d.ip}",
            f"    community_string: {d.community}",
            f"    namespace: {NAMESPACE}",
            f"    min_collection_interval: {COLLECTION_INTERVAL}",
            "    collect_topology: true",
            "    tags:",
            *[f"      - {t}" for t in agent_tags(d)],
        ]
    return "\n".join(out) + "\n"


def render_endpoints(devices: List[Device]) -> str:
    return "\n".join(d.ip for d in devices) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("walks")
    w.add_argument("--profiles", required=True)
    w.add_argument("--out", required=True)
    c = sub.add_parser("check")
    c.add_argument("--profiles", required=True)
    sub.add_parser("agent-conf")
    sub.add_parser("endpoints")
    args = ap.parse_args(argv)

    devices = build_estate()
    if args.cmd == "agent-conf":
        sys.stdout.write(render_agent_conf(devices))
        return 0
    if args.cmd == "endpoints":
        sys.stdout.write(render_endpoints(devices))
        return 0

    cache: Dict[str, Profile] = {}

    def prof(name: str) -> Profile:
        if name not in cache:
            cache[name] = load_profile(args.profiles, name)
        return cache[name]

    if args.cmd == "check":
        bad = 0
        for d in devices:
            for p in check_device(d, prof(d.profile)):
                print(f"{d.hostname}: {p}")
                bad += 1
        print(f"{len(devices)} devices, {bad} problem(s)")
        return 1 if bad else 0

    os.makedirs(args.out, exist_ok=True)
    total = 0
    for d in devices:
        rows = build_rows(d, prof(d.profile))
        with open(os.path.join(args.out, f"{d.community}.snmprec"), "w", encoding="utf-8") as fh:
            fh.write(render_snmprec(rows))
        total += len(rows)
    print(f"wrote {len(devices)} walks ({total} OIDs) to {args.out}; IPAM range {IPAM_RANGE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
