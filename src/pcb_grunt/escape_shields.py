"""Follow DDR breakouts inward from stitched ground rails, with fixed signal copper."""

from collections import Counter
from dataclasses import replace
import math

import numpy as np
import shapely as sh
from shapely.ops import nearest_points, substring

from .escape_ground import link_paths, pin_conflicts
from .escape_returns import clear_sites
from .escape_rules import CLEARANCE, DRILL_COPPER, PDN
from .stage3_escape import Copper, Index, via


STEP = PDN["ddr_wrap_grid_mm"]
DEPTH = PDN["ddr_wrap_depth_x_mm"]
ENTRY = PDN["ddr_wrap_entry_x_mm"]


def west_guards(routes):
    return [c for c in routes if c.role == "guard" and c.points[-1][0] < -9
            and c.points[-1][1] == c.points[-2][1]]


def clearance(guard, xs, ys, nearby):
    """Signed gap to other nets, accounting for drill clearance on every layer."""
    x, y = xs[:, None], ys[None, :]
    space = np.full((len(xs), len(ys)), 1.)
    for c in nearby:
        if c.layer not in (0, guard.layer):
            continue
        radius = guard.width/2 + max(c.width/2 + CLEARANCE, c.drill/2 + DRILL_COPPER if c.drill else 0)
        for (a, b), (u, v) in zip(c.points, c.points[1:] or c.points):
            dx, dy = u-a, v-b
            if dx or dy:
                t = np.clip(((x-a)*dx + (y-b)*dy)/(dx*dx+dy*dy), 0, 1)
                d = np.sqrt((x-a-t*dx)**2 + (y-b-t*dy)**2)
            else:
                d = np.sqrt((x-a)**2+(y-b)**2)
            np.minimum(space, d-radius, out=space)
    return space


def corridor(guard, nearby):
    """Dynamic program on inward 0/45 degree steps; turns cost more than straight runs."""
    x, y = guard.points[0]
    xs = x + STEP*np.arange(1 + int((DEPTH-x)/STEP))
    ys = y + STEP*np.arange(-72, 73)
    gaps = clearance(guard, xs, ys, nearby)
    score = np.full((*gaps.shape, 3), np.inf)
    prev = np.zeros(score.shape, dtype=np.int8)
    score[0, 72, 1] = 0
    turn = np.array([[0, 10, np.inf], [10, 0, 10], [np.inf, 10, 0]])
    for i in range(1, len(xs)):
        for k, step in enumerate((-1, 0, 1)):
            src = slice(max(0, -step), len(ys)-max(0, step))
            dst = slice(max(0, step), len(ys)-max(0, -step))
            options = score[i-1, src] + turn[k]
            prev[i, dst, k] = np.argmin(options, axis=1)
            score[i, dst, k] = options.min(axis=1) + (1.4142 if step else 1)
        # Prefer the middle of a neck over scraping a pad for a shorter diagonal.
        score[i] += np.maximum(0, 0.048-gaps[i, :, None])*20
        score[i, gaps[i] < 0.0006] = np.inf
    return xs, ys, score, prev


def rewind(grid, i, j, k):
    xs, ys, _, prev = grid
    result = [(float(xs[i]), float(ys[j]))]
    while i:
        old = int(prev[i, j, k])
        j -= k-1
        i -= 1
        if k != old or not i:
            result.append((float(xs[i]), float(ys[j])))
        k = old
    return tuple(reversed(result))


def approach(grid, anchor):
    """Snap only the final run to the exact exported pad/via centre."""
    xs, ys, scores, _ = grid
    x, y = anchor
    start = (float(xs[0]), float(ys[len(ys)//2]))
    run = x-start[0]-abs(y-start[1])
    if run > 0.1:
        # A 45-degree jog may need to be split to pass a trace-width step.
        dy = y-start[1]
        for last in (0.075, 0.1, 0.15, 0.2):
            if abs(dy) < last+0.1:
                continue
            lane = y - math.copysign(last, dy)
            for end in (0.3, 0.425, 0.5):
                if end > run-0.25:
                    continue
                for dx in np.arange(0.1, run-end-0.09, 0.025):
                    turn = float(start[0]+dx)
                    yield (start, (turn, start[1]), (turn+abs(dy)-last, lane),
                           (x-end-last, lane), (x-end, y), anchor)
        for dx in np.arange(0, run, STEP):
            first = (float(start[0]+dx), start[1])
            second = (first[0]+abs(y-start[1]), y)
            if x-second[0] >= 0.05:
                yield (start, first, second, anchor) if dx else (start, second, anchor)
    options = []
    for i in np.where((xs < x-0.08) & (xs > x-0.56))[0]:
        for slope in (-1, 0, 1):
            j = round((y - slope*(x-xs[i]) - ys[0])/STEP)
            if not 0 <= j < len(ys):
                continue
            for k in range(3):
                score = scores[i, j, k]
                if np.isfinite(score) and abs(k-1-slope) <= 1:
                    cost = score + (x-xs[i])/STEP*(1.4142 if slope else 1) + 10*(k-1 != slope)
                    options.append((cost, i, j, k))
    seen = set()
    for _, i, j, k in sorted(options):
        row = rewind(grid, i, j, k)
        if row in seen:
            continue
        seen.add(row)
        for tail in link_paths(row[-2], anchor):
            p = row[:-2] + tail
            if len(p) < 3 or math.dist(*p[-2:]) < 0.08:
                continue
            vectors = np.diff(p, axis=0)
            if np.any(np.sum(vectors[1:]*vectors[:-1], axis=1) <= 0):
                continue
            yield p
        # Back up the last elbow to hit the exact arrival lane.
        if len(row) >= 3:
            a, b = row[-3:-1]
            if abs(b[1]-a[1]) > 1e-6 and abs(b[1]-y) < 0.03:
                joint = (a[0]+abs(a[1]-y), y)
                if joint[0] < x-0.05:
                    yield row[:-2]+(joint, anchor)


def routing_cost(line):
    lengths = [math.dist(a, b) for a, b in zip(line.points, line.points[1:])]
    return sum(lengths) + len(lengths)*0.14 + 4*sum(max(0, 0.11-d) for d in lengths)


def narrow_entry(g, holes, obstacles, pitch):
    """Try sub-grid offsets on the last straight between a signal barrel and a neck."""
    a = g.points[0]
    options = []
    for x, y in sorted(holes):
        if not ENTRY <= x <= DEPTH or not 0.1 < abs(y-a[1]) < 0.9:
            continue
        for dy in (0.1, 0.105, 0.11, 0.125, 0.15):
            lane = y+math.copysign(dy, y-a[1])
            rise = abs(lane-a[1])
            for turn in np.arange(a[0]+0.1, x-dy-rise-0.1, STEP):
                points = (a, (float(turn), a[1]), (float(turn+rise), lane), (x-dy, lane), (x, y))
                c = Copper("GND", g.layer, points, g.width, role="shield")
                if c.shape.length <= pitch:
                    options.append(c)
    blocked = {i for i, _ in Index(options).clashes(obstacles, routing_margin=False)}
    return min((s for i, s in enumerate(options) if i not in blocked), key=routing_cost, default=None)


def land_on_stitch(g, grid, fixed, obstacles, pitch):
    """Use only reachable grid points. Require room for a through hole on every layer."""
    xs, ys, score, _ = grid
    best = score.min(axis=2)
    i, j = np.where(np.isfinite(best) & (xs[:, None] >= ENTRY) &
                    (xs[:, None]-xs[0]+0.4142*abs(ys[None, :]-g.points[0][1]) <= pitch))
    sites = clear_sites(np.column_stack((xs[i], ys[j])), fixed)
    if not len(sites):
        return
    i, j = np.rint((sites-[xs[0], ys[0]])/STEP).astype(int).T
    # Prefer a straight entry beyond the first bend, not two closely spaced vias at the edge.
    costs = best[i, j] + 1.4*np.maximum(0, -7.65-sites[:, 0])/STEP
    for k in np.argsort(costs, kind="stable")[:40]:
        points = rewind(grid, i[k], j[k], score[i[k], j[k]].argmin())
        c = Copper("GND", g.layer, points, g.width, role="shield")
        if c.shape.length <= pitch and not Index([c]).clashes(obstacles, routing_margin=False):
            return c, via("GND", points[-1], "shield_stitch")


def merge_trunks(lines, obstacles):
    """At converging ends, route one branch into the other's exact centreline."""
    result = []
    for line in lines:
        for main in result:
            if main.layer != line.layer or main.points[-1] != line.points[-1]:
                continue
            # Extend a straight or diagonal by at most 0.12 mm to meet a near-parallel run.
            for k, (a, b) in enumerate(zip(line.points, line.points[1:])):
                scale = 0.12/math.dist(a, b)
                tip = tuple(q+(q-p)*scale for p, q in zip(a, b))
                hit = sh.LineString([a, tip]).intersection(main.shape)
                if hit.is_empty:
                    continue
                pt = nearest_points(sh.Point(a), hit)[1].coords[0]
                if math.dist(a, pt) < 0.01 or math.dist(pt, main.points[-1]) < 0.12:
                    continue
                branch = replace(line, points=line.points[:k+1]+(pt,))
                if not Index([branch]).clashes(obstacles, routing_margin=False):
                    line = branch
                    break
        result.append(line)
    return result


def shared_path(s, lines):
    for main in lines:
        end = sh.Point(s.points[-1])
        if (main is s or main.layer != s.layer or end.distance(main.shape) > 1e-6 or
                end.distance(sh.Point(main.points[-1])) < 1e-6):
            continue
        tail = substring(main.shape, main.shape.project(end), main.shape.length)
        return replace(s, points=s.points+tuple(tail.coords)[1:])
    return s


def stitch_site(s, fixed, pitch, leads):
    total = s.shape.length + leads.get(s.points[-1], 0)
    sites = np.arange(max(total-pitch+0.001, 0.35), min(s.shape.length, pitch), 0.005)
    points = sh.get_coordinates(sh.line_interpolate_point(s.shape, sites))
    legal = clear_sites(points, fixed)
    if len(legal):
        pt = min(legal, key=lambda p: abs(s.shape.project(sh.Point(p))-total/2))
        return via("GND", tuple(map(float, pt)), "shield_stitch")


def choose_path(options, fixed, obstacles, pitch, leads, holes):
    """Prefer a direct via path, then slide the first elbow to open a stitch site."""
    for s in options:
        if s.shape.length+leads.get(s.points[-1], 0) <= pitch:
            return s
        for pt in holes:
            if s.shape.distance(sh.Point(pt)) < 1e-6:
                at = s.shape.project(sh.Point(pt))
                if max(at, s.shape.length+leads.get(s.points[-1], 0)-at) <= pitch:
                    return s
    for s in options[:20]:
        if stitch_site(s, fixed, pitch, leads):
            return s
        if len(s.points) < 5:
            continue
        a, b, c, d = s.points[:4]
        if abs(a[1]-b[1])+abs(c[1]-d[1]) > 1e-6:
            continue
        for dx in np.arange(0.025, min(d[0]-c[0]-0.06, 0.4), 0.025):
            moved = ((float(b[0]+dx), b[1]), (float(c[0]+dx), c[1]))
            trial = replace(s, points=(a, *moved, *s.points[3:]))
            if (not Index([trial]).clashes(obstacles, routing_margin=False)
                    and stitch_site(trial, fixed, pitch, leads)):
                return trial
    return options[0]


def intermediate_stitches(lines, fixed, pitch, leads):
    """Split long intervals on actual ground copper only; never count a nearby unconnected via."""
    holes = []
    reserved = [h for h in fixed if h.role == "shield_stitch"]
    for line in lines:
        s = shared_path(line, lines)
        total = s.shape.length + leads.get(s.points[-1], 0)
        if total <= pitch or any(h.shape.distance(s.shape) < 1e-6 for h in reserved+holes):
            continue
        if hole := stitch_site(s, Index(fixed+holes), pitch, leads):
            holes.append(hole)
    return holes


def extend(bench, pads, routes, reference, pitch):
    """A guard extension starts at a real stitch and ends at a ground pad or through via."""
    disputed = pin_conflicts(bench, reference)
    forbidden = {p.xy for p in bench.pads if p.ball in disputed}
    for c in routes:
        if c.role in ("bridge", "ground_lead") and forbidden.intersection(c.points):
            forbidden.update(c.points)
    landings = {p.xy for p in bench.pads if p.net == "GND" and p.ball not in disputed}
    holes = {c.points[0] for c in routes if c.drill and c.net == "GND"} - forbidden
    leads = {p: math.dist(p, c.points[1]) for c in routes if c.role in ("bridge", "ground_lead")
             for p in (c.points[0], c.points[-1]) if p in landings}
    fixed = [replace(c, net="") if c.net == "GND" else c for c in pads + routes
             if c.net != "GND" or forbidden.intersection(c.points)]
    obstacles = Index(fixed)
    reserved = [tuple(p) for p in PDN["return_seed_adjustments_mm"]["shared_stitches_xy"]]
    result, added = [], [via("GND", pt, "shield_stitch") for pt in reserved]
    drilling = Index(pads + routes + added)
    for g in west_guards(routes):
        x, y = g.points[0]
        if x >= ENTRY or abs(g.points[1][0]-x) < 1e-6:
            continue
        box = sh.box(x-0.4, y-2.2, DEPTH+0.4, y+2.2)
        nearby = [fixed[i] for i in obstacles.tree.query(box)]
        grid = corridor(g, nearby)
        choices = []
        # Top paths continue through shared stitches to the GND ball when possible.
        for pt in sorted(holes | (landings if g.layer == 1 else set(reserved))):
            if not ENTRY <= pt[0] <= DEPTH or abs(pt[1]-y) > 1.8:
                continue
            i = min(len(grid[0])-1, round((pt[0]-x)/STEP))
            j = round((pt[1]-y)/STEP)+72
            if not np.isfinite(grid[2][max(0, i-5):i+1, max(j-6,0):j+7]).any():
                continue
            for path in approach(grid, pt):
                c = Copper("GND", g.layer, path, g.width, role="shield")
                cost = routing_cost(c) + (0.55 if pt in holes and g.layer == 1 else 0)
                choices.append((cost, c))
        blocked = {i for i, _ in Index([c for _, c in choices]).clashes(obstacles, routing_margin=False)}
        legal = sorted((cost, i) for i, (cost, _) in enumerate(choices) if i not in blocked)
        if legal:
            options = [choices[i][1] for _, i in legal[:160]]
            result.append(choose_path(options, drilling, obstacles, pitch, leads, reserved))
        elif link := narrow_entry(g, holes, obstacles, pitch):
            result.append(link)
        elif landing := land_on_stitch(g, grid, drilling, obstacles, pitch):
            line, hole = landing
            holes.add(hole.points[0])
            added.append(hole)
            drilling = Index(pads + routes + added)
            result.append(line)
    result = merge_trunks(result, obstacles)
    added += intermediate_stitches(result, pads + routes + added, pitch, leads)
    return routes + result + added


def group_coverage(bench, copper, report):
    """Count the two distinct flanks of each non-empty west outlet group, ignoring ZQ loads."""
    groups = []
    for layer in sorted({r["layer"] for r in report}):
        rows = sorted((r for r in report if r["layer"] == layer), key=lambda r: r["lane_mm"])
        lanes = sorted((c.points[-1][1], c.net) for c in copper if c.layer == layer and
                       c.role in ("pair", "signal") and c.net.startswith("LP4X_") and bench.ports[c.net] == "W")
        for a, b in zip(rows, rows[1:]):
            nets = [net for y, net in lanes if a["lane_mm"] < y < b["lane_mm"]]
            if not nets:
                continue
            sides = [r for r in (a, b) if r["status"] != "outlet_only"]
            groups.append(dict(layer=layer, nets=nets, flanks_mm=[a["lane_mm"], b["lane_mm"]],
                               reached=len(sides), within_pitch=sum(not r["pitch_review"] for r in sides)))
    return dict(groups=len(groups), both_reached=sum(r["reached"] == 2 for r in groups),
                both_within_pitch=sum(r["within_pitch"] == 2 for r in groups),
                one_reached=sum(r["reached"] == 1 for r in groups), rows=groups)


def shield_audit(bench, copper, pitch):
    """Measure from inner stitch to actual via, including the lead beyond a ground ball."""
    guards = west_guards(copper)
    lines = [s for s in copper if s.role == "shield"]
    links = {(s.layer, s.points[0]): s for s in lines}
    holes = [c for c in copper if c.net == "GND" and c.drill]
    tree = sh.STRtree([h.shape for h in holes])
    pads = [p for p in bench.pads if p.net == "GND"]
    leads = [c for c in copper if c.net == "GND" and c.layer == 1 and c.role in ("bridge", "ground_lead")]
    report, used = [], Counter()
    for g in guards:
        x, y = g.points[0]
        row = dict(layer=g.layer, lane_mm=round(g.points[-1][1], 5), from_mm=(x,y))
        report.append(row)
        if g.net != "GND" or not tree.query(sh.Point(x, y), predicate="dwithin", distance=1e-6).size:
            raise ValueError("Missing outlet ground stitch")
        s = links.pop((g.layer, g.points[0]), None)
        if s is None:
            row["status"] = "existing" if x >= ENTRY else "outlet_only"
            if x >= ENTRY:
                pos = sorted(g.shape.project(holes[i].shape)
                             for i in tree.query(g.shape, predicate="dwithin", distance=1e-6))
                if len(pos) < 2 or g.shape.length-pos[-1] > 1e-6:
                    raise ValueError("Missing outer stitch on existing guard")
                gap = max(b-a for a, b in zip(pos, pos[1:]))
                row.update(to_mm=(x, y), via_interval_mm=round(gap, 5), pitch_review=gap > pitch+1e-6)
            continue
        original = s
        s = shared_path(s, lines)
        if s is not original:
            row["junction_mm"] = original.points[-1]
        if s.net != "GND" or s.drill or s.points[-1][0] < ENTRY:
            raise ValueError("Invalid inward GND guard")
        hits = tree.query(s.shape, predicate="dwithin", distance=1e-6)
        used.update(hits)
        pos = sorted(s.shape.project(holes[i].shape) for i in hits)
        if not pos or pos[0] > 1e-6:
            raise ValueError("Guard extension missing outlet stitch")
        end = s.points[-1]
        if s.shape.length-pos[-1] > 1e-6:
            ball = next((p for p in pads if math.dist(p.xy, end) < 1e-6), None)
            if not ball or s.layer != 1:
                raise ValueError("Shield must end on a ground via or a top ground ball")
            row["ball"] = ball.ball
            lead = min((math.dist(end, c.points[1]) for c in leads
                        if end in (c.points[0], c.points[-1]) and
                        tree.query(sh.Point(c.points[1]), predicate="dwithin", distance=1e-6).size),
                       default=None)
            if lead is None:
                raise ValueError(f"No adjacent via at {ball.ball}")
            pos.append(s.shape.length + lead)
        gap = max(b-a for a,b in zip(pos, pos[1:]))
        row.update(status="extended", to_mm=end, length_mm=round(s.shape.length, 5),
                   via_interval_mm=round(gap, 5), pitch_review=gap > pitch+1e-6)
    if links or sum(s.role == "shield" for s in copper) != sum(r["status"] == "extended" for r in report):
        raise ValueError("Duplicate or orphan shield")
    if any(i not in used for i, h in enumerate(holes) if h.role == "shield_stitch"):
        raise ValueError("Orphan DDR shield stitch")
    counts = Counter(r["status"] for r in report)
    reached = counts["extended"] + counts["existing"]
    review = sum(r.get("pitch_review", False) for r in report)
    additions = [dict(xy_mm=h.points[0], served_rails=used[i]) for i, h in enumerate(holes)
                 if h.role == "shield_stitch"]
    return dict(rails=len(guards), reached=reached, outlet_only=counts["outlet_only"], pitch_review=review,
                reached_within_pitch=reached-review, added_stitches=additions,
                by_group=group_coverage(bench, copper, report), rows=report)
