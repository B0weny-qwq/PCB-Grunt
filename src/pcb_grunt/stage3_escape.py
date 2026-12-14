"""Local, constraint-selected escape corridors for the RK3576 JLCEDA benchmark."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from functools import cache, cached_property

import numpy as np
import shapely as sh
from ortools.sat.python import cp_model

from .adapters.jlc_escape import Bench, Pad
from .escape_rules import CLEARANCE, DRILL_COPPER, DRILL_GAP, LIMITS, PDN, RULES, TOL
from .ir import StackupPreset

XY = tuple[float, float]
EDGE = 15.5
LAYERS = (1, 2, 16)
SE_PITCH = 0.28
GUARD_WIDTH = PDN["guard_width_mm"]


@dataclass(frozen=True)
class EscapeLayout:
    group_pitch: float
    west_neck_end: float
    west_turn: float
    short_bend_space: float
    near_bga: bool
    edge: float = EDGE

    @property
    def short(self):
        return self.edge < EDGE


GROUPED = EscapeLayout(0.94, 8.55, 8.60, 0.47, False)
GUARDED = EscapeLayout(0.90, 8.05, 8.10, 0.35, True)
SHORT = EscapeLayout(0.84, 8.05, 8.15, 0.35, True, RULES["routing"]["short_escape_limit_mm"])


@dataclass(frozen=True)
class Copper:
    net: str
    layer: int  # 0 = through via
    points: tuple[XY, ...]
    width: float
    drill: float = 0.0
    role: str = "signal"

    @cached_property
    def shape(self):
        return sh.Point(self.points[0]) if len(self.points) == 1 else sh.LineString(self.points)


class Index:
    """Exact centreline distances for round pads, holes and round-ended tracks."""

    def __init__(self, items):
        self.items = items
        self.shapes = np.array([c.shape for c in items], dtype=object)
        self.tree = sh.STRtree(self.shapes)
        self.layer = np.array([c.layer for c in items])
        self.net = np.array([c.net for c in items], dtype=object)
        self.r = np.array([c.width / 2 for c in items])
        self.h = np.array([c.drill / 2 for c in items])
        self.pad = np.array([c.role == "pad" for c in items])

    def clashes(self, other=None, groups=None, *, routing_margin=True):
        """Return colliding item indices, not just bounding box overlaps."""
        other = self if other is None else other
        if not len(self.items) or not len(other.items):
            return []
        radius = self.r.max() + other.r.max() + max(CLEARANCE, DRILL_COPPER, DRILL_GAP)
        i, j = other.tree.query(self.shapes, predicate="dwithin", distance=radius)
        mask = (self.layer[i] == 0) | (other.layer[j] == 0) | (self.layer[i] == other.layer[j])
        if self is other:
            mask &= i < j
        if groups is not None:
            mask &= groups[i] == groups[j]
        i, j = i[mask], j[mask]
        a, b = self.h[i], other.h[j]
        r, s = self.r[i], other.r[j]
        # Original solver retains its conservative centreline margin while placing signals.
        # At physical verification only a real drill contributes a drill-to-copper limit.
        limit = np.maximum.reduce([r + s + CLEARANCE,
                                   np.where((a > 0) | routing_margin, a + s + DRILL_COPPER, 0),
                                   np.where((b > 0) | routing_margin, b + r + DRILL_COPPER, 0)])
        # No via-in-pad, including ground, inactive balls and the source pad itself.
        drill_pad = ((a > 0) & other.pad[j]) | ((b > 0) & self.pad[i])
        limit = np.where((self.net[i] != other.net[j]) | drill_pad, limit, 0)
        limit = np.where((a > 0) & (b > 0), np.maximum(limit, a + b + DRILL_GAP), limit)
        bad = sh.distance(self.shapes[i], other.shapes[j]) < limit - TOL
        return list(zip(i[bad].tolist(), j[bad].tolist()))


@dataclass
class Choice:
    key: str | tuple[str, str]
    cost: int
    copper: list[Copper]

    @property
    def covers(self):
        return (self.key,) if isinstance(self.key, str) else self.key


def feasible(options, fixed: Index, *, check_self=False):
    """Filter candidates against fixed copper and the opposite leg of their own pair."""
    for offset in range(0, len(options), 300):
        batch = options[offset:offset + 300]
        owner = np.repeat(np.arange(len(batch)), [len(o.copper) for o in batch])
        index = Index([c for o in batch for c in o.copper])
        bad = {owner[i] for i, _ in index.clashes(fixed)}
        if check_self:
            bad.update(owner[i] for i, _ in index.clashes(groups=owner))
        for i, opt in enumerate(batch):
            if i not in bad:
                yield opt


def select(options, *, max_per_layer=8):
    """One indivisible candidate per net/pair. Missing routes are explicit, never half a pair."""
    model = cp_model.CpModel()
    by_key = defaultdict(list)
    counts = defaultdict(int)
    kept = []
    variables = []
    for opt in sorted(options, key=lambda o: o.cost):
        group = (opt.key, opt.copper[-1].layer)
        if counts[group] >= max_per_layer:
            continue
        counts[group] += 1
        kept.append(opt)
        variables.append(model.new_bool_var(str(len(kept))))
        for key in opt.covers:
            by_key[key].append(variables[-1])
    for choices in by_key.values():
        model.add_at_most_one(choices)
    index = Index([c for opt in kept for c in opt.copper])
    owner = np.repeat(np.arange(len(kept)), [len(o.copper) for o in kept])
    conflicts = {(int(owner[i]), int(owner[j])) for i, j in index.clashes()
                 if kept[owner[i]].key != kept[owner[j]].key}
    for i, j in sorted(conflicts):
        model.add_at_most_one(variables[i], variables[j])
    model.maximize(sum((100000 * len(o.covers) - o.cost) * v for o, v in zip(kept, variables)))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_deterministic_time = 5
    if solver.solve(model) not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise RuntimeError("No feasible corridor assignment within search limit")
    return {o.key: o.copper for o, v in zip(kept, variables) if solver.value(v)}


def frame(side, point):
    """Convert between board XY and outward / transverse axes."""
    x, y = point
    if side == "W":
        return -x, y
    if side == "E":
        return x, y
    if side == "N":
        return y, x
    return -y, x


def world(side, uv):
    u, v = uv
    return (v, -u) if side == "S" else frame(side, uv)


def compact(points):
    result = []
    for p in points:
        if not result or math.dist(result[-1], p) > 1e-7:
            result.append(p)
    return tuple(result)


def ordered_groups(tracks, pair_of):
    """Partition a sorted lane list without splitting a pair or swapping single-ended nets."""
    @cache
    def partition(i):
        if i == len(tracks):
            return 0, []
        a = tracks[i]
        b = tracks[i + 1] if i + 1 < len(tracks) else None
        if a.net in pair_of:
            if b is None or pair_of.get(b.net) != pair_of[a.net]:
                raise ValueError(f"Separated differential pair at {a.net}")
            cost, tail = partition(i + 2)
            return cost, [(a, b), *tail]
        cost, tail = partition(i + 1)
        best = cost + 5, [(a,), *tail]
        if b and b.net not in pair_of:
            cost, tail = partition(i + 2)
            cost += math.dist(a.points[-1], b.points[-1])
            cost += 1.5 * (a.net.startswith("LP4X_DQ") != b.net.startswith("LP4X_DQ"))
            if a.net.startswith("LP4X_") and a.net[-2:] != b.net[-2:]:
                cost += 2
            if cost < best[0]:
                best = cost, [(a, b), *tail]
        return best

    return partition(0)[1]


def slots(centers, origin, step):
    """Closest strictly increasing grid locations. A common grid lets the two faces share vias."""
    states = {-100: (0, [])}
    for center in centers:
        next_states = {}
        for i in range(-16, 17):
            prev = min((value for j, value in states.items() if j < i), default=None)
            if prev is not None:
                next_states[i] = (prev[0] + (origin + step * (i + 0.5) - center)**2, prev[1] + [i])
        states = next_states
    return min(states.values())[1]


def spread(side, tracks, pair_of, origin, layout):
    """Open a shared guard channel between bundles, with mitered 45-degree pair bends."""
    def lane(c):
        return frame(side, c.points[-1])[1]

    groups = ordered_groups(sorted(tracks, key=lane), pair_of)
    centers = [sum(map(lane, group)) / len(group) for group in groups]
    targets, boundaries = {}, set()
    for group, slot in zip(groups, slots(centers, origin, layout.group_pitch)):
        paired = group[0].net in pair_of
        center = origin + (slot + 0.5) * layout.group_pitch
        pitch = lane(group[-1]) - lane(group[0]) if paired else (0.24 if layout.short else SE_PITCH)
        for i, c in enumerate(group):
            targets[c] = center + (i - (len(group) - 1) / 2) * pitch
        if paired or side == "W":
            boundaries.update((slot, slot + 1))

    result = []
    for sign in (1, -1):
        prev = None
        for c in sorted(tracks, key=lambda t: -sign * lane(t)):
            v, target = lane(c), targets[c]
            if (target >= v) != (sign == 1):
                continue
            start = {"S": 9.04, "W": layout.west_turn, "E": 8.60}[side]
            if layout.near_bga:
                start = max(start, frame(side, c.points[-2])[0] + 0.025)
            if abs(target - v) < 1e-6:
                result.append(c)
                prev = None
                continue
            if prev:
                gap = abs(lane(prev) - v)
                if c.net in pair_of and pair_of[c.net] == pair_of.get(prev.net):
                    # Offset the two vertices by tan(22.5 degrees) * pitch.
                    start = max(start, last + (math.sqrt(2) - 1) * gap)
                else:
                    between = abs(target - targets[prev]) > 0.5
                    if sign * (lane(prev) - target) < 0.25:
                        space = 0.34
                        if between and not layout.short:
                            space = 0.85 if abs(target - v) > 1.0 else layout.short_bend_space
                        elif between:
                            space = layout.short_bend_space
                        start = max(start, last + space - gap)
            last, prev = start, c
            end = start + abs(target - v)
            if end > layout.edge - (0.25 if layout.short else 0.5):
                raise ValueError(f"Insufficient room for {c.net} to leave the fanout")
            jog = [(start, v), (end, target), (EDGE, target)]
            result.append(replace(c, points=compact([*c.points[:-1], *(world(side, p) for p in jog)])))
    return result, [origin + i * layout.group_pitch for i in sorted(boundaries)]


def guard_paths(side, layer, lane, signals, edge):
    """Follow either flanking bend inward, or start on the straight if the BGA is too dense."""
    gate = 8.15 if side != "S" else 8.65
    yield ((gate, lane), (edge, lane))
    for c in signals:
        end, v = frame(side, c.points[-2])
        if abs(v - lane) > 0.50 or c.layer != layer:
            continue
        if len(c.points) < 3:
            continue
        _, old = frame(side, c.points[-3])
        if abs(v - old) < 1e-6:
            continue
        direction = 1 if v > old else -1
        # Offset a parallel diagonal, then trim to the part that really fits.
        for offset in (0.30, 0.28, 0.33):
            bend = end + direction * (lane - v - math.copysign(offset * math.sqrt(2), lane - v))
            if gate < bend < edge:
                yield ((gate, lane - direction * (bend - gate)), (bend, lane), (edge, lane))


def stitched_options(side, layer, lane, tracks, holes, max_pitch, layout):
    """Reuse drills on the overlapping part before placing any on the diverging bend."""
    for path in guard_paths(side, layer, lane, tracks, layout.edge):
        line = sh.LineString([world(side, p) for p in path])
        candidates = list(np.arange(0, line.length - (0.35 if layout.short else 0.5), 0.10))
        candidates.extend(line.project(p.shape) for p in holes if line.distance(p.shape) < 1e-6)
        for d in candidates:
            tip = line.interpolate(d).coords[0]
            points = compact([tip, *(p for p in list(line.coords)[1:]
                                     if frame(side, p)[0] > frame(side, tip)[0])])
            if len(points) < 2 or len(points) == 3 and math.dist(*points[:2]) < 0.15:
                continue
            guard = Copper("GND", layer, points, GUARD_WIDTH, role="guard")
            length = guard.shape.length
            if length < (0.35 if layout.short else 1.5):
                continue
            reused = sorted(guard.shape.project(p.shape) for p in holes if guard.shape.distance(p.shape) < 1e-6)
            anchors = [0, *reused, length]
            distances = []
            if not reused or reused[0] > 1e-6:
                distances.append(0)
            if not reused or length - reused[-1] > 1e-6:
                distances.append(length)
            for a, b in zip(anchors, anchors[1:]):
                n = math.ceil((b - a - 1e-6) / max_pitch)
                distances.extend(a + (b - a) * i / n for i in range(1, n))
            drills = [via("GND", guard.shape.interpolate(t).coords[0], "stitch") for t in distances]
            # Prefer a shared first hole over two nearly coincident through vias.
            cost = round(-100 * length + 38 * len(drills) + 150 * max(0, 4.5 - length))
            yield Choice("GND", cost, [guard, *drills])


def stitch_guards(items, corridors, max_pitch, layout):
    """Grow guards inward from common outlets, checking every drill against all layers."""
    if not 0.5 <= max_pitch <= 2.5:
        raise ValueError("Guard pitch outside the 0.5..2.5 mm experiment range")
    fixed = Index(items)
    holes = []
    guards = []
    for side, layer, lane, tracks in corridors:
        outlet = world(side, (layout.edge, lane))
        nearby = [p for p in holes if abs(frame(side, p.points[0])[1] - lane) < 0.001
                  and math.dist(p.points[0], outlet) < 8]
        options = list(stitched_options(side, layer, lane, tracks, nearby, max_pitch, layout))
        viable = feasible(list(feasible(options, fixed)), Index(holes), check_self=True)
        best = min(viable, key=lambda o: o.cost, default=None)
        if not best:
            raise ValueError(f"No stitched guard at {side} layer {layer} lane {lane:.3f}")
        guards.append(best.copper[0])
        holes.extend(best.copper[1:])
    if layout.near_bga:
        guards = connect_returns(guards, items, fixed, max_pitch, layout.edge)
    roots = [c for c in items if c.role == "ground"]
    return guards + prune_stitches(guards, holes, max_pitch, roots)


def connect_returns(guards, items, fixed, max_pitch, edge=EDGE):
    """Reach actual fanout GND vias through the space between the first bends."""
    roots = [c.points[0] for c in items if c.role == "ground"]
    result = []
    for g in guards:
        side, = [s for s in "WENS" if abs(frame(s, g.points[-1])[0] - edge) < 1e-6]
        u, v = frame(side, g.points[0])
        options = []
        for root in roots:
            a, b = frame(side, root)
            jog = abs(v - b)
            straight = u - a - jog
            if straight < 0 or straight + math.sqrt(2) * jog > max_pitch or jog > 1.0:
                continue
            # End with a straight before a diagonal, never a 90 degree reversal.
            for lead in np.linspace(0, straight, math.ceil(straight / 0.08) + 1):
                tail = straight - lead
                if tail < 0.09 and len(g.points) > 2:
                    continue
                pts = [root, world(side, (a + lead, b)), world(side, (u - tail, v)), *g.points]
                trace = replace(g, points=compact(pts))
                cost = round(100 * (jog - min(u - a, 1.6)) + 5 * len(trace.points))
                options.append(Choice("GND", cost, [trace]))
        best = min(feasible(options, fixed), key=lambda o: o.cost, default=None)
        result.append(best.copper[0] if best else g)
    return result


def prune_stitches(guards, holes, max_pitch, roots=()):
    """Delete only interior stitches whose removal is valid on every sharing layer."""
    positions = defaultdict(list)
    anchors = [*holes, *roots]
    tree = sh.STRtree([h.shape for h in anchors])
    for g in guards:
        row = sorted((g.shape.project(anchors[i].shape), i)
                     for i in tree.query(g.shape, predicate="dwithin", distance=1e-6))
        for _, i in row:
            if i < len(holes):
                positions[i].append(row)
    removed = set()
    for i, rows in positions.items():
        for row in rows:
            active = [(s, j) for s, j in row if j not in removed]
            where = next(k for k, (_, j) in enumerate(active) if j == i)
            if (where == 0 or where == len(active) - 1
                    or active[where+1][0] - active[where-1][0] > max_pitch + 1e-6):
                break
        else:
            removed.add(i)
    return [h for i, h in enumerate(holes) if i not in removed]


def group_escape(bench, pads, routes, guard_pitch, layout, targets=None):
    pair_of = {net: key for key, pair in bench.pairs.items() for net in pair.values()}
    sides = defaultdict(list)
    result = []
    for c in routes:
        if c.role in ("pair", "signal") and bench.ports[c.net] != "N":
            sides[bench.ports[c.net], c.layer].append(c)
        else:
            result.append(c)
    corridors = []
    mid = sum(c.points[-1][1] for c in routes if c.role == "pair" and c.net.startswith("LP4X_CLK")) / 4
    if layout.short:
        return short_outlets(bench, pads, result, sides, pair_of, mid, guard_pitch, layout, targets)
    for (side, layer), tracks in sorted(sides.items()):
        # Keep the clock pairs on opposite sides of the same GND line.
        origin = mid if side == "W" else 0
        spread_tracks, lanes = spread(side, tracks, pair_of, origin, layout)
        result.extend(spread_tracks)
        corridors.extend((side, layer, lane, spread_tracks) for lane in lanes)
    copper = pads + result
    conflicts = Index(copper).clashes()
    if conflicts:
        raise ValueError([(copper[i].net, copper[j].net) for i, j in conflicts])
    return result + stitch_guards(copper, corridors, guard_pitch, layout)


def trim_side(side, tracks, lanes, fixed, guard_pitch, layout):
    """Stop just beyond the last bend, leaving enough room for stitched guard ends."""
    last = max(frame(side, c.points[-2])[0] for c in tracks)
    first = min(layout.edge, math.ceil((last + 0.52) * 20) / 20)
    for edge in dict.fromkeys((first, layout.edge)):
        ends = []
        for c in tracks:
            u, v = frame(side, c.points[-2])
            stop = edge if side == "W" or c.role == "pair" else min(edge, u + 0.4)
            if u > stop - 0.2:
                raise ValueError(f"Short escape ends inside bend on {c.net}")
            ends.append(replace(c, points=(*c.points[:-1], world(side, (stop, v)))))
        if not lanes:
            return ends
        try:
            guards = stitch_guards(fixed + ends, lanes, guard_pitch, replace(layout, edge=edge))
        except ValueError:
            if edge == layout.edge:
                raise
            continue
        return ends + guards


def short_outlets(bench, pads, routes, sides, pair_of, mid, guard_pitch, layout, targets):
    from .escape_order import metrics

    north = [c for c in routes if c.role == "signal"]
    result = [c for c in routes if c.role != "signal"]
    result.extend(trim_side("N", north, [], [], guard_pitch, layout))
    for side in "ESW":
        # Shift both layers together so the GND fence can still share through vias.
        phases = (0, -0.2, 0.2, -0.36, 0.36, -0.4, 0.4) if targets and side in "WE" else (0,)
        fixed = pads + result
        options = []
        for phase in phases:
            tracks, lanes = [], []
            origin = (mid if side == "W" else 0) + phase
            try:
                for (s, layer), row in sorted(sides.items()):
                    if s != side:
                        continue
                    spread_row, marks = spread(s, row, pair_of, origin, layout)
                    tracks.extend(spread_row)
                    lanes.extend((s, layer, lane, spread_row) for lane in marks)
                candidate = trim_side(side, tracks, lanes, fixed, guard_pitch, layout)
                if Index(fixed + candidate).clashes():
                    raise ValueError(f"Clearance conflict on {side}")
            except ValueError as exc:
                last_error = exc
                continue
            cost = 0
            if len(phases) > 1:
                score = metrics(bench, result + candidate, targets)
                cost = (8 * score["inversions"] + score["projected_crossings"]
                        + 2 * score["detour_mm"] + 0.25 * sum(c.role == "stitch" for c in candidate))
            options.append((cost, candidate))
        if not options:
            raise last_error
        result.extend(min(options, key=lambda item: item[0])[1])
    return result


def solve(bench: Bench, stack: StackupPreset, guard_pitch=2.45, *, layout=SHORT, targets=None):
    pads, routes = breakout(bench, stack, layout, targets=targets)
    if targets:
        from .escape_order import refine

        routes = refine(bench, stack, layout, pads, routes, targets)
        # Slightly tighter outlet grid after reference-guided layer selection.
        layout = replace(layout, group_pitch=0.83)
    return pads, group_escape(bench, pads, routes, guard_pitch, layout, targets)


def via(net, xy, role):
    return Copper(net, 0, (xy,), LIMITS["via_pad_mm"], LIMITS["via_drill_mm"], role)


def sites(pad):
    """One short diagonal to each interstice, with alternatives at pitch boundaries."""
    x, y = pad.xy
    for step in (0.30, 0.275, 0.325):
        for dx, dy in ((1, 1), (-1, 1), (1, -1), (-1, -1)):
            yield replace(pad, xy=(x + dx * step, y + dy * step))
    for step in (0.4, 0.6):
        for dx, dy in ((1, 0), (0, 1), (-1, 0), (0, -1)):
            yield replace(pad, xy=(x + dx * step, y + dy * step))


def dogbone(pad, site, role, width):
    return [Copper(pad.net, 1, (pad.xy, site.xy), width, role=role + "_lead"),
            via(pad.net, site.xy, role)]


def access_sites(pads, fixed, role, width):
    candidates = [Choice(p.ball, i, dogbone(p, site, role, width))
                  for p in pads for i, site in enumerate(sites(p))]
    found = defaultdict(dict)
    for c in feasible(candidates, fixed):
        lead = c.copper[0]
        direction = tuple(np.sign(b-a) for a, b in zip(*lead.points))
        # Keep the first feasible pitch in each quadrant.
        found[c.key].setdefault(direction, c.copper)
    return {k: list(row.values()) for k, row in found.items()}


def protect_returns(options, returns):
    """Reserve a witness return for balls in the path of one or more pairs."""
    rows = [(key, route) for key, sites_ in returns.items() for route in sites_]
    fixed = Index([item for key, route in rows for item in route])
    touched = set()
    for opt in options:
        blocked = defaultdict(set)
        for _, j in Index(opt.copper).clashes(fixed):
            blocked[rows[j // 2][0]].add(j // 2)
        touched.update(blocked)
        opt.cost += sum(round(25 * len(lost) / len(returns[key])) for key, lost in blocked.items())
        yield opt
    for key in sorted(touched):
        for route in returns[key]:
            yield Choice(key, 0, route)


def launch(pad, side, layer, lane, target, width, *, gate, pair=False, lead=0):
    """45 degree launch, then a straight, constant-width controlled corridor."""
    u, v = frame(side, pad.xy)
    turn = u + lead + abs(lane - v)
    end = max(gate, turn + 0.15)
    local = [(u, v), (u + lead, v), (turn, lane), (end, lane)]
    local.extend([(end + abs(target - lane), target), (EDGE, target)])
    points = compact(world(side, p) for p in local)
    route = []
    if pair:
        route.append(Copper(pad.net, layer, points, width, role="pair"))
    else:
        route.append(Copper(pad.net, layer, points[:-1], 0.09, role="neck"))
        route.append(Copper(pad.net, layer, points[-2:], width))
    return route


def pair_choices(name, pads, side, stack, clock_mid, layout, access):
    """Keep both polarities together through layer choice, pitch conversion and egress."""
    front, rear = sorted(pads, key=lambda p: -frame(side, p.xy)[0])
    _, a = frame(side, front.xy)
    profile = stack.impedance_profiles["DIFF_90_USB" if name.startswith("USB") else "DIFF_100_HS"]
    gate = 8.15 if side in "EW" else 8.65
    for layer in LAYERS:
        width = profile.outer_width_mm if layer in (1, 2) else profile.inner_width_mm
        gap = profile.outer_gap_mm if layer in (1, 2) else profile.inner_gap_mm
        pitch = width + gap
        if layer != 1:
            for left in access.get(front.ball, []):
                for right in access.get(rear.ball, []):
                    f, r = (replace(p, xy=leg[1].points[0])
                            for p, leg in ((front, left), (rear, right)))
                    _, y1 = frame(side, f.xy)
                    _, y2 = frame(side, r.xy)
                    for sign in (-1, 1) if abs(y2-y1) < 0.05 else (math.copysign(1, y2-y1),):
                        for first in (y1, y2-sign*pitch, (y1+y2-sign*pitch)/2):
                            second = first + sign * pitch
                            t1 = launch(f, side, layer, first, first, width, gate=gate, pair=True)
                            t2 = launch(r, side, layer, second, second, width, gate=gate, pair=True)
                            l1 = left[0].shape.length + t1[0].shape.length
                            l2 = right[0].shape.length + t2[0].shape.length
                            cost = round(80 * abs(l1-l2) + 25 * (abs(first-y1) + abs(second-y2)))
                            cost += 250 if layer == 2 else 1200
                            yield Choice(name, cost, [*left, *right, *t1, *t2])
            continue
        _, b = frame(side, rear.xy)
        for sign in (-1, 1):
            for shift in (0, -0.275, 0.275, -0.30, 0.30, -0.15, 0.15):
                for step in (0.275, 0.30, 0.325, pitch):
                    first, second = a + shift, a + shift + sign * step
                    center = (first + second) / 2
                    if name.startswith("LP4X_CLK"):
                        center = clock_mid + math.copysign(layout.group_pitch / 2, a - clock_mid)
                    tracks = launch(front, side, layer, first, center - sign * pitch / 2,
                                    width, gate=gate, pair=True)
                    tracks += launch(rear, side, layer, second, center + sign * pitch / 2,
                                     width, gate=gate, pair=True)
                    lengths = [x.shape.length for x in tracks if x.layer]
                    cost = round(80 * abs(lengths[0] - lengths[1]) + 25 * (abs(shift) + abs(second - b)))
                    cost += round(abs(step - pitch) * 150)
                    yield Choice(name, cost, tracks)


def strobe(net):
    """The LP4X data byte is associated with one DQS pair, not a second DQ leg."""
    match = re.fullmatch(r"LP4X_(DQ|DMI)(\d+)_([AB])", net)
    if match:
        kind, number, channel = match.groups()
        index = int(number) // (8 if kind == "DQ" else 1)
        return f"LP4X_DQS{index}_{channel}"
    return None


def single_choices(pad, side, stack, rows, preferred, layout, access):
    _, v = frame(side, pad.xy)
    profile = stack.impedance_profiles["SE_50"]
    gate = {"W": layout.west_neck_end, "E": 8.55}.get(side, 9.0)
    for layer in LAYERS:
        width = profile.outer_width_mm if layer in (1, 2) else profile.inner_width_mm
        offsets = [0, 0.275, -0.275, 0.30, -0.30, 0.325, -0.325, 0.25, -0.25,
                   0.20, -0.20, 0.40, -0.40, 0.60, -0.60, 0.90, -0.90]
        if layer == 1:
            offsets += [mid - v for mid in rows if abs(mid - v) < 0.7]
        else:
            offsets = [0, 0.30, -0.30, 0.275, -0.275, 0.60, -0.60, 0.90, -0.90]
        for lead in ([[]] if layer == 1 else access.get(pad.ball, [])):
            start = replace(pad, xy=lead[-1].points[0]) if lead else pad
            for offset in dict.fromkeys(offsets):
                lane = frame(side, start.xy)[1] + offset
                cost = round(abs(offset) * 50) + {1: 0, 2: 200, 16: 1200}[layer]
                if layout.near_bga and preferred is not None and layer != preferred:
                    cost += 205
                if layer != 1 and pad.net.startswith(("LP4X_A0", "LP4X_A1")):
                    cost += 100
                route = launch(start, side, layer, lane, lane, width, gate=gate)
                yield Choice(pad.net, cost, [*lead, *route])


def ground_choices(ground, signals, access):
    """Local only: max two ground balls per hole. No chaining, no sharing of supply rails."""
    transitions = [c.points[0] for c in signals if c.role == "transition"]
    for i, p in enumerate(ground):
        for route in access.get(p.ball, []):
            yield Choice(p.ball, 110, route)
        x, y = p.xy
        for q in ground[:i]:
            d = math.dist(p.xy, q.xy)
            dx, dy = q.xy[0] - x, q.xy[1] - y
            if d > 0.66 or min(abs(dx), abs(dy)) > 0.002:
                continue
            # Maintain separate returns immediately beside a signal transition where possible.
            close = any(min(math.dist(p.xy, t), math.dist(q.xy, t)) < 0.67 for t in transitions)
            for sign in (-1, 1):
                xy = (x + (dx + sign * dy) / 2, y + (dy - sign * dx) / 2)
                yield Choice((p.ball, q.ball), 125 + 90 * close, [
                    Copper("GND", 1, (p.xy, xy, q.xy), 0.16, role="bridge"),
                    via("GND", xy, "ground")])


def move_returns(selected, choices, fixed):
    """Move a return only if no signal transition loses ground proximity."""
    keys = [key for key, route in selected.items() if route[-1].role == "ground"]
    signals = [c.points[0] for c in fixed if c.role == "transition"]
    if len(keys) < 2 or not signals:
        return
    candidates = defaultdict(list)
    for opt in feasible([o for o in choices if o.key in selected], Index(fixed)):
        candidates[opt.key].append(opt.copper)
    centers = np.array([selected[key][-1].points[0] for key in keys])
    distances = np.linalg.norm(centers[:, None, :] - signals, axis=2)
    for i, key in enumerate(keys):
        best = distances.min(axis=0)
        others = np.delete(centers, i, axis=0)
        baseline = np.delete(distances, i, axis=0).min(axis=0)
        for route in candidates[key]:
            site = route[-1].points[0]
            # All other movable features are GND, so only drill spacing can conflict.
            if np.linalg.norm(others - site, axis=1).min() < route[-1].drill + 0.20 - 1e-6:
                continue
            candidate = np.linalg.norm(np.asarray(signals) - site, axis=1)
            nearest = np.minimum(candidate, baseline)
            if np.all(nearest <= best + 1e-6) and nearest.sum() < best.sum() - 1e-6:
                selected[key] = route
                centers[i], distances[i], best = site, candidate, nearest


def outer_channels(pads: list[Pad], side, depth=1):
    """Try gaps in each staggered row separately; the copper check filters blocked lanes."""
    rows = defaultdict(list)
    for pad in pads:
        u, v = frame(side, pad.xy)
        rows[round(u, 2)].append(v)
    channels = set()
    for u in sorted(rows, reverse=True)[:depth]:
        row = sorted(rows[u])
        channels.update((v + w) / 2 for v, w in zip(row, row[1:]) if w - v > 0.52)
    return sorted(channels)


def breakout(bench: Bench, stack: StackupPreset, layout=GROUPED, *, targets=None):
    pads = [Copper(p.net, 1, (p.xy,), p.diameter, role="pad") for p in bench.pads]
    by_net = {p.net: p for p in bench.pads if p.net in bench.ports}
    ground = [p for p in bench.pads if p.net == "GND"]
    power = [p for p in bench.pads if p.net and p.net != "GND" and p.net not in by_net]
    fixed = Index(pads)
    access = access_sites(by_net.values(), fixed, "transition", 0.09)
    clock_mid = sum(by_net[bench.pairs["LP4X_CLK_" + ch]["n"]].xy[1] for ch in "AB") / 2
    paired = {n for pair in bench.pairs.values() for n in pair.values()}
    options = []
    for name, pair in sorted(bench.pairs.items()):
        p, n = by_net[pair["p"]], by_net[pair["n"]]
        side = bench.ports[p.net]
        if bench.ports[n.net] != side:
            raise ValueError(f"{name} split across board edges")
        for option in pair_choices(name, [p, n], side, stack, clock_mid, layout, access):
            if targets and p.net in targets and n.net in targets:
                a, b = option.copper[-2:]
                actual = frame(side, a.points[-1])[1] - frame(side, b.points[-1])[1]
                desired = targets[a.net]["lane_mm"] - targets[b.net]["lane_mm"]
                option.cost += 140 * (actual * desired < 0)
            options.append(option)
    returns = access_sites(ground, fixed, "ground", 0.145)
    initial = select(protect_returns(feasible(options, fixed, check_self=True), returns), max_per_layer=20)
    pairs = {key: route for key, route in initial.items() if key in bench.pairs}
    if pairs.keys() != bench.pairs.keys():
        raise ValueError(f"No paired corridor: {sorted(bench.pairs.keys() - pairs.keys())}")
    pair_routes = [c for items in pairs.values() for c in items]
    occupied = Index(pads + pair_routes)
    returns = access_sites(ground, occupied, "ground", 0.145)
    ground_opts = list(feasible(list(ground_choices(ground, pair_routes, returns)), occupied))
    power_sites = access_sites(power, occupied, "power", 0.16)
    power_opts = [Choice(k, 100, route) for k, sites_ in power_sites.items() for route in sites_]
    singles = [p for n, p in by_net.items() if n not in paired]
    rows = {side: outer_channels(bench.pads, side, depth=3)
            for side in "NSEW"}
    paired_layers = {name: items[-1].layer for name, items in pairs.items()}
    choices = []
    for p in singles:
        side = bench.ports[p.net]
        preferred = paired_layers.get(strobe(p.net))
        target = targets.get(p.net) if targets else None
        if target and target["layer"] in (1, 2):
            preferred = target["layer"]
        for option in single_choices(p, side, stack, rows[side], preferred, layout, access):
            if target:
                c = option.copper[-1]
                lane = frame(side, c.points[-1])[1]
                option.cost += round(45 * abs(lane - target["lane_mm"]))
            choices.append(option)
    selected = select([*feasible(choices, occupied), *ground_opts, *power_opts], max_per_layer=12)
    covered = {ball for key in selected for ball in ([key] if isinstance(key, str) else key)}
    missing = {p.ball for p in ground + power} - covered
    absent = by_net.keys() - paired - covered
    if missing or absent:
        raise ValueError(f"No off-pad escape for balls {sorted(missing)}, nets {sorted(absent)}")
    fixed_routes = [c for items in selected.values() if items[-1].role != "ground" for c in items]
    move_returns(selected, ground_opts, pads + pair_routes + fixed_routes)
    routes = pair_routes + [c for items in selected.values() for c in items]
    return pads, routes
