"""RK3576 OTG1 study on the reviewed standard-hole seed. Local geometry in mil."""

from dataclasses import replace
import json
import math

from .adapters.jlc_escape import MIL
from .escape_render import artwork
from .escape_standard import MilIndex, PAIR_GAP, scale, via
from .ir import PinAssignment
from .stage1_pinmux import load_pinout_table, validate_pinmux
from .stage2_fab_bom import presets_root
from .stage3_escape import Copper


USB_PAIRS = {
    "USB3_OTG1_SSRX": {"p": "USB3_OTG1_SSRXP", "n": "USB3_OTG1_SSRXN"},
    "USB3_OTG1_SSTX": {"p": "USB3_OTG1_SSTXP", "n": "USB3_OTG1_SSTXN"},
    "USB2_OTG1_D": {"p": "USB2_OTG1_DP", "n": "USB2_OTG1_DM"},
}
USB = {
    "M28": ("USB3_OTG1_SSRXP", "USB3_OTG1_SSRX_P"),
    "M29": ("USB3_OTG1_SSRXN", "USB3_OTG1_SSRX_N"),
    "N28": ("USB3_OTG1_SSTXP", "USB3_OTG1_SSTX_P"),
    "N29": ("USB3_OTG1_SSTXN", "USB3_OTG1_SSTX_N"),
    "2T4": ("USB2_OTG1_DP", "USB2_OTG1_D+"),
    "2T5": ("USB2_OTG1_DM", "USB2_OTG1_D-"),
    "2U8": ("USB2_OTG1_REXT", "$5N4663"),
}
SS_WIDTH = 4.08  # Trial only: keep the 5 mil differential minimum and report violations.


def variant(board, locked, reference_nets):
    raw = json.loads(locked.read_bytes())
    assignments = [PinAssignment.model_validate(a) for a in raw["assignments"]]
    unused = {p.ball for p in board.pads if not p.net}
    for ball, (name, reference) in USB.items():
        if ball not in unused or reference_nets[ball] != reference or name in board.ports:
            raise ValueError(f"Cannot assign {ball} to {name}")
        assignments.append(PinAssignment(ball=ball, net=name, function=name,
                           group="USB3_OTG1" if name.startswith("USB3") else "USB2",
                           tier="LS" if name.endswith("REXT") else "HS_DIFF"))
    pins = load_pinout_table(presets_root() / "chips/rk3576/pinout_v1.5.json")
    result = validate_pinmux("RK3576", pins, assignments)
    if not result.ok or set(result.unused_balls) != unused - USB.keys():
        raise ValueError(result.violations)
    return result


def reference_sites(board, example, names):
    """Match function and ball, then use actual U38 centres, including the north shoulder."""
    pads = {p.ball: p for p in board.pads}
    sites = {}
    for ball, net, ref in (
        ("1E10", "GND", "GND"), ("1U23", "CLK_32K_IN", "RTC_32K_IN"),
        ("A2", "LP4X_DQ11_B", "LP4X_DQB11"), ("B2", "LP4X_DQ10_B", "LP4X_DQB10"),
    ):
        p = pads[ball]
        if names[ball] != ref or p.net != net:
            raise ValueError(f"Reference mismatch: {ball}")
        v = min((c for c in example if c.drill and c.net == ref),
                key=lambda c: math.dist(c.points[0], p.xy))
        if math.dist(v.points[0], p.xy) > 70 * MIL:
            raise ValueError(f"No local reference via at {ball}")
        sites[net] = tuple(round(x/MIL, 6) for x in v.points[0])
    return sites


def line(net, width, *points, layer=1):
    return Copper(net, layer, points, width)


def superspeed(pads, *, legacy_guard=False):
    """Keep the gap between RX and TX clear unless reproducing the first trial."""
    tracks = []
    for row, x in (("M", 374), ("N", 330)):
        p, n = pads[row+"28"], pads[row+"29"]
        pitch = n[0]-p[0]
        spacing = pitch/2
        if p[1] != n[1] or spacing-SS_WIDTH < PAIR_GAP:
            raise ValueError("Unexpected USB pad pitch")
        # The N leg runs on the outside of both 45-degree bends. Finish both
        # legs at the same Y so the length check cannot benefit from staggered tips.
        delta = spacing * (math.sqrt(2)-1)
        for pos, ball in enumerate((row+"28", row+"29")):
            start = pads[ball]
            y = start[1] - (1-pos)*spacing
            path = [start] if pos else [start, (start[0]+spacing, y)]
            bend = x-15+pos*delta
            end = x+pos*spacing
            path.extend([(bend, y), (end, y-(end-bend)), (end, 30)])
            tracks.append(line(USB[ball][0], SS_WIDTH, *path))
    if legacy_guard:
        a, b = (357.4, 30), (357.4, 54.5)
        tracks.extend([via("GND", a, "stitch"), line("GND", 9, a, b), via("GND", b, "stitch")])
    return tracks


def companion(pads):
    """Use the two adjacent south channels. No USB data vias in the ground grid."""
    return [
        line("USB2_OTG0_VBUSDET", 4.08, pads["2P3"], (-101.566,-191.134),
             (-101.566,-286.134), (-97.431,-290.269), (-97.431,-388)),
        line("USB2_OTG1_DP", 4.08, pads["2T4"], (-63.976,-236.314), (-51,-249.29),
             (-51,-286), (-54.131,-289.131), (-54.131,-336), (-50,-340.131), (-50,-360)),
        line("USB2_OTG1_DM", 4.08, pads["2T5"], (-25.591,-243.109),
             (-25.591,-284.7), (-32.476,-291.585), (-32.476,-330), (-39,-336.524), (-39,-360)),
        line("USB2_OTG1_REXT", 4.08, pads["2U8"], (25.599,-268.699), (25.599,-285.10),
             (32.484,-291.985), (32.484,-347)),
        line("GND", 9, pads["2U3"], pads["2V3"], pads["2V4"]),
        line("GND", 9, pads["2U3"], pads["2U4"]),
        line("GND", 9, pads["2U4"], (-76.771,-268.699)),
        via("GND", (-76.771,-268.699), "ground"),
        line("GND", 9, pads["2V5"], pads["2U5"]),
        line("GND", 4.08, pads["2U5"], (-42.386,-251.904), (-42.386,-243),
             (-51.181,-234.205), (-51.181,-217.519), pads["2R5"]),
    ]


def north_and_clock(pads, sites):
    d, e, f = "LP4X_DQ10_B", "LP4X_DQ11_B", "LP4X_DMI0_B"
    clock, g = "CLK_32K_IN", "GND"
    q, r = sites[d], sites[e]
    a, b = sites[g], sites[clock]
    return [
        line(g, 9, pads["1E10"], (-55.6639,a[1]), a), via(g, a, "ground"),
        line(clock, 5.42, pads["1U23"], (236.224,-119.7939), b),
        via(clock, b, "transition"), line(clock, 5.42, b, (370,b[1]), layer=2),
        line("SDMMC0_DETN", 5.42, (206.984,-112.494), (206.984,-124.494),
             (224.984,-142.494), (370,-142.494), layer=2),
        line(d, 4.08, pads["B2"], (-292.321,313.971), (-292.321,330), (q[0],342.7843), q),
        via(d, q, "transition"), line(d, 4.08, q, (-370,q[1]), layer=2),
        # A 0.604 mil offset inside A2 avoids a tiny jog on the way to the exact donor site.
        line(e, 5.42, (r[0],pads["A2"][1]), r), via(e, r, "transition"),
        line(e, 5.42, r, (-286.487,346.5), (-370,346.5), layer=2),
        line(f, 4.08, pads["B4"], (-249.011,313.971), (-249.011,344)),
        via(f, (-249.011,344), "transition"),
        line(f, 4.08, (-249.011,344), (-286.011,307), (-370,307), layer=2),
        line(g, 9, pads["A4"], (-225.011,337.971), (-225.011,344)),
        via(g, (-225.011,344), "ground"),
        line(g, 9, pads["A1"], (-323.146,324.796)), via(g, (-323.146,324.796), "ground"),
        via(g, (-283,375), "return"),
        via(g, (-326,383), "stitch"), line(g, 4.08, (-326,383), (-375,383), layer=2),
        via(g, (-375,383), "stitch"),
    ]


def reroute(seed, sites, *, legacy_guard=False):
    pads = {p.ball: tuple(round(x/MIL, 6) for x in p.xy) for p in seed.pads}
    extra = superspeed(pads, legacy_guard=legacy_guard) + companion(pads) + north_and_clock(pads, sites)
    original = [scale(c, 1/MIL) for c in artwork(seed)]
    for i, p in enumerate(seed.pads):
        if p.ball in USB:
            original[i] = replace(original[i], net=USB[p.ball][0])
    old = {(-52.856,206.976), (-257.186,343.796), (-326,361.796), (-375,361.796),
           (-284.53724,361.52), (-51.181,-268.699)}
    remove = set()
    # Keep the entire untouched mesh. Only release the seven horizontal bridges cut by USB.
    for i, c in enumerate(original[len(pads):]):
        if (c.net in {"USB2_OTG0_VBUSDET", "CLK_32K_IN", "LP4X_DQ11_B", "LP4X_DMI0_B"}
                or (c.net == "SDMMC0_DETN" and c.layer == 2)):
            remove.add(i)
        elif c.net == "GND":
            ends = {tuple(round(x, 6) for x in pt) for pt in c.points}
            if ends & old or (c.layer == 1 and c.points[0][0] < 42 and
                             any(abs(c.points[0][1]-y) < 1e-4 for y in (-255.904,-281.494))
                             and abs(c.points[0][1]-c.points[-1][1]) < 1e-4
                             and round(c.points[0][0], 3) in {-115.156,-63.976,-38.386,12.804}):
                remove.add(i)
    kept = [c for i,c in enumerate(original) if i-len(pads) not in remove]
    combined = MilIndex(kept+extra)
    conflicts = combined.clashes()
    if conflicts:
        raise ValueError([(combined.items[i], combined.items[j]) for i,j in conflicts[:5]])
    return remove, [scale(c,MIL) for c in extra]
