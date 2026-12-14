"""Select local GND through vias for transitions between the two outer faces."""

from collections import defaultdict
import math

import numpy as np
from ortools.sat.python import cp_model
import shapely as sh

from .stage3_escape import Index, via
from .escape_rules import CLEARANCE, DRILL_COPPER, DRILL_GAP, PDN


# Centre-to-centre design target for this experiment, not a fabrication rule.
RETURN_MM = PDN["signal_via_to_ground_center_max_mm"]


def open_sites(xy, fixed, step=0.025):
    """Sample interstices; check the annulus and drill on every copper layer."""
    if not len(xy):
        return np.empty((0, 2))
    n = math.ceil(RETURN_MM / step)
    grid = np.mgrid[-n:n+1, -n:n+1].reshape(2, -1).T * step
    radius = np.linalg.norm(grid, axis=1)
    offsets = grid[(radius >= 0.35 - 1e-6) & (radius <= RETURN_MM)]
    points = np.unique((np.asarray(xy)[:, None, :] + offsets).reshape(-1, 2).round(6), axis=0)
    return clear_sites(points, fixed)


def clear_sites(points, fixed):
    """Test GND via centres against fixed tracks, pads and all existing drills."""
    if not fixed.items:
        return points
    drill = via("GND", (0, 0), "return")
    # Same limits as Index.clashes, vectorized for thousands of possible GND centres.
    limit = np.maximum.reduce([fixed.r + drill.width/2 + CLEARANCE, fixed.r + drill.drill/2 + DRILL_COPPER,
                               fixed.h + drill.width/2 + DRILL_COPPER])
    limit = np.where((fixed.net == "GND") & ~fixed.pad, 0, limit)
    limit = np.maximum(limit, np.where(fixed.h > 0, fixed.h + drill.drill/2 + DRILL_GAP, 0))
    _, taken = sh.STRtree(sh.points(points)).query(fixed.shapes, predicate="dwithin",
                                                  distance=np.maximum(0, limit-1e-6))
    return np.delete(points, np.unique(taken), axis=0)


def uncovered(routes):
    gnd = [c.shape for c in routes if c.drill and c.net == "GND"]
    tree = sh.STRtree(gnd)
    return [c for c in routes if c.role == "transition" and
            not len(tree.query(c.shape, predicate="dwithin", distance=RETURN_MM))]


def return_pool(holes, fixed, *, step=0.025, keep=6):
    """Retain separated alternatives per coverage set, including shared via sites."""
    sites = open_sites([c.points[0] for c in holes], fixed, step)
    if not len(sites):
        return []
    near = defaultdict(list)
    i, j = sh.STRtree(sh.points(sites)).query([c.shape for c in holes],
                                             predicate="dwithin", distance=RETURN_MM)
    for k, s in zip(i, j):
        near[s].append(int(k))
    choices = defaultdict(list)
    for s, ids in near.items():
        distances = [math.dist(sites[s], holes[k].points[0]) for k in ids]
        # Leave a little margin at the minimum drill separation.
        score = max(distances) + max(0, 0.41-min(distances))*1.5
        choices[tuple(ids)].append((score, tuple(map(float, sites[s]))))
    result = []
    for ids, candidates in choices.items():
        chosen = []
        for score, pt in sorted(candidates):
            if any(math.dist(pt, p) < 0.09 for p in chosen):
                continue
            chosen.append(pt)
            result.append((via("GND", pt, "return"), ids, score))
            if len(chosen) == keep:
                break
    return result


def constrain_returns(model, fixed, options=(), active=(), *, strict=True):
    """Cover every selected transition, with mutual exclusions against route choices."""
    required = defaultdict(list)
    holes = {}
    for c in uncovered(fixed):
        holes[c.points[0]] = c
        required[c.points[0]].append(True)
    grounds = sh.STRtree([c.shape for c in fixed if c.net == "GND" and c.drill])
    for opt, var in zip(options, active, strict=True):
        for c in opt.copper:
            if c.role == "transition" and not len(grounds.query(c.shape, predicate="dwithin", distance=RETURN_MM)):
                holes[c.points[0]] = c
                required[c.points[0]].append(var)
    if not holes:
        return [], []
    pool = return_pool(list(holes.values()), Index(fixed), keep=18 if options else 6)
    index = Index([c for c, _, _ in pool])
    if options:
        owners = np.repeat(np.arange(len(options)), [len(o.copper) for o in options])
        wires = Index([c for o in options for c in o.copper])
        blocked = {(i, int(owners[j])) for i, j in index.clashes(wires)}
    options = [model.new_bool_var("") for _ in pool]
    if active:
        for i, j in sorted(blocked):
            model.add_at_most_one(options[i], active[j])
    by_hole = defaultdict(list)
    costs = []
    for i, (_, ids, score) in enumerate(pool):
        costs.append((10000 + round(100*score))*options[i])
        for k in ids:
            by_hole[k].append(options[i])
    for i, j in index.clashes():
        model.add_at_most_one(options[i], options[j])
    for k, users in enumerate(required.values()):
        if not strict:
            missing = model.new_bool_var("")
            by_hole[k].append(missing)
            costs.append(10000000*missing)
        for user in users:
            model.add_bool_or(by_hole[k]).only_enforce_if(user)
    return list(zip(options, index.items)), costs


def add_returns(pads, routes):
    """Minimum set cover. Uncovered transitions are returned for local rerouting."""
    base = [c for c in routes if c.role != "return"]
    model = cp_model.CpModel()
    choices, costs = constrain_returns(model, pads + base, strict=False)
    model.minimize(sum(costs))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    if solver.solve(model) != cp_model.OPTIMAL:
        raise ValueError("GND cover not solved")
    result = base + [c for v, c in choices if solver.value(v)]
    return result, uncovered(result)
