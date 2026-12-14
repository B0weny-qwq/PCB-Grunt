"""Audit signal-via usage from real copper contacts, independently of router status."""

from __future__ import annotations

import math
from collections import Counter, defaultdict

import numpy as np
import shapely as sh

from .adapters.jlc_escape import MIL, Bench
from .stage3_escape import EDGE, Copper, Index, frame


def contacts(items):
    """Connectivity for one net. A through drill joins layers; crossing traces do not."""
    graph = [set() for _ in items]
    for i, a in enumerate(items):
        for j, b in enumerate(items[:i]):
            if a.layer and b.layer and a.layer != b.layer:
                continue
            if a.shape.distance(b.shape) <= (a.width + b.width) / 2 + 1e-6:
                graph[i].add(j)
                graph[j].add(i)
    return graph


def reachable(graph, start, removed):
    reached = {start}
    todo = [start]
    while todo:
        for nxt in graph[todo.pop()] - reached - removed:
            reached.add(nxt)
            todo.append(nxt)
    return reached


def signal_vias(items):
    """U1 and destination are nodes 0 and 1. Never classify an open circuit as removable."""
    graph = contacts(items)
    connected = 1 in reachable(graph, 0, set())
    removed = set()
    result = []
    for i, c in enumerate(items):
        if not c.drill or c.role != "signal":
            continue
        layers = sorted({items[j].layer for j in graph[i] if items[j].layer})
        if not connected:
            role = "open_review"
        elif 1 not in reachable(graph, 0, removed | {i}):
            role = "transition_required"
        else:
            # Test a cumulative deletion, so two parallel vias cannot both be removed.
            removed.add(i)
            role = "dead_end" if len(layers) <= 1 else "alternate_path"
        result.append(dict(net=c.net, xy_mm=c.points[0], layers=layers, role=role))
    return connected, result


def pad_clearances(pads, holes):
    """Measure every via against every circular BGA pad, regardless of net and layer."""
    if not pads or not holes:
        raise ValueError("Expected U1 pads and through vias")
    centers = np.asarray([p.xy for p in pads])
    radii = np.asarray([p.diameter / 2 for p in pads])
    gaps, drills = [], []
    for via in holes:
        distance = np.linalg.norm(centers - via.points[0], axis=1) - radii
        gaps.append(float(distance.min()) - via.width / 2)
        drills.append(float(distance.min()) - via.drill / 2)
    return dict(pads=len(pads), vias=len(holes), overlapping_rings=sum(g <= 0 for g in gaps),
                min_ring_to_pad_mm=round(min(gaps), 6), min_drill_to_pad_mm=round(min(drills), 6))


def audit_archive(board: Bench, ports=None):
    """Old bench: BP pads are endpoints. New local escapes: use the explicit cut plane."""
    if ports is None:
        ports = {}
        for h, data in board.pcb:
            if h["type"] == "PAD":
                point = tuple((data["center" + axis] - c) * MIL for axis, c in zip("XY", board.center))
                ports[data["netName"]] = dict(xy=point, layer=0 if data["plated"] else data["layerId"],
                                               width=data["defaultPad"]["width"] * MIL)
    groups = defaultdict(list)
    counts = Counter()
    holes = []
    for record in board.geometry():
        item = Copper(*record)
        if item.net in ports:
            groups[item.net].append(item)
        if item.drill:
            holes.append(item)
            counts["signal" if item.net in ports else "ground" if item.net == "GND" else "power"] += 1
    pads = {p.net: p for p in board.pads if p.net in ports}
    opened, via_log, top = [], [], []
    for net, spec in sorted(ports.items()):
        p = pads[net]
        start = Copper(net, 1, (p.xy,), p.diameter, role="pad")
        end = Copper(net, spec["layer"], (spec["xy"],), spec["width"], role="endpoint")
        ok, usage = signal_vias([start, end, *groups[net]])
        if not ok:
            opened.append(net)
        elif not usage and {c.layer for c in groups[net]} == {1}:
            top.append(net)
        via_log.extend(usage)
    return dict(endpoints=len(ports), open_nets=opened, direct_top=len(top), via_count=dict(counts),
                pad_clearances=pad_clearances(board.pads, holes),
                signal_via_roles=dict(Counter(v["role"] for v in via_log)), signal_vias=via_log)


def return_distances(routes):
    grounds = [x.points[0] for x in routes if x.drill and x.net == "GND"]
    return {c.net: round(min(math.dist(c.points[0], xy) for xy in grounds), 5)
            for c in routes if c.role == "transition"}


def audit_returns(board, routes, ports, limit):
    """Check every physical signal via against the two planned GND pours, not just net names."""
    roles = {c.points[0]: c.role for c in routes if c.drill and c.net == "GND"}
    holes = [Copper(*rec) for rec in board.geometry() if rec[-1]]
    signals = [c for c in holes if c.net in ports]
    grounds = [c for c in holes if c.net == "GND"]
    if not grounds or not signals:
        raise ValueError("Missing signal or ground through vias")
    enabled = {d["layerId"] for h, d in board.pcb if h["type"] == "LAYER" and d["use"]}
    planes = {d["layerId"]: d for h, d in board.pcb if h["type"] == "POUR" and d["netName"] == "GND"}
    if set(planes) != {15, 18} or not planes.keys() <= enabled:
        raise ValueError("Expected both return plane outlines")
    if any(d["viaType"] != "NORMAL" or set(d["unusedInnerLayers"]) & planes.keys()
           for h, d in board.pcb if h["type"] == "VIA" and d["netName"] == "GND"):
        raise ValueError("Ground via does not span both return planes")
    # Conservative connectivity proxy, not the editor's fill. Erode clear space by
    # half a 0.09 mm track so a pinched sliver cannot count as a return path.
    for layer, pour in planes.items():
        paths = pour["path"]
        if len(paths) != 1 or paths[0][2:3] != ["L"] or pour["pourType"]["pourType"] != "SOLID":
            raise ValueError("Unsupported return plane boundary")
        path = paths[0]
        vertices = np.array(path[:2] + path[3:]).reshape(-1, 2)
        area = sh.Polygon((vertices - board.center)*MIL).buffer(-0.045)
        voids = [c.shape.buffer(max(c.width/2+0.09, c.drill/2+0.15)+0.045)
                 for c in routes if c.net != "GND" and (c.drill or c.layer == layer)]
        copper = max(sh.get_parts(area.difference(sh.union_all(voids))), key=lambda a: a.area, default=None)
        if copper is None or any(not copper.covers(c.shape) for c in grounds):
            raise ValueError(f"Isolated GND via in plane model on {layer}")
    witnesses = []
    for c in signals:
        g = min(grounds, key=lambda x: math.dist(x.points[0], c.points[0]))
        distance = math.dist(c.points[0], g.points[0])
        if distance > limit + 1e-6:
            raise ValueError(f"No nearby ground via for {c.net}: {distance:.5f} mm")
        witnesses.append(dict(net=c.net, signal_xy=c.points[0], ground_xy=g.points[0],
                              role=roles[g.points[0]], distance_mm=round(distance, 6)))
    added = sum(role == "return" for role in roles.values())
    if len({w["ground_xy"] for w in witnesses if w["role"] == "return"}) != added:
        raise ValueError("Unused local return via")
    return dict(limit_mm=limit, checked=len(signals), added=added, max_mm=max(w["distance_mm"] for w in witnesses),
                modeled_planes=sorted(planes), native_refill=False, witnesses=witnesses)


def readback(board, routes):
    """Recover polylines with their role labels only if each serialized segment matches."""
    records = iter(board.geometry())
    result = []
    for expected in routes:
        points = []
        for _ in range(max(1, len(expected.points) - 1)):
            data = next(records, None)
            if data is None:
                raise ValueError(f"Missing {expected.net} copper")
            net, layer, xy, width, drill = data
            if ((net, layer) != (expected.net, expected.layer) or abs(width - expected.width) > 1e-6
                    or abs(drill - expected.drill) > 1e-6 or (points and points[-1] != xy[0])):
                raise ValueError(f"Unexpected {net} primitive")
            points.extend(xy[1:] if points else xy)
        if any(math.dist(a, b) > 1e-6 for a, b in zip(points, expected.points, strict=True)):
            raise ValueError(f"{net} coordinate mismatch")
        result.append(Copper(net, layer, tuple(points), width, drill, expected.role))
    if next(records, None):
        raise ValueError("Unaccounted copper")
    return result


def check_guards(routes, max_pitch):
    stitches = [c.shape for c in routes if c.role == "stitch" and c.net == "GND" and c.drill]
    holes = stitches + [c.shape for c in routes if c.role == "ground" and c.net == "GND" and c.drill]
    tree = sh.STRtree(holes)
    used = Counter()
    spans, lengths = [], []
    for c in routes:
        if c.role != "guard":
            continue
        ids = tree.query(c.shape, predicate="dwithin", distance=1e-6)
        used.update(ids.tolist())
        pos = sorted(c.shape.project(holes[i]) for i in ids)
        if c.net != "GND" or len(pos) < 2 or pos[0] > 1e-6 or c.shape.length - pos[-1] > 1e-6:
            raise ValueError(f"Unstitched guard end: {c.points}")
        spans.extend(b - a for a, b in zip(pos, pos[1:]))
        lengths.append(c.shape.length)
    if any(i not in used for i in range(len(stitches))) or not spans or max(spans) > max_pitch + 1e-6:
        raise ValueError("Unused stitch or excessive stitching interval")
    return dict(guards=len(lengths), holes=len(stitches), reused_returns=len(used)-len(stitches),
                shared_holes=sum(used[i] > 1 for i in range(len(stitches))),
                min_length_mm=round(min(lengths), 4), max_pitch_mm=round(max(spans), 4))


def physical_exits(items, ports):
    """The outermost point must be a unique terminal, never an internal bend."""
    outer = {}
    for c in items:
        if not c.layer or c.net not in ports:
            continue
        for point in c.points:
            u, _ = frame(ports[c.net], point)
            best = outer.get(c.net)
            if not best or u > best[0] + 1e-6:
                outer[c.net] = (u, point, c.layer, 1)
            elif abs(u - best[0]) <= 1e-6:
                outer[c.net] = (*best[:3], best[3]+1)
    if outer.keys() != ports.keys():
        raise ValueError(f"Missing physical exits: {sorted(ports.keys() - outer.keys())}")
    for net, (_, _, _, count) in outer.items():
        if count != 1:
            raise ValueError(f"Multiple exits at {net}")
    return {n: dict(xy=p, layer=layer, width=0) for n, (_, p, layer, _) in outer.items()}


def check_pairs(bench, routes, edge=EDGE):
    exits = {c.net: c for c in routes if c.role in ("pair", "signal")}
    if exits.keys() != bench.ports.keys() or len(exits) != 210:
        raise ValueError("Missing fanout endpoints")
    rows = defaultdict(list)
    stops = {}
    for c in routes:
        if c.role not in ("pair", "signal", "guard"):
            continue
        if c.role == "guard":
            side, = [s for s in "WES" if frame(s, c.points[-1])[0] > frame(s, c.points[-2])[0] + 1e-6]
        else:
            side = bench.ports[c.net]
        u, _ = frame(side, c.points[-1])
        if u > edge + 1e-6 or edge == EDGE and abs(u-edge) > 1e-6:
            raise ValueError(f"Incorrect exit on {c.net}")
        if c.role != "signal" or side == "W":
            if abs(stops.setdefault(side, u)-u) > 1e-6:
                raise ValueError(f"Guard and signal ends disagree on {side}")
        rows[side, c.layer].append((frame(side, c.points[-1])[1], c.net))
    rows = {k: [net for _, net in sorted(row)] for k, row in rows.items()}
    counts = Counter(c.net for c in routes if c.drill)
    lengths = Counter()
    for c in routes:
        if c.role in ("pair", "transition_lead"):
            lengths[c.net] += c.shape.length
    pairs = {}
    for name, pair in bench.pairs.items():
        a, b = (exits[pair[k]] for k in ("p", "n"))
        side = bench.ports[a.net]
        row = rows[side, a.layer]
        if a.layer != b.layer or counts[a.net] != counts[b.net]:
            raise ValueError(f"Asymmetric transitions on {name}")
        i, j = sorted((row.index(a.net), row.index(b.net)))
        if i == 0 or j != i + 1 or j+1 >= len(row) or row[i-1] != "GND" or row[j+1] != "GND":
            raise ValueError(f"Pair without flanking guards: {name}")
        parallel = min(math.dist(*t.points[-2:]) for t in (a, b))
        pairs[name] = dict(layer=a.layer, vias_per_leg=counts[a.net],
                           exit_gap_mm=round(math.dist(a.points[-1], b.points[-1]) - a.width, 5),
                           final_parallel_mm=round(parallel, 5),
                           trace_delta_mm=round(abs(lengths[a.net] - lengths[b.net]), 5))
    for (side, layer), row in rows.items():
        if side == "W":
            if row[0] != "GND" or row[-1] != "GND" or any("GND" not in row[k:k+3]
                                                           for k in range(len(row) - 2)):
                raise ValueError(f"Unprotected DDR bundle on layer {layer}")
    return pairs, {f"{s}_{layer}": row for (s, layer), row in rows.items()}


def verify(source, board, proposed, max_pitch, edge=EDGE):
    if source.pads != board.pads or source.pairs != board.pairs or board.ports:
        raise ValueError("U1 or differential metadata changed, or dummy pads still present")
    routes = readback(board, proposed)
    pads = [Copper(p.net, 1, (p.xy,), p.diameter, role="pad") for p in board.pads]
    if Index(pads + routes).clashes(routing_margin=False):
        raise ValueError("Copper clearance conflict after export")
    ports = physical_exits((Copper(*r) for r in board.geometry()), source.ports)
    limits = {s: max(frame(s, p.xy)[0] + p.diameter/2 for p in source.pads) for s in "WENS"}
    for c in routes:
        if c.role not in ("signal", "pair"):
            continue
        side = source.ports[c.net]
        terminal = ports[c.net]
        if (frame(side, terminal["xy"])[0] <= limits[side] or terminal["layer"] != c.layer
                or terminal["xy"] != c.points[-1]):
            raise ValueError(f"Not a physical exit outside the ball field: {c.net}")
    audit = audit_archive(board, ports)
    if audit["pad_clearances"]["overlapping_rings"]:
        raise ValueError("Via in U1 pad")
    if audit["open_nets"] or set(audit["signal_via_roles"]) - {"transition_required"}:
        raise ValueError("Disconnected signal or redundant signal via")
    returns = [c for c in routes if c.net == "GND" and c.role in ("ground", "ground_lead", "bridge")]
    grounds = [c for c in pads if c.net == "GND"]
    graph = contacts(grounds + returns)
    drills = {i for i, c in enumerate(grounds + returns) if c.drill}
    for i in range(len(grounds)):
        if not reachable(graph, i, set()) & drills:
            raise ValueError(f"Disconnected ground pad {grounds[i].points}")
    power = [c for c in routes if c.role == "power" and c.drill]
    for pad in pads:
        if pad.net and pad.net not in source.ports and pad.net != "GND":
            holes = [c for c in power if c.net == pad.net]
            leads = [c for c in routes if c.net == pad.net and c.role == "power_lead"]
            if len(holes) != 1 or 1 not in reachable(contacts([pad, *holes, *leads]), 0, set()):
                raise ValueError(f"Missing or disconnected supply via on {pad.net}")
    pairs, rows = check_pairs(source, routes, edge)
    distances = [frame(source.ports[n], t["xy"])[0] for n, t in ports.items()]
    audit["exit_distance_mm"] = dict(min=round(min(distances), 4), max=round(max(distances), 4))
    audit["signal_copper_mm"] = round(sum(c.shape.length for c in routes if c.net in ports), 4)
    audit.update(local_clearance_conflicts=0, ground_pads_to_via=len(grounds),
                 ground_fanout_vias=len(drills), paired_ground_balls=sum(c.role == "bridge" for c in returns)*2,
                 power_vias=len(power),
                 stitching=check_guards(routes, max_pitch), pairs=pairs, exit_rows=rows,
                 nearest_return_mm=return_distances(routes))
    return audit
