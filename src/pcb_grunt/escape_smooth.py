"""Refit short ball-to-exit paths between fixed vias and stitched guard rows."""

from collections import Counter, defaultdict
from dataclasses import replace
from itertools import product
import math

import shapely as sh

from .adapters.rk3576_reference import bus
from .escape_order import check_order
from .stage3_escape import Index, frame, world


def simplify(points):
    """Join collinear primitives without cutting a corner or backtracking."""
    result = []
    for p in points:
        if result and math.dist(result[-1], p) < 1e-7:
            continue
        if len(result) >= 2:
            a, b = result[-2:]
            if abs(math.dist(a, b) + math.dist(b, p) - math.dist(a, p)) < 1e-9:
                result.pop()
        result.append(p)
    return tuple(result)


def paths(c, side):
    """In outward coordinates, keep the pad/via fixed and try at most two diagonals."""
    pts = [frame(side, p) for p in c.points]
    (u, v), (end, target) = pts[0], pts[-1]
    yield c
    if c.role == "pair":
        # Absorb tiny pitch corrections into the existing common 45-degree bend.
        if len(pts) >= 5:
            i = 1 if abs(pts[1][1]-v) > 1e-6 else 0
            lane = pts[i][1]
            turn = pts[-2][0] - abs(target-lane)
            if turn > pts[i][0] and abs(lane-pts[-3][1]) < 0.04:
                row = [*pts[:i+1], (turn, lane), *pts[-2:]]
                yield replace(c, points=simplify(world(side, p) for p in row))
        return
    first = pts[1][1]
    lanes = {first, v, target}
    if c.layer in (2, 16):
        # Recenter tracks between the 0.55/0.60 mm pitch through holes.
        lanes.update(first + d for d in (-0.025, -0.0125, 0.0125, 0.025))
    if c.layer == 16:
        lanes.update(v + d for d in (-0.6, -0.3, -0.2875, 0.2875, 0.3, 0.6))
    for lane in sorted(lanes):
        head = u + abs(lane-v)
        if head > end-0.2:
            continue
        row = [(u, v), (head, lane)]
        if abs(target-lane) < 1e-7:
            yield replace(c, points=simplify(world(side, p) for p in [*row, (end, target)]))
            continue
        # A near-straight single-ended lane may snap to the original launch row.
        if abs(lane-target) <= 0.12:
            yield replace(c, points=simplify(world(side, p) for p in [*row, (end, lane)]))
        rise = abs(target-lane)
        join = pts[-2][0]
        turns = {join, pts[-3][0]+rise if len(pts) > 2 else head+rise}
        if c.layer == 16:
            turns.update(i/40 for i in range(math.ceil(40*(head+rise+0.2)), int(40*(end-0.2))+1))
        else:
            turns.update(join+d for d in (-0.4, -0.2, -0.1, -0.05, 0.05, 0.1, 0.2))
        for finish in sorted(turns):
            if finish-rise < head+0.15 or finish > end-0.2:
                continue
            tail = [(finish-rise, lane), (finish, target), (end, target)]
            yield replace(c, points=simplify(world(side, p) for p in [*row, *tail]))


def cost(c, base, side):
    pts = [frame(side, p) for p in c.points]
    segments = [math.dist(p, q) for p, q in zip(pts, pts[1:])]
    short = sum(max(0, 0.18-s) for s in segments)
    shift = math.dist(c.points[-1], base.points[-1])
    move = abs(pts[-2][0]-frame(side, base.points[-2])[0])
    return (len(pts)*0.42 + sum(segments) + 4*short + shift*3
            + (0.35*pts[-2][0] if c.layer == 16 else 0.22*move))


def parallel_error(a, b, side):
    """Parallel 45s require a stagger of pitch * (sqrt(2)-1) at the final elbow."""
    if min(len(a.points), len(b.points)) < 3:
        return 0
    (x, v), (y, w) = (frame(side, c.points[-2]) for c in (a, b))
    da, db = (frame(side, c.points[-2])[1]-frame(side, c.points[-3])[1] for c in (a, b))
    if da*db <= 0:
        return 0
    return abs((x-y) + math.copysign(math.sqrt(2)-1, da)*(v-w))


def fit_group(side, group, fixed, targets, bench, nominal):
    obstacles = Index(fixed)
    crosses = [c for c in fixed if c.layer and c.layer != group[0].layer and bus(c.net)]
    tree = sh.STRtree([c.shape for c in crosses])

    def count(c):
        return len({crosses[j].net for j in tree.query(c.shape, predicate="dwithin", distance=1e-6)})

    candidates = []
    for c in group:
        pool = list(dict.fromkeys(paths(c, side)))
        if c.role != "pair":
            widths = (nominal.inner_width_mm, 0.1) if c.layer == 16 else (
                nominal.outer_width_mm, nominal.inner_width_mm, 0.1)
            pool = [replace(p, width=w) for w in widths for p in pool]
        blocked = {i for i, _ in Index(pool).clashes(obstacles)}
        old_cross = count(c) if bus(c.net) else 0
        valid = []
        for i, p in enumerate(pool):
            if i in blocked:
                continue
            if c.net in targets and p.points[-1] != c.points[-1]:
                try:
                    check_order(bench, fixed + [p if q.net == c.net else q for q in group], targets)
                except ValueError:
                    continue
            delta = count(p)-old_cross if bus(c.net) else 0
            if delta > 0:
                continue
            valid.append((cost(p, c, side)+0.18*delta, p))
        # Keep different elbow locations, not just multiple near-identical lanes
        # that all block the second trace at the same bend.
        options = defaultdict(list)
        for item in sorted(valid, key=lambda row: row[0]):
            p = item[1]
            key = (p.width, round(frame(side, p.points[-2])[0], 2))
            if len(options[key]) < 2 or p.points == c.points:
                options[key].append(item)
        candidates.append([opt for row in options.values() for opt in row])
    best, chosen = math.inf, None
    for combo in product(*candidates):
        score = sum(price for price, _ in combo)
        tracks = [c for _, c in combo]
        if len(tracks) == 2:
            a, b = tracks
            if a.width != b.width:
                continue
            score += 5*parallel_error(a, b, side)
        if tracks[0].role != "pair":
            score -= 55*tracks[0].width
        if score >= best:
            continue
        if len(tracks) == 2 and Index(tracks).clashes():
            continue
        if any(c.points[-1] != p.points[-1] for c, p in zip(tracks, group)):
            try:
                check_order(bench, fixed + tracks, targets)
            except ValueError:
                continue
        best, chosen = score, tracks
    if chosen is None:
        raise ValueError(f"No clear continuous width for {[c.net for c in group]}")
    return chosen


def smooth(bench, pads, routes, targets, stack):
    nominal = stack.impedance_profiles["SE_50"]
    necks = {c.net: c for c in routes if c.role == "neck"}
    fixed, rows, tracks = [], defaultdict(list), {}
    for c in routes:
        if c.role == "neck":
            continue
        if c.role not in ("pair", "signal"):
            fixed.append(c)
            continue
        side = bench.ports[c.net]
        if c.role == "signal":
            neck = necks[c.net]
            if neck.layer != c.layer or neck.points[-1] != c.points[0]:
                raise ValueError(f"Unexpected launch at {c.net}")
            c = replace(c, points=neck.points + c.points[1:], width=0.1)
        tracks[c.net] = replace(c, points=simplify(c.points))
        rows[side, c.layer].append((frame(side, c.points[-1])[1], c.net))
    if Index(pads + fixed + list(tracks.values())).clashes():
        raise ValueError("Seed not clear at the minimum continuous width")
    for (side, _), row in sorted(rows.items()):
        pending = sorted(row, reverse=True)
        while pending:
            lane, name = pending.pop()
            group = [name]
            if pending and side != "N" and pending[-1][0] - lane < 0.3:
                group.append(pending.pop()[1])
            current = [tracks[n] for n in group]
            other = pads + fixed + [c for n, c in tracks.items() if n not in group]
            for c in fit_group(side, current, other, targets, bench, nominal):
                tracks[c.net] = c
    return fixed + list(tracks.values())


def signal_quality(routes):
    """Measure actual turns, not straight continuations between serialized primitives."""
    by_layer = defaultdict(set)
    paths = defaultdict(list)
    widths = Counter()
    for c in routes:
        if c.role not in ("signal", "neck", "pair"):
            continue
        by_layer[c.net, c.layer].add(round(c.width, 5))
        paths[c.net, c.layer].extend(c.points)
        if c.role == "signal":
            widths[round(c.width, 5)] += 1
    polylines = [simplify(points) for points in paths.values()]
    bends = sum(len(pts)-2 for pts in polylines)
    small = sum(math.dist(p, q) < 0.1-1e-6 for pts in polylines for p, q in zip(pts, pts[1:]))
    return dict(signal_paths=len(by_layer), width_steps=sum(len(w)>1 for w in by_layer.values()),
                bends=bends, segments_below_0_1_mm=small, single_ended_widths_mm=dict(widths))
