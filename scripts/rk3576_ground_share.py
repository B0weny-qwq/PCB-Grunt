"""Short, shared GND escapes for the 2A..2P power bank of the PowerOut review."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
from itertools import combinations, product
import json
from math import dist
from pathlib import Path
import zipfile

from ortools.sat.python import cp_model

from pcb_grunt.adapters.jlc_escape import Bench, MIL
from pcb_grunt.escape_ground import components
from pcb_grunt.escape_render import artwork
from pcb_grunt.escape_standard import MilIndex, REVIEW, scale, via
from pcb_grunt.stage3_escape import Copper
from rk3576_jlc_rules import review
from rk3576_otg1 import write_archive
from rk3576_power_quadrants import MAIN, ROOT, RULE_SEED, SAFE, pad_rule, replace_row


SOURCE_HASH = "4857f95d893ea8db49ee1ba04f8597049513e494aa49ebdb36e96312469deeec"
GROUND = ROOT / "ProPrj_RK3576_GroundShare_Review_2026-12-14.epro2"
WIDTH = 8
QUOTA = {1: 1, 2: 1, 3: 1, 4: 2, 5: 2}


def mil(xy):
    return tuple(round(u / MIL, 6) for u in xy)


def bank(board):
    return {p.ball: mil(p.xy) for p in board.pads if p.net == "GND"
            and p.ball.startswith("2") and p.ball[1] in "ABCDEFGHJKLMNP"}


def holes(board):
    return {mil(pts[0]) for n, _, pts, _, d in board.geometry() if d and n == "GND"}


@dataclass(frozen=True)
class Group:
    balls: frozenset
    sites: tuple
    lines: tuple


def neighbours(board):
    # Only exterior ground pads collinear with a bank pad within one pitch.
    inner, adjacent = bank(board), {}
    for p in board.pads:
        if p.net != "GND" or p.ball.startswith("2") or p.ball in REVIEW:
            continue
        b = mil(p.xy)
        if any(dist(a, b) <= 25.61 and (a[0] == b[0] or a[1] == b[1]) for a in inner.values()):
            adjacent[p.ball] = b
    return adjacent


def candidates(pads, original, fixed, gap, adjacent):
    # Adjacent grid cells only. The footprint rounds a few rows/columns by 0.01 mil.
    cells = defaultdict(dict)
    for ball, (x, y) in pads.items():
        for dx, dy in product((-12.795, 12.795), repeat=2):
            site = round(x+dx, 6), round(y+dy, 6)
            key = round(site[0]/25.59), round(site[1]/25.59 - .5)
            cells[key][ball] = site
    stars = []
    for entries in cells.values():
        center = next(iter(entries.values()))
        old = [p for p in original if dist(p, center) < .02]
        site = old[0] if old else center
        if not old and MilIndex([via("GND", site, "ground")]).clashes(fixed, hole_smd=gap):
            continue
        spokes = {}
        for ball in entries:
            line = Copper("GND", 1, (pads[ball], site), WIDTH, role="ground_lead")
            if not MilIndex([line]).clashes(fixed, hole_smd=gap):
                spokes[ball] = line
        for count in (1, 2, 3):
            for balls in combinations(spokes, count):
                star = Group(frozenset(balls), (site,), tuple(spokes[b] for b in balls))
                stars.append(star)
                yield star

    # Join nearby stars at one common pad, or with a single horizontal/vertical
    # pitch. At the bridge ends the spoke must point away, not fold back at 45 deg.
    pads = pads | adjacent
    bridges = {}
    for a, b in combinations(pads.values(), 2):
        if dist(a, b) <= 25.61 and (a[0] == b[0] or a[1] == b[1]):
            line = Copper("GND", 1, (a, b), WIDTH, role="bridge")
            if not MilIndex([line]).clashes(fixed, hole_smd=gap):
                bridges[a, b] = bridges[b, a] = line

    def outward(a, b, hole):
        return sum((y-x)*(z-x) for x, y, z in zip(a, b, hole)) < 0

    direct = set().union(*(s.balls for s in stars))
    for s in stars:
        if len(s.balls) < 3:
            for ball in sorted(pads.keys()-direct):
                for a in sorted(s.balls):
                    link = bridges.get((pads[a], pads[ball]))
                    if link and outward(pads[a], pads[ball], s.sites[0]):
                        yield Group(s.balls | {ball}, s.sites, s.lines+(link,))
    for s, t in combinations(stars, 2):
        if min(len(s.balls), len(t.balls)) < 2:
            continue
        u, v = s.sites[0], t.sites[0]
        balls = s.balls | t.balls
        if len(balls) not in (4, 5) or not 25.55 < dist(u, v) < 62:
            continue
        if len(s.balls & t.balls) == 1:
            yield Group(balls, (u, v), s.lines+t.lines)
        elif s.balls.isdisjoint(t.balls):
            for a, b in product(sorted(s.balls), sorted(t.balls)):
                x, y = pads[a], pads[b]
                if (x, y) in bridges and outward(x, y, u) and outward(y, x, v):
                    yield Group(balls, (u, v), s.lines+t.lines+(bridges[x, y],))


def solve(board, gap):
    original = holes(board)
    pads = {b: xy for b, xy in bank(board).items() if b not in REVIEW}
    fixed = MilIndex([scale(c, 1/MIL) for c in artwork(board)])
    options = list(candidates(pads, original, fixed, gap, neighbours(board)))
    model = cp_model.CpModel()
    usage = defaultdict(list)
    variables, objective = [], []
    for i, g in enumerate(options):
        v = model.new_bool_var(f"group{i}")
        variables.append(v)
        for item in (*sorted(g.balls), *g.sites):
            usage[item].append(v)
        n = len(g.balls)
        reuse = len(original.intersection(g.sites))
        # Coverage dominates; favour shared returns and compact 5/2 trees.
        score = n*10000 + reuse*250 + {1: -200, 2: 25, 3: 29, 4: 54, 5: 75}[n]
        objective.append(v*(score - sum(c.role == "bridge" for c in g.lines)))
    for bucket in usage.values():
        model.add_at_most_one(bucket)
    model.maximize(sum(objective))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_deterministic_time = 5
    if solver.solve(model) != cp_model.OPTIMAL:
        raise RuntimeError("No optimal shared GND assignment")
    routes = []
    for g, v in zip(options, variables):
        if solver.value(v):
            routes.extend(g.lines)
            routes.extend(via("GND", xy, "ground") for xy in g.sites if xy not in original)
    if MilIndex(fixed.items+routes).clashes(hole_smd=gap):
        raise ValueError("GND conflicts with existing copper")
    return routes


def measure(board, original):
    """Rebuild physical islands, not logical nets or the solver's group names."""
    ground = [c for c in artwork(board) if c.net == "GND" and c.layer in (0, 1)]
    names = {mil(p.xy): p.ball for p in board.pads if p.net == "GND"}
    region, adjacent = bank(board), neighbours(board)
    attached, used, groups = set(), set(), []
    for ids in components(ground):
        items = [ground[i] for i in sorted(ids)]
        pads = {mil(c.points[0]) for c in items if c.role == "pad"}
        sites = {mil(c.points[0]) for c in items if c.drill}
        lines = [c for c in items if len(c.points) > 1]
        if not lines and not sites-original:
            continue
        balls = {names[p] for p in pads}
        if (not balls or not balls <= (region.keys() | adjacent.keys())-REVIEW or QUOTA.get(len(balls)) != len(sites)
                or len(lines) != len(pads)+len(sites)-1):
            raise ValueError(f"Unexpected ground island: {balls} {sites}")
        # Propagate along actual centre lines from the nearest barrel.
        distance = {p: 0 for p in sites}
        for _ in range(len(lines)):
            for c in lines:
                a, b = map(mil, c.points)
                if (not {a, b} <= pads | sites or abs(c.width/MIL-WIDTH) > 1e-5
                        or dist(a, b) > 25.61):
                    raise ValueError("Invalid GND lead")
                for x, y in ((a, b), (b, a)):
                    if x in distance:
                        distance[y] = min(distance.get(y, float("inf")), distance[x]+dist(x, y))
        if not pads <= distance.keys() or max(distance.values()) > 43.72:
            raise ValueError("Floating pad or long GND detour")
        attached.update(balls)
        used.update(sites)
        groups.append(dict(balls=sorted(balls), sites=sorted(sites), reused=sorted(sites & original),
                           distance={names[p]: round(distance[p], 5) for p in sorted(pads)}))
    if not original <= holes(board) or holes(board)-original != used-original:
        raise ValueError("Removed or unused new via")
    return dict(connected=len(attached & region.keys()), total=len(region), neighbours=sorted(attached-region.keys()),
                held=sorted(region.keys() & REVIEW),
                unconnected=sorted(region.keys()-attached-REVIEW), added=len(used-original),
                reused=len(used & original), counts=Counter(f"{len(g['balls'])}/{len(g['sites'])}" for g in groups),
                groups=groups)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if hashlib.sha256(MAIN.read_bytes()).hexdigest() != SOURCE_HASH:
        raise ValueError("Unexpected PowerOut revision")
    board = Bench(MAIN, expected_pairs=29)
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
    report = dict(unit="mil", source=MAIN.name, scope="2A..2P, top GND to through vias only",
                  ground=result, geometry=audit)
    if args.verify:
        args.output.with_suffix(".json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(len(rows), "records;", audit["vias"], "vias;", audit["below_minimum"])
    print({k: v for k, v in result.items() if k != "groups"})


if __name__ == "__main__":
    main()
