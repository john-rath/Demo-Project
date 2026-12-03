"""Read the Datadog Agent's SNMP device profiles and list every OID a profile polls.

The simulated walks are generated against the SAME profiles the agent uses
(copied out of the agent image at build time), so every metric, tag and
metadata field a profile asks for has an answer. Curated values in roster.py
win; this module only describes what the profile wants.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import yaml


@dataclass
class Column:
    """One OID the profile reads: a scalar, or a column of a table."""

    oid: str
    name: str
    role: str  # "metric" | "tag" | "metadata"
    table_oid: Optional[str] = None
    table_name: Optional[str] = None
    metric_type: Optional[str] = None
    mapping: Optional[Dict] = None
    scale_factor: Optional[float] = None
    extract_value: Optional[str] = None
    match_pattern: Optional[str] = None


@dataclass
class Profile:
    name: str
    sysobjectids: List[str] = field(default_factory=list)
    columns: List[Column] = field(default_factory=list)

    def tables(self) -> Dict[str, List[Column]]:
        out: Dict[str, List[Column]] = {}
        for c in self.columns:
            if c.table_oid:
                out.setdefault(c.table_oid, []).append(c)
        return out

    def scalars(self) -> List[Column]:
        return [c for c in self.columns if not c.table_oid]


def _load_yaml(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _symbol_column(sym: dict, role: str, table: Optional[dict], entry: dict) -> Optional[Column]:
    if not isinstance(sym, dict) or not sym.get("OID"):
        return None
    oid = str(sym["OID"]).strip(".")
    t_oid = str(table["OID"]).strip(".") if table and table.get("OID") else None
    # A column belongs to the table only if it sits under the table's entry.
    if t_oid and not oid.startswith(t_oid + "."):
        t_oid = None
    return Column(
        oid=oid,
        name=str(sym.get("name", "")),
        role=role,
        table_oid=t_oid,
        table_name=(table or {}).get("name") if t_oid else None,
        metric_type=entry.get("metric_type") or sym.get("metric_type"),
        mapping=sym.get("mapping") or entry.get("mapping"),
        scale_factor=sym.get("scale_factor"),
        extract_value=sym.get("extract_value"),
        match_pattern=sym.get("match_pattern"),
    )


def _metric_columns(entry: dict) -> List[Column]:
    cols: List[Column] = []
    table = entry.get("table")
    if "symbol" in entry:
        c = _symbol_column(entry["symbol"], "metric", None, entry)
        if c:
            cols.append(c)
    for sym in entry.get("symbols") or []:
        if sym.get("constant_value_one"):
            continue
        c = _symbol_column(sym, "metric", table, entry)
        if c:
            cols.append(c)
    for tag in entry.get("metric_tags") or []:
        sym = tag.get("symbol")
        if sym is None and tag.get("OID"):
            sym = {"OID": tag["OID"], "name": tag.get("symbol", "")}
        if not isinstance(sym, dict):
            continue
        tag_table = tag.get("table")
        if tag_table and tag.get("index_transform"):
            continue  # cross-table tag with a reshaped index; skip (optional data)
        c = _symbol_column(sym, "tag", table, {"mapping": tag.get("mapping")})
        if c:
            if tag_table and table and c.table_oid is None:
                # Tag read from another table with the same index.
                c.table_oid = str(sym["OID"]).strip(".").rsplit(".", 1)[0]
                c.table_name = str(tag_table)
            cols.append(c)
    return cols


def _metadata_columns(metadata: dict) -> List[Column]:
    cols: List[Column] = []
    for resource in (metadata or {}).values():
        if not isinstance(resource, dict):
            continue
        for fld in (resource.get("fields") or {}).values():
            if not isinstance(fld, dict):
                continue
            syms = [fld["symbol"]] if "symbol" in fld else list(fld.get("symbols") or [])
            for sym in syms:
                c = _symbol_column(sym, "metadata", None, {})
                if c:
                    cols.append(c)
    return cols


def load_profile(profiles_dir: str, name: str, _seen: Optional[set] = None) -> Profile:
    """Resolve a profile and everything it `extends`, depth first."""
    _seen = _seen if _seen is not None else set()
    fname = name if name.endswith(".yaml") else name + ".yaml"
    if fname in _seen:
        return Profile(name=name)
    _seen.add(fname)
    data = _load_yaml(os.path.join(profiles_dir, fname))
    prof = Profile(name=name)
    for parent in data.get("extends") or []:
        sub = load_profile(profiles_dir, parent, _seen)
        prof.columns.extend(sub.columns)
    sysoid = data.get("sysobjectid")
    if sysoid:
        prof.sysobjectids = [sysoid] if isinstance(sysoid, str) else [str(s) for s in sysoid]
    for entry in data.get("metrics") or []:
        prof.columns.extend(_metric_columns(entry))
    for tag in data.get("metric_tags") or []:
        if tag.get("OID"):
            prof.columns.append(
                Column(oid=str(tag["OID"]).strip("."), name=str(tag.get("symbol", "")), role="tag")
            )
    prof.columns.extend(_metadata_columns(data.get("metadata") or {}))
    # De-duplicate by OID, keeping the first (most specific role info wins later).
    seen_oids: Dict[str, Column] = {}
    for c in prof.columns:
        prev = seen_oids.get(c.oid)
        if prev is None:
            seen_oids[c.oid] = c
        elif prev.mapping is None and c.mapping is not None:
            prev.mapping = c.mapping
    prof.columns = list(seen_oids.values())
    return prof
