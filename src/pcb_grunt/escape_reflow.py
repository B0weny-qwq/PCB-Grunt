"""Short fanout repair with joint lane, transition and return-via choices."""

from collections import defaultdict
from dataclasses import replace
from itertools import combinations
import math

import numpy as np
from ortools.sat.python import cp_model
import shapely as sh

from .adapters.rk3576_reference import bus
from .escape_order import lanes_of, metrics
from .escape_returns import add_returns, constrain_returns, uncovered
from .stage3_escape import Choice, Copper, Index, compact, dogbone, feasible, frame, outer_channels, sites, world


def outlets(side, fixed):
    if side != "W":
        return {}
    # Preserve the existing guard pairs, including shared through vias.
    slots = defaultdict(list)
    for layer in (1, 2):
        row = sorted((c.points[-1][1], c.role) for c in fixed
                     if c.layer == layer and c.points[-1][0] < -9 and c.role in ("guard", "pair"))
        for (a, x), (b, y) in zip(row, row[1:]):
            if x == y == "guard" and 0.8 < b-a < 0.9:
                slots[layer].extend([a+0.295, (a+b)/2, b-0.295])
    return slots


def inner_fences(fixed):
    """A short inner guard can reuse the exact two drills from an outer guard."""
    rows = defaultdict(list)
    anchors = {c.points[0] for c in fixed if c.role == "stitch"}
    for c in fixed:
        if c.role == "guard" and c.points[-1][0] < -9 and c.layer in (1, 2):
            y = c.points[-1][1]
            for pt in c.points[:-1]:
                if pt in anchors and abs(pt[1]-y) < 1e-6 and pt[0]-c.points[-1][0] >= 0.35:
                    rows[y].append(Copper("GND", 16, (pt, c.points[-1]), c.width, role="guard"))
    return {y: min(row, key=lambda c: c.shape.length) for y, row in rows.items()}


def launch_options(pad, side, old, slots, rows, obstacles, inner_width=None):
    """Try alternative dogbones and launch lanes, keeping a straight exit after the bend."""
    end, target = frame(side, old[-1].points[-1])
    gate = {"W": 8.05, "N": 9, "S": 9, "E": 8.55}[side]
    leads = [Choice(pad.net, 0, dogbone(pad, s, "transition", 0.09)) for s in sites(pad)]
    necks = []
    passages = set()
    if side == "W" and inner_width:
        # Between two adjacent via barrels there may be only a few microns of lane freedom.
        columns = defaultdict(list)
        for c in obstacles.items:
            if c.drill and -8.2 < c.points[0][0] < pad.xy[0] and abs(c.points[0][1]-pad.xy[1]) < 1.6:
                columns[round(c.points[0][0], 1)].append(c.points[0][1])
        for column in columns.values():
            values = sorted(column)
            for a, b in zip(values, values[1:]):
                if 0.54 <= b-a < 0.6:
                    passages.add((a+b)/2)
    for lead in [[], *(opt.copper for opt in feasible(leads, obstacles))]:
        start = lead[-1].points[0] if lead else pad.xy
        layer = 2 if lead else 1
        u, v = frame(side, start)
        lanes = {v + sign*delta for delta in (0, 0.275, 0.3, 0.55, 0.6, 0.9) for sign in (-1, 1)}
        if side == "N":
            lanes.update(v + sign*x for x in (0.15, 0.225, 0.35, 0.4, 0.5, 0.75) for sign in (-1, 1))
        if layer == 1:
            lanes.update(x for x in rows if abs(x-v) <= 0.7)
        else:
            lanes.update(x for x in passages if abs(x-v) <= 0.95)
        for lane in sorted(lanes):
            turn = u + abs(v-lane)
            stop = max(gate, turn+0.1)
            if stop > end-0.22:
                continue
            points = compact([start, world(side, (turn, lane)), world(side, (stop, lane))])
            neck = Copper(pad.net, layer, points, 0.09, role="neck")
            necks.append(Choice(pad.net, 0, [*lead, neck]))
            if inner_width and lead and side == "W":
                early = max(7.25, turn+0.1)
                points = compact([start, world(side, (turn, lane)), world(side, (early, lane))])
                necks.append(Choice(pad.net, 0, [*lead, Copper(pad.net, 16, points, 0.09, role="neck")]))
    options = []
    for prefix in feasible(necks, obstacles):
        neck = prefix.copper[-1]
        u, v = frame(side, neck.points[-1])
        lanes = slots[neck.layer] if side == "W" else [v] if side == "N" else [target]
        for lane in lanes:
            if abs(lane-v) > end-u-0.2 or (neck.layer == 16 and abs(lane-target) > 2.2):
                continue
            leads = (0, 0.1, 0.25, 0.45, 0.65)
            if neck.layer == 16:
                leads = (*leads, 0.85, 1.05, 1.25)
            for lead in leads if abs(lane-v) > 0.001 else (0,):
                last = u + lead + abs(lane-v)
                if last > end-0.2:
                    continue
                points = compact(world(side, pt) for pt in [(u, v), (u+lead, v), (last, lane), (end, lane)])
                line = Copper(pad.net, neck.layer, points, inner_width if neck.layer == 16 else old[-1].width)
                options.append(Choice(pad.net, 0, [*prefix.copper, line]))
    return feasible(options, obstacles)


def alternatives(bench, pads, routes, selected, side, *, inner_width=None, inner_nets=(), diversity=1,
                 late_bends=False):
    old = defaultdict(list)
    fixed = []
    for c in routes:
        if c.net in selected:
            old[c.net].append(c)
        elif c.role != "return":
            fixed.append(c)
    rows = outer_channels(bench.pads, side, 3)
    slots = outlets(side, fixed)
    auxiliary = []
    if inner_width and side == "W":
        guards = inner_fences(fixed)
        fences = sorted(guards)
        auxiliary = list(guards.values())
        for a, b in zip(fences, fences[1:]):
            if 0.8 < b-a < 0.9:
                slots[16].extend([a+0.295, (a+b)/2, b-0.295])
    obstacles = Index(pads + fixed + auxiliary)
    options = []
    for pad in bench.pads:
        if pad.net not in selected:
            continue
        net = pad.net
        original = old[net]
        assert original[-1].role == "signal" and bench.ports[net] == side
        grouped = defaultdict(list)
        options.append(Choice(net, 0, original))
        for opt in launch_options(pad, side, original, slots, rows, obstacles,
                                  inner_width if net in inner_nets else None):
            c = opt.copper[-1]
            key = (c.layer, tuple(round(v, 4) for v in c.points[-1]),
                   opt.copper[0].points[-1] if c.layer != 1 else None)
            grouped[key].append(opt)
        for items in grouped.values():
            items.sort(key=lambda o: (sum(c.shape.length for c in o.copper), len(o.copper[-1].points)))
            if items[0].copper[-1].layer == 16:
                seen = set()
                for item in items:
                    turn = round(item.copper[-2].points[-1][1], 2)
                    if turn in seen:
                        continue
                    options.append(item)
                    seen.add(turn)
                    if late_bends:
                        # Another line can require the same lane to stay straight for longer.
                        last = max((x for x in items if x.copper[-2] == item.copper[-2]),
                                   key=lambda x: -x.copper[-1].points[-2][0])
                        if last != item:
                            options.append(last)
                    if len(seen) >= diversity:
                        break
            else:
                options.extend(items[:4])
    return fixed, options


def ordered_options(bench, fixed, options, targets):
    """Remove impossible outlet choices by propagating the order along each reference row."""
    lanes = lanes_of(bench, fixed)
    for opt in options:
        lanes[opt.key] = None
    rows = defaultdict(list)
    for n in lanes:
        if n in targets:
            rows[bus(n), targets[n]["layer"]].append(n)
    positions = defaultdict(set)
    for opt in options:
        v = frame(bench.ports[opt.key], opt.copper[-1].points[-1])[1]
        positions[opt.key].add(v)
    for row in rows.values():
        for sign in (1, -1):
            prev = -math.inf
            for n in sorted(row, key=lambda n: sign*targets[n]["lane_mm"]):
                if lanes[n] is not None:
                    prev = max(prev, sign*lanes[n])
                else:
                    positions[n] = {v for v in positions[n] if sign*v >= prev+0.1}
                    if not positions[n]:
                        return []
                    prev = min(sign*v for v in positions[n])
    return [o for o in options if frame(bench.ports[o.key], o.copper[-1].points[-1])[1] in positions[o.key]]


def choose(bench, pads, fixed, options, targets, *, strict=False, ordered=False):
    if ordered:
        options = ordered_options(bench, fixed, options, targets)
        if not options:
            return None
    model = cp_model.CpModel()
    active = [model.new_bool_var("") for _ in options]
    by_net = defaultdict(list)
    costs = []
    fixed_lanes = lanes_of(bench, fixed)
    traces = [c for c in fixed if c.layer and bus(c.net)]
    tree = sh.STRtree([c.shape for c in traces])
    lanes = []
    for i, opt in enumerate(options):
        n = opt.key
        c = opt.copper[-1]
        lane = frame(bench.ports[n], c.points[-1])[1]
        lanes.append(round(10000*lane))
        length = sum(w.shape.length for w in opt.copper)
        cross = {traces[j].net for w in opt.copper if w.layer
                 for j in tree.query(w.shape, predicate="dwithin", distance=1e-6) if traces[j].layer != w.layer}
        cost = round(1000*length) + 320*len(cross) + 5000*(c.layer != 1) + 25000*(c.layer == 16)
        if n in targets:
            tgt = targets[n]
            cost += 2800*(c.layer != tgt["layer"]) + round(80*abs(lane-tgt["lane_mm"]))
            for m, y in fixed_lanes.items():
                if m in targets and bus(m) == bus(n) and targets[m]["layer"] == tgt["layer"]:
                    if abs(lane-y) < 0.1 or (lane-y)*(tgt["lane_mm"]-targets[m]["lane_mm"]) <= 1e-6:
                        cost += 200000
        costs.append((cost + 40*bool(by_net[n]))*active[i])
        by_net[n].append(i)
    positions = {}
    groups = {}
    for n, ids in by_net.items():
        model.add_exactly_one(active[i] for i in ids)
        positions[n] = sum(lanes[i]*active[i] for i in ids)
        owner = np.repeat(ids, [len(options[i].copper) for i in ids])
        groups[n] = Index([w for i in ids for w in options[i].copper]), owner
    for n, m in combinations(by_net, 2):
        a, x = groups[n]
        b, y = groups[m]
        for i, j in sorted({(int(x[u]), int(y[v])) for u, v in a.clashes(b)}):
            model.add_at_most_one(active[i], active[j])
        if n not in targets or m not in targets or bus(n) != bus(m) or targets[n]["layer"] != targets[m]["layer"]:
            continue
        higher, lower = sorted((n, m), key=lambda k: -targets[k]["lane_mm"])
        ordered_pair = model.add(positions[higher] >= positions[lower]+1000)
        if not ordered:
            inverted = model.new_bool_var("")
            ordered_pair.only_enforce_if(~inverted)
            costs.append(200000*inverted)
    returns, prices = constrain_returns(model, pads + fixed, options, active, strict=strict)
    model.minimize(sum(costs) + sum(prices))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_deterministic_time = 2
    if solver.solve(model) not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
        return None
    result = (fixed + [c for i, opt in enumerate(options) if solver.value(active[i]) for c in opt.copper]
              + [c for var, c in returns if solver.value(var)])
    fences = inner_fences(result)
    for c in tuple(result):
        if c.layer == 16 and c.role == "signal":
            for y, guard in fences.items():
                if abs(c.points[-1][1]-y) < 0.55 and guard not in result:
                    result.append(guard)
    return result


def free_power_site(bench, pads, routes, hole):
    """Keep one short lead per supply ball, but try the other free quadrants."""
    nearby = {c.net for c in routes if c.role == "power" and c.shape.distance(hole.shape) < 1}
    for pad in bench.pads:
        if pad.net not in nearby:
            continue
        fixed = [c for c in routes if c.net != pad.net and c.role != "return"]
        options = [Choice(pad.net, 0, dogbone(pad, s, "power", 0.16)) for s in sites(pad)]
        for opt in feasible(options, Index(pads + fixed)):
            candidate, missing = add_returns(pads, fixed + opt.copper)
            if hole not in missing:
                return candidate
    return routes


def pair_launches(routes, pair):
    """Vary the two dogbone lengths without changing the coupled corridor or polarity."""
    yield routes
    members = [c for c in routes if c.net in pair.values()]
    if len(members) != 6:
        return
    for n in pair.values():
        lead, drill, line = [c for c in members if c.net == n]
        if (lead.role, drill.role, line.role) != ("transition_lead", "transition", "pair"):
            continue
        x, y = lead.points[0]
        u, v = drill.points[0]
        for step in (0.275, 0.325):
            site = (x + math.copysign(step, u-x), y + math.copysign(step, v-y))
            lane = line.points[1][1]
            first = (site[0]-abs(site[1]-lane), lane)
            if first[0] <= line.points[2][0]:
                continue
            moved = [replace(lead, points=(lead.points[0], site)), replace(drill, points=(site,)),
                     replace(line, points=compact([site, first, *line.points[2:]]))]
            yield [c for c in routes if c.net != n] + moved


def reflow(bench, pads, routes, targets, stack):
    """PCB5-specific repair windows. Their outlets and vias are selected from geometry."""
    width = stack.impedance_profiles["SE_50"].inner_width_mm
    routes, missing = add_returns(pads, routes)
    for hole in missing:
        routes = free_power_site(bench, pads, routes, hole)

    def window(names, inner="", diversity=1, *, ordered=True, pair=None):
        nonlocal routes
        selected = set(names.split())
        side = bench.ports[next(iter(selected))]
        variants = pair_launches(routes, bench.pairs[pair]) if pair else [routes]
        for variant in variants:
            base = [c for c in variant if c.role != "return"]
            if Index(pads + [c for c in base if c.net not in selected]).clashes():
                continue
            fixed, choices = alternatives(bench, pads, base, selected, side, inner_width=width,
                                          inner_nets=inner.split(), diversity=diversity, late_bends=bool(pair))
            result = choose(bench, pads, fixed, choices, targets, strict=not uncovered(routes), ordered=ordered)
            if not result or Index(pads + result).clashes():
                continue
            if len(uncovered(result)) > len(uncovered(routes)):
                continue
            if metrics(bench, result, targets)["inversions"] <= metrics(bench, routes, targets)["inversions"]:
                routes = result
                return

    window("CLK_32K_IN SYS_I2C0_SDA PMIC_SPI2_CSN0 PMIC_SPI2_CLK")
    window("ETH1_TXD0_M0 ETH1_MDC_M0 ETH1_MDIO_M0 ETH1_MCLK_M0 ETH1_TXCLK_M0")
    window("ETH0_RXD0_M0 ETH0_RXCTL_M0 ETH0_RXD1_M0 ETH0_RXCLK_M0 ETH_CLK0_25M_OUT_M0 ETH1_MDC_M0")
    window("LP4X_DQ12_B LP4X_DQ7_B")
    window("LP4X_A2_A LP4X_A5_A LP4X_CSN0_A LP4X_CSN1_A LP4X_DQ4_A LP4X_DQ5_A LP4X_DQ7_A LP4X_DQ6_A",
           "LP4X_A5_A LP4X_A2_A LP4X_CSN0_A LP4X_CSN1_A LP4X_DQ4_A LP4X_DQ5_A", 4)
    window("LP4X_DQ10_B LP4X_DQ11_B LP4X_DQ6_B LP4X_DMI0_B",
           "LP4X_DQ6_B LP4X_DMI0_B", 6, pair="LP4X_DQS1_B")
    window("LP4X_DMI1_B LP4X_DQ15_B LP4X_DQ14_B LP4X_DQ13_B LP4X_DQ12_B LP4X_DQ7_B",
           "LP4X_DMI1_B LP4X_DQ15_B LP4X_DQ13_B LP4X_DQ7_B", 4)
    window("LP4X_A3_B LP4X_A2_B LP4X_A4_B LP4X_CSN0_B LP4X_A5_B LP4X_CSN1_B",
           "LP4X_A3_B LP4X_CSN0_B LP4X_A2_B LP4X_A5_B", 6)
    window("LP4X_A0_A LP4X_A1_A LP4X_CKE0_A LP4X_CKE1_A LP4X_CKE1_B LP4X_A4_A",
           "LP4X_CKE1_B LP4X_A4_A LP4X_CKE1_A", 3)
    routes, missing = add_returns(pads, routes)
    if missing:
        raise ValueError(f"Uncovered signal transitions: {[c.net for c in missing]}")
    return routes
