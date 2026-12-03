"""KnitWell simulated network estate: the single source of truth.

Every device here becomes (1) an .snmprec walk served by snmpsim on its own IP
and (2) an instance in the Datadog Agent's snmp check, so it shows up in
Network Device Monitoring with the agent's NATIVE vendor profile (picked by
sysObjectID), real interfaces, and LLDP neighbors for the topology map.

Stack assumptions (the POS/network vendors are a KWG discovery question; these
are the common specialty-apparel choices, swap them here if discovery says
otherwise):

* Store (one sample store per brand): Fortinet Secure SD-Branch (FortiGate 60F
  SD-WAN edge + PCI segmentation firewall, FortiSwitch 124F-FPOE), Aruba AP-515
  Wi-Fi, Cradlepoint CBR450 LTE failover, APC Smart-UPS for the network rack,
  Zebra ZD621 label printer (BOPIS / ship-from-store). Store VLANs: POS/CDE,
  associates, guest Wi-Fi, IoT, management.
* Primary DC on the Fort Myers campus (ftm-dc1) and a DR colo in Columbus
  (cmh-dc2): ASR 1001-X WAN edge (DIA, DCI, AWS Direct Connect), Palo Alto
  perimeter + CDE firewalls, FortiGate 1800F SD-WAN hubs terminating the store
  overlays, Nexus 9000 fabric, F5 BIG-IP for Xstore Office (Xcenter/Xadmin),
  OMS, RMS, EDI and SSO, NetApp AFF with SnapMirror to DR, VMware ESXi hosts,
  Infoblox DDI, ClearPass NAC, APC UPS/PDU and a Liebert CRAC.

Only the curated values below are hand-set. Everything else a profile polls is
filled by walkgen.py from the agent's own profile definitions.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

NAMESPACE = "knitwell"
SUBNET = "10.240.0.0/16"
# Docker IPAM hands out dynamic addresses only from this range, so the device
# aliases (10.240.11.x stores, .100.x DC1, .200.x DC2) never collide.
IPAM_RANGE = "10.240.250.0/24"
# Boot reference: 2026-11-01T00:00Z. Devices boot a deterministic number of days
# before it, so uptime is stable across container restarts.
BOOT_REF = 1793491200
CONTACT = "Network Operations <netops@knitwell.example>"

Value = Tuple[str, str]  # (snmprec tag, value)

# ifType values used below (IANAifType-MIB).
ETH, LAG, L2VLAN, TUNNEL, LOOPBACK, PROPVIRTUAL, WIFI, OTHER = 6, 161, 135, 131, 24, 53, 71, 1

# Store-local afternoon peak, in UTC (December: EST/CST/PST).
STORE_PEAK_UTC = {"east": 20.0, "central": 21.0, "west": 23.0}
DC_PEAK_UTC = 19.0


@dataclass
class Iface:
    index: int
    name: str
    alias: str = ""
    if_type: int = ETH
    speed_mbps: int = 1000
    admin_up: bool = True
    oper_up: bool = True
    in_bps: Optional[float] = None  # None: filled from the LLDP peer, else 0
    out_bps: Optional[float] = None
    descr: str = ""
    errors: bool = False  # trickle of CRC/input errors (WAN copper, Wi-Fi)


@dataclass
class Device:
    hostname: str
    ip: str
    profile: str
    sys_object_id: str
    sys_descr: str
    location: str
    category: str  # store_network; corp_datacenter (same values as the sim fleet)
    region: str
    brand: Optional[str] = None
    model: str = ""
    serial: str = ""
    sw_version: str = ""
    vendor_name: str = ""
    peak_utc: float = DC_PEAK_UTC
    traffic_amp: float = 0.35
    interfaces: List[Iface] = field(default_factory=list)
    oids: Dict[str, Value] = field(default_factory=dict)
    tables: Dict[str, int] = field(default_factory=dict)  # autofill row counts
    lldp: bool = True
    mgmt_ifname: str = ""
    boot: int = 0
    chassis_mac: str = ""
    neighbors: List[Tuple[str, "Device", str]] = field(default_factory=list)

    def __post_init__(self):
        # Set before any counter/uptime value is built: they integrate from boot.
        r = self.rng("boot")
        self.boot = BOOT_REF - r.randint(14, 420) * 86400 - r.randint(0, 86399)

    @property
    def community(self) -> str:
        return self.hostname.lower()

    def rng(self, salt: str = "") -> random.Random:
        return random.Random(f"{self.hostname}:{salt}")

    def iface(self, name: str) -> Iface:
        for i in self.interfaces:
            if i.name == name:
                return i
        raise KeyError(f"{self.hostname} has no interface {name}")

    # Value helpers ---------------------------------------------------------
    def gauge(self, base, amp=0.0, noise=0.0, lo=None, hi=None, tag="66") -> Value:
        lo = 0 if lo is None and tag == "66" else lo
        hi = 4_294_967_295 if hi is None and tag == "66" else hi
        parts = [f"kind=gauge,base={base:g},amp={amp:g},noise={noise:g},peak={self.peak_utc:g}"]
        if lo is not None:
            parts.append(f"min={lo:g}")
        if hi is not None:
            parts.append(f"max={hi:g}")
        return (f"{tag}:netsim", ",".join(parts))

    def counter(self, rate, amp=None, bits=64, salt="") -> Value:
        if rate <= 0:
            return ("70" if bits == 64 else "65", "0")
        amp = self.traffic_amp if amp is None else amp
        phase = self.rng(salt).random()
        return (
            f"{'70' if bits == 64 else '65'}:netsim",
            f"kind=counter,rate={rate:.6g},amp={amp:g},peak={self.peak_utc:g},"
            f"boot={self.boot},phase={phase:.3f},bits={bits}",
        )


def _s(text: str) -> Value:
    return ("4", text)


def _i(n: int) -> Value:
    return ("2", str(int(n)))


def _g(n: int) -> Value:
    return ("66", str(int(n)))


def _mac(rng: random.Random, oui: str) -> str:
    return oui + "".join(f"{rng.randrange(256):02x}" for _ in range(3))


def _serial(rng: random.Random, prefix: str, length: int, alphabet="0123456789") -> str:
    return prefix + "".join(rng.choice(alphabet) for _ in range(length))


ALNUM = "0123456789ABCDEFGHJKLMNPRSTUVWXYZ"

# Vendor OUIs (first 3 bytes of the base MAC), so MACs look like the real gear.
OUI = {
    "fortinet": "906cac",
    "aruba": "20a6cd",
    "cradlepoint": "003044",
    "apc": "28297d",
    "zebra": "00074d",
    "cisco": "00a3d1",
    "paloalto": "b40c25",
    "f5": "00942a",
    "netapp": "00a098",
    "dell": "b07b25",
    "infoblox": "000c29",
    "vertiv": "00e086",
}


def _finish(dev: Device, oui: str) -> Device:
    dev.chassis_mac = _mac(dev.rng("id"), OUI[oui])
    return dev


# ---------------------------------------------------------------------------
# Stores
# ---------------------------------------------------------------------------

# (brand, hostname code, store number, city, region, POS lanes)
STORES = [
    ("ann-taylor", "AT", "0112", "Short Hills, NJ", "east", 3),
    ("loft", "LOFT", "1427", "Schaumburg, IL", "central", 3),
    ("talbots", "TAL", "0583", "Scottsdale, AZ", "west", 3),
    ("chicos", "CHS", "0031", "Fort Myers, FL", "east", 3),
    ("whbm", "WHBM", "0764", "Dallas, TX", "central", 3),
    ("soma", "SOMA", "0218", "San Diego, CA", "west", 2),
    ("lane-bryant", "LB", "2039", "Atlanta, GA", "east", 3),
    ("haven-well-within", "HWW", "0007", "Nashville, TN", "central", 2),
]

BRAND_NAMES = {
    "ann-taylor": "Ann Taylor",
    "loft": "LOFT",
    "talbots": "Talbots",
    "chicos": "Chico's",
    "whbm": "White House Black Market",
    "soma": "Soma",
    "lane-bryant": "Lane Bryant",
    "haven-well-within": "Haven Well Within",
}

ISPS = {
    "east": "Comcast Business 300x35",
    "central": "Spectrum Business 300x20",
    "west": "Cox Business 300x30",
}


def _store_devices(idx: int, brand, code, num, city, region, lanes) -> List[Device]:
    base = f"10.240.{11 + idx}"
    site = f"{code}{num}"
    loc = f"{city}; {BRAND_NAMES[brand]} store #{num}"
    peak = STORE_PEAK_UTC[region]
    common = dict(category="store_network", region=region, brand=brand, peak_utc=peak, traffic_amp=0.7)
    devs: List[Device] = []

    # FortiGate 60F: SD-WAN edge + PCI segmentation firewall.
    fgt = Device(
        hostname=f"{site}-FGT01", ip=f"{base}.1", profile="fortinet-fortigate",
        sys_object_id="1.3.6.1.4.1.12356.101.1.641",
        sys_descr="FortiGate-60F v7.4.4,build2662,240514 (GA.M)",
        location=loc, model="FGT_60F", sw_version="v7.4.4,build2662,240514 (GA.M)",
        mgmt_ifname="mgmt", **common,
    )
    fgt.serial = _serial(fgt.rng("sn"), "FGT60FTK2", 7)
    tunnels = [
        ("HUB1-INET", "SD-WAN overlay to FTM-DC1 hub (internet, primary)", 0.45e6, 0.9e6),
        ("HUB1-LTE", "SD-WAN overlay to FTM-DC1 hub (LTE, standby)", 6e3, 9e3),
        ("HUB2-INET", "SD-WAN overlay to CMH-DC2 hub (internet, DR)", 40e3, 60e3),
        ("HUB2-LTE", "SD-WAN overlay to CMH-DC2 hub (LTE, DR standby)", 3e3, 4e3),
    ]
    fgt.interfaces = [
        Iface(1, "wan1", f"WAN1: {ISPS[region]} (primary)", in_bps=24e6, out_bps=7.5e6, errors=True),
        Iface(2, "wan2", "WAN2: Cradlepoint CBR450 LTE failover (Verizon)"),
        Iface(3, "dmz", admin_up=False, oper_up=False),
        Iface(4, "internal1", f"FortiLink to {site}-FSW01 port24"),
        *[Iface(4 + n, f"internal{n}", admin_up=False, oper_up=False) for n in range(2, 6)],
        Iface(9, "fortilink", "FortiLink (switch management)", if_type=LAG, in_bps=60e3, out_bps=45e3),
        Iface(10, "pos", "VLAN10: POS lanes + PIN pads (PCI CDE)", L2VLAN, in_bps=0.5e6, out_bps=0.35e6),
        Iface(11, "associates", "VLAN20: associates, back office, handhelds", L2VLAN, in_bps=2.4e6, out_bps=6.5e6),
        Iface(12, "guest", "VLAN30: guest Wi-Fi (internet only)", L2VLAN, in_bps=2.8e6, out_bps=13e6),
        Iface(13, "iot", "VLAN40: cameras, people counters, printers", L2VLAN, in_bps=1.3e6, out_bps=0.25e6),
        Iface(14, "mgmt", "VLAN99: network management", L2VLAN, in_bps=40e3, out_bps=30e3),
        *[
            Iface(15 + n, name, alias, TUNNEL, speed_mbps=1000, in_bps=i, out_bps=o)
            for n, (name, alias, o, i) in enumerate(tunnels)
        ],
    ]
    # Single-VDOM, standalone, 4-core SoC.
    hub_gw = {"HUB1": "198.51.100.10", "HUB2": "203.0.113.20"}
    tun_base = "1.3.6.1.4.1.12356.101.12.2.2.1"
    for n, (name, _alias, o, i) in enumerate(tunnels, start=1):
        fgt.oids[f"{tun_base}.2.{n}"] = _s(name)
        fgt.oids[f"{tun_base}.3.{n}"] = _s(f"{name}_p2")
        fgt.oids[f"{tun_base}.4.{n}"] = ("64", hub_gw[name[:4]])
        fgt.oids[f"{tun_base}.18.{n}"] = fgt.counter(i / 8, salt=f"tun-in-{n}")
        fgt.oids[f"{tun_base}.19.{n}"] = fgt.counter(o / 8, salt=f"tun-out-{n}")
        fgt.oids[f"{tun_base}.20.{n}"] = _i(2)  # up
    _fortigate_system(fgt, cpu=12, mem=48, sessions=1800, cores=4, ha_state=3)
    devs.append(_finish(fgt, "fortinet"))

    # FortiSwitch 124F-FPOE (FortiLink-managed access switch).
    fsw = Device(
        hostname=f"{site}-FSW01", ip=f"{base}.2", profile="fortinet-fortiswitch",
        sys_object_id="1.3.6.1.4.1.12356.106.1.1243",
        sys_descr="FortiSwitch-124F-FPOE v7.4.3,build0858,240229 (GA)",
        location=loc, model="FS1E24F", sw_version="v7.4.3,build0858,240229 (GA)",
        mgmt_ifname="internal", **common,
    )
    fsw.serial = _serial(fsw.rng("sn"), "S124FFTF2", 7)
    ports = {n: Iface(n, f"port{n}", admin_up=False, oper_up=False) for n in range(1, 29)}
    for n in range(1, lanes + 1):
        ports[n] = Iface(n, f"port{n}", f"POS-LANE-{n:02d} (Oracle Xstore, Toshiba TCx 810)", in_bps=45e3, out_bps=60e3)
        ports[n + 3] = Iface(n + 3, f"port{n + 3}", f"PINPAD-{n:02d} (Verifone M450, P2PE)", speed_mbps=100, in_bps=6e3, out_bps=5e3)
    ports[7] = Iface(7, "port7", "BACKOFFICE-PC (manager workstation)", in_bps=0.6e6, out_bps=1.8e6)
    ports[8] = Iface(8, "port8", f"{site}-PRN01 Zebra ZD621 (BOPIS labels)", speed_mbps=100)
    ports[9] = Iface(9, "port9", "PEOPLE-COUNTER (entrance)", speed_mbps=100, in_bps=2e3, out_bps=1e3)
    ports[10] = Iface(10, "port10", "NVR (6 cameras)", in_bps=1.2e6, out_bps=0.1e6)
    ports[11] = Iface(11, "port11", f"{site}-AP01 (sales floor)")
    ports[12] = Iface(12, "port12", f"{site}-AP02 (stockroom, fitting rooms)")
    ports[13] = Iface(13, "port13", f"{site}-UPS01 network card", speed_mbps=100)
    ports[24] = Iface(24, "port24", f"FortiLink uplink to {site}-FGT01 internal1")
    fsw.interfaces = list(ports.values()) + [
        Iface(29, "internal", "management (FortiLink VLAN 4094)", PROPVIRTUAL, in_bps=20e3, out_bps=15e3)
    ]
    fsw.oids.update(
        {
            "1.3.6.1.4.1.12356.106.4.1.1.0": _s(fsw.sw_version),
            "1.3.6.1.4.1.12356.106.1.1.1.0": _s(fsw.serial),
            "1.3.6.1.4.1.12356.106.4.1.2.0": fsw.gauge(9, 4, 2, 0, 100),  # cpu %
            "1.3.6.1.4.1.12356.106.4.1.3.0": fsw.gauge(212000, 6000, 3000),  # memory used (KB)
            "1.3.6.1.4.1.12356.106.4.1.4.0": _g(524288),  # memory total (KB)
            "1.3.6.1.4.1.12356.106.4.1.5.0": fsw.gauge(410, 0, 2),  # flash used (MB)
            "1.3.6.1.4.1.12356.106.4.1.6.0": _g(3800),  # flash capacity (MB)
        }
    )
    devs.append(_finish(fsw, "fortinet"))

    # Aruba AP-515 x2 (Instant, 802.1X for associates via ClearPass).
    for n, (name, where, wifi_in, wifi_out) in enumerate(
        [("AP01", "sales floor", 2.6e6, 9e6), ("AP02", "stockroom + fitting rooms", 0.9e6, 2.4e6)], start=1
    ):
        ap = Device(
            hostname=f"{site}-{name}", ip=f"{base}.{10 + n}", profile="aruba-access-point",
            sys_object_id="1.3.6.1.4.1.14823.1.2.111",
            sys_descr="ArubaOS (MODEL: 515), Version 8.10.0.12-8.10.0.12",
            location=f"{loc}; {where}", model="AP-515", sw_version="8.10.0.12",
            mgmt_ifname="br0", **common,
        )
        ap.serial = _serial(ap.rng("sn"), "CNM", 7, ALNUM)
        ap.interfaces = [
            Iface(1, "eth0", f"uplink to {site}-FSW01 port{10 + n}"),
            Iface(2, "eth1", admin_up=False, oper_up=False),
            Iface(3, "wifi0", "5 GHz radio (ch 149, 80 MHz)", WIFI, speed_mbps=1200, in_bps=wifi_in, out_bps=wifi_out, errors=True),
            Iface(4, "wifi1", "2.4 GHz radio (ch 6, 20 MHz)", WIFI, speed_mbps=287, in_bps=wifi_in / 6, out_bps=wifi_out / 6, errors=True),
            Iface(5, "br0", "management bridge", PROPVIRTUAL, in_bps=8e3, out_bps=6e3),
        ]
        devs.append(_finish(ap, "aruba"))

    # Cradlepoint CBR450 LTE failover adapter on the FortiGate's wan2.
    lte = Device(
        hostname=f"{site}-LTE01", ip=f"{base}.3", profile="cradlepoint",
        sys_object_id="1.3.6.1.4.1.20992.2.13",
        sys_descr="Cradlepoint CBR450-C7A, NetCloud OS 7.24.40",
        location=loc, model="CBR450", sw_version="7.24.40", mgmt_ifname="ethernet-lan",
        **common,
    )
    lte.serial = _serial(lte.rng("sn"), "WA", 12, ALNUM)
    lte.interfaces = [
        Iface(1, "ethernet-lan", f"to {site}-FGT01 wan2"),
        Iface(2, "mdm-int1", "Verizon LTE (SIM1)", OTHER, speed_mbps=150, in_bps=10e3, out_bps=7e3),
    ]
    r = lte.rng("rf")
    mdm = "1.3.6.1.4.1.20992.1.2.2.1"
    lte.oids.update(
        {
            f"{mdm}.2.1": _s("Internal LTE CAT7 (SIM1)"),
            f"{mdm}.3.1": _s("int1"),
            f"{mdm}.4.1": lte.gauge(r.randint(62, 84), 0, 4, 0, 100, tag="2"),
            f"{mdm}.5.1": _i(1),
            f"{mdm}.6.1": lte.gauge(-7, 0, 1, tag="2"),
            f"{mdm}.12.1": lte.gauge(14, 0, 2, tag="2"),
            f"{mdm}.13.1": lte.gauge(r.randint(9, 17), 0, 2, tag="2"),
            f"{mdm}.14.1": lte.gauge(-r.randint(84, 101), 0, 3, tag="2"),
            f"{mdm}.15.1": lte.gauge(-r.randint(8, 12), 0, 1, tag="2"),
            f"{mdm}.16.1": _s("NO"),
            f"{mdm}.17.1": _s(r.choice(["B13", "B66", "B2", "B4"])),
            f"{mdm}.18.1": _s("Verizon Wireless"),
            f"{mdm}.21.1": _s("we01.vzwstatic"),
            f"{mdm}.22.1": _s(str(r.choice([5230, 66786, 1100, 2000]))),
        }
    )
    lte.tables["mdmTable"] = 1
    devs.append(_finish(lte, "cradlepoint"))

    # APC Smart-UPS 1500 (network rack) with an NMC3 card.
    ups = Device(
        hostname=f"{site}-UPS01", ip=f"{base}.20", profile="apc_ups",
        sys_object_id="1.3.6.1.4.1.318.1.3.27",
        sys_descr="", location=f"{loc}; network rack", model="SMT1500RM2UC",
        sw_version="UPS 15.6", mgmt_ifname="eth0",
        **{**common, "traffic_amp": 0.1},
    )
    ups.serial = _serial(ups.rng("sn"), "AS2", 9, ALNUM)
    ups.sys_descr = (
        "APC Web/SNMP Management Card (MB:v4.5.4 PF:v2.6.4 PN:apc_hw21_aos_2.6.4.bin "
        f"AF1:v2.6.4 AN1:apc_hw21_su_2.6.4.bin MN:SMT1500RM2UC HR:000 SN: {ups.serial} MD:03/14/2023)"
    )
    ups.interfaces = [Iface(1, "eth0", f"to {site}-FSW01 port13", speed_mbps=100, in_bps=3e3, out_bps=4e3)]
    _apc_ups(ups, load=22, runtime_min=48, model="Smart-UPS 1500", watts_base=210)
    devs.append(_finish(ups, "apc"))

    # Zebra ZD621 desktop label printer: BOPIS + ship-from-store labels.
    prn = Device(
        hostname=f"{site}-PRN01", ip=f"{base}.30", profile="zebra-printer",
        sys_object_id="1.3.6.1.4.1.10642.1.1",
        sys_descr="ZTC ZD621-203dpi ZPL", location=f"{loc}; stockroom",
        model="ZD621-203dpi ZPL", sw_version="V93.21.26Z", mgmt_ifname="eth0",
        **{**common, "traffic_amp": 0.6},
    )
    prn.serial = _serial(prn.rng("sn"), "D6J2", 8, ALNUM)
    prn.interfaces = [Iface(1, "eth0", "ZebraNet 10/100 PrintServer", speed_mbps=100, in_bps=15e3, out_bps=2e3)]
    prn.oids.update(
        {
            "1.3.6.1.4.1.10642.1.1.0": _s("ZD621-203dpi ZPL"),
            "1.3.6.1.4.1.10642.1.2.0": _s("V93.21.26Z"),
            "1.3.6.1.4.1.10642.1.18.0": _s("7.3"),
            "1.3.6.1.4.1.10642.1.9.0": _s(prn.serial),
        }
    )
    devs.append(_finish(prn, "zebra"))

    _link(fgt, "internal1", fsw, "port24")
    _link(fgt, "wan2", lte, "ethernet-lan")
    _link(fsw, "port11", devs[2], "eth0")
    _link(fsw, "port12", devs[3], "eth0")
    _link(fsw, "port13", ups, "eth0")
    _link(fsw, "port8", prn, "eth0")
    # The FortiLink port carries the whole store LAN; the hub tunnels ride wan1.
    fsw.iface("port24").in_bps, fsw.iface("port24").out_bps = 9.5e6, 25e6
    return devs


# ---------------------------------------------------------------------------
# Data centers
# ---------------------------------------------------------------------------


def _fortigate_system(dev: Device, cpu, mem, sessions, cores, ha_state):
    p = "1.3.6.1.4.1.12356.101"
    dev.oids.update(
        {
            # The profile reads product_name from entPhysicalSoftwareRev ("FortiGate-60F v7.4.4,...").
            "1.3.6.1.2.1.47.1.1.1.1.10.1": _s(f"{dev.sys_descr.split()[0]} {dev.sw_version}"),
            f"{p}.4.1.1.0": _s(dev.sw_version),
            f"{p}.4.1.3.0": dev.gauge(cpu, cpu * 0.5, 3, 0, 100),
            f"{p}.4.1.4.0": dev.gauge(mem, 3, 1, 0, 100),
            f"{p}.4.1.8.0": dev.gauge(sessions, sessions * 0.5, sessions * 0.05),
            f"{p}.4.1.11.0": dev.gauge(sessions / 40, sessions / 80, sessions / 400),
            f"{p}.4.1.15.0": dev.gauge(4, 2, 1),
            f"{p}.3.1.1.0": _i(1),
            f"{p}.3.1.2.0": _i(10),
            f"{p}.3.2.1.1.1.1": _i(1),
            f"{p}.3.2.1.1.2.1": _s("root"),
            f"{p}.3.2.1.1.3.1": _i(1),  # NAT mode
            f"{p}.3.2.1.1.4.1": _i(ha_state),  # 1 master, 2 backup, 3 standalone
            f"{p}.3.2.1.1.5.1": dev.gauge(cpu, cpu * 0.5, 3, 0, 100),
            f"{p}.3.2.1.1.6.1": dev.gauge(mem, 3, 1, 0, 100),
            f"{p}.3.2.1.1.7.1": dev.gauge(sessions, sessions * 0.5, sessions * 0.05),
            f"{p}.3.2.1.1.8.1": dev.gauge(sessions / 40, sessions / 80, sessions / 400),
        }
    )
    for c in range(1, cores + 1):
        t = f"{p}.4.4.2.1"
        dev.oids[f"{t}.1.{c}"] = _i(c)
        dev.oids[f"{t}.2.{c}"] = dev.gauge(cpu, cpu * 0.6, 5, 0, 100)
        dev.oids[f"{t}.10.{c}"] = dev.gauge(cpu / 3, cpu / 6, 2, 0, 100)
        dev.oids[f"{t}.6.{c}"] = dev.counter(sessions * 9 / cores, salt=f"cpu-rx-{c}")
        dev.oids[f"{t}.7.{c}"] = dev.counter(sessions * 9 / cores, salt=f"cpu-tx-{c}")
        dev.oids[f"{t}.8.{c}"] = dev.counter(0)


def _apc_ups(dev: Device, load, runtime_min, model, watts_base):
    b = "1.3.6.1.4.1.318.1.1.1"
    dev.oids.update(
        {
            f"{b}.1.1.1.0": _s(model),
            f"{b}.1.1.2.0": _s(dev.hostname),
            f"{b}.1.2.1.0": _s(dev.sw_version),
            f"{b}.1.2.3.0": _s(dev.serial),
            f"{b}.2.1.1.0": _i(2),  # upsBasicBatteryStatus: batteryNormal
            f"{b}.2.1.2.0": ("67", "0"),  # time on battery
            f"{b}.2.2.1.0": _g(100),  # capacity %
            f"{b}.2.2.2.0": dev.gauge(25, 1, 0.4),  # battery temp C
            f"{b}.2.2.3.0": ("67", str(runtime_min * 6000)),
            f"{b}.2.2.4.0": _i(1),  # replace indicator: noBatteryNeedsReplacing
            f"{b}.2.2.5.0": _i(1),
            f"{b}.2.2.6.0": _i(0),
            f"{b}.3.2.1.0": dev.gauge(121, 1, 1),  # input line voltage
            f"{b}.3.2.4.0": _g(60),
            f"{b}.3.2.5.0": _i(1),  # last fail cause: noTransfer
            f"{b}.4.1.1.0": _i(2),  # upsBasicOutputStatus: onLine
            f"{b}.4.2.1.0": _g(120),
            f"{b}.4.2.2.0": _g(60),
            f"{b}.4.2.3.0": dev.gauge(load, load * 0.15, 1, 0, 100),
            f"{b}.4.2.4.0": dev.gauge(max(load // 8, 1), 0, 0),
            f"{b}.4.2.8.0": dev.gauge(watts_base, watts_base * 0.12, watts_base * 0.03),
            f"{b}.4.2.9.0": dev.gauge(watts_base * 1.1, watts_base * 0.12, watts_base * 0.03),
            f"{b}.4.3.1.0": dev.gauge(1210, 10, 5),  # high-precision input voltage (0.1V)
            f"{b}.4.3.4.0": _g(600),
            f"{b}.2.3.2.0": dev.gauge(250, 6, 2),
            f"{b}.3.3.1.0": dev.gauge(1210, 10, 5),
            f"{b}.3.3.4.0": _g(600),
            f"{b}.7.2.3.0": _i(1),  # self-test: ok
            f"{b}.11.1.1.0": _s("0001010000000000001000000000000000000000000000000000000000000000"),
        }
    )


def _cisco_system(dev: Device, cpu, mem_used_mb, mem_free_mb, temps, fans, psus, pool_used=1.25e9, pool_free=2.6e9):
    c = "1.3.6.1.4.1.9.9"
    dev.oids.update(
        {
            f"{c}.109.1.1.1.1.2.1": _i(22),  # cpmCPUTotalPhysicalIndex
            f"{c}.109.1.1.1.1.7.1": dev.gauge(cpu, cpu * 0.4, 3, 0, 100),
            f"{c}.109.1.1.1.1.10.1": dev.gauge(cpu, cpu * 0.4, 3, 0, 100),
            f"{c}.109.1.1.1.1.12.1": dev.gauge(mem_used_mb * 1024, mem_used_mb * 20, mem_used_mb * 5),
            f"{c}.109.1.1.1.1.13.1": dev.gauge(mem_free_mb * 1024, mem_used_mb * 20, mem_used_mb * 5),
            f"{c}.48.1.1.1.2.1": _s("Processor"),
            # ciscoMemoryPool* are Gauge32 bytes: keep the processor pool under 4 GiB.
            f"{c}.48.1.1.1.5.1": dev.gauge(pool_used, pool_used * 0.02, pool_used * 0.005),
            f"{c}.48.1.1.1.6.1": dev.gauge(pool_free, pool_used * 0.02, pool_used * 0.005),
            f"{c}.48.1.1.1.7.1": dev.gauge(pool_free * 0.6, 0, 0),
        }
    )
    for n, (name, base) in enumerate(temps, start=1):
        dev.oids[f"{c}.13.1.3.1.2.{n}"] = _s(name)
        dev.oids[f"{c}.13.1.3.1.3.{n}"] = dev.gauge(base, 2, 1, tag="66")
        dev.oids[f"{c}.13.1.3.1.6.{n}"] = _i(1)  # normal
    for n in range(1, fans + 1):
        dev.oids[f"{c}.13.1.4.1.1.{n}"] = _i(n)
        dev.oids[f"{c}.13.1.4.1.2.{n}"] = _s(f"Fan Module-{n}")
        dev.oids[f"{c}.13.1.4.1.3.{n}"] = _i(1)
    for n in range(1, psus + 1):
        dev.oids[f"{c}.13.1.5.1.2.{n}"] = _s(f"PowerSupply-{n}")
        dev.oids[f"{c}.13.1.5.1.3.{n}"] = _i(1)
        dev.oids[f"{c}.13.1.5.1.4.{n}"] = _i(2)  # source: ac


def _bgp(dev: Device, peers):
    """peers: (remote ip, remote AS, in update/s, out update/s)."""
    b = "1.3.6.1.2.1.15.3.1"
    for ip, asn, upd_in, upd_out in peers:
        dev.oids.update(
            {
                f"{b}.1.{ip}": ("64", ip),
                f"{b}.2.{ip}": _i(6),  # established
                f"{b}.3.{ip}": _i(2),  # start
                f"{b}.4.{ip}": _i(4),
                f"{b}.7.{ip}": ("64", ip),
                f"{b}.9.{ip}": _i(asn),
                f"{b}.10.{ip}": dev.counter(upd_in, bits=32, salt=f"bgp-in-{ip}"),
                f"{b}.11.{ip}": dev.counter(upd_out, bits=32, salt=f"bgp-out-{ip}"),
                f"{b}.12.{ip}": dev.counter(upd_in + 1 / 30, bits=32, salt=f"bgp-min-{ip}"),
                f"{b}.13.{ip}": dev.counter(upd_out + 1 / 30, bits=32, salt=f"bgp-mout-{ip}"),
                f"{b}.15.{ip}": ("65", "1"),
                f"{b}.16.{ip}": ("66:netsim", f"kind=gauge,base={dev.rng(ip).randint(2, 9) * 86400},amp=0,noise=0"),
                f"{b}.17.{ip}": _i(120),
                f"{b}.18.{ip}": _i(180),
                f"{b}.19.{ip}": _i(60),
                f"{b}.20.{ip}": _i(180),
                f"{b}.21.{ip}": _i(60),
            }
        )


def _hr_system(dev: Device, cpus, cpu_load, storage):
    """HOST-RESOURCES: processors + storage. storage: (descr, type suffix, units, size, used)."""
    for n in range(1, cpus + 1):
        idx = 196607 + n
        dev.oids[f"1.3.6.1.2.1.25.3.3.1.1.{idx}"] = ("6", "0.0")
        dev.oids[f"1.3.6.1.2.1.25.3.3.1.2.{idx}"] = dev.gauge(cpu_load, cpu_load * 0.5, 6, 0, 100, tag="2")
    for n, (descr, typ, units, size, used) in enumerate(storage, start=1):
        h = "1.3.6.1.2.1.25.2.3.1"
        dev.oids[f"{h}.1.{n}"] = _i(n)
        dev.oids[f"{h}.2.{n}"] = ("6", f"1.3.6.1.2.1.25.2.1.{typ}")
        dev.oids[f"{h}.3.{n}"] = _s(descr)
        dev.oids[f"{h}.4.{n}"] = _i(units)
        dev.oids[f"{h}.5.{n}"] = _i(size)
        dev.oids[f"{h}.6.{n}"] = dev.gauge(used, used * 0.02, used * 0.005, 0, size, tag="2")
        dev.oids[f"{h}.7.{n}"] = ("65", "0")
    dev.oids["1.3.6.1.2.1.25.1.1.0"] = ("67:netsim", f"kind=uptime,boot={dev.boot}")
    dev.oids["1.3.6.1.2.1.25.1.5.0"] = _g(1)  # hrSystemNumUsers
    dev.oids["1.3.6.1.2.1.25.1.6.0"] = dev.gauge(cpus * 14 + 200, 20, 6)  # hrSystemProcesses
    dev.oids["1.3.6.1.2.1.25.1.7.0"] = _i(0)  # no fixed process limit


def _nexus(host, ip, site, region, model, sysoid, n_access, uplinks, loc) -> Device:
    d = Device(
        hostname=host, ip=ip, profile="cisco-nexus", sys_object_id=sysoid,
        sys_descr=(
            "Cisco NX-OS(tm) Nexus9000 Software (NXOS 64-bit), Version 10.3(4a)M, RELEASE SOFTWARE "
            "Copyright (c) 2002-2024 by Cisco Systems, Inc. Compiled 11/7/2024 15:00:00"
        ),
        location=loc, category="corp_datacenter", region=region, model=model,
        sw_version="10.3(4a)M", mgmt_ifname="mgmt0",
    )
    d.serial = _serial(d.rng("sn"), "FDO2", 7, ALNUM)
    ifs = [Iface(n, f"Ethernet1/{n}", speed_mbps=10000, admin_up=False, oper_up=False) for n in range(1, n_access + 1)]
    ifs += [
        Iface(100 + n, f"Ethernet2/{n}", speed_mbps=40000, admin_up=n <= uplinks, oper_up=n <= uplinks)
        for n in range(1, 7)
    ]
    ifs += [
        Iface(200, "mgmt0", "OOB management", speed_mbps=1000, in_bps=60e3, out_bps=80e3),
        Iface(201, "loopback0", "router-id / VTEP", LOOPBACK, speed_mbps=8000, in_bps=0, out_bps=0),
        Iface(202, "port-channel1", "vPC peer-link", LAG, speed_mbps=80000, in_bps=1.1e9, out_bps=1.0e9),
        Iface(203, "nve1", "VXLAN NVE", TUNNEL, speed_mbps=40000, in_bps=2.2e9, out_bps=2.0e9),
    ]
    d.interfaces = ifs
    _cisco_system(
        d, cpu=14, mem_used_mb=9800, mem_free_mb=14600,
        temps=[("module-1 FRONT", 31), ("module-1 BACK", 38), ("module-1 CPU", 47)], fans=4, psus=2,
    )
    for t in ("cpmCPUTotalTable", "ciscoMemoryPoolTable", "ciscoEnvMonTemperatureStatusTable"):
        d.tables[t] = 0  # curated above
    return _finish(d, "cisco")


def _use(dev: Device, ifname: str, alias: str, in_bps=None, out_bps=None, speed=None):
    i = dev.iface(ifname)
    i.alias, i.admin_up, i.oper_up = alias, True, True
    if in_bps is not None:
        i.in_bps, i.out_bps = in_bps, out_bps
    if speed:
        i.speed_mbps = speed
    return i


def _asr(host, ip, region, loc, isp, isp_as, dci, dx, isp_bps) -> Device:
    d = Device(
        hostname=host, ip=ip, profile="cisco-asr", sys_object_id="1.3.6.1.4.1.9.1.1861",
        sys_descr=(
            "Cisco IOS Software [Dublin], ASR1000 Software (X86_64_LINUX_IOSD-UNIVERSALK9-M), "
            "Version 17.9.4a, RELEASE SOFTWARE (fc3) Technical Support: http://www.cisco.com/techsupport "
            "Copyright (c) 1986-2023 by Cisco Systems, Inc."
        ),
        location=loc, category="corp_datacenter", region=region, model="ASR1001-X",
        sw_version="17.9.4a", mgmt_ifname="GigabitEthernet0",
    )
    d.serial = _serial(d.rng("sn"), "FXS2", 7, ALNUM)
    d.interfaces = [
        Iface(1, "TenGigabitEthernet0/0/0", f"ISP: {isp} (AS{isp_as})", speed_mbps=10000,
              in_bps=isp_bps[0], out_bps=isp_bps[1], errors=True),
        Iface(2, "TenGigabitEthernet0/0/1", "", speed_mbps=10000),
        Iface(3, "GigabitEthernet0/0/0", dci, in_bps=180e6, out_bps=240e6),
        Iface(4, "GigabitEthernet0/0/1", dx, in_bps=210e6, out_bps=160e6),
        *[Iface(3 + n, f"GigabitEthernet0/0/{n}", admin_up=False, oper_up=False) for n in range(2, 6)],
        Iface(9, "GigabitEthernet0", "OOB management", in_bps=40e3, out_bps=50e3),
        Iface(10, "Loopback0", "router-id", LOOPBACK, speed_mbps=8000, in_bps=0, out_bps=0),
    ]
    _cisco_system(
        d, cpu=11, mem_used_mb=1900, mem_free_mb=2100,
        temps=[("Temp: Inlet 1", 27), ("Temp: Outlet 1", 36), ("Temp: CPU Die", 52)], fans=2, psus=2,
    )
    return _finish(d, "cisco")


def _palo(host, ip, region, loc, model, series, sessions, gp_tunnels) -> Device:
    d = Device(
        hostname=host, ip=ip, profile="palo-alto", sys_object_id="1.3.6.1.4.1.25461.2.3.38",
        sys_descr=f"Palo Alto Networks {series} series firewall", location=loc,
        category="corp_datacenter", region=region, model=model, sw_version="11.1.4-h7",
        mgmt_ifname="mgmt",
    )
    d.serial = _serial(d.rng("sn"), "0130", 8)
    d.interfaces = [
        Iface(1, "ethernet1/1", "", speed_mbps=10000),
        Iface(2, "ethernet1/2", "", speed_mbps=10000),
        Iface(3, "ethernet1/3", "", speed_mbps=10000),
        Iface(4, "ethernet1/4", "HA1 control link", speed_mbps=1000, in_bps=180e3, out_bps=180e3),
        Iface(5, "ethernet1/5", "", speed_mbps=10000),
        *[Iface(5 + n, f"ethernet1/{5 + n}", admin_up=False, oper_up=False, speed_mbps=10000) for n in range(1, 5)],
        Iface(20, "mgmt", "OOB management", in_bps=90e3, out_bps=140e3),
        Iface(21, "tunnel.10", "GlobalProtect remote associates", TUNNEL, speed_mbps=10000, in_bps=48e6, out_bps=130e6),
    ]
    pan = "1.3.6.1.4.1.25461.2.1.2"
    d.oids.update(
        {
            f"{pan}.1.1.0": _s(d.sw_version),
            f"{pan}.1.3.0": _s(d.serial),
            f"{pan}.2.1.0": _s(model),
            f"{pan}.3.1.0": d.gauge(max(sessions * 100 // 4_000_000, 1), 1, 0, 0, 100, tag="2"),
            f"{pan}.3.2.0": _i(4_000_000),
            f"{pan}.3.3.0": d.gauge(sessions, sessions * 0.45, sessions * 0.03, tag="2"),
            f"{pan}.3.4.0": d.gauge(sessions * 0.78, sessions * 0.35, sessions * 0.02, tag="2"),
            f"{pan}.3.5.0": d.gauge(sessions * 0.2, sessions * 0.1, sessions * 0.01, tag="2"),
            f"{pan}.3.6.0": d.gauge(sessions * 0.02, sessions * 0.01, 40, tag="2"),
            f"{pan}.3.7.0": d.gauge(sessions * 0.15, sessions * 0.08, 200, tag="2"),
            f"{pan}.3.8.0": d.gauge(6, 3, 1, 0, 100, tag="2"),
            f"{pan}.5.1.1.0": d.gauge(max(gp_tunnels * 100 // 10000, 1), 2, 0, 0, 100, tag="2"),
            f"{pan}.5.1.2.0": _i(10000),
            f"{pan}.5.1.3.0": d.gauge(gp_tunnels, gp_tunnels * 0.5, gp_tunnels * 0.03, 0, tag="2"),
        }
    )
    _hr_system(
        d, cpus=2, cpu_load=18,
        storage=[("Physical memory", 2, 1024, 16_000_000, 9_100_000), ("/opt/panlogs", 4, 4096, 60_000_000, 27_000_000)],
    )
    return _finish(d, "paloalto")


def _fgt_hub(host, ip, region, loc, overlay, tunnels, ha_state) -> Device:
    d = Device(
        hostname=host, ip=ip, profile="fortinet-fortigate", sys_object_id="1.3.6.1.4.1.12356.101.1.1810",
        sys_descr="FortiGate-1800F v7.4.4,build2662,240514 (GA.M)", location=loc,
        category="corp_datacenter", region=region, model="FGT_1800F",
        sw_version="v7.4.4,build2662,240514 (GA.M)", mgmt_ifname="mgmt1",
    )
    d.serial = _serial(d.rng("sn"), "FG180FTK2", 7)
    # The table lists a sample of tunnels; the overlay interface carries the whole fleet.
    fleet_in = sum(t[2] for t in tunnels) / max(len(tunnels), 1) * 3000
    fleet_out = sum(t[3] for t in tunnels) / max(len(tunnels), 1) * 3000
    d.interfaces = [
        Iface(1, "mgmt1", "OOB management", in_bps=80e3, out_bps=90e3),
        Iface(2, "port17", "", speed_mbps=25000),
        Iface(3, "port18", "", speed_mbps=25000),
        Iface(4, "ha1", "FGCP heartbeat", speed_mbps=1000, in_bps=300e3, out_bps=300e3),
        *[Iface(4 + n, f"port{18 + n}", admin_up=False, oper_up=False, speed_mbps=25000) for n in range(1, 5)],
        Iface(9, overlay, f"ADVPN hub: {overlay} overlay from ~3,000 stores", TUNNEL, speed_mbps=25000,
              in_bps=fleet_in, out_bps=fleet_out),
    ]
    tun_base = "1.3.6.1.4.1.12356.101.12.2.2.1"
    for n, (name, gw, bps_in, bps_out) in enumerate(tunnels, start=1):
        d.oids[f"{tun_base}.2.{n}"] = _s(name)
        d.oids[f"{tun_base}.3.{n}"] = _s(f"{overlay}_p2")
        d.oids[f"{tun_base}.4.{n}"] = ("64", gw)
        d.oids[f"{tun_base}.18.{n}"] = d.counter(bps_in / 8, salt=f"tun-in-{n}")
        d.oids[f"{tun_base}.19.{n}"] = d.counter(bps_out / 8, salt=f"tun-out-{n}")
        d.oids[f"{tun_base}.20.{n}"] = _i(2)
    _fortigate_system(d, cpu=23, mem=41, sessions=310_000, cores=16, ha_state=ha_state)
    return _finish(d, "fortinet")


# F5 virtual servers: (name, pool, members, avg Mbps in, avg Mbps out, cur conns)
F5_APPS = [
    ("vs_xcenter_443", "pool_xcenter", 4, 46, 21, 3400),  # Xstore Office: store transaction poll
    ("vs_xadmin_443", "pool_xadmin", 2, 3, 9, 140),
    ("vs_oms_api_443", "pool_oms_api", 4, 38, 52, 2100),
    ("vs_rms_443", "pool_rms", 3, 6, 22, 380),  # Oracle Retail Merchandising
    ("vs_edi_as2_443", "pool_edi_as2", 2, 4, 2, 60),
    ("vs_adfs_443", "pool_adfs", 2, 2, 5, 520),
    ("vs_citrix_storefront_443", "pool_citrix", 3, 9, 34, 610),
    ("vs_sftp_vendor_22", "pool_sftp_vendor", 2, 7, 1, 25),
]


def _f5(host, ip, region, loc, active: bool) -> Device:
    d = Device(
        hostname=host, ip=ip, profile="f5-big-ip", sys_object_id="1.3.6.1.4.1.3375.2.1.3.4.123",
        sys_descr="BIG-IP i5800 : Linux 3.10.0-1160.80.1.el7.x86_64 : BIG-IP software release 17.1.1.3, build 0.0.5",
        location=loc, category="corp_datacenter", region=region, model="i5800",
        sw_version="17.1.1.3", mgmt_ifname="mgmt",
    )
    d.serial = f"f5-{d.rng('sn').randrange(16**4):04x}-{d.rng('sn2').randrange(16**4):04x}"
    k = 1.0 if active else 0.0
    vs_in = sum(a[3] for a in F5_APPS) * 1e6 * k
    vs_out = sum(a[4] for a in F5_APPS) * 1e6 * k
    d.interfaces = [
        Iface(1, "1.1", "", speed_mbps=10000, in_bps=vs_in * 0.55 + 20e3, out_bps=vs_out * 0.55 + 20e3),
        Iface(2, "1.2", "", speed_mbps=10000, in_bps=vs_in * 0.45 + 20e3, out_bps=vs_out * 0.45 + 20e3),
        Iface(3, "1.3", admin_up=False, oper_up=False, speed_mbps=10000),
        Iface(4, "1.4", admin_up=False, oper_up=False, speed_mbps=10000),
        Iface(5, "mgmt", "OOB management", in_bps=70e3, out_bps=60e3),
    ]
    s = "1.3.6.1.4.1.3375.2.1"
    ltm = "1.3.6.1.4.1.3375.2.2"
    d.oids.update(
        {
            f"{s}.4.1.0": _s("BIG-IP"),
            f"{s}.4.2.0": _s(d.sw_version),
            f"{s}.3.3.1.0": _s("C119"),
            f"{s}.3.3.3.0": _s(d.serial),
            f"{s}.6.1.0": _s("Linux"),
            f"{s}.6.3.0": _s("3.10.0-1160.80.1.el7.x86_64"),
            # F5 memory is Integer64 (Counter64 on the wire); the profile forces gauge.
            f"{s}.1.2.1.44.0": ("70", str(64 * 2**30)),
            f"{s}.1.2.1.45.0": d.gauge(23 * 2**30, 2 * 2**30, 2**28, tag="70"),
            f"{s}.1.2.21.28.0": ("70", str(48 * 2**30)),
            f"{s}.1.2.21.29.0": d.gauge(19 * 2**30, 2 * 2**30, 2**28, tag="70"),
            f"{s}.1.2.20.44.0": ("70", str(16 * 2**30)),
            f"{s}.1.2.20.45.0": d.gauge(6 * 2**30, 2**29, 2**27, tag="70"),
            f"{s}.1.2.20.46.0": ("70", str(8 * 2**30)),
            f"{s}.1.2.20.47.0": ("70", "0"),
            f"{s}.1.2.12.6.0": d.counter(sum(a[5] for a in F5_APPS) * k / 30 + 0.01, salt="tcp-acc"),
            f"{ltm}.10.1.1.0": _i(len(F5_APPS)),
            f"{ltm}.5.1.1.0": _i(len(F5_APPS)),
            f"{ltm}.5.3.1.0": _i(sum(a[2] for a in F5_APPS)),
            f"{ltm}.4.1.1.0": _i(sum(a[2] for a in F5_APPS)),
        }
    )
    mem_i = 0
    for n, (vs, pool, members, mb_in, mb_out, conns) in enumerate(F5_APPS, start=1):
        vs_idx = _str_index(f"/Common/{vs}")
        pool_idx = _str_index(f"/Common/{pool}")
        d.oids[f"{ltm}.10.1.2.1.1.{vs_idx}"] = _s(f"/Common/{vs}")
        d.oids[f"{ltm}.10.1.2.1.9.{vs_idx}"] = _i(1)
        d.oids[f"{ltm}.10.1.2.1.10.{vs_idx}"] = _i(0)
        st = f"{ltm}.10.2.3.1"
        d.oids[f"{st}.1.{vs_idx}"] = _s(f"/Common/{vs}")
        d.oids[f"{st}.6.{vs_idx}"] = d.counter(mb_in * 1e6 * k / 8 / 900, salt=f"vs-pi-{n}")
        d.oids[f"{st}.7.{vs_idx}"] = d.counter(mb_in * 1e6 * k / 8, salt=f"vs-bi-{n}")
        d.oids[f"{st}.8.{vs_idx}"] = d.counter(mb_out * 1e6 * k / 8 / 1100, salt=f"vs-po-{n}")
        d.oids[f"{st}.9.{vs_idx}"] = d.counter(mb_out * 1e6 * k / 8, salt=f"vs-bo-{n}")
        d.oids[f"{st}.11.{vs_idx}"] = d.counter(conns * k / 25, salt=f"vs-tc-{n}")
        d.oids[f"{st}.12.{vs_idx}"] = d.gauge(conns * k, conns * k * 0.5, conns * k * 0.05)
        d.oids[f"{st}.27.{vs_idx}"] = d.counter(conns * k / 6, salt=f"vs-req-{n}")
        d.oids[f"{st}.34.{vs_idx}"] = d.gauge(conns * k / 25, conns * k / 50, 2)
        for col in (5, 35, 40, 41):
            d.oids[f"{st}.{col}.{vs_idx}"] = ("70", "0")
        vss = f"{ltm}.10.13.2.1"
        d.oids[f"{vss}.1.{vs_idx}"] = _s(f"/Common/{vs}")
        d.oids[f"{vss}.2.{vs_idx}"] = _i(1)  # green
        d.oids[f"{vss}.3.{vs_idx}"] = _i(1)  # enabled
        pt = f"{ltm}.5.1.2.1"
        d.oids[f"{pt}.1.{pool_idx}"] = _s(f"/Common/{pool}")
        d.oids[f"{pt}.8.{pool_idx}"] = _i(members)
        d.oids[f"{pt}.23.{pool_idx}"] = _i(members)
        ps = f"{ltm}.5.2.3.1"
        d.oids[f"{ps}.1.{pool_idx}"] = _s(f"/Common/{pool}")
        d.oids[f"{ps}.3.{pool_idx}"] = d.counter(mb_in * 1e6 * k / 8, salt=f"p-bi-{n}")
        d.oids[f"{ps}.5.{pool_idx}"] = d.counter(mb_out * 1e6 * k / 8, salt=f"p-bo-{n}")
        d.oids[f"{ps}.8.{pool_idx}"] = d.gauge(conns * k, conns * k * 0.5, conns * k * 0.05)
        d.oids[f"{ps}.18.{pool_idx}"] = _i(0)
        d.oids[f"{ps}.30.{pool_idx}"] = d.counter(conns * k / 6, salt=f"p-req-{n}")
        for m in range(1, members + 1):
            mem_i += 1
            node = f"/Common/{pool.replace('pool_', '')}-{m:02d}"
            mi = f"{pool_idx}.{_str_index(node)}.443"
            pm = f"{ltm}.5.3.2.1"
            d.oids[f"{pm}.1.{mi}"] = _s(f"/Common/{pool}")
            d.oids[f"{pm}.10.{mi}"] = _i(4)  # up
            d.oids[f"{pm}.19.{mi}"] = _s(node)
            na = f"{ltm}.4.1.2.1"
            ni = _str_index(node)
            d.oids[f"{na}.17.{ni}"] = _s(node)
            d.oids[f"{na}.6.{ni}"] = _i(4)
            d.oids[f"{na}.7.{ni}"] = _i(1)
    for c in range(8):
        h = f"{s}.7.5.2.1"
        idx = f"1.48.{c}"
        d.oids[f"{h}.3.{idx}"] = _i(c)
        d.oids[f"{h}.27.{idx}"] = d.gauge(16 * k + 3, 8 * k, 3, 0, 100)
        d.oids[f"{h}.11.{idx}"] = d.gauge(16 * k + 3, 8 * k, 3, 0, 100)
    d.tables["sysMultiHostCpuTable"] = 0
    return _finish(d, "f5")


def _str_index(text: str) -> str:
    """SNMP index for a string key: length, then one sub-identifier per byte."""
    return ".".join([str(len(text))] + [str(b) for b in text.encode()])


def _netapp(host, ip, region, loc, model, volumes, mirrors) -> Device:
    d = Device(
        hostname=host, ip=ip, profile="netapp", sys_object_id="1.3.6.1.4.1.789.2.5",
        sys_descr="NetApp Release 9.14.1P6: Tue Jul 02 12:00:00 UTC 2024", location=loc,
        category="corp_datacenter", region=region, model=model, sw_version="9.14.1P6", lldp=False,
    )
    d.serial = _serial(d.rng("sn"), "7213", 8)
    d.oids["1.3.6.1.4.1.789.1.1.9.0"] = _s(d.serial)
    d.oids["1.3.6.1.4.1.789.1.1.5.0"] = _s(model)
    df = "1.3.6.1.4.1.789.1.5.4.1"
    for n, (vol, tb, used_pct) in enumerate(volumes, start=1):
        total_kb = int(tb * 1024**3)
        d.oids[f"{df}.1.{n}"] = _i(n)
        d.oids[f"{df}.2.{n}"] = _s(f"/vol/{vol}/")
        d.oids[f"{df}.14.{n}"] = ("70", str(total_kb))
        d.oids[f"{df}.18.{n}"] = d.gauge(total_kb * (100 - used_pct) / 100, total_kb * 0.004, total_kb * 0.001, tag="70")
        d.oids[f"{df}.7.{n}"] = d.gauge(4_000_000 * tb, 0, 2000, tag="66")
        d.oids[f"{df}.8.{n}"] = d.gauge(28_000_000 * tb, 0, 2000, tag="66")
    sm = "1.3.6.1.4.1.789.1.9.20.1"
    for n, (rel, lag_s) in enumerate(mirrors, start=1):
        d.oids[f"{sm}.1.{n}"] = _i(n)
        d.oids[f"{sm}.2.{n}"] = _s(rel)
        d.oids[f"{sm}.5.{n}"] = _s("snapmirrored")
        d.oids[f"{sm}.6.{n}"] = d.gauge(lag_s * 100, lag_s * 40, lag_s * 10, tag="67")
        d.oids[f"{sm}.9.{n}"] = ("65", "0")
    ni = "1.3.6.1.4.1.789.1.22.1.2.1"
    for n, (port, mbps) in enumerate([("e0e", 1800), ("e0f", 1700), ("e0M", 1)], start=1):
        d.oids[f"{ni}.1.{n}"] = _i(n)
        d.oids[f"{ni}.2.{n}"] = _s(port)
        d.oids[f"{ni}.3.{n}"] = d.counter(mbps * 1e6 / 8, salt=f"netif-{n}")
    return _finish(d, "netapp")


def _esx(host, ip, region, loc, cpu_load) -> Device:
    d = Device(
        hostname=host, ip=ip, profile="vmware-esx", sys_object_id="1.3.6.1.4.1.6876.4.1",
        sys_descr="VMware ESXi 8.0.3 build-24022510 VMware, Inc. x86_64", location=loc,
        category="corp_datacenter", region=region, model="PowerEdge R760", sw_version="8.0.3",
        mgmt_ifname="vmk0",
    )
    d.serial = _serial(d.rng("sn"), "", 7, ALNUM)
    d.interfaces = [
        Iface(1, "vmnic0", "", speed_mbps=10000),
        Iface(2, "vmnic1", "", speed_mbps=10000),
        Iface(3, "vmnic2", admin_up=False, oper_up=False, speed_mbps=10000),
        Iface(4, "vmnic3", admin_up=False, oper_up=False, speed_mbps=10000),
        Iface(5, "vmk0", "Management Network", PROPVIRTUAL, speed_mbps=10000, in_bps=0.4e6, out_bps=0.3e6),
        Iface(6, "vmk1", "vMotion", PROPVIRTUAL, speed_mbps=10000, in_bps=12e6, out_bps=11e6),
    ]
    _hr_system(
        d, cpus=32, cpu_load=cpu_load,
        storage=[
            ("Real Memory", 2, 1024, 805_306_368, int(805_306_368 * 0.71)),  # 768 GiB
            ("/vmfs/volumes/ds-tier1-01", 4, 1024**2, 16_777_216, 11_200_000),
            ("/vmfs/volumes/ds-tier1-02", 4, 1024**2, 16_777_216, 10_100_000),
        ],
    )
    v = "1.3.6.1.4.1.6876.4.20.3.1"
    for n, sub in enumerate([2, 3, 4, 5, 9], start=1):  # chassis, PSU, fan, CPU, RAID controller
        d.oids[f"{v}.1.{n}"] = _i(n)
        d.oids[f"{v}.2.{n}"] = _i(sub)
        d.oids[f"{v}.3.{n}"] = _i(2)  # normal
    return _finish(d, "dell")


def _infoblox(host, ip, region, loc, model, sysoid, qps) -> Device:
    d = Device(
        hostname=host, ip=ip, profile="infoblox-ipam", sys_object_id=sysoid,
        sys_descr=f"Infoblox {model} NIOS 9.0.4-50212", location=loc,
        category="corp_datacenter", region=region, model=model, sw_version="9.0.4-50212",
        mgmt_ifname="LAN1",
    )
    d.serial = _serial(d.rng("sn"), "", 32, "0123456789abcdef")
    d.interfaces = [
        Iface(1, "LAN1", "", speed_mbps=1000),
        Iface(2, "HA", "grid HA", speed_mbps=1000, in_bps=200e3, out_bps=200e3),
        Iface(3, "MGMT", "OOB management", speed_mbps=1000, in_bps=60e3, out_bps=60e3),
    ]
    ib = "1.3.6.1.4.1.7779.3.1.1"
    d.oids.update(
        {
            f"{ib}.3.1.6.0": d.gauge(qps, qps * 0.6, qps * 0.05),  # ibDnsQueryRate
            f"{ib}.4.1.4.0": d.gauge(1, 1, 1),  # ibDhcpDeferredQueueSize
            f"{ib}.2.1.4.0": _s(model),
            f"{ib}.2.1.6.0": _s(d.serial),
            f"{ib}.2.1.7.0": _s(d.sw_version),
        }
    )
    svc = f"{ib}.2.1.9.1"
    for n, (svc_id, descr) in enumerate(
        [(1, "DHCP Service is working"), (2, "DNS Service is working"), (3, "NTP Service is working")], start=1
    ):
        d.oids[f"{svc}.1.{svc_id}"] = _i(svc_id)
        d.oids[f"{svc}.2.{svc_id}"] = _i(1)  # working
        d.oids[f"{svc}.3.{svc_id}"] = _s(descr)
    zt = f"{ib}.3.1.1.1"
    for zone, share in [("knitwell.corp", 0.45), ("stores.knitwell.corp", 0.4), ("dc.knitwell.corp", 0.15)]:
        zi = _str_index(zone)
        d.oids[f"{zt}.1.{zi}"] = _s(zone)
        d.oids[f"{zt}.2.{zi}"] = d.counter(qps * share * 0.93, salt=f"z-ok-{zone}")
        d.oids[f"{zt}.3.{zi}"] = ("70", "0")
        d.oids[f"{zt}.4.{zi}"] = d.counter(qps * share * 0.01, salt=f"z-nxrr-{zone}")
        d.oids[f"{zt}.5.{zi}"] = d.counter(qps * share * 0.03, salt=f"z-nxd-{zone}")
        d.oids[f"{zt}.6.{zi}"] = d.counter(qps * share * 0.03, salt=f"z-rec-{zone}")
        d.oids[f"{zt}.7.{zi}"] = ("70", "0")
    _hr_system(d, cpus=4, cpu_load=17, storage=[("Physical memory", 2, 1024, 32_000_000, 15_500_000)])
    return _finish(d, "infoblox")


def _clearpass(host, ip, region, loc) -> Device:
    d = Device(
        hostname=host, ip=ip, profile="aruba-clearpass", sys_object_id="1.3.6.1.4.1.14823.1.6.1",
        sys_descr="Aruba ClearPass Policy Manager C3010 6.12.2", location=loc,
        category="corp_datacenter", region=region, model="C3010", sw_version="6.12.2",
        mgmt_ifname="mgmt",
    )
    d.serial = _serial(d.rng("sn"), "CP", 10, ALNUM)
    d.interfaces = [Iface(1, "mgmt", "", speed_mbps=1000), Iface(2, "data", "RADIUS / data port", speed_mbps=1000, in_bps=2.5e6, out_bps=1.9e6)]
    cp = "1.3.6.1.4.1.14823.1.6.1.1"
    d.oids.update(
        {
            f"{cp}.1.1.1.3.0": _s(d.sw_version),
            f"{cp}.1.1.1.16.0": _i(24),
            f"{cp}.1.1.1.4.1": _s(host),
            # UCD memory (KB): what the profile's memory.total / memory.free read.
            "1.3.6.1.4.1.2021.4.5.0": _i(67_108_864),
            "1.3.6.1.4.1.2021.4.6.0": d.gauge(31_000_000, 1_500_000, 300_000, tag="2"),
            # cppmSystemMemory*/DiskSpace* are Counter64 bytes the profile doesn't force to
            # gauge, so the agent would submit a flat 0 rate. Leave them out.
            f"{cp}.1.1.1.12.1": ("skip", ""),
            f"{cp}.1.1.1.13.1": ("skip", ""),
            f"{cp}.1.1.1.14.1": ("skip", ""),
            f"{cp}.1.1.1.15.1": ("skip", ""),
        }
    )
    rad = f"{cp}.2.2.1"
    # Associates' Zebra handhelds + corporate laptops authenticating 802.1X in stores.
    for n, (src, ok, fail) in enumerate(
        [("AD: knitwell.corp", 38.0, 0.6), ("Endpoints Repository (MAC auth)", 12.0, 0.2), ("Local User Repository", 0.4, 0.02)],
        start=1,
    ):
        d.oids[f"{rad}.2.{n}"] = _s(src)
        d.oids[f"{rad}.3.{n}"] = d.counter(ok, amp=0.6, bits=32, salt=f"rad-ok-{n}")
        d.oids[f"{rad}.4.{n}"] = d.counter(fail, amp=0.6, bits=32, salt=f"rad-fail-{n}")
        d.oids[f"{rad}.5.{n}"] = d.counter(ok + fail, amp=0.6, bits=32, salt=f"rad-all-{n}")
        d.oids[f"{rad}.6.{n}"] = d.gauge(38, 10, 4)
    d.tables["cppmSystemTable"] = 0
    return _finish(d, "aruba")


def _apc_pdu(host, ip, region, loc, amps) -> Device:
    d = Device(
        hostname=host, ip=ip, profile="apc-pdu", sys_object_id="1.3.6.1.4.1.318.1.3.4.6",
        sys_descr="", location=loc, category="corp_datacenter", region=region, model="AP8861",
        sw_version="v7.1.2", mgmt_ifname="eth0", lldp=False,
    )
    d.serial = _serial(d.rng("sn"), "ZA2", 9, ALNUM)
    d.sys_descr = (
        "APC Web/SNMP Management Card (MB:v4.5.4 PF:v7.1.2 PN:apc_hw21_aos_7.1.2.bin "
        f"AF1:v7.1.2 AN1:apc_hw21_rpdu2g_7.1.2.bin MN:AP8861 HR:02 SN: {d.serial} MD:06/02/2022)"
    )
    d.interfaces = [Iface(1, "eth0", "OOB management", speed_mbps=100, in_bps=3e3, out_bps=5e3)]
    r = "1.3.6.1.4.1.318.1.1.12"
    d.oids.update(
        {
            f"{r}.1.1.0": _s(host),
            f"{r}.1.2.0": _s("02"),
            f"{r}.1.3.0": _s(d.sw_version),
            f"{r}.1.5.0": _s("AP8861"),
            f"{r}.1.6.0": _s(d.serial),
            f"{r}.4.1.3.0": _i(1),  # allAvailablePowerSuppliesOK
        }
    )
    for ph in (1, 2, 3):
        d.oids[f"{r}.2.3.1.1.1.{ph}"] = _i(ph)
        d.oids[f"{r}.2.3.1.1.2.{ph}"] = d.gauge(amps * 10, 6, 3)  # tenths of amps
        d.oids[f"{r}.2.3.1.1.3.{ph}"] = _i(1)  # phaseLoadNormal
        d.oids[f"{r}.5.4.1.1.{ph}"] = _i(ph)
        d.oids[f"{r}.5.4.1.2.{ph}"] = _i(ph)
        d.oids[f"{r}.5.4.1.3.{ph}"] = _i(1)
    return _finish(d, "apc")


def _crac(host, ip, region, loc) -> Device:
    d = Device(
        hostname=host, ip=ip, profile="vertiv-liebert-ac", sys_object_id="1.3.6.1.4.1.476.1.42",
        sys_descr="Liebert DS 053 with IntelliSlot Unity card", location=loc,
        category="corp_datacenter", region=region, model="Liebert DS053", sw_version="8.4.6.0",
        mgmt_ifname="eth0", lldp=False,
    )
    d.serial = _serial(d.rng("sn"), "2204", 8)
    d.interfaces = [Iface(1, "eth0", "OOB management", speed_mbps=100, in_bps=2e3, out_bps=4e3)]
    g = "1.3.6.1.4.1.476.1.42.3.4"
    d.oids.update(
        {
            f"{g}.1.2.1.0": _i(72),
            f"{g}.1.2.2.0": _i(3),
            f"{g}.1.3.3.1.1.1": _i(1),
            f"{g}.1.3.3.1.3.1": d.gauge(29, 1, 0.4, tag="2"),  # return air C
            f"{g}.1.3.3.1.1.2": _i(2),
            f"{g}.1.3.3.1.3.2": d.gauge(18, 0, 0.3, tag="2"),  # supply air C
            f"{g}.2.2.3.1.1.1": _i(1),
            f"{g}.2.2.3.1.3.1": d.gauge(46, 2, 1, tag="2"),  # relative humidity
            "1.3.6.1.4.1.476.1.42.2.1.2.0": _s("Liebert DS053"),
            "1.3.6.1.4.1.476.1.42.2.1.4.0": _s(d.serial),
        }
    )
    # Run hours as totals (compressors 1-2, fan, humidifier, reheats 1-3).
    for col, hrs in ((1, 28400), (2, 21900), (3, 61200), (4, 3100), (7, 410), (8, 380), (9, 0)):
        d.oids[f"{g}.6.{col}.0"] = _g(hrs)
    return _finish(d, "vertiv")


def _dc1() -> List[Device]:
    site, region, net = "ftm-dc1", "east", "10.240.100"
    loc = "Fort Myers, FL; KnitWell campus data center (DC1); "
    asr01 = _asr(f"{site}-asr01", f"{net}.1", region, loc + "Row A Rack 01", "Lumen DIA 10G", 3356,
                 "DCI: Lumen E-Line 1G to CMH-DC2", "AWS Direct Connect 1G (us-east-1)", (2.2e9, 3.1e9))
    asr02 = _asr(f"{site}-asr02", f"{net}.2", region, loc + "Row A Rack 02", "AT&T DIA 10G", 7018,
                 "DCI: AT&T Switched Ethernet 1G to CMH-DC2", "AWS Direct Connect 1G (us-east-1, diverse)", (1.9e9, 1.2e9))
    _bgp(asr01, [("192.0.2.1", 3356, 0.8, 0.02), ("172.31.255.2", 65010, 0.05, 0.05),
                 ("169.254.10.1", 7224, 0.1, 0.02), ("10.240.100.2", 65001, 0.05, 0.05)])
    _bgp(asr02, [("192.0.2.5", 7018, 0.8, 0.02), ("172.31.255.6", 65010, 0.05, 0.05),
                 ("169.254.20.1", 7224, 0.1, 0.02), ("10.240.100.1", 65001, 0.05, 0.05)])
    pa01 = _palo(f"{site}-pa01", f"{net}.11", region, loc + "Row A Rack 03", "PA-5220", "PA-5200", 210_000, 640)
    pa02 = _palo(f"{site}-pa02", f"{net}.12", region, loc + "Row A Rack 04", "PA-5220", "PA-5200", 4_000, 0)
    hub_rows = _hub_tunnels("HUB1-INET", 64)
    hub01 = _fgt_hub(f"{site}-fgthub01", f"{net}.21", region, loc + "Row A Rack 03", "HUB1-INET", hub_rows, 1)
    hub02 = _fgt_hub(f"{site}-fgthub02", f"{net}.22", region, loc + "Row A Rack 04", "HUB1-LTE",
                     [(n.replace("INET", "LTE"), gw, i / 300, o / 300) for n, gw, i, o in hub_rows], 1)
    spines = [
        _nexus(f"{site}-spine0{n}", f"{net}.3{n}", site, region, "N9K-C9508", "1.3.6.1.4.1.9.1.1915", 0, 0,
               loc + f"Row B Rack 0{n}")
        for n in (1, 2)
    ]
    for sp in spines:
        sp.interfaces = [Iface(n, f"Ethernet1/{n}", speed_mbps=100000, admin_up=n <= 4, oper_up=n <= 4) for n in range(1, 9)] + [
            Iface(200, "mgmt0", "OOB management", in_bps=60e3, out_bps=80e3),
            Iface(201, "loopback0", "router-id", LOOPBACK, speed_mbps=8000, in_bps=0, out_bps=0),
        ]
    leaves = [
        _nexus(f"{site}-leaf0{n}", f"{net}.4{n}", site, region, "N9K-C9396PX", "1.3.6.1.4.1.9.1.1925", 16, 2,
               loc + f"Row B Rack 0{2 + n}")
        for n in (1, 2, 3, 4)
    ]
    for lf in leaves:
        _use(lf, "Ethernet2/5", "vPC peer-link member", 0.55e9, 0.5e9)
        _use(lf, "Ethernet2/6", "vPC peer-link member", 0.55e9, 0.5e9)
    f5s = [_f5(f"{site}-f5-0{n}", f"{net}.5{n}", region, loc + f"Row A Rack 0{2 + n}", n == 1) for n in (1, 2)]
    aff = _netapp(
        f"{site}-aff01", f"{net}.61", region, loc + "Row C Rack 01", "AFF-A400",
        volumes=[("vol_vmware_ds01", 40, 71), ("vol_vmware_ds02", 40, 64), ("vol_xcenter_db", 12, 58),
                 ("vol_oracle_rms", 18, 66), ("vol_sql_bi", 24, 77), ("vol_home_dirs", 30, 52), ("vol_edi_archive", 8, 81)],
        mirrors=[("ftm-dc1-aff01:vol_xcenter_db -> cmh-dc2-aff01:vol_xcenter_db_dr", 420),
                 ("ftm-dc1-aff01:vol_oracle_rms -> cmh-dc2-aff01:vol_oracle_rms_dr", 780),
                 ("ftm-dc1-aff01:vol_vmware_ds01 -> cmh-dc2-aff01:vol_vmware_ds01_dr", 1500)],
    )
    esx = [_esx(f"{site}-esx0{n}", f"{net}.7{n}", region, loc + "Row C Rack 0" + str(1 + n), 34 + 4 * n) for n in (1, 2, 3, 4)]
    ib = _infoblox(f"{site}-ib01", f"{net}.81", region, loc + "Row A Rack 05", "IB-1425", "1.3.6.1.4.1.7779.1.1504", 2600)
    cppm = _clearpass(f"{site}-cppm01", f"{net}.82", region, loc + "Row A Rack 05")
    ups = []
    for n, side in ((1, "a"), (2, "b")):
        u = Device(
            hostname=f"{site}-ups-{side}", ip=f"{net}.9{n}", profile="apc_ups",
            sys_object_id="1.3.6.1.4.1.318.1.3.27", sys_descr="", location=loc + f"Electrical room, UPS-{side.upper()}",
            category="corp_datacenter", region=region, model="SY100K100F", sw_version="UPS 6.8.2",
            mgmt_ifname="eth0", traffic_amp=0.1, peak_utc=DC_PEAK_UTC,
        )
        u.serial = _serial(u.rng("sn"), "PD2", 9, ALNUM)
        u.sys_descr = (
            "APC Web/SNMP Management Card (MB:v4.5.4 PF:v6.8.2 PN:apc_hw05_aos_6.8.2.bin "
            f"AF1:v6.8.2 AN1:apc_hw05_sy_6.8.2.bin MN:SY100K100F HR:05 SN: {u.serial} MD:09/18/2020)"
        )
        u.interfaces = [Iface(1, "eth0", "OOB management", speed_mbps=100, in_bps=3e3, out_bps=5e3)]
        _apc_ups(u, load=41, runtime_min=11, model="Symmetra PX 100kW", watts_base=41000)
        u.lldp = False
        ups.append(_finish(u, "apc"))
    pdus = [_apc_pdu(f"{site}-pdu-c12{s}", f"{net}.10{n}", region, loc + f"Row C Rack 12, feed {s.upper()}", 7.4)
            for n, s in ((1, "a"), (2, "b"))]
    crac = _crac(f"{site}-crac01", f"{net}.110", region, loc + "Row C, CRAC-1")

    _link(asr01, "TenGigabitEthernet0/0/1", pa01, "ethernet1/1", "to ftm-dc1-pa01 ethernet1/1 (outside)", 2.9e9, 2.0e9)
    _link(asr02, "TenGigabitEthernet0/0/1", pa02, "ethernet1/1", "to ftm-dc1-pa02 ethernet1/1 (outside, HA standby)", 30e3, 30e3)
    _link(pa01, "ethernet1/4", pa02, "ethernet1/4")
    for pa, hub, lf_a, lf_b, k in ((pa01, hub01, leaves[2], leaves[3], 1.0), (pa02, hub02, leaves[3], leaves[2], 0.01)):
        _link(pa, "ethernet1/5", hub, "port17", "DMZ: SD-WAN hub underlay", 2.8e9 * k + 1e5, 1.4e9 * k + 1e5)
        _link(pa, "ethernet1/2", lf_a, "Ethernet1/1", "inside: corp + server zones", 0.9e9 * k + 1e5, 1.3e9 * k + 1e5)
        _link(pa, "ethernet1/3", lf_b, "Ethernet1/2", "PCI CDE zone (payment, Xcenter)", 0.2e9 * k + 1e5, 0.15e9 * k + 1e5)
    _link(leaves[2], "Ethernet1/5", hub01, "port18", "to ftm-dc1-fgthub01 port18 (overlay LAN)", 1.4e9, 2.8e9)
    _link(leaves[3], "Ethernet1/5", hub02, "port18", "to ftm-dc1-fgthub02 port18 (overlay LAN)", 4e6, 6e6)
    for f5, a, b in ((f5s[0], leaves[2], leaves[3]), (f5s[1], leaves[3], leaves[2])):
        _link(a, "Ethernet1/3", f5, "1.1", f"to {f5.hostname} 1.1")
        _link(b, "Ethernet1/4", f5, "1.2", f"to {f5.hostname} 1.2")
    for n, host in enumerate(esx, start=1):
        _link(leaves[0], f"Ethernet1/{n}", host, "vmnic0", f"to {host.hostname} vmnic0", 1.1e9, 1.4e9)
        _link(leaves[1], f"Ethernet1/{n}", host, "vmnic1", f"to {host.hostname} vmnic1", 0.9e9, 1.2e9)
    _use(leaves[0], "Ethernet1/5", "to ftm-dc1-aff01 e0e (NFS/iSCSI)", 1.4e9, 1.9e9)
    _use(leaves[1], "Ethernet1/5", "to ftm-dc1-aff01 e0f (NFS/iSCSI)", 1.3e9, 1.8e9)
    _link(leaves[0], "Ethernet1/6", ib, "LAN1", "to ftm-dc1-ib01 LAN1", 1.6e6, 1.9e6)
    _link(leaves[1], "Ethernet1/6", cppm, "mgmt", "to ftm-dc1-cppm01 mgmt", 0.3e6, 0.2e6)
    for n, lf in enumerate(leaves, start=1):
        _link(lf, "Ethernet2/1", spines[0], f"Ethernet1/{n}", f"to ftm-dc1-spine01 Ethernet1/{n}", 3.4e9, 3.1e9)
        _link(lf, "Ethernet2/2", spines[1], f"Ethernet1/{n}", f"to ftm-dc1-spine02 Ethernet1/{n}", 3.2e9, 2.9e9)
    _link(leaves[0], "Ethernet2/5", leaves[1], "Ethernet2/5")
    _link(leaves[0], "Ethernet2/6", leaves[1], "Ethernet2/6")
    _link(leaves[2], "Ethernet2/5", leaves[3], "Ethernet2/5")
    _link(leaves[2], "Ethernet2/6", leaves[3], "Ethernet2/6")
    return [asr01, asr02, pa01, pa02, hub01, hub02, *spines, *leaves, *f5s, aff, *esx, ib, cppm, *ups, *pdus, crac]


def _dc2() -> List[Device]:
    site, region, net = "cmh-dc2", "central", "10.240.200"
    loc = "Columbus, OH; colocation cage C214 (DR, DC2); "
    asr = _asr(f"{site}-asr01", f"{net}.1", region, loc + "Rack 01", "Lumen DIA 1G", 3356,
               "DCI: Lumen E-Line 1G to FTM-DC1", "AWS Direct Connect 1G (us-east-2)", (140e6, 90e6))
    asr.iface("TenGigabitEthernet0/0/0").speed_mbps = 1000
    _bgp(asr, [("192.0.2.9", 3356, 0.8, 0.02), ("172.31.255.1", 65001, 0.05, 0.05), ("169.254.30.1", 7224, 0.1, 0.02)])
    pa01 = _palo(f"{site}-pa01", f"{net}.11", region, loc + "Rack 02", "PA-3220", "PA-3200", 18_000, 35)
    pa02 = _palo(f"{site}-pa02", f"{net}.12", region, loc + "Rack 02", "PA-3220", "PA-3200", 600, 0)
    rows = _hub_tunnels("HUB2-INET", 64, gw_prefix="203.0.113", dr=True)
    hub = _fgt_hub(f"{site}-fgthub01", f"{net}.21", region, loc + "Rack 02", "HUB2-INET", rows, 3)
    cores = [
        _nexus(f"{site}-core0{n}", f"{net}.3{n}", site, region, "N9K-C9396PX", "1.3.6.1.4.1.9.1.1925", 16, 0,
               loc + f"Rack 0{2 + n}")
        for n in (1, 2)
    ]
    f5 = _f5(f"{site}-f5-01", f"{net}.51", region, loc + "Rack 03", False)
    aff = _netapp(
        f"{site}-aff01", f"{net}.61", region, loc + "Rack 04", "AFF-A250",
        volumes=[("vol_xcenter_db_dr", 12, 58), ("vol_oracle_rms_dr", 18, 66), ("vol_vmware_ds01_dr", 40, 71), ("vol_backup_vault", 60, 62)],
        mirrors=[],
    )
    esx = [_esx(f"{site}-esx0{n}", f"{net}.7{n}", region, loc + "Rack 04", 9 + 3 * n) for n in (1, 2)]
    ib = _infoblox(f"{site}-ib01", f"{net}.81", region, loc + "Rack 02", "IB-1415", "1.3.6.1.4.1.7779.1.1503", 380)
    pdus = [_apc_pdu(f"{site}-pdu-r07{s}", f"{net}.10{n}", region, loc + f"Rack 07, feed {s.upper()}", 4.1)
            for n, s in ((1, "a"), (2, "b"))]

    _link(asr, "TenGigabitEthernet0/0/1", pa01, "ethernet1/1", "to cmh-dc2-pa01 ethernet1/1 (outside)", 120e6, 80e6)
    _link(pa01, "ethernet1/4", pa02, "ethernet1/4")
    _link(pa01, "ethernet1/5", hub, "port17", "DMZ: SD-WAN hub underlay (DR)", 40e6, 30e6)
    _link(pa01, "ethernet1/2", cores[0], "Ethernet1/5", "inside: DR server zones", 90e6, 140e6)
    _link(pa02, "ethernet1/2", cores[1], "Ethernet1/5", "inside: DR server zones (HA standby)", 50e3, 50e3)
    _link(cores[0], "Ethernet1/6", hub, "port18", "to cmh-dc2-fgthub01 port18 (overlay LAN)", 30e6, 45e6)
    _link(cores[0], "Ethernet1/7", f5, "1.1", "to cmh-dc2-f5-01 1.1")
    _link(cores[1], "Ethernet1/7", f5, "1.2", "to cmh-dc2-f5-01 1.2")
    for n, host in enumerate(esx, start=1):
        _link(cores[0], f"Ethernet1/{n}", host, "vmnic0", f"to {host.hostname} vmnic0", 120e6, 160e6)
        _link(cores[1], f"Ethernet1/{n}", host, "vmnic1", f"to {host.hostname} vmnic1", 100e6, 140e6)
    _use(cores[0], "Ethernet1/3", "to cmh-dc2-aff01 e0e (SnapMirror target)", 210e6, 40e6)
    _use(cores[1], "Ethernet1/3", "to cmh-dc2-aff01 e0f (SnapMirror target)", 190e6, 35e6)
    _link(cores[0], "Ethernet1/4", ib, "LAN1", "to cmh-dc2-ib01 LAN1", 0.3e6, 0.4e6)
    for c in cores:
        _use(c, "Ethernet2/5", "vPC peer-link member", 60e6, 55e6)
        _use(c, "Ethernet2/6", "vPC peer-link member", 60e6, 55e6)
    _link(cores[0], "Ethernet2/5", cores[1], "Ethernet2/5")
    _link(cores[0], "Ethernet2/6", cores[1], "Ethernet2/6")
    return [asr, pa01, pa02, hub, *cores, f5, aff, *esx, ib, *pdus]


def _hub_tunnels(overlay: str, n_total: int, gw_prefix: str = "198.51.100", dr: bool = False):
    """Hub-side dial-up instances: the sample stores first, then more of the fleet."""
    rows = []
    for code, num in [(s[1], s[2]) for s in STORES]:
        rows.append((code, num))
    rng = random.Random(overlay)
    codes = [s[1] for s in STORES]
    while len(rows) < n_total:
        cand = (rng.choice(codes), f"{rng.randint(1, 2999):04d}")
        if cand not in rows:
            rows.append(cand)
    out = []
    for n, (code, num) in enumerate(rows):
        scale = 0.02 if dr else 1.0
        # Store -> hub (POS, Xcenter polls, OMS) and hub -> store (RMS, Citrix, updates).
        bps_in = rng.uniform(0.35e6, 0.6e6) * scale
        bps_out = rng.uniform(0.7e6, 1.2e6) * scale
        out.append((f"{overlay}_{code}{num}", f"{gw_prefix}.{100 + n % 150}", bps_in, bps_out))
    return out


def _link(a: Device, a_if: str, b: Device, b_if: str, alias: str = "", in_bps=None, out_bps=None):
    """Cable a:a_if to b:b_if. Traffic given is from a's point of view; b mirrors it."""
    ia, ib = a.iface(a_if), b.iface(b_if)
    for i in (ia, ib):
        i.admin_up = i.oper_up = True
    if alias:
        ia.alias = alias
    if not ib.alias:
        ib.alias = f"to {a.hostname} {a_if}"
    if in_bps is not None:
        ia.in_bps, ia.out_bps = in_bps, out_bps
    if ib.in_bps is None and ia.in_bps is not None:
        ib.in_bps, ib.out_bps = ia.out_bps, ia.in_bps
    if ia.in_bps is None and ib.in_bps is not None:
        ia.in_bps, ia.out_bps = ib.out_bps, ib.in_bps
    a.neighbors.append((a_if, b, b_if))
    b.neighbors.append((b_if, a, a_if))


def build_estate() -> List[Device]:
    devices: List[Device] = []
    for idx, store in enumerate(STORES):
        devices.extend(_store_devices(idx, *store))
    devices.extend(_dc1())
    devices.extend(_dc2())
    return devices


def agent_tags(dev: Device) -> List[str]:
    # device_hostname is NDM's own key; set it on the instance so dashboards can split
    # snmp.* metrics per device without relying on backend enrichment.
    tags = [
        f"device_hostname:{dev.hostname.lower()}",
        f"region:{dev.region}",
        f"category:{dev.category}",
        "vertical:retail",
        "dd-demo-toolkit:true",
    ]
    if dev.brand:
        tags.insert(0, f"brand:{dev.brand}")
    tags.append("team:network-engineering" if dev.category == "store_network" else "team:infrastructure")
    return tags
