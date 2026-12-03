#
# snmpsim variation module for the KnitWell network simulation.
#
# Referenced from .snmprec records as  OID|TAG:netsim|kind=...,key=value,...
#
#   kind=counter  rate=<units/s avg> amp=<0..0.75 diurnal> peak=<UTC hour>
#                 boot=<epoch> bits=<32|64> phase=<0..1>
#       Value = integral of rate(t) since boot, where
#       rate(t) = R * (1 + amp*cos(day) + 0.15*cos(30 min) + 0.08*cos(7 min)).
#       Closed form, so it is stateless, monotonic and identical no matter how
#       often (or how many times per poll) the agent reads it.
#   kind=gauge    base=<v> amp=<abs diurnal swing> peak=<UTC hour> noise=<abs>
#                 min=<v> max=<v>
#   kind=uptime   boot=<epoch>   -> TimeTicks (1/100 s) since boot
#
# This file is exec'd by snmpsim (see snmpsim/variation.py), which injects
# `recordContext` per OID before each variate() call.
#
import math
import random
import time

DAY = 86400.0
W_DAY = 2 * math.pi / DAY
W_30M = 2 * math.pi / 1800.0
W_7M = 2 * math.pi / 420.0


def init(**context):
    random.seed()


def _settings(value):
    if "settings" not in recordContext:  # noqa: F821 (injected by snmpsim)
        parsed = {}
        for pair in value.split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                parsed[k.strip()] = v.strip()
        recordContext["settings"] = parsed  # noqa: F821
    return recordContext["settings"]  # noqa: F821


def _f(s, key, default):
    try:
        return float(s.get(key, default))
    except ValueError:
        return float(default)


def counter_value(s, now):
    rate = _f(s, "rate", 1)
    amp = min(_f(s, "amp", 0), 0.75)
    tp = _f(s, "peak", 20) * 3600.0
    boot = _f(s, "boot", now - 30 * DAY)
    ph = _f(s, "phase", 0) * 2 * math.pi
    t = max(now - boot, 0.0)

    def integral(x):
        return (
            x
            + amp / W_DAY * math.sin(W_DAY * (x + boot - tp))
            + 0.15 / W_30M * math.sin(W_30M * x + ph)
            + 0.08 / W_7M * math.sin(W_7M * x + 2 * ph)
        )

    v = rate * (integral(t) - integral(0.0)) + _f(s, "initial", 0)
    modulus = 2**64 if int(_f(s, "bits", 64)) == 64 else 2**32
    return int(max(v, 0)) % modulus


def gauge_value(s, now):
    base = _f(s, "base", 0)
    amp = _f(s, "amp", 0)
    tp = _f(s, "peak", 20) * 3600.0
    noise = _f(s, "noise", 0)
    v = base + amp * math.cos(W_DAY * (now - tp))
    if noise:
        v += random.uniform(-noise, noise)
    v = max(_f(s, "min", -(2**31)), min(_f(s, "max", 2**64 - 1), v))
    return int(round(v))


def variate(oid, tag, value, **context):
    if not context["nextFlag"] and not context["exactMatch"]:
        return context["origOid"], tag, context["errorStatus"]
    if context["setFlag"]:
        return context["origOid"], tag, context["errorStatus"]

    s = _settings(value)
    now = time.time()
    kind = s.get("kind", "gauge")
    if kind == "counter":
        v = counter_value(s, now)
    elif kind == "uptime":
        v = int(max(now - _f(s, "boot", now), 0) * 100) % 2**32
    else:
        v = gauge_value(s, now)
    return oid, tag, v


def record(oid, tag, value, **context):
    raise Exception("netsim is a variation-only module")


def shutdown(**context):
    pass
