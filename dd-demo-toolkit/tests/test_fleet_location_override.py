"""
Per-device-type `location:` override in the fleet builder.

Why: every device is otherwise placed by round-robin over ALL location
dimensions, so data-center gear in the retail vertical would get a `brand` tag
(and round-robin across brands) even though a data center belongs to no brand.
`location:` pins a dimension (`region: east`), cycles a subset
(`region: [east, central]`) or drops it (`brand: null`).
"""

from dd_demo_toolkit.config import ConfigLoader
from dd_demo_toolkit.simulator.engine import SimulatorEngine

DIMS = [
    {"name": "brand", "values": ["a", "b", "c", "d"]},
    {"name": "region", "values": ["east", "central", "west"]},
]
METRIC = [{"name": "t.m", "type": "gauge", "range": [0, 1]}]


def _fleet(devices):
    cfg = {
        "vertical": {"name": "t", "display_name": "T", "env_prefix": "t", "emit_interval_sec": 15},
        "locations": {"dimensions": DIMS},
        "device_categories": {"cat": {"devices": devices}},
    }
    return SimulatorEngine(cfg).fleet


def test_null_drops_dimension_and_scalar_pins_it():
    fleet = _fleet([{"type": "dc", "count": 3, "location": {"brand": None, "region": "east"}, "metrics": METRIC}])
    assert [d.location for d in fleet] == [{"region": "east"}] * 3


def test_list_cycles_over_subset():
    fleet = _fleet([{"type": "dc", "count": 4, "location": {"brand": None, "region": ["east", "central"]}, "metrics": METRIC}])
    assert [d.location["region"] for d in fleet] == ["east", "central", "east", "central"]
    assert all("brand" not in d.location for d in fleet)


def test_override_is_per_device_type():
    fleet = _fleet(
        [
            {"type": "store", "count": 12, "metrics": METRIC},
            {"type": "dc", "count": 1, "location": {"brand": None}, "metrics": METRIC},
        ]
    )
    stores = [d for d in fleet if d.type == "store"]
    assert {d.location["brand"] for d in stores} == {"a", "b", "c", "d"}
    assert {d.location["region"] for d in stores} == {"east", "central", "west"}
    assert "brand" not in next(d for d in fleet if d.type == "dc").location


def test_retail_datacenter_devices_have_no_brand():
    fleet = SimulatorEngine(ConfigLoader().load_vertical("retail")).fleet
    dc = [d for d in fleet if d.category == "corp_datacenter"]
    assert dc, "retail config should define corp_datacenter devices"
    assert all("brand" not in d.location for d in dc)
    assert {d.location["region"] for d in dc} == {"east", "central"}
    # Store aggregates still cover every brand x region pair.
    lanes = [d for d in fleet if d.type == "pos_lane"]
    assert len({(d.location["brand"], d.location["region"]) for d in lanes}) == 24
