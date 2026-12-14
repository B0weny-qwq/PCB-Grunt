"""U1 outward power and shared ground escapes with explicit same-ball via-in-pad."""

import argparse
from collections import Counter, defaultdict
from copy import copy
from dataclasses import replace
from hashlib import sha256
import json
from math import dist
from pathlib import Path
import zipfile

from ortools.sat.python import cp_model

from pcb_grunt.adapters.jlc_escape import Bench, MIL
from pcb_grunt.adapters.rk3576_reference import bus, extract
from pcb_grunt.escape_otg1 import USB
from pcb_grunt.escape_audit import audit_archive, contacts, physical_exits, reachable
from pcb_grunt.escape_ground import components
from pcb_grunt.escape_order import inversions, projected_crossings
from pcb_grunt.escape_render import artwork
from pcb_grunt.escape_standard import EDGE, HOLE_GAP, MilIndex, REVIEW, links, scale, select, via
from pcb_grunt.stage3_escape import Choice, Copper, frame, world
from rk3576_ground_mesh import Network, distances, point
from rk3576_ground_share import bank, holes, mil
from rk3576_jlc_rules import review
from rk3576_otg1 import write_archive
from rk3576_power_quadrants import ROOT, direction, replace_row, supplies
from rk3576_via_profile import OUTER


SOURCE = ROOT / "ProPrj_RK3576_Via157_Review_2026-12-14.epro2"
SOURCE_HASH = "7aa84d1582171590635ad112a5e54bb2a57302226fd9802165384e90ac185944"
GAP = 6.9291
REFERENCE = Path("D:/Hardware/ProPrj_RK3576_public_copy_2026-12-14.epro2")
FINAL = ROOT / "ProPrj_RK3576_QuadrantVIP_Review_2026-12-14.epro2"


def hole(net, xy):
    return via(net, xy, "escape", outer=OUTER)


def owner(a, b):
    """Only exempt a hole centered inside its own assigned pad, never a near miss."""
    if b.drill:
        a, b = b, a
    return (a.drill and b.role == "pad" and a.net and a.net == b.net
            and dist(a.points[0], b.points[0]) <= b.width/2)


def conflicts(idx, fixed=None, *, hole_gap=HOLE_GAP):
    other = fixed if fixed is not None else idx
    return [(i, j) for i, j in idx.clashes(fixed, hole_smd=GAP, hole_gap=hole_gap)
            if not owner(idx.items[i], other.items[j])]


def local(board):
    return [replace(scale(c, 1/MIL), points=tuple(map(mil, c.points))) for c in artwork(board)]


def trial(board, remove, new):
    result = copy(board)
    kept = [(h, b) for h, b in board.pcb if h["type"] not in ("LINE", "VIA") or b["netName"] not in remove]
    result.pcb = kept + [({"type": k}, b) for k, b in board.copper_records([scale(c, MIL) for c in new])]
    return result


def ddr(board):
    # Keep the four west-facing CA exits and widths. Move the parallel part to
    # L6, opening the inter-row links at 1N2, 1P2 and 1R2 on L1.
    pads = {p.ball: p for p in board.pads}
    for ball, name, bend in (("1M5", "A4", -303), ("1N3", "CKE0", -303),
                             ("1R3", "A2", -282), ("1T4", "CSN1", -278)):
        p = pads[ball]
        if p.net != "LP4X_"+name+"_A":
            raise ValueError(ball)
        (tip, width), = [(mil(pts[-1]), round(w/MIL, 5)) for n, _, pts, w, _ in board.geometry()
                         if n == p.net and mil(pts[-1])[0] == -370]
        start = mil(p.xy)
        y = start[1]
        yield hole(p.net, start)
        yield Copper(p.net, 2, (start, (bend, y), (bend-abs(y-tip[1]), tip[1]), tip), width)


def perimeter(board):
    """Free the blocked ground corridors while preserving signal endpoints."""
    pads = {p.ball: p for p in board.pads}
    paths = {
        "1B3": (2,),
        "1AE2": (1, (-249.011, -294.289), (-249.011, -332), (-261.011, -344),
                  (-261.011, -370), (-249.011, -382)),
        "1D22": (2, (177.396, 212.596), (154, 235.992)),
        "1B21": (2, (188.984, 280), (170.984, 298)),
        "1A7": (2, (-141.726, 307), (-123.726, 325)),
        "1A12": (2, (-23.616, 307), (-41.616, 325)),
        "1D18": (2, (118.114, 236), (100.114, 254)),
        "1C15": (2, (29.254, 254.216)),
        "1E15": (2, (65.254, 206.976), (65.254, 260), (49.254, 276)),
        "1D13": (2, (19.004, 231.596), (19.004, 262), (8.004, 273)),
        "1T23": (2, (254.224, -52.874)),
        "1U23": (2, (264.1996, -123.4696)),
        "F28": (1, (299, 216.526), (305, 222.526), (353, 222.526), (359, 216.526)),
    }
    for ball, (layer, *path) in paths.items():
        p = pads[ball]
        segments = [(mil(pts[-1]), round(w/MIL, 5)) for n, l, pts, w, d in board.geometry()
                    if n == p.net and l]
        tip, width = segments[-1]
        start = mil(p.xy)
        if ball == "1B21":
            start = (start[0], start[1]+1)
        if ball == "1U23":
            start = (start[0], start[1]-1)
        if layer == 2:
            yield hole(p.net, start)
        yield Copper(p.net, layer, (start, *path, tip), width)
    # Widen the local gap for C1 rather than extending its stub past the bus.
    tracks_by_net = defaultdict(list)
    for c in local(board):
        if c.layer == 1 and c.role != "pad":
            tracks_by_net[c.net].append(c)
    for ball, offset, skew in (("B1", 9, 0), ("1A1", 9, 4), ("1B1", -2.5, 5), ("D1", -1.4, 0)):
        p = pads[ball]
        tracks = tracks_by_net[p.net]
        tip = tracks[-1].points[-1]
        y = tip[1]
        pts = [c.points[0] for c in tracks]
        pts.extend([(-308-skew, y), (-308-skew-abs(offset), y+offset), (-352+skew, y+offset),
                    (-352+skew-abs(offset), y), tip])
        yield Copper(p.net, 1, tuple(pts), tracks[-1].width)


def clock_paths(board, run, rise):
    pads = {p.ball: mil(p.xy) for p in board.pads}
    px, y = pads["1H22"]
    nx = pads["1H23"][0]+1
    pair = board.pairs["MIPI_DPHY_CSI3_RX_CLK"]
    for net, pts in (
        (pair["p"], ((px, y), (px+17, y-17), (px+run, y-17), (px+run+70, y+53), (370, y+53))),
        (pair["n"], ((nx, y), (nx, y+rise), (nx+65-rise, y+65), (370, y+65))),
    ):
        yield hole(net, pts[0])
        yield Copper(net, 2, tuple(map(point, pts)), 5)


def pairs(board):
    # Only the pad-to-transition part changes. Keep exit pitch and polarity.
    pads = {p.ball: p for p in board.pads}
    for ball, start, path in (
        ("1F1", None, [(-286.802, 162), (-370, 162)]),
        ("1K1", [(-293.59, 81), (-322, 81)], [(-328, 81), (-331, 78), (-370, 78)]),
        ("N1", (-303.146, 62.956), [(-322.146, 43.956), (-331, 43.956), (-353.044, 66), (-370, 66)]),
        ("1U1", [(-289.962, -101), (-322, -101)], [(-328, -101), (-331, -98), (-370, -98)]),
        ("Y1", (-303.146, -83.614), [(-321.146, -65.614), (-329, -65.614), (-349.386, -86), (-370, -86)]),
        ("AK26", (238.194, -301.154), [(253.194, -316.154), (253.194, -338), (250, -341.194), (250, -388)]),
        ("AL26", (234.194, -325.304), [(208.194, -351.304), (208.194, -355.304),
                                     (238, -385.11), (238, -388)]),
        # PCB5 uses two vias in A3 and B3. Stagger them along the column so
        # that the 21.65 mil pitch still clears a 12 mil drill pair.
        ("A3", (-259.836, 326.796), [(-273.352, 313.28), (-341, 313.28), (-359.72, 332), (-370, 332)]),
        ("B3", (-260.836, 301.38), [(-346, 301.38), (-364.62, 320), (-370, 320)]),
        ("B4", (-236.9, 301.646), [(-269.846, 268.7), (-334.4, 268.7), (-353, 287.3),
                                   (-353, 295.3), (-364.7, 307), (-370, 307)]),
        ("1AD4", (-213.596, -259.844), [(-225, -271.248), (-225, -388)]),
        ("1AD5", None, [(-212.8, -283.678), (-212.8, -388)]),
        ("1AD6", (-164.346, -259.844), [(-188.3, -283.798), (-188.3, -285.5),
                                        (-158, -315.8), (-158, -388)]),
        ("1AC6", (-164.346, -235.84), [(-146, -254.186), (-146, -388)]),
        ("1AB4", (-211.596, -212.604), [(-228.596, -195.604), (-269, -195.604),
                                        (-276.396, -203), (-370, -203)]),
        ("1AB3", None, [(-236.216, -226.604), (-245.216, -235.604), (-282, -235.604),
                        (-302.604, -215), (-370, -215)]),
        ("1AC22", None, [(229.604, -253.224), (254, -253.224), (271.224, -236), (370, -236)]),
        ("1AC23", (237.224, -236.224), [(237.224, -208), (248, -197.224),
                                         (272, -197.224), (298.776, -224), (370, -224)]),
        ("L28", None, [(319, 108.266), (337, 126.266), (370, 126.266)]),
        ("L29", [(321.154, 126.266), (321.154, 138.266)], [(370, 138.266)]),
        ("AH28", None, [(323, -259.844), (345, -281.844), (370, -281.844)]),
        ("AH29", [(324.154, -280.844), (324.154, -293.844)], [(370, -293.844)]),
    ):
        p = pads[ball]
        if isinstance(start, list):
            yield Copper(p.net, 1, (mil(p.xy), *start), 5)
            start = start[-1]
        start = start or mil(p.xy)
        yield hole(p.net, start)
        yield Copper(p.net, 2, (start, *path), 4.08 if ball == "B4" else 5)
    yield from clock_paths(board, 32, 53)


def choices(pads, fixed):
    candidates = []
    for p in pads:
        x, y = a = mil(p.xy)
        sx, sy = direction(x, y)
        if p.ball == "B5":
            candidates.append((p.ball, [hole(p.net, (-212.9, y))], 36))
        if p.ball == "AJ29":
            candidates.append((p.ball, [hole(p.net, (x-2, y-1))], 32))
        for step in (12.795, 12, 14, 16, 18, 0, 1.5, 2.5, 3.25):
            b = point((x+sx*step, y+sy*step))
            items = [hole(p.net, b)]
            if step > 4:
                items.append(Copper(p.net, 1, (a, b), 8, role="lead"))
                cost = 0 if step == 12.795 else round(abs(step-12.795)*3)
            else:
                cost = 24+round(step*3)
            candidates.append((p.ball, items, cost))
    index = MilIndex([c for _, items, _ in candidates for c in items])
    ids = [i for i, (_, items, _) in enumerate(candidates) for _ in items]
    bad = {ids[i] for i, _ in conflicts(index, fixed)}
    return [c for i, c in enumerate(candidates) if i not in bad]


def edge_choices(pads, fixed):
    # At the staggered outer rows, search on both sides of the 45 degree ray.
    for p in pads:
        x, y = a = mil(p.xy)
        sx, sy = direction(x, y)
        if p.ball == "AK6":
            tip = hole("GND", (x, y+1))
            if not conflicts(MilIndex([tip]), fixed):
                yield p.ball, [tip], 28
        sites = [point((x+sx*u, y+sy*v)) for u in range(3, 48) for v in range(3, 48)
                 if 16.6 <= dist((u, v), (0, 0)) <= 47]
        if p.ball == "C1":
            sites.extend(point((x-u, y+3.35)) for u in range(20, 37))
        vias = [hole("GND", b) for b in sites]
        bad = {i for i, _ in conflicts(MilIndex(vias), fixed)}
        opts = []
        for i, b in enumerate(sites):
            if i in bad:
                continue
            routes = list(links(a, b))
            if p.ball == "A29" and b == point((x+41, y+21)):
                routes.append((a, (x, y+4), (x+17, y+21), b))
            for path in routes:
                for w in (8, 6, 5):
                    opts.append((vias[i], Copper("GND", 1, path, w, role="lead")))
        if not opts:
            continue
        bad = {i for i, _ in MilIndex([line for _, line in opts]).clashes(fixed, hole_smd=GAP)}
        valid = [(round(line.shape.length + 8*(len(line.points)-2) + 9*(8-line.width)), i)
                 for i, (_, line) in enumerate(opts) if i not in bad]
        for cost, i in sorted(valid)[:12]:
            yield p.ball, list(opts[i]), cost


def model_for(options):
    model = cp_model.CpModel()
    variables = [model.new_bool_var(f"site{i}") for i in range(len(options))]
    by_ball = defaultdict(list)
    for i, (ball, _, _) in enumerate(options):
        by_ball[ball].append(variables[i])
    idx = MilIndex([c for _, items, _ in options for c in items])
    ids = [i for i, (_, items, _) in enumerate(options) for _ in items]
    for i, j in sorted({(ids[i], ids[j]) for i, j in conflicts(idx)}):
        if i != j and options[i][0] != options[j][0]:
            model.add_at_most_one(variables[i], variables[j])
    return model, variables, by_ball


def selected(options, model, variables):
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_deterministic_time = 3
    if solver.solve(model) not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise ValueError("No assignment")
    return {ball: items for (ball, items, _), var in zip(options, variables) if solver.value(var)}


def power_escapes(board, power):
    pads = [p for p in board.pads if p.net in power and p.ball not in REVIEW]
    opts = choices(pads, MilIndex(local(board)))
    model, variables, by_ball = model_for(opts)
    for p in pads:
        model.add_exactly_one(by_ball[p.ball])
    model.minimize(sum(cost*v for (_, _, cost), v in zip(opts, variables)))
    return selected(opts, model, variables)


def ground_escapes(board):
    mesh = Network(board, GAP)
    mesh.join()
    # These groups sit between existing parallel signal runs. Use the short
    # gap between rows to join a neighbouring ground pad instead of a new via.
    positions = {k: a for a, k in mesh.balls.items()}
    for start, end, middle in (
        ("2U5", "2R5", [(-38.386, -246.904), (-51.386, -233.904), (-51.386, -225.904),
                         (-42.386, -216.904), (-42.386, -208.724)]),
        ("1A3", "B5", [(-231.216, 283.456), (-216.536, 298.136)]),
    ):
        path = (positions[start], *middle, positions[end])
        for link in mesh.options([path], (6, 5, 4.08)):
            mesh.connect(path, link.width)
    pads = [p for p in board.pads if p.net == "GND" and p.ball not in REVIEW]
    fixed = MilIndex(local(board))
    opts = choices(pads, fixed)
    xy = {p.ball: mil(p.xy) for p in pads}
    reach = {ball: distances(mesh.lines, [a]) for ball, a in xy.items()}
    # A shared hole has one outward lead. Neighbours reach its owner through
    # short pad-to-pad bars, not reverse-facing spokes.
    options = []
    available = {k for k, _, _ in opts}
    blocked = [p for p in pads if not any(xy[n] in reach[p.ball] for n in available)]
    opts.extend(edge_choices(blocked, fixed))
    for ball, items, cost in opts:
        if len(items) > 1:
            h, lead = items
            if any(c.shape.distance(h.shape) < 12 or c.shape.crosses(lead.shape)
                   or c.shape.overlaps(lead.shape) for c in mesh.lines):
                continue
        options.append((ball, items, cost))
    model, variables, by_ball = model_for(options)
    for vs in by_ball.values():
        model.add_at_most_one(vs)
    costs = [(100+cost)*v for (_, _, cost), v in zip(options, variables)]
    for ball, a in xy.items():
        for limit, penalty in ((36.5, 26), (53, 145), (84, 500), (1000, 20000)):
            near = [v for (key, items, _), v in zip(options, variables)
                    if reach[key].get(a, 1e5)+dist(items[0].points[0], xy[key]) <= limit]
            missing = model.new_bool_var(f"{ball}_{limit}")
            model.add_bool_or([*near, missing])
            costs.append(penalty*missing)
    model.minimize(sum(costs))
    sites = selected(options, model, variables)
    reached = distances(mesh.lines, [xy[k] for k in sites])
    routes = [c for c in mesh.routes if c.points[0] in reached]
    return sites, routes, sorted(k for k, a in xy.items() if a not in reached)


def reference():
    stage = Bench(ROOT.parent / "jlc/rk3576_stage3_jlc.epro2")
    ports = stage.ports | {net: "S" for net, _ in USB.values()}
    return ports, extract(REFERENCE, stage)["targets"]


def singles(board, ports, targets):
    fixed = MilIndex(local(board))
    used = {n for n, *_ in board.geometry() if n in ports}
    paired = {n for pair in board.pairs.values() for n in pair.values()}
    ends = physical_exits(fixed.items, {n: ports[n] for n in used})
    options = []
    for pad in board.pads:
        net = pad.net
        if net not in ports or net in used or net in paired or pad.ball in REVIEW:
            continue
        side = ports[net]
        u, v = frame(side, mil(pad.xy))
        if u < 188 or net.endswith("_REXT"):
            continue
        lanes = []
        if net in targets:
            for n in ends.keys() & targets.keys():
                if bus(n) == bus(net) and targets[n]["layer"] == targets[net]["layer"]:
                    lanes.append((frame(ports[n], ends[n]["xy"])[1], targets[net]["lane_mm"]-targets[n]["lane_mm"]))
        paths = []
        via_offsets = [(0, 0), (1, 0), (2.5, 0), (0, 2.5), (0, -2.5), (-1, 0)]
        candidates = [hole(net, point(world(side, (u+du, v+dv)))) for du, dv in via_offsets]
        bad = {i for i, _ in conflicts(MilIndex(candidates), fixed)}
        starts = [(None, u, v)] + [(c, *frame(side, c.points[0])) for i, c in enumerate(candidates) if i not in bad]
        for h, x, y in starts:
            for drift in (0, 10.825, -10.825, 11.81, -11.81, 16, -16, 22, -22, 32, -32, 44, -44):
                if any((y+drift-lane)*delta <= 0 or abs(y+drift-lane) < 3.94 for lane, delta in lanes):
                    continue
                for run in ((0, 8, 16, 28, 44) if drift else (0,)):
                    if x+run+abs(drift) > EDGE[side]-8:
                        continue
                    uv = [(x, y)]
                    if run:
                        uv.append((x+run, y))
                    if drift:
                        uv.append((x+run+abs(drift), y+drift))
                    uv.append((EDGE[side], y+drift))
                    path = tuple(point(world(side, pos)) for pos in uv)
                    cost = (200+round(10*dist(mil(pad.xy), path[0])) if h else 0) + round(abs(drift)*2) + len(path)*8
                    paths.append((cost, h, Copper(net, 2 if h else 1, path, 4.08)))
        bad = {i for i, _ in conflicts(MilIndex([line for _, _, line in paths]), fixed)}
        valid = sorted((cost, i) for i, (cost, _, _) in enumerate(paths) if i not in bad)
        for cost, i in valid[:24]:
            _, h, line = paths[i]
            options.append(Choice(net, cost, [h, line] if h else [line]))
    return select(options, ports, targets) if options else []


def solve(board):
    power = supplies(board)
    changes = [*ddr(board), *perimeter(board), *pairs(board)]
    remove = {"GND", *power, *(c.net for c in changes)}
    base = trial(board, remove, changes)
    fixed = MilIndex(local(base))
    if bad := conflicts(fixed):
        raise ValueError([(fixed.items[i], fixed.items[j]) for i, j in bad][:10])
    sources = power_escapes(base, power)
    changes.extend(c for items in sources.values() for c in items)
    earth, links, missing = ground_escapes(trial(board, remove, changes))
    changes.extend(links)
    changes.extend(c for items in earth.values() for c in items)
    extra = singles(trial(board, remove, changes), *reference())
    changes.extend(extra)
    print("extra singles", [c.net for c in extra if c.layer])
    if missing:
        raise ValueError(f"Unreached grounds: {missing}")
    return remove, changes, sources, earth


def ground_report(board, items):
    names = {mil(p.xy): p.ball for p in board.pads if p.net == "GND"}
    copper = [c for c in items if c.net == "GND" and c.layer in (0, 1)]
    groups, attached, used = [], set(), set()
    for ids in components(copper):
        group = [copper[i] for i in sorted(ids)]
        pads = [c for c in group if c.role == "pad"]
        pins = {c.points[0]: names[c.points[0]] for c in pads}
        vias = [c for c in group if c.drill]
        sites = {c.points[0] for c in vias}
        if len(group) == 1 and pads and set(pins.values()) <= REVIEW:
            continue
        lines = [c for c in group if len(c.points) > 1]
        # Include the in-pad offset in the distance graph only. No stub is emitted.
        lines.extend(Copper("GND", 1, (p.points[0], h.points[0]), p.width)
                     for p in pads for h in vias if owner(h, p) and h.points != p.points)
        reach = distances(lines, sites)
        if not pins or not sites or not pins.keys() <= reach.keys() or REVIEW.intersection(pins.values()):
            raise ValueError(f"Unanchored ground component: {pins}, {sites}")
        used.update(sites)
        attached.update(pins.values())
        groups.append(dict(balls=sorted(pins.values()), sites=sorted(sites),
                           distance={k: round(reach[a], 4) for a, k in pins.items()}))
    if used != holes(board) or attached != set(names.values()) - REVIEW:
        raise ValueError("Ground coverage or via mismatch")
    return dict(connected=len(attached), total=len(names), outer=len(attached-bank(board).keys()),
                held=sorted(set(names.values())-attached), vias=len(used), groups=groups)


def via_report(board, items, power, earth):
    pads = {p.ball: p for p in board.pads}
    by_net = {p.net: p.ball for p in board.pads if p.net and p.net != "GND"}
    ground = {group[0].points[0]: ball for ball, group in earth.items()}
    rows = []
    for h in (c for c in items if c.drill):
        if abs(h.width-OUTER) + abs(h.drill-12) > 1e-5:
            raise ValueError(f"Via profile: {h}")
        xy = h.points[0]
        kind = "ground" if h.net == "GND" else "power" if h.net in power else "signal"
        ball = ground[xy] if kind == "ground" else by_net[h.net]
        p = pads[ball]
        a = mil(p.xy)
        dx, dy = point((xy[0]-a[0], xy[1]-a[1]))
        sx, sy = direction(*a)
        vip = dist(a, xy) <= p.diameter/(2*MIL)
        if not vip and (dx*sx <= 0 or dy*sy <= 0):
            raise ValueError(f"Reversed escape: {ball}, {dx}, {dy}")
        if ball in REVIEW or p.net != h.net:
            raise ValueError(f"Invalid via owner: {ball}")
        rows.append(dict(ball=ball, net=h.net, kind=kind, xy=xy, offset=(dx, dy), via_in_pad=vip,
                         quadrant=("N" if sy > 0 else "S")+("E" if sx > 0 else "W")))
    return rows


def signals(board, before, items, *, breakout=False):
    ports, targets = reference()
    routed = {n for n, *_ in board.geometry()}
    if unknown := routed-ports.keys()-supplies(board).keys()-{"GND"}:
        raise ValueError(f"Unassigned route: {unknown}")
    used = routed & ports.keys()
    prev = {n for n, *_ in before.geometry() if n in ports}
    ends = physical_exits(artwork(board), {n: ports[n] for n in used})
    proof = audit_archive(board, ends)
    if (not prev <= used or proof["open_nets"]
            or set(proof["signal_via_roles"])-{"transition_required"}):
        raise ValueError("Dropped, open or redundant signal")
    old = physical_exits(artwork(before), {n: ports[n] for n in prev})
    moved = sorted(n for n in prev if mil(old[n]["xy"]) != mil(ends[n]["xy"]))
    if moved and not breakout:
        raise ValueError("Moved an existing signal exit")
    if breakout and (prev != used or any(frame(ports[n], mil(old[n]["xy"]))[0] !=
                                         frame(ports[n], mil(ends[n]["xy"]))[0] for n in moved)):
        raise ValueError("Shortened or extended the measurement window")
    groups = defaultdict(list)
    for c in items:
        groups[c.net].append(c)
    for n in routed-{"GND"}:
        group = groups[n]
        if (len(reachable(contacts(group), 0, set())) != len(group)
                or len({c.width for c in group if len(c.points) > 1}) > 1):
            raise ValueError(f"Disconnected copper or width step: {n}")
    pairs = {}
    for name, pair in board.pairs.items():
        a, b = pair["p"], pair["n"]
        if not {a, b} & used:
            continue
        lengths = [sum(c.shape.length for c in groups[n]) for n in (a, b)]
        counts = [sum(bool(c.drill) for c in groups[n]) for n in (a, b)]
        skew = round(abs(lengths[0]-lengths[1]), 4)
        if (not {a, b} <= used or ends[a]["layer"] != ends[b]["layer"]
                or counts[0] != counts[1] or (skew > 10 and not breakout)):
            raise ValueError(f"Pair mismatch: {name}, {skew} mil")
        pairs[name] = dict(layer=ends[a]["layer"], skew=skew, vias_per_leg=counts[0])
    refs = {n: frame(ports[n], e["xy"])[1] for n, e in ends.items() if n in targets}
    if not refs:
        raise ValueError("No reference matches")
    if bad := list(inversions(refs, targets)):
        raise ValueError(f"Reference order: {bad}")
    extra = dict(moved=moved, skew_over_10={n: p["skew"] for n, p in pairs.items() if p["skew"] > 10}) if breakout else {}
    return dict(**extra, connected=len(used), total=len(ports), prior=len(prev), added=sorted(used-prev),
                missing=sorted(ports.keys()-used), direct_top=proof["direct_top"], pairs=pairs,
                via_roles=proof["signal_via_roles"], reference_nets=len(refs), inversions=[],
                projected_crossings=projected_crossings([c for c in items if c.net in refs and len(c.points)>1]))


def audit(board, before, power_sites, earth, config, *, breakout=False):
    items, power = local(board), supplies(board)
    idx = MilIndex(items)
    spacing = config["Spacing"]["Other Spacing"]["otherClearance"]["form"]["hole2Hole"]
    if bad := conflicts(idx, hole_gap=spacing if breakout else HOLE_GAP):
        raise ValueError([(items[i], items[j]) for i, j in bad[:5]])
    vias = via_report(board, items, power, earth)
    for ball, group in (power_sites | earth).items():
        if len(group) > 1:
            path = group[1].points
            sx, sy = direction(*path[0])
            if any((u-x)*sx < 0 or (v-y)*sy < 0 for (x, y), (u, v) in zip(path, path[1:])):
                raise ValueError(f"Inward leg on {ball}")
    if {v["ball"] for v in vias if v["kind"] == "power"} != power_sites.keys() or (
            power_sites.keys() != set(power.values())-REVIEW):
        raise ValueError("Power via mismatch")
    geometry = review(board, config)
    vip = Counter(r["kind"] for r in vias if r["via_in_pad"])
    if (geometry["rings_overlapping_pads"] != vip.total() or geometry["thin_rings"]
            or geometry["below_minimum"] != review(before, config)["below_minimum"]):
        raise ValueError(f"Geometry regression: {geometry}")
    ground = ground_report(board, items)
    signal = signals(board, before, items, breakout=breakout)
    geometry["min_hole_edge_gap"] = round(min(dist(v["xy"], w["xy"])-12
                                               for i, v in enumerate(vias) for w in vias[:i]), 5)
    return dict(unit="mil", status="Partial escape review only", source=SOURCE.name, geometry=geometry,
                vias=vias, via_in_pad=vip, outward=Counter(v["quadrant"] for v in vias if not v["via_in_pad"]),
                power=dict(connected=len(power_sites), total=len(power), held=sorted(set(power.values()) & REVIEW)),
                ground=ground, signals=signal)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if sha256(SOURCE.read_bytes()).hexdigest() != SOURCE_HASH:
        raise ValueError("Unexpected Via157 revision")
    board = Bench(SOURCE, expected_pairs=29)
    remove, changes, power, earth = solve(board)
    rows = replace_row(board, remove, changes, None)
    if not args.verify:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        write_archive(board, rows, args.output)
    with zipfile.ZipFile(args.output) as z:
        if z.testzip():
            raise ValueError("Archive CRC failure")
    saved = Bench(args.output, expected_pairs=29)
    if saved.rows != rows or saved.pads != board.pads or saved.pairs != board.pairs:
        raise ValueError("Archive readback mismatch")
    for field in ("id", "ticket"):
        if len({h.get(field) for h, _ in saved.pcb}) != len(saved.pcb):
            raise ValueError(f"Duplicate {field}")
    config = json.loads(SOURCE.with_suffix(".rules.json").read_bytes())
    report = audit(saved, board, power, earth, config)
    if args.verify:
        for suffix, data in ((".json", report), (".rules.json", config)):
            args.output.with_suffix(suffix).write_text(
                json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
    print(len(rows), "records", len(report["vias"]), "holes", report["outward"], report["via_in_pad"])
    for key in ("power", "ground", "signals"):
        print(key, report[key]["connected"], "/", report[key]["total"])
    print("GND longest", max((d, k) for g in report["ground"]["groups"] for k, d in g["distance"].items()))


if __name__ == "__main__":
    main()
