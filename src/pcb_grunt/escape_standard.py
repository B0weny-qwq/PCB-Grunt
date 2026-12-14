"""Partial RK3576 breakout using 12/18 mil through vias. All search coordinates are mil."""

from collections import defaultdict
from dataclasses import replace
import heapq
from itertools import combinations, product
import math

import numpy as np
from ortools.sat.python import cp_model
import shapely as sh

from .adapters.jlc_escape import MIL
from .adapters.rk3576_reference import bus
from .escape_ground import components, mesh_links
from .escape_rules import RULES
from .stage3_escape import Choice, Copper, Index, compact, frame, world


DRILL, OUTER = 12, 18
HOLE_CU, HOLE_GAP = 7.874, 11.811
GAP, PAD_GAP, PAIR_GAP = 4.0157, 4, 5.9843
EDGE = dict(W=370, E=370, N=388, S=388)
REVIEW = set(RULES["release"]["review_balls"])


def scale(c, factor):
    return replace(c, points=tuple((x*factor, y*factor) for x, y in c.points),
                   width=c.width*factor, drill=c.drill*factor)


class MilIndex(Index):
    def clashes(self, other=None, groups=None, *, hole_smd=HOLE_CU, hole_gap=HOLE_GAP):
        if other is None:
            other = self
        if not len(self.items) or not len(other.items):
            return []
        radius = self.r.max()+other.r.max()+max(hole_gap, HOLE_CU, hole_smd)
        a, b = other.tree.query(self.shapes, predicate="dwithin", distance=radius)
        take = (self.layer[a] == 0) | (other.layer[b] == 0) | (self.layer[a] == other.layer[b])
        if self is other:
            take &= a < b
        if groups is not None:
            take &= groups[a] == groups[b]
        a, b = a[take], b[take]
        h, k, r, s = self.h[a], other.h[b], self.r[a], other.r[b]
        pads = self.pad[a] | other.pad[b]
        holes = (h > 0) | (k > 0)
        foreign = (self.net[a] != other.net[b]) | (self.net[a] == "")
        limits = np.where(foreign | (holes & pads), r+s+np.where(pads | holes, PAD_GAP, GAP), 0)
        drill_gap = np.where(pads, hole_smd, HOLE_CU)
        limits = np.maximum(limits, np.where(foreign & (h > 0), h+s+drill_gap, 0))
        limits = np.maximum(limits, np.where(foreign & (k > 0), k+r+drill_gap, 0))
        limits = np.maximum(limits, np.where((h > 0) & (k > 0), h+k+hole_gap, 0))
        bad = sh.distance(self.shapes[a], other.shapes[b]) < limits-1e-5
        return list(zip(a[bad].tolist(), b[bad].tolist()))


def legal(options, fixed, internal=False):
    for start in range(0, len(options), 300):
        batch = options[start:start+300]
        index = MilIndex([c for o in batch for c in o.copper])
        group = np.repeat(np.arange(len(batch)), [len(o.copper) for o in batch])
        bad = {group[i] for i, _ in index.clashes(fixed)}
        if internal:
            bad.update(group[i] for i, _ in index.clashes(groups=group))
        yield from (o for i, o in enumerate(batch) if i not in bad)


def select(options, ports, targets):
    """Forbid order inversions even when two routes use different layers."""
    model = cp_model.CpModel()
    var = [model.new_bool_var(f"x{i}") for i in range(len(options))]
    by_key, lanes = defaultdict(list), defaultdict(list)
    scores = []
    for i, o in enumerate(options):
        by_key[o.key].append(var[i])
        for c in o.copper:
            if c.role in ("pair", "signal") and c.net in targets:
                t = targets[c.net]
                lanes[bus(c.net), t["layer"]].append(
                    (i, c.net, frame(ports[c.net], c.points[-1])[1], t["lane_mm"]))
        score = sum(12500 if bus(n) else 10000 for n in o.covers)
        scores.append((score + (24000 if len(o.covers) == 2 else 0) - o.cost) * var[i])
    for group in by_key.values():
        model.add_at_most_one(group)
    index = MilIndex([c for o in options for c in o.copper])
    ids = np.repeat(np.arange(len(options)), [len(o.copper) for o in options]).tolist()
    blocked = {(ids[i], ids[j]) for i, j in index.clashes() if options[ids[i]].key != options[ids[j]].key}
    for row in lanes.values():
        for (i, n, a, x), (j, m, b, y) in combinations(row, 2):
            if n != m and ((a-b)*(x-y) <= 0 or abs(a-b) < 3.94):
                blocked.add((i, j))
    for i, j in sorted(blocked):
        if i == j:
            model.add(var[i] == 0)
        else:
            model.add_at_most_one(var[i], var[j])
    model.maximize(sum(scores))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_deterministic_time = 4
    if solver.solve(model) not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise RuntimeError("No assignment in time budget")
    return [c for o, v in zip(options, var) if solver.value(v) for c in o.copper]


def via(net, xy, role, *, outer=OUTER):
    return Copper(net, 0, (xy,), outer, DRILL, role)


def sites(pads, *, outer=OUTER):
    """Void centres plus off-centre alternatives for irregular windows and missing balls."""
    centers = np.array([p.xy for p in pads])
    vertices = sh.get_coordinates(sh.voronoi_polygons(sh.MultiPoint(centers), only_edges=True))
    grid = np.mgrid[-344:345:2, -366:367:2].reshape(2, -1).T
    xy = np.unique(np.vstack((vertices.round(4), grid)), axis=0)
    xy = xy[(abs(xy[:, 0]) <= 344) & (abs(xy[:, 1]) <= 366)]
    tree = sh.STRtree(sh.points(centers))
    (idx, _), dist = tree.query_nearest(sh.points(xy), all_matches=False, return_distance=True)
    return sh.STRtree(sh.points(xy[idx[dist >= min(p.diameter for p in pads)/2 + outer/2 + PAD_GAP]]))


def links(a, b):
    dx, dy = b[0]-a[0], b[1]-a[1]
    rise, run = min(abs(dx), abs(dy)), abs(abs(dx)-abs(dy))
    if min(rise, run) < 0.02:
        yield a, b
    elif min(rise, run) >= 3:
        x, y = math.copysign(rise, dx), math.copysign(rise, dy)
        yield a, (a[0]+x, a[1]+y), b
        yield a, (b[0]-x, b[1]-y), b
        if run >= 16:
            u, v = (dx-x)/2, (dy-y)/2
            yield a, (a[0]+u, a[1]+v), (b[0]-u, b[1]-v), b


def leads(p, tree, fixed, role, widths, radius, keep, *, outer=OUTER):
    x, y = p.xy
    pts = {tuple(row) for row in sh.get_coordinates(tree.geometries[
        tree.query(sh.Point(p.xy), predicate="dwithin", distance=radius)])}
    for dx, dy in product(range(-1, 2), repeat=2):
        if dx or dy:
            for r in (18, 19, 20, 22, 24, 26, 30, 34, 38, 44, 48):
                if math.hypot(dx, dy)*r <= radius:
                    pts.add((x+r*dx, y+r*dy))
    holes = [via(p.net, pt, role, outer=outer) for pt in sorted(pts)]
    bad = {i for i, _ in MilIndex(holes).clashes(fixed)}
    paths = [(h, path) for i, h in enumerate(holes) if i not in bad for path in links(p.xy, h.points[0])]
    result = []
    for width in widths:
        traces = [Copper(p.net, 1, path, width, role="lead") for h, path in paths]
        blocked = {i for i, _ in MilIndex(traces).clashes(fixed)}
        for i, line in enumerate(traces):
            if i not in blocked:
                cost = round(line.shape.length + 3*(len(line.points)-2) + (widths[0]-width)*6)
                result.append(Choice(p.ball, cost, [line, paths[i][0]]))
        paths = [paths[i] for i in sorted(blocked)]
    picked = []
    for o in sorted(result, key=lambda q: q.cost):
        pos = o.copper[-1].points[0]
        if all(math.dist(pos, a.copper[-1].points[0]) > 7 for a in picked):
            picked.append(o)
            if len(picked) == keep:
                break
    return picked


def channels(pads, side):
    rows = defaultdict(list)
    for p in pads:
        u, v = frame(side, p.xy)
        rows[round(u, 1)].append(v)
    lanes = set()
    for u in sorted(rows, reverse=True)[:9]:
        row = sorted(rows[u])
        lanes.update((a+b)/2 for a, b in zip(row, row[1:]) if b-a >= 21.5)
    return sorted(lanes)


def top_paths(p, side, lanes, paired, fixed):
    u, v = frame(side, p.xy)
    end = EDGE[side]
    paths = set()
    for y in [v]+[w for w in lanes if 4 < abs(w-v) <= 42]:
        delta = abs(y-v)
        for delay in (0, 5, 10, 12, 16, 21, 24, 32, 35, 47, 59):
            if u+delay+delta > end-10:
                continue
            pts = compact([(u, v), (u+delay, v), (u+delay+delta, y), (end, y)]) if delta else ((u,v),(end,v))
            paths.add(tuple(world(side, t) for t in pts))
            if not delta:
                break
    paths = sorted(paths)
    result = []
    for width in ([5] if paired else [5.42, 4.08]):
        tracks = [Copper(p.net, 1, points, width, role="pair" if paired else "signal") for points in paths]
        blocked = {i for i, _ in MilIndex(tracks).clashes(fixed)}
        for i, c in enumerate(tracks):
            if i not in blocked:
                cost = round(c.shape.length-(end-u) + 4*(len(c.points)-2) + (5.42-width)*10)
                result.append(Choice(p.net, cost, [c]))
        paths = [paths[i] for i in sorted(blocked)]
    return result


def varied(opts, side, limit):
    picks = []
    counts = defaultdict(int)
    for o in sorted(opts, key=lambda q: q.cost):
        c = o.copper[-1]
        key = c.layer, round(frame(side, c.points[-1])[1]/4)
        if counts[key] < 2:
            picks.append(o)
            counts[key] += 1
            if len(picks) == limit:
                break
    return picks


def search_gaps(p, fixed, width, side=None, paired=False, *, outer=OUTER):
    """Walk narrow staggered lanes on a local 1 mil lattice and recheck the exact segments."""
    radius = 122
    span = 2*radius+1
    delta = np.arange(-radius, radius+1)
    x, y = delta[:, None], delta[None, :]
    free = x*x+y*y <= (radius-1)**2
    hole = free & (x*x+y*y >= (p.diameter/2 + outer/2 + PAD_GAP)**2)
    around = fixed.tree.query(sh.Point(p.xy), predicate="dwithin", distance=radius+20)
    for i in around:
        pad = fixed.items[i]
        if pad.net == p.net:
            continue
        a, b = (round(c-o, 6) for c, o in zip(pad.points[0], p.xy))
        xx, yy = [slice(max(0, radius+int(k)-20), radius+int(k)+21) for k in (a,b)]
        d2 = (x[xx]-a)**2 + (y[:, yy]-b)**2
        free[xx, yy] &= d2 >= (pad.width/2+PAD_GAP+width/2)**2
        hole[xx, yy] &= d2 >= (pad.width/2+HOLE_CU+DRILL/2)**2
    limit = (322 if side in ("W","E") else 344) if side else 1000
    launch = frame(side, p.xy)[0] if side else 0
    if not hole.any() and limit-launch > radius:
        return [], []
    delta8 = [(1,0),(1,1),(0,1),(-1,1),(-1,0),(-1,-1),(0,-1),(1,-1)]
    steps = [a*span+b for a, b in delta8]
    start = radius*(span+1)
    heap, seen = [(0, start, -1)], {start: (0, None, -1)}
    free, hole = free.ravel(), hole.ravel()
    found, direct, pts, outlets = [], [], [], []

    def point(pos):
        a, b = divmod(pos, span)
        return p.xy[0]+(a-radius), p.xy[1]+(b-radius)

    def path_to(pos):
        path = [point(pos)]
        while pos != start:
            _, last, turn = seen[pos]
            if turn != seen[last][2]:
                path.append(point(last))
            pos = last
        return tuple(reversed(path))

    while heap and (len(pts)<10 or (side and limit-launch < radius and len(outlets)<3)):
        cost, pos, direction = heapq.heappop(heap)
        if cost != seen[pos][0]:
            continue
        if cost > 1760:
            break
        loc = point(pos)
        u, v = frame(side, loc)
        if side and u >= limit:
            if all(abs(v-t) > 6 for t in outlets):
                end = world(side, (EDGE[side], v))
                path = path_to(pos)
                if frame(side, path[-2])[1] == v:
                    path = path[:-1]
                c = Copper(p.net, 1, path+(end,), width, role="pair" if paired else "signal")
                direct.append(Choice(p.net, round(cost/10+launch-u+24), [c]))
                outlets.append(v)
            continue
        if hole[pos] and len(pts)<10 and all(math.dist(loc, q) >= 9 for q in pts):
            trace = Copper(p.net, 1, path_to(pos), width, role="lead")
            if min(math.dist(a,b) for a,b in zip(trace.points, trace.points[1:])) >= 2:
                found.append(Choice(p.ball, round(cost/10+30), [trace, via(
                    p.net, loc, "transition" if side else "power", outer=outer)]))
                pts.append(loc)
        for k in (range(8) if direction < 0 else (direction, (direction+1)%8, (direction-1)%8)):
            nxt = pos+steps[k]
            if not free[nxt]:
                continue
            new = cost + (14 if k%2 else 10) + (22 if k != direction and direction >= 0 else 0)
            if nxt not in seen or new < seen[nxt][0]:
                seen[nxt] = (new, pos, k)
                heapq.heappush(heap, (new, nxt, k))
    return list(legal(direct, fixed)), list(legal(found, fixed))


def single(p, side, top, access, fixed):
    result = varied(top, side, 9)
    options = []
    for o in access:
        lead, hole = o.copper
        u, v = frame(side, hole.points[0])
        if u > EDGE[side]-16:
            continue
        for layer, dy in product((2, 16), (0, -10, 10, -20, 20)):
            if EDGE[side]-u < abs(dy)+10:
                continue
            points = compact([hole.points[0], world(side, (u+abs(dy), v+dy)), world(side, (EDGE[side], v+dy))])
            c = Copper(p.net, layer, points, lead.width)
            cost = round(o.cost + c.shape.length + 65 + (layer == 16)*12)
            options.append(Choice(p.net, cost, [lead, hole, c]))
    valid = list(legal(options, fixed))
    for lid in (2, 16):
        result.extend(varied((q for q in valid if q.copper[-1].layer == lid), side, 8))
    return result


def pairs(pair, side, top, access, fixed, targets):
    p, n = pair
    result = []
    end = EDGE[side]
    order = 0
    if p in targets and n in targets:
        order = targets[p]["lane_mm"] - targets[n]["lane_mm"]

    def finish(a, b, layer, leads, cost):
        (x, y), (u, v) = frame(side, a[-2]), frame(side, b[-2])
        if abs(y-v) > 54 or (y-v)*order < 0:
            return
        sign = 1 if y > v else -1
        for mid in sorted({(v+y)/2, v+sign*6, y-sign*6}):
            traces = []
            for net, path, start, lane, dest in [(p, a, x, y, mid+sign*6), (n, b, u, v, mid-sign*6)]:
                shift = abs(lane-dest)
                first = max(start, min(end-41, max(x, u)+8))
                if shift < 0.1:
                    points = path
                elif shift < 2 or first+shift > end-10:
                    break
                else:
                    points = compact([*path[:-1], world(side, (first, lane)),
                                      world(side, (first+shift, dest)), world(side, (end, dest))])
                traces.append(Copper(net, layer, points, 5, role="pair"))
            if len(traces) != 2:
                continue
            items = [*leads, *traces]
            lengths = [sum(c.shape.length for c in items if c.net == k) for k in pair]
            skew = abs(lengths[0]-lengths[1])
            if skew > 9.98:
                continue
            if any(a.shape.distance(b.shape) < 5+PAIR_GAP for a, b in combinations(items, 2)
                   if a.net != b.net and a.layer == b.layer and a.layer):
                continue
            result.append(Choice(pair, round(cost + sum(lengths) + 3*skew), items))

    for a, b in product(varied(top[p], side, 14), varied(top[n], side, 14)):
        finish(a.copper[0].points, b.copper[0].points, 1, [], a.cost+b.cost)
    for a, b in product(access[p], access[n]):
        x, y = [o.copper[-1].points[0] for o in (a, b)]
        if math.dist(x, y) < DRILL+HOLE_GAP:
            continue
        paths = [(pt, world(side, (end, frame(side, pt)[1]))) for pt in (x, y)]
        for layer in (2, 16):
            finish(*paths, layer, a.copper+b.copper, 120 + (layer == 16)*12)
    valid = list(legal(result, fixed, internal=True))
    return [o for lid in (1, 2, 16) for o in varied((q for q in valid if q.copper[-1].layer == lid), side, 12)]


def solve(bench, targets):
    pads = [replace(p, xy=tuple(x/MIL for x in p.xy), diameter=p.diameter/MIL) for p in bench.pads]
    fixed = MilIndex([Copper(p.net if p.ball not in REVIEW else "", 1, (p.xy,), p.diameter, role="pad")
                      for p in pads])
    tree = sites(pads)
    paired = {n for pair in bench.pairs.values() for n in pair.values()}
    lanes = {side: channels(pads, side) for side in EDGE}
    top, access, choices = {}, {}, []
    for p in pads:
        if not p.net or p.net == "GND" or p.ball in REVIEW:
            continue
        if p.net not in bench.ports:
            power = leads(p, tree, fixed, "power", [9, 7, 5], 72, 12)
            if len(power) < 4:
                power.extend(search_gaps(p, fixed, 5)[1])
            choices.extend(power)
            continue
        side = bench.ports[p.net]
        is_pair = p.net in paired
        top[p.net] = top_paths(p, side, lanes[side], is_pair, fixed)
        access[p.net] = leads(p, tree, fixed, "transition", [5] if is_pair else [5.42, 4.08], 62, 14)
        if len(access[p.net]) < 4 or not top[p.net]:
            direct, holes = search_gaps(p, fixed, 5 if is_pair else 4.08, side, is_pair)
            top[p.net].extend(direct)
            access[p.net].extend(holes)
        if not is_pair:
            choices.extend(single(p, side, top[p.net], access[p.net], fixed))
    for pair in bench.pairs.values():
        p, n = pair["p"], pair["n"]
        if p in top and n in top:
            choices.extend(pairs((p, n), bench.ports[p], top, access, fixed, targets))
    print("Signal/power choices", len(choices), "pair candidates", sum(len(o.covers)==2 for o in choices),
          "available nets", len({k for o in choices for k in o.covers}), flush=True)
    selected = select(choices, bench.ports, targets)
    ground = ground_grid(pads, tree, fixed, selected)
    guards = shields(fixed, selected, ground)
    routed = selected + ground + guards
    routed.extend(returns(fixed, routed))
    if MilIndex(fixed.items+routed).clashes():
        raise ValueError("Invalid mil routing")
    return [scale(c, MIL) for c in routed]


def returns(fixed, routed):
    """Share plane-to-plane stitches across adjacent transitions when space permits."""
    signals = {c.points[0]:25 if c.net.startswith("LP4X_") else 40 for c in routed if c.role == "transition"}
    anchors = [c.points[0] for c in routed if c.net == "GND" and c.drill]
    missing = [pt for pt in signals if all(math.dist(pt, a)>signals[pt] for a in anchors)]
    if not missing:
        return []
    offsets = [(dx, dy) for dx in range(-70,71,2) for dy in range(-70,71,2)
               if DRILL+HOLE_GAP <= math.hypot(dx,dy) <= 70]
    points = {(round(x)+dx,round(y)+dy) for x,y in missing for dx,dy in offsets}
    # DDR: only a narrow annulus fits between the mechanical pitch and the 25 mil return target.
    for x,y in missing:
        if signals[x,y] == 25:
            for r in (23.85, 24.4, 24.95):
                for a in range(360):
                    points.add((round(x+r*math.cos(math.radians(a)),5), round(y+r*math.sin(math.radians(a)),5)))
    points = sorted(points)
    candidates = [via("GND", pos, "return") for pos in points]
    blocked = {i for i,_ in MilIndex(candidates).clashes(MilIndex(fixed.items+routed))}
    xy = np.array([pt for i,pt in enumerate(points) if i not in blocked])
    if not len(xy):
        return []
    dist = np.linalg.norm(xy[:,None]-missing,axis=2)
    goal = np.array([signals[p] for p in missing])
    limits = np.where(dist.min(axis=0)<=goal, goal, np.minimum(70, dist.min(axis=0)+2))
    uncovered = (dist <= limits).any(axis=0)
    picks = []
    while uncovered.any():
        ok = (dist <= limits) & uncovered
        score = np.where(ok, 200-dist + 500*(goal==25), 0).sum(axis=1)
        if score.max() <= 0:
            break
        i = score.argmax()
        picks.append(i)
        uncovered &= ~ok[i]
        dist[np.linalg.norm(xy-xy[i], axis=1) < DRILL+HOLE_GAP] = np.inf
    return [via("GND", tuple(xy[i].tolist()), "return") for i in picks]


def ground_grid(pads, tree, fixed, selected):
    balls = [p for p in pads if p.net == "GND" and p.ball not in REVIEW]
    occupied = MilIndex(fixed.items+selected)
    obstacles = Index([scale(c, MIL) for c in occupied.items if c.net != "GND"])
    nodes = [tuple(x*MIL for x in p.xy) for p in balls]
    # Use the existing cross-grid topology, then enforce the tighter process on every edge.
    mesh = [scale(c, 1/MIL) for c in mesh_links(nodes, [], obstacles) if c.width >= GAP*MIL]
    bad = {i for i, _ in MilIndex(mesh).clashes(occupied)}
    mesh = [c for i, c in enumerate(mesh) if i not in bad]
    groups = [Copper("GND", 1, (p.xy,), p.diameter, role="pad") for p in balls]+mesh
    roots = {balls[i].ball: root for root, g in enumerate(components(groups)) for i in g if i < len(balls)}
    candidates = []
    transitions = [c.points[0] for c in selected if c.role == "transition"]
    for p in balls:
        for o in leads(p, tree, occupied, "ground", [9, 7, 5], 52, 9):
            pos = o.copper[-1].points[0]
            near = min((math.dist(pos, q) for q in transitions), default=200)
            o.cost += round(min(40, near-24))
            candidates.append(o)
    # Cover each reachable component before adding low-inductance local returns.
    attached, anchors, ground = set(), [], []
    for extra in (False, True):
        for o in sorted(candidates, key=lambda o: o.cost):
            pt = o.copper[-1].points[0]
            if not extra and roots[o.key] in attached:
                continue
            near = any(math.dist(pt, q) < 40 and all(math.dist(a, q)>40 for a in anchors)
                       for q in transitions)
            spacing = HOLE_GAP+DRILL if near or not extra else 55
            if any(math.dist(pt, a) < spacing for a in anchors):
                continue
            attached.add(roots[o.key])
            anchors.append(pt)
            ground.extend(o.copper)
    # Try a second, narrower bridge to a neighbouring grounded island where a
    # full-width grid link was blocked. Do not tie disputed balls into the mesh.
    landed = {p.xy for p in balls if roots[p.ball] in attached}
    for root in sorted(set(roots.values())-attached):
        trials = []
        for p in balls:
            if roots[p.ball] != root:
                continue
            for pt in sorted(landed):
                if math.dist(p.xy, pt) > 74:
                    continue
                for path in links(p.xy, pt):
                    for width in (9, 7, 5):
                        c = Copper("GND", 1, path, width, role="mesh")
                        cost = c.shape.length+6*(len(path)-2)+6*(9-width)
                        trials.append(Choice(p.ball, round(cost), [c]))
        best = min(legal(trials, occupied), key=lambda o:o.cost, default=None)
        if best:
            mesh.extend(best.copper)
            landed.update(p.xy for p in balls if roots[p.ball] == root)
    return mesh+ground


def shields(fixed, selected, ground):
    """Add a return only when both ends physically terminate in GND copper."""
    rails = []
    layers = defaultdict(list)
    for c in selected:
        if c.net.startswith("LP4X_") and c.role in ("signal", "pair"):
            layers[c.layer].append(c.points[-1][1])
    anchors = [c for c in fixed.items+ground if c.net == "GND" and (c.drill or c.role == "pad")]
    occupied = MilIndex(fixed.items+selected+ground)
    for layer, row in sorted(layers.items()):
        row.sort()
        for a, b in zip([row[0]-36]+row, row+[row[-1]+36]):
            if b-a < 17.6:
                continue
            options = []
            for y in sorted({(a+b)/2, a+10, b-10, a+13, b-13}):
                starts = [(c.points[0], []) for c in anchors
                          if (c.drill or layer == 1) and -338 < c.points[0][0] < -262
                          and abs(c.points[0][1]-y) < 14]
                for x in (-306, -316, -326, -334):
                    starts.append(((x, y), [via("GND", (x,y), "stitch")]))
                for start, new in starts:
                    for x in (-375, -388, -401):
                        end = (x, y)
                        dy = abs(start[1]-y)
                        if 0.02 < dy < 3:
                            continue
                        pts = compact([start, (start[0]-dy, y), end]) if dy > 0.02 else (start, end)
                        trace = Copper("GND", layer, pts, 4.08, role="guard")
                        if trace.shape.length > 96:
                            continue
                        cost = round(len(new)*70 + dy + abs(x+375) + abs((a+b)/2-y))
                        options.append(Choice("GND", cost, [*new, trace, via("GND", end, "stitch")]))
            best = min(legal(options, occupied, internal=True), key=lambda o: o.cost, default=None)
            if best:
                rails.extend(best.copper)
                anchors.extend(c for c in best.copper if c.drill)
                occupied = MilIndex(occupied.items+best.copper)
    return rails
