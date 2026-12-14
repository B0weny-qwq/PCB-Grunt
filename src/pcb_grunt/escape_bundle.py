"""Jointly reassign short launch paths, never the nets attached to the pads."""

from collections import defaultdict
import heapq
from itertools import combinations
import math

import numpy as np
from ortools.sat.python import cp_model
import shapely as sh

from .adapters.rk3576_reference import bus
from .escape_order import lanes_of, metrics
from .stage3_escape import (
    Choice, Copper, GUARD_WIDTH, Index, access_sites, compact, feasible, frame, outer_channels, strobe, via, world,
)


def launches(pad, side, slots, access, rows):
    """Generate two 45-degree bends into an existing shielded slot or a free north lane."""
    for lead in [[], *access.get(pad.ball, [])]:
        start = lead[-1].points[0] if lead else pad.xy
        layer = 2 if lead else 1
        if not slots[layer]:
            continue
        u, v = frame(side, start)
        lanes = {v + sign*x for sign in (-1, 1) for x in (0, 0.275, 0.30, 0.6, 0.9)}
        if layer == 1:
            lanes.update(x for x in rows if abs(x-v) <= 0.7)
        for lane in sorted(lanes):
            turn = u + abs(lane-v)
            gate = max(8.05 if side == "W" else 9.0, turn + 0.15)
            pts = compact((start, world(side, (turn, lane)), world(side, (gate, lane))))
            neck = Copper(pad.net, layer, pts, 0.09, role="neck")
            if side == "N":
                _, _, width = slots[layer][0]
                end = slots[layer][0][0]
                exits = [(end, lane, width)]
            else:
                exits = slots[layer]
            for end, target, width in exits:
                if abs(target-lane) > end-gate-0.24:
                    continue
                for offset in (0.10, 0.25, 0.40) if side == "W" else (0,):
                    bend = gate + offset
                    last = bend + abs(target-lane)
                    if last > end-0.24:
                        continue
                    points = compact(world(side, p) for p in (
                        (gate, lane), (bend, lane), (last, target), (end, target)))
                    yield Choice(pad.net, 0, [*lead, neck, Copper(pad.net, layer, points, width)])


def candidates(bench, pads, routes, side, selected):
    by_net = {p.net: p for p in bench.pads if p.net in selected}
    old, slots, fixed = defaultdict(list), defaultdict(list), []
    for c in routes:
        if c.net not in selected:
            fixed.append(c)
            continue
        old[c.net].append(c)
        if c.role == "signal":
            slots[c.layer].append((*frame(side, c.points[-1]), c.width))
    if side == "W":
        # A fence may enclose an unused or half-full channel on the opposite face.
        for layer in (1, 2):
            guards = sorted(c.points[-1][1] for c in fixed if c.layer == layer
                            and c.role == "guard" and c.points[-1][0] < -9)
            end, _, width = next(s[0] for s in slots.values() if s)
            for left, right in zip(guards, guards[1:]):
                if right-left < 0.82:
                    continue
                slots[layer].extend((end, v, width) for v in (left+0.295, right-0.295))
            slots[layer] = list(dict.fromkeys(slots[layer]))
    obstacles = Index(pads + fixed)
    access = access_sites(by_net.values(), obstacles, "transition", 0.09)
    rows = outer_channels(bench.pads, side, depth=3)
    grounds = [c.points[0] for c in fixed if c.drill and c.net == "GND"]
    tree = sh.STRtree([sh.Point(xy) for xy in grounds])

    def return_gap(items):
        hole = next((c for c in items if c.drill), None)
        return 0 if hole is None else math.dist(hole.points[0], grounds[tree.nearest(hole.shape)])

    options = []
    for n, pad in by_net.items():
        current = old[n]
        cap = max(0.635 if side == "W" else 1.35, return_gap(current))
        access[pad.ball] = [a for a in access.get(pad.ball, []) if return_gap(a) <= cap + 1e-6]
        opts = list(launches(pad, side, slots, access, rows))
        grouped = defaultdict(list)
        options.append(Choice(n, 0, current))
        for opt in feasible(opts, obstacles):
            end = opt.copper[-1]
            if opt.copper != current:
                grouped[end.layer, end.points[-1]].append(opt)
        for group in grouped.values():
            group.sort(key=lambda opt: sum(c.shape.length for c in opt.copper))
            options.extend(group[:6 if side == "N" else 4])
    return options, fixed


def select_bundle(bench, routes, side, targets, options, fixed):
    """One route per net, with hard copper conflicts and soft order/projection conflicts."""
    model = cp_model.CpModel()
    choices = [model.new_bool_var(str(i)) for i in range(len(options))]
    costs = []
    by_net = defaultdict(list)
    owners = np.repeat(np.arange(len(options)), [len(opt.copper) for opt in options])
    index = Index([c for opt in options for c in opt.copper])
    blocked = {(int(owners[i]), int(owners[j])) for i, j in index.clashes()
               if options[owners[i]].key != options[owners[j]].key}
    for i, j in sorted(blocked):
        model.add_at_most_one(choices[i], choices[j])
    fixed_lanes = lanes_of(bench, fixed)
    fixed_signals = [c for c in fixed if c.layer and bus(c.net)]
    fixed_tree = sh.STRtree([c.shape for c in fixed_signals])
    lanes = []
    vias = []
    for i, opt in enumerate(options):
        by_net[opt.key].append(i)
        end = opt.copper[-1]
        lane = frame(side, end.points[-1])[1]
        lanes.append(lane)
        if end.layer != 1:
            vias.append(choices[i])
        length = sum(c.shape.length for c in opt.copper)
        target = targets.get(opt.key, dict(layer=end.layer, lane_mm=lane))
        inverted = sum((v-lane)*(targets[n]["lane_mm"]-target["lane_mm"]) < -1e-6
                       for n, v in fixed_lanes.items() if n in targets and bus(n) == bus(opt.key)
                       and targets[n]["layer"] == target["layer"])
        conflicts = {fixed_signals[j].net for c in opt.copper if c.layer
                     for j in fixed_tree.query(c.shape, predicate="dwithin", distance=1e-6)
                     if c.layer != fixed_signals[j].layer}
        cost = (round(80*length) + 400*inverted + 90*len(conflicts)
                + 60*(end.layer != target["layer"]) + 120*(end.layer != 1))
        costs.append((cost + (i != by_net[opt.key][0]))*choices[i])
    for ids in by_net.values():
        model.add_exactly_one(choices[i] for i in ids)
        for i in ids:
            model.add_hint(choices[i], int(i == ids[0]))
    model.add(sum(vias) <= sum(c.net in by_net and c.drill > 0 for c in routes))

    penalties = defaultdict(int)
    for n, m in combinations(by_net, 2):
        if n not in targets or m not in targets:
            continue
        a, b = targets[n], targets[m]
        if bus(n) != bus(m) or a["layer"] != b["layer"]:
            continue
        for i in by_net[n]:
            for j in by_net[m]:
                if (lanes[i]-lanes[j])*(a["lane_mm"]-b["lane_mm"]) < -1e-6:
                    penalties[i, j] += 400
    a, b = index.tree.query(index.shapes, predicate="dwithin", distance=1e-6)
    mask = (a < b) & (index.layer[a] != index.layer[b]) & (index.layer[a] > 0) & (index.layer[b] > 0)
    for i, j in sorted(set(zip(owners[a[mask]].tolist(), owners[b[mask]].tolist()))):
        if options[i].key != options[j].key:
            penalties[i, j] += 90
    for (i, j), penalty in penalties.items():
        if (i, j) in blocked:
            continue
        together = model.new_bool_var("")
        model.add_bool_or(~choices[i], ~choices[j], together)
        costs.append(penalty*together)
    model.minimize(sum(costs))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_deterministic_time = 3
    if solver.solve(model) not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return routes
    return fixed + [c for i, opt in enumerate(options) if solver.value(choices[i]) for c in opt.copper]


def optimize(bench, pads, routes, targets, max_pitch):
    """Reassign paired-bus neighbours without adding signal vias or changing the pin map."""
    routes = reset_bypass(pads, routes, targets, max_pitch)
    groups = defaultdict(set)
    for c in routes:
        if c.role != "signal":
            continue
        if c.net.startswith(("ETH0_", "ETH1_")):
            groups["N", c.net[:4]].add(c.net)
        elif c.net.startswith("LP4X_") and c.net in targets and c.net != "LP4X_RESET":
            groups["W", strobe(c.net) or "CA_" + c.net[-1]].add(c.net)
    before = metrics(bench, routes, targets)
    for (side, _), selected in sorted(groups.items()):
        options, fixed = candidates(bench, pads, routes, side, selected)
        trial = select_bundle(bench, routes, side, targets, options, fixed)
        after = metrics(bench, trial, targets)
        if (after["inversions"] <= before["inversions"]
                and after["projected_crossings"] <= before["projected_crossings"]
                and after["detour_mm"] <= before["detour_mm"] + 0.3):
            routes, before = trial, after
    return routes


def corner_path(start, end_x, window, obstacles, width=0.09, step=0.05):
    """Search the SW corner on a via-relative grid. Limit turns to 45 degrees."""
    x, y = start
    lo, hi = window
    nx = math.floor((x-end_x)/step)
    ny = math.floor((y-lo)/step)
    if nx <= 0 or ny <= 0 or hi <= lo:
        return None
    grid = np.indices((nx+1, ny+1)).reshape(2, -1).T
    points = sh.points(np.array(start) - step*grid)
    index = Index([c for c in obstacles if c.layer in (0, 2)])
    free = np.ones(len(points), dtype=bool)
    if index.items:
        # Inflate by the half-diagonal chord error to keep whole grid edges clear.
        gap = width/2 + np.maximum(index.r+0.09, index.h+0.15)
        distance = np.hypot(gap, step/math.sqrt(2))
        _, blocked = sh.STRtree(points).query(index.shapes, predicate="dwithin", distance=distance)
        free[blocked] = False
    free = free.reshape(nx+1, ny+1)
    directions = ((-1, 1), (0, 1), (1, 1), (1, 0), (1, -1))
    queue, costs, prev = [], {}, {}
    for k in (1, 2, 3):
        costs[0, 0, k] = 0
        heapq.heappush(queue, (0, 0, 0, k))
    while queue:
        cost, i, j, k = heapq.heappop(queue)
        if cost > costs[i, j, k]:
            continue
        if i == nx and k == 3 and y-j*step <= hi:
            path = [(x-step*i, y-step*j)]
            while (i, j, k) in prev:
                pi, pj, pk = prev[i, j, k]
                if pk != k:
                    path.append((x-step*pi, y-step*pj))
                i, j, k = pi, pj, pk
            return compact([start, *reversed(path)])
        for turn in range(max(0, k-1), min(len(directions), k+2)):
            dx, dy = directions[turn]
            a, b = i+dx, j+dy
            if not (0 <= a <= nx and 0 <= b <= ny and free[a, b]):
                continue
            value = cost + (14 if dx*dy else 10) + 40*(turn != k)
            if value < costs.get((a, b, turn), math.inf):
                costs[a, b, turn] = value
                prev[a, b, turn] = (i, j, k)
                heapq.heappush(queue, (value, a, b, turn))
    return None


def reset_bypass(pads, routes, targets, max_pitch):
    """Reach the PCB5 outer RESET lane without threading through the DQ groups."""
    net = "LP4X_RESET"
    if net not in targets or targets[net]["layer"] != 2:
        return routes
    original = [c for c in routes if c.net == net]
    signal = next(c for c in original if c.role == "signal")
    start = next((c.points[0] for c in original if c.role == "transition"), None)
    if not start or signal.layer != 2:
        return routes
    x = signal.points[-1][0]
    guards = [c for c in routes if c.role == "guard" and c.layer == 2
              and abs(c.points[-1][0]-x) < 1e-6]
    outer = min(guards, key=lambda c: c.points[-1][1])
    high = outer.points[-1][1]
    if targets[net]["lane_mm"] >= high:
        return routes
    fixed = [c for c in routes if c not in (outer, signal) and not (c.net == net and c.role == "neck")]
    # A guard extended to a third GND contact can end at its first dedicated stitch.
    stitches = [c for c in fixed if c.role == "stitch" and c.shape.distance(outer.shape) < 1e-6]
    if len(stitches) >= 2:
        d = min(outer.shape.project(c.shape) for c in stitches)
        points = tuple(p for p in outer.points if outer.shape.project(sh.Point(p)) >= d-1e-6)
        if len(points) >= 2 and outer.shape.length-d >= 0.35:
            outer = Copper("GND", 2, points, GUARD_WIDTH, role="guard")
    fixed.append(outer)
    for hole in fixed:
        a, low = hole.points[0]
        if not (hole.role == "ground" and 0.6 < high-low < 1.1 and 0.5 < a-x <= max_pitch):
            continue
        fence = [Copper("GND", 2, ((a, low), (x, low)), GUARD_WIDTH, role="guard"),
                 via("GND", (x, low), "stitch")]
        obstacles = [c for c in pads + fixed + fence if c.net != net]
        path = corner_path(start, x+0.48, (low+0.29, high-0.29), obstacles)
        if path:
            neck = Copper(net, 2, path, 0.09, role="neck")
            end = Copper(net, 2, (path[-1], (x, path[-1][1])), signal.width)
            trial = fixed + fence + [neck, end]
            if not Index(pads + trial).clashes():
                return trial
    return routes
