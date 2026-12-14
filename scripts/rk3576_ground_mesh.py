"""Extend the fixed GroundShare breakout through all eligible U1 ground pads."""

import argparse
from collections import Counter, defaultdict
from dataclasses import replace
from hashlib import sha256
import heapq
from itertools import combinations, product
import json
from math import dist
from pathlib import Path
import zipfile

import numpy as np
import shapely as sh

from pcb_grunt.adapters.jlc_escape import Bench, MIL
from pcb_grunt.escape_ground import components, direction
from pcb_grunt.escape_render import artwork
from pcb_grunt.escape_standard import GAP, HOLE_CU, MilIndex, REVIEW, links, scale, sites, via
from pcb_grunt.stage3_escape import Copper
from rk3576_ground_share import GROUND, ROOT, RULE_SEED, SAFE, bank, holes, mil, pad_rule, replace_row
from rk3576_jlc_rules import review
from rk3576_otg1 import write_archive


SOURCE_HASH = "b9bf1f49475af76aa81a655f6f2da9aa1e9e4ddc932cf0c65af344c8e8453fd4"
MESH = ROOT / "ProPrj_RK3576_GroundMesh_Review_2026-12-14.epro2"


def point(xy):
    return tuple(round(t, 6) for t in xy)


def traces(path, width):
    return [Copper("GND", 1, (point(a), point(b)), width, role="bridge") for a, b in zip(path, path[1:])]


def terminate(path, end):
    """Move the last corner to intersect the exact 45/90-degree line through end."""
    if len(path) == 2:
        a = path[0]
        dx, dy = abs(end[0]-a[0]), abs(end[1]-a[1])
        if min(dx, dy, abs(dx-dy)) < .02:
            yield a, end
        return
    a, b, c = path[-3:]
    u, v = b[0]-a[0], b[1]-a[1]
    s, t = c[0]-b[0], c[1]-b[1]
    if u*t == v*s:
        return
    k = ((end[0]-a[0])*t-(end[1]-a[1])*s)/(u*t-v*s)
    corner = point((a[0]+k*u, a[1]+k*v))
    yield (*path[:-2], corner, end)


def distances(lines, starts):
    graph = defaultdict(list)
    for c in lines:
        a, b = map(point, c.points)
        graph[a].append(b)
        graph[b].append(a)
    reached = dict.fromkeys(starts, 0)
    queue = [(0, a) for a in starts]
    heapq.heapify(queue)
    while queue:
        d, a = heapq.heappop(queue)
        if d > reached[a]:
            continue
        for b in graph[a]:
            if (new := d + dist(a, b)) < reached.get(b, float("inf")):
                reached[b] = new
                heapq.heappush(queue, (new, b))
    return reached


class Network:
    def __init__(self, board, gap):
        self.balls = {mil(p.xy): p.ball for p in board.pads if p.net == "GND" and p.ball not in REVIEW}
        self.sites = holes(board)
        self.parent = {a: a for a in self.balls.keys() | self.sites}
        self.dirs = defaultdict(set)
        self.lines = []
        self.routes = []
        self.gap = gap
        reserved = {mil(p.xy) for p in board.pads if p.ball in REVIEW}
        self.fixed = MilIndex([scale(replace(c, net="reserved") if c.role == "pad" and mil(c.points[0]) in reserved
                                     else c, 1/MIL) for c in artwork(board)])
        for c in self.fixed.items:
            if c.net == "GND" and c.layer == 1 and c.role != "pad":
                self.connect(tuple(map(point, c.points)), c.width, seed=True)

    def root(self, a):
        while self.parent[a] != a:
            self.parent[a] = self.parent[self.parent[a]]
            a = self.parent[a]
        return a

    def connect(self, path, width, seed=False):
        a, b = path[0], path[-1]
        self.parent[self.root(b)] = self.root(a)
        for end, other in ((a, path[1]), (b, path[-2])):
            self.dirs[end].add(direction(end, other))
        copper = traces(path, width)
        self.lines.extend(copper)
        if not seed:
            self.routes.extend(copper)

    def options(self, paths, widths=(8, 6, 5)):
        """Test the widest whole link first. No neck-down inside a connection."""
        paths = list(paths)
        for width in widths:
            if not paths:
                return
            tracks = [Copper("GND", 1, path, width) for path in paths]
            bad = {i for i, _ in MilIndex(tracks).clashes(self.fixed, hole_smd=self.gap)}
            for i, c in enumerate(tracks):
                if i not in bad:
                    yield c
            paths = [paths[i] for i in sorted(bad)]

    def clear(self, c):
        a, b = c.points[0], c.points[-1]
        for end, other in ((a, c.points[1]), (b, c.points[-2])):
            if direction(end, other) in self.dirs[end]:
                return False
        return True

    def join(self):
        nodes = sorted(self.parent)
        tree = sh.STRtree(sh.points(nodes))

        def local_links(a, b):
            yield from links(a, b)
            # Adjacent pitches differ at the outer ring. Put the small axial
            # correction at a pad, never in the middle of a diagonal run.
            dx, dy = b[0]-a[0], b[1]-a[1]
            delta = abs(dx)-abs(dy)
            if a in self.balls and b in self.balls and .02 <= abs(delta) < 3 and min(abs(dx), abs(dy)) >= 18:
                x = delta*(1 if dx > 0 else -1) if delta > 0 else 0
                y = -delta*(1 if dy > 0 else -1) if delta < 0 else 0
                yield a, point((a[0]+x, a[1]+y)), b
                yield a, point((b[0]-x, b[1]-y)), b
            if (a in self.sites) != (b in self.sites) and .02 <= min(abs(dx), abs(dy)) < 3:
                pad, site = (a, b) if b in self.sites else (b, a)
                z = site[0]-pad[0], site[1]-pad[1]
                length = min(map(abs, z))
                yield pad, point([t-(length if v > 0 else -length) for t, v in zip(site, z)]), site
            # A power via beside the direct path can block a whole row. Pass
            # the barrel on its open side without leaving the adjacent cell.
            if a in self.balls and b in self.balls and (not dx or not dy) and 21 < dist(a, b) < 26:
                for side in (-6, 6):
                    u, v = (6, side) if dx else (side, 6)
                    s, t = (-6, side) if dx else (side, -6)
                    yield a, point((a[0]+u, a[1]+v)), point((b[0]+s, b[1]+t)), b

        def paths():
            for a, b in combinations(nodes, 2):
                if dist(a, b) > 52 or (a in self.sites and b in self.sites and dist(a, b) > 26):
                    continue
                for path in local_links(a, b):
                    line = sh.LineString(path)
                    near = tree.query(line, predicate="dwithin", distance=13.1)
                    if all(nodes[i] in (a, b) or (nodes[i] in self.balls and line.distance(tree.geometries[i]) >= 10)
                           for i in near):
                        yield path

        def cost(c):
            return c.shape.length + 10*(len(c.points)-2) + 7*(8-c.width), c.points

        candidates = sorted(self.options(paths()), key=cost)
        shortcuts = []
        for c in candidates:
            a, b = c.points[0], c.points[-1]
            if not self.clear(c):
                continue
            if self.root(a) == self.root(b):
                # Complete local mesh cells even when a remote return already exists.
                if c.width != 8 or len(c.points) != 2 or dist(a, b) > 36.3:
                    if (a in self.sites) != (b in self.sites) and c.shape.length <= 42:
                        shortcuts.append(c)
                    continue
                if any(used.intersection({(d-1) % 8, (d+1) % 8})
                       for used, d in ((self.dirs[a], direction(a, b)), (self.dirs[b], direction(b, a)))):
                    continue
            if c.shape.length > 42 and (a in self.sites or b in self.sites):
                continue
            self.connect(c.points, c.width)

        reach = distances(self.lines, self.sites)
        for c in shortcuts:
            pad = c.points[-1] if c.points[0] in self.sites else c.points[0]
            if self.clear(c) and reach[pad] > c.shape.length + 42:
                self.connect(c.points, c.width)
                reach = distances(self.lines, self.sites)

    def anchors(self, board):
        pads = [replace(p, xy=mil(p.xy), diameter=p.diameter/MIL) for p in board.pads]
        pts = {point(p.coords[0]) for p in sites(pads).geometries}
        for x, y in self.balls:
            for dx, dy in product((-1, 0, 1), repeat=2):
                if dx or dy:
                    for r in (12.795, 18, 20, 22, 24, 28, 32, 36, 42, 48, 54, 60):
                        pts.add(point((x+dx*r, y+dy*r)))
        nearby = sh.STRtree(sh.points(list(self.balls)))
        pts = sorted(pts)
        mask = set(nearby.query(sh.points(pts), predicate="dwithin", distance=65)[0])
        holes_ = [via("GND", pts[i], "ground") for i in sorted(mask)]
        bad = {i for i, _ in MilIndex(holes_).clashes(self.fixed, hole_smd=self.gap)}
        free = [c.points[0] for i, c in enumerate(holes_) if i not in bad]
        tree = sh.STRtree(sh.points(free))
        for a in self.balls:
            choices = [free[i] for i in tree.query(sh.Point(a), predicate="dwithin", distance=65)]
            choices.sort(key=lambda b: (dist(a, b), b))
            # Keep axial, grid-diagonal and a few distinct off-axis sites.
            picks = []
            for b in choices:
                if all(dist(b, p) >= 5 for p in picks):
                    picks.append(b)
                if len(picks) == 30:
                    break
            for b in picks:
                yield from links(a, b)

    def land(self, board):
        candidates = list(self.options(self.anchors(board)))
        while True:
            current = distances(self.lines, self.sites)
            candidates = [c for c in candidates if self.clear(c)
                          and all(dist(c.points[-1], q) >= 23.811 for q in self.sites)
                          and current.get(c.points[0], 999) > 43]
            if not candidates:
                return
            def cost(c):
                a = c.points[0]
                length = c.shape.length
                return (length + 6*(len(c.points)-2) + 7*(8-c.width) -
                        .6*current.get(a, 1000), c.points)
            best = min(candidates, key=cost)
            a, b = best.points[0], best.points[-1]
            if a in current and current[a] < max(52, best.shape.length*2):
                candidates = [c for c in candidates if c.points[0] != a]
                continue
            self.sites.add(b)
            self.parent[b] = b
            self.routes.append(via("GND", b, "ground"))
            self.connect(best.points, best.width)

    def channel(self, a, reach, width, radius=92):
        """Walk a short 45-degree channel to a connected pad or a legal drill site."""
        x, y = a
        size = radius*2+1
        gx, gy = np.ogrid[-radius:radius+1, -radius:radius+1]
        open_ = gx*gx+gy*gy < (radius-1)**2
        drill = open_ & (abs(x+gx) <= 395) & (abs(y+gy) <= 409)
        near = self.fixed.tree.query(sh.Point(a), predicate="dwithin", distance=radius+26)
        obstacles = [self.fixed.items[i] for i in near]
        obstacles.extend(via("GND", p, "ground") for p in self.sites if dist(a, p) < radius+26)
        for c in obstacles:
            same = c.net == "GND"
            if same and not c.drill and c.role != "pad":
                continue
            copper = 4 if c.drill or c.role == "pad" else GAP
            r = max(c.width/2+copper, c.drill/2+HOLE_CU if c.drill else 0)
            via_limit = max(9+r, 6+c.width/2+(self.gap if c.role == "pad" else HOLE_CU))
            if c.drill:
                via_limit = max(via_limit, 23.811)
            if same:
                via_limit = 23.811 if c.drill else 9+r
            x0, y0, x1, y1 = c.shape.bounds
            i = slice(max(0, int(x0-x+radius)-26), min(size, int(x1-x+radius)+27))
            j = slice(max(0, int(y0-y+radius)-26), min(size, int(y1-y+radius)+27))
            dx, dy = x+gx[i]-c.points[0][0], y+gy[:, j]-c.points[0][1]
            if len(c.points) == 2:
                u, v = (e-s for s, e in zip(*c.points))
                k = np.clip((u*dx+v*dy)/(u*u+v*v), 0, 1)
                dx, dy = dx-u*k, dy-v*k
            d2 = dx*dx+dy*dy
            drill[i, j] &= d2 >= via_limit**2
            if not same and c.layer in (0, 1):
                open_[i, j] &= d2 >= (r+width/2+.012)**2
        goals = {}
        budget = reach.get(a, 999)
        for b in self.balls.keys() | self.sites:
            if b in reach and dist(a, b) < radius and dist(a, b)+reach[b]+60 < budget:
                goals[(radius+round(b[0]-x))*size+radius+round(b[1]-y)] = b
        if not goals and not drill.any():
            return
        cross = sh.STRtree([c.shape for c in self.lines])
        nodes = sh.STRtree(sh.points(sorted(self.parent.keys()-{a})))
        open_, drill = open_.ravel(), drill.ravel()
        steps = [size, size+1, 1, 1-size, -size, -1-size, -1, size-1]
        start = radius*(size+1)
        heap, seen = [(0, start, -1)], {start: (0, None, -1)}
        best = None
        while heap:
            cost, pos, turn = heapq.heappop(heap)
            if cost != seen[pos][0]:
                continue
            if cost > 1450 or (best and cost > best[0]):
                break
            if pos in goals or drill[pos]:
                node = pos
                path = []
                while node != start:
                    _, prev, d = seen[node]
                    if node == pos or d != last:
                        path.append(point((x+node//size-radius, y+node%size-radius)))
                    last = d
                    node = prev
                # Reconstruct turns at the common vertex, and terminate on
                # the actual copper, not the snapped grid, for existing pads.
                path = [a, *reversed(path)]
                for route in (terminate(path, goals[pos]) if pos in goals else [tuple(path)]):
                    end = route[-1]
                    score = cost + (round(reach[end]*4) if pos in goals else 160 + 100*(len(route)>2))
                    if (best and score >= best[0]) or any(dist(u, v)<3 for u,v in zip(route, route[1:])):
                        continue
                    if any(abs(u)>370 or abs(v)>388 for u, v in route[1:-1]):
                        continue
                    line = Copper("GND", 1, route, width)
                    if len(cross.query(line.shape, predicate="crosses")):
                        continue
                    touching = nodes.query(line.shape, predicate="dwithin", distance=9+width/2)
                    if any(point(nodes.geometries[i].coords[0]) != end for i in touching):
                        continue
                    test = [line] if end in reach else [line, via("GND", end, "ground")]
                    if (line.shape.length+reach.get(end, 0)+60 < budget and self.clear(line)
                            and not MilIndex(test).clashes(self.fixed, hole_smd=self.gap)):
                        best = score, line
                if drill[pos]:
                    continue
            for d in (range(8) if turn == -1 else (turn, (turn-1)%8, (turn+1)%8)):
                nxt = pos+steps[d]
                if not open_[nxt] or (turn == -1 and d in self.dirs[a]):
                    continue
                new = cost + (14 if d%2 else 10) + (56 if turn >= 0 and d != turn else 0)
                if nxt not in seen or new < seen[nxt][0]:
                    seen[nxt] = new, pos, d
                    heapq.heappush(heap, (new, nxt, d))
        return best

    def fill(self):
        reach = distances(self.lines, self.sites)
        for width in (8, 6, 5, 4.08):
            for a in sorted(self.balls, key=lambda p: -reach.get(p, 999)):
                if reach.get(a, 999) < (135 if width >= 5 else 175):
                    continue
                result = self.channel(a, reach, width)
                if result:
                    _, c = result
                    end = c.points[-1]
                    if end not in reach:
                        self.sites.add(end)
                        self.parent[end] = end
                        self.routes.append(via("GND", end, "ground"))
                    self.connect(c.points, width)
                    reach = distances(self.lines, self.sites)


def solve(board, gap):
    trial = Network(board, gap)
    trial.join()
    trial.land(board)
    # Rebuild local links with the new holes as nodes, so a pad-to-pad bar
    # cannot just brush a barrel that was added in the previous pass.
    mesh = Network(board, gap)
    for p in sorted(trial.sites-mesh.sites):
        mesh.sites.add(p)
        mesh.parent[p] = p
        mesh.routes.append(via("GND", p, "ground"))
    mesh.join()
    mesh.fill()
    connected = distances(mesh.lines, mesh.sites)
    used = {p for c in mesh.lines for p in c.points}
    routes = [c for c in mesh.routes if c.points[0] in connected and (not c.drill or c.points[0] in used)]
    if MilIndex(mesh.fixed.items+routes).clashes(hole_smd=gap):
        raise ValueError("Ground mesh clearance failure")
    return routes


def measure(board, original):
    names = {mil(p.xy): p.ball for p in board.pads if p.net == "GND"}
    region = bank(board)
    copper = [c for c in artwork(board) if c.net == "GND" and c.layer in (0, 1)]
    groups, used, attached = [], set(), set()
    for ids in components(copper):
        group = [copper[i] for i in sorted(ids)]
        balls = {mil(c.points[0]): names[mil(c.points[0])] for c in group if c.role == "pad"}
        sites_ = {mil(c.points[0]) for c in group if c.drill}
        lines = [scale(c, 1/MIL) for c in group if len(c.points) > 1]
        if not lines and not sites_-original:
            continue
        reach = distances(lines, sites_)
        if not balls or not sites_ or REVIEW.intersection(balls.values()) or not balls.keys() <= reach.keys():
            raise ValueError(f"Invalid ground component: {balls}")
        used.update(sites_)
        attached.update(balls.values())
        groups.append(dict(balls=sorted(balls.values()), sites=sorted(sites_), reused=sorted(sites_ & original),
                           distance={k: round(reach[a], 4) for a, k in balls.items()}))
    if not original <= holes(board) or holes(board)-original != used-original:
        raise ValueError("Missing or orphaned ground via")
    return dict(connected=len(attached), total=len(names), core=len(attached & region.keys()),
                outer=len(attached-region.keys()), held=sorted(REVIEW.intersection(names.values())),
                unconnected=sorted(set(names.values())-attached-REVIEW), added=len(used-original),
                reused=len(used & original), largest=max(len(g["balls"]) for g in groups), groups=groups)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if sha256(GROUND.read_bytes()).hexdigest() != SOURCE_HASH:
        raise ValueError("Unexpected GroundShare revision")
    board = Bench(GROUND, expected_pairs=29)
    _, config, rule, gap = pad_rule(Bench(RULE_SEED, expected_pairs=29))
    if [b for h, b in board.pcb if h.get("id") == SAFE] != [rule]:
        raise ValueError("Unexpected clearance profile")
    routes = solve(board, gap)
    rows = replace_row(board, set(), routes, None)
    if not args.verify:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        write_archive(board, rows, args.output)
    with zipfile.ZipFile(args.output) as archive:
        if archive.testzip():
            raise ValueError("Archive CRC failure")
    saved = Bench(args.output, expected_pairs=29)
    if saved.rows != rows or saved.pads != board.pads or saved.pairs != board.pairs:
        raise ValueError("Archive readback mismatch")
    for field in ("id", "ticket"):
        if len({h.get(field) for h, _ in saved.pcb}) != len(saved.pcb):
            raise ValueError(f"Duplicate {field}")
    extra = Counter(saved.geometry()) - Counter(board.geometry())
    audit = review(saved, config)
    if (Counter(board.geometry())-Counter(saved.geometry()) or extra.total() != len(routes)
            or any(n != "GND" or l not in (0, 1) for n, l, *_ in extra)
            or audit["rings_overlapping_pads"] or audit["thin_rings"]
            or audit["below_minimum"] != review(board, config)["below_minimum"]
            or MilIndex([scale(c, 1/MIL) for c in artwork(saved)]).clashes(hole_smd=gap)):
        raise ValueError("Geometry or rule regression")
    result = measure(saved, holes(board))
    report = dict(unit="mil", source=GROUND.name, scope="U1, top GND to through vias",
                  ground=result, geometry=audit)
    if args.verify:
        args.output.with_suffix(".json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(len(rows), "records;", audit["vias"], "vias;", audit["below_minimum"])
    print({k: v for k, v in result.items() if k != "groups"})


if __name__ == "__main__":
    main()
