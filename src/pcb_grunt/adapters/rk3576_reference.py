"""Read-only local escape order from Baicai_RK3576_V5 / PCB5."""

import hashlib
import json
import re
import zipfile
from collections import Counter, defaultdict

from .jlc_escape import MIL

SHA256 = "27cb8de1da6f069742c07326df1fd58c6ba85360b349ee429858211416b6056c"
PCB5 = "06addf92cb624c4e9d752423a8cd1d0a"
SOC, RAM = "e425", "e407"
SECTIONS = {"W": 10.0, "N": 9.0, "E": 10.0}


def bus(net):
    if net.startswith("LP4X_"):
        return "LPDDR4X"
    if m := re.fullmatch(r"MIPI_DPHY_(CSI[13])_RX_(?:D[0-3]|CLK)[PN]", net):
        return m[1]
    if m := re.fullmatch(r"(ETH[01]_[TR]X)(?:D[0-3]|CTL|CLK)_M0", net):
        return m[1]
    return None


def reference_name(net):
    """Translate naming conventions only. The reference ball must also match."""
    if net == "LP4X_RESET":
        return net
    if m := re.fullmatch(r"LP4X_(DQ|DMI|A|CSN|CKE)(\d+)_([AB])", net):
        name, bit, ch = m.groups()
        return "LP4X_" + {"A": "SA", "CSN": "CS", "DMI": "DM"}.get(name, name) + ch + bit
    if m := re.fullmatch(r"LP4X_(CLK|DQS)(\d?)([PN])_([AB])", net):
        name, bit, leg, ch = m.groups()
        return f"LP4X_{name}{ch}{bit}_{leg}"
    if net.startswith("ETH") and bus(net):
        return net.removesuffix("_M0").replace("ETH", "GMAC")
    if m := re.fullmatch(r"MIPI_DPHY_CSI1_RX_(D[0-3]|CLK)([PN])", net):
        return f"MIPI_CSI_{m[1]}_{m[2]}"
    return None


def records(path, *, footprint=False):
    with zipfile.ZipFile(path) as z:
        member, = [n for n in z.namelist() if n.endswith(".epru")]
        active = pads = False
        with z.open(member) as stream:
            for row in stream:
                head, _, body = row.partition(b"||")
                if b"DOCHEAD" in head:
                    if active and not footprint:
                        return
                    doc = json.loads(body.rstrip(b"|\r\n"))
                    active = doc["docType"] == "PCB" and doc["uuid"] == PCB5
                    pads = footprint and doc["uuid"] == f"{PCB5}_{SOC}"
                if pads and b'"PAD"' in head:
                    h = json.loads(head)
                    if h["type"] == "PAD":
                        yield "SOC_PAD", h["id"], json.loads(body.rstrip(b"|\r\n"))
                if active and body.startswith(b"{"):
                    h = json.loads(head)
                    if h["type"] in ("COMPONENT", "PAD_NET", "VIA", "LINE", "META"):
                        yield h["type"], h["id"], json.loads(body.rstrip(b"|\r\n"))


def pdn_artwork(path):
    """Read actual U38 pad dimensions and top-layer copper before cropping."""
    from ..stage3_escape import Copper

    with path.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != SHA256:
            raise ValueError("Unexpected PCB5 reference")
    pads, nets, traces, holes = {}, {}, [], []
    soc = None
    for kind, key, d in records(path, footprint=True):
        if kind == "SOC_PAD":
            pads[key] = d
        elif kind == "COMPONENT" and key == SOC:
            soc = d
        elif kind == "PAD_NET":
            _, ref, ball, pad_id = json.loads(key)
            if ref == SOC:
                nets[pad_id] = (ball, d["padNet"])
        elif kind == "LINE" and d["layerId"] == 1:
            traces.append(d)
        elif kind == "VIA":
            holes.append(d)
    if not soc or soc["angle"] != 180 or len(pads) != 698 or pads.keys() != nets.keys():
        raise ValueError("Expected PCB5 U38 pad mapping")

    def local(d, prefix):
        return tuple((soc[k.lower()] - d[prefix+k])*MIL for k in "XY")

    items = []
    for key, p in pads.items():
        ball, net = nets[key]
        if p["num"] != ball or p["defaultPad"]["width"] != p["defaultPad"]["height"]:
            raise ValueError(f"Unexpected U38 pad {ball}")
        pt = (p["centerX"]*MIL, p["centerY"]*MIL)
        items.append(Copper(net, 1, (pt,), p["defaultPad"]["width"]*MIL, role="pad"))
    for d in traces:
        items.append(Copper(d["netName"], 1, (local(d, "start"), local(d, "end")), d["width"]*MIL))
    for d in holes:
        items.append(Copper(d["netName"], 0, (local(d, "center"),), d["viaDiameter"]*MIL, d["holeDiameter"]*MIL))
    return items, dict(nets.values())


def section(line, center, side):
    """One half-open intersection, excluding the far side of a returning bus."""
    def uv(prefix):
        x, y = [(c-line[prefix+axis])*MIL for axis, c in zip("XY", center)]
        return {"W": (-x, y), "E": (x, y), "N": (y, x)}[side]
    (a, b), (x, y) = uv("start"), uv("end")
    u = SECTIONS[side]
    if min(a, x) <= u < max(a, x):
        v = b + (y-b)*(u-a)/(x-a)
        if abs(v) < 11:
            return round(v, 5)
    return None


def extract(path, bench):
    with path.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != SHA256:
            raise ValueError("Expected the reviewed RK3576_public_copy PCB5 reference")
    components, lines, balls, holes = {}, defaultdict(list), defaultdict(dict), Counter()
    for kind, key, d in records(path):
        if kind == "COMPONENT":
            components[key] = d
        elif kind == "PAD_NET":
            _, ref, ball, _ = json.loads(key)
            balls[ref][ball] = d["padNet"]
        elif kind == "LINE":
            lines[d["netName"]].append(d)
        elif kind == "VIA":
            holes[d["netName"]] += 1
    soc = components[SOC]
    center = soc["x"], soc["y"]
    if soc["angle"] != 180 or len(balls[SOC]) != 698 or len(balls[RAM]) != 200:
        raise ValueError("Unexpected PCB5 placement")
    targets, excluded = {}, {}
    destinations = {"LPDDR4X": (RAM, "U40"), "CSI1": ("e45469", "U14"),
                    "ETH0": ("e420", "U23"), "ETH1": ("e421", "U29")}
    for p in bench.pads:
        group = bus(p.net)
        if not group:
            continue
        name = balls[SOC][p.ball]
        side = bench.ports[p.net]
        if not name or reference_name(p.net) != name:
            excluded[p.net] = dict(ball=p.ball, reference=name, reason="unconnected or different function")
            continue
        ref, designator = destinations[group.split("_")[0]]
        pins = [k for k, n in balls[ref].items() if n == name]
        cuts = [(d["layerId"], v) for d in lines[name] if (v := section(d, center, side)) is not None]
        if len(cuts) != 1 or len(pins) != 1:
            excluded[p.net] = dict(ball=p.ball, reference=name, reason="ambiguous cut or destination")
            continue
        layer, lane = cuts[0]
        targets[p.net] = dict(ball=p.ball, reference=name, to=f"{designator}.{pins[0]}",
                              layer=layer, lane_mm=lane, vias_on_reference_net=holes[name])
    ram = components[RAM]
    return dict(sha256=SHA256, pcb=PCB5, via_count=holes.total(), sections_mm=SECTIONS,
                u40_from_u38_mm=[round((c-ram[k])*MIL, 5) for k, c in zip("xy", center)],
                u40_relative_deg=(ram["angle"]-soc["angle"]) % 360, targets=targets, excluded=excluded)
