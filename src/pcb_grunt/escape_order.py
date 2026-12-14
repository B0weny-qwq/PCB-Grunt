"""Local corridor refinement. No net swaps or changes to the locked ball map."""

from collections import defaultdict
from itertools import combinations
import math

import shapely as sh

from .adapters.rk3576_reference import bus
from .stage3_escape import (
    Index, access_sites, feasible, frame, outer_channels, pair_choices, single_choices,
)


def inversions(lanes, targets):
    """Order on a reference layer, even when the proposed exits use different layers."""
    rows = defaultdict(list)
    for net, v in lanes.items():
        if net in targets:
            t = targets[net]
            rows[bus(net), t["layer"]].append((net, v, t["lane_mm"]))
    for row in rows.values():
        for (n, a, x), (m, b, y) in combinations(sorted(row), 2):
            if (a-b)*(x-y) < -1e-6:
                yield n, m


def lanes_of(bench, routes):
    return {c.net: frame(bench.ports[c.net], c.points[-1])[1]
            for c in routes if c.role in ("signal", "pair") and bus(c.net)}


def check_order(bench, routes, targets):
    """A tie or missing net must not masquerade as a successful order repair."""
    lanes = lanes_of(bench, routes)
    if not targets or not targets.keys() <= lanes.keys():
        raise ValueError("Missing reference exits")
    rows = defaultdict(list)
    for net, t in targets.items():
        rows[bus(net), t["layer"]].append((t["lane_mm"], net))
    gaps = []
    for row in rows.values():
        row.sort()
        for (_, a), (_, b) in zip(row, row[1:]):
            gap = lanes[b] - lanes[a]
            if gap < 0.1 - 1e-6:
                raise ValueError(f"Reversed or coincident exits: {a}, {b}")
            gaps.append(gap)
    return dict(matched=len(targets), adjacent_pairs=len(gaps),
                min_gap_mm=round(min(gaps), 6) if gaps else None)


def projected_crossings(traces):
    """Count distinct net pairs with intersecting XY centrelines on different layers."""
    tree = sh.STRtree([c.shape for c in traces])
    # Count touches/overlaps consistently before and after rounding to JLC mil units.
    i, j = tree.query(tree.geometries, predicate="dwithin", distance=1e-6)
    return sorted({tuple(sorted((traces[a].net, traces[b].net))) for a, b in zip(i, j)
                   if a < b and traces[a].net != traces[b].net and traces[a].layer != traces[b].layer})


def metrics(bench, routes, targets):
    lanes = lanes_of(bench, routes)
    traces = [c for c in routes if c.net in lanes and c.layer]
    xy = {p.net: p.xy for p in bench.pads if p.net in lanes}
    detour = {n: 0.0 for n in lanes}
    for c in traces:
        detour[c.net] += c.shape.length
        if c.role in ("pair", "signal"):
            detour[c.net] -= math.dist(xy[c.net], c.points[-1])
    groups = {}
    crossings = projected_crossings(traces)
    reversed_ = list(inversions(lanes, targets))
    for group in sorted(set(map(bus, lanes))):
        nets = {n for n in lanes if bus(n) == group}
        groups[group] = dict(nets=len(nets), matched=len(nets & targets.keys()),
                             inversions=sum(a in nets for a, _ in reversed_) if nets & targets.keys() else None,
                             detour_mm=round(sum(detour[n] for n in nets), 4),
                             vias=sum(c.net in nets and c.drill > 0 for c in routes))
    return dict(groups=groups, inversions=len(reversed_) if targets else None, inverted_nets=reversed_,
                projected_crossings=len(crossings), crossing_nets=crossings,
                detour_mm=round(sum(detour.values()), 4))


def refine(bench, stack, layout, pads, routes, targets):
    """Try alternate launches against locked neighbours, with the original always available."""
    by_net = {p.net: p for p in bench.pads if bus(p.net)}
    pairs = {key: tuple(pair.values()) for key, pair in bench.pairs.items() if bus(pair["p"])}
    paired = {n for pair in pairs.values() for n in pair}
    units = {**pairs, **{n: (n,) for n in by_net if n not in paired}}
    fixed = [*pads, *(c for c in routes if c.net not in by_net)]
    access = access_sites(by_net.values(), Index(fixed), "transition", 0.09)
    mid = sum(by_net[bench.pairs["LP4X_CLK_" + ch]["n"]].xy[1] for ch in "AB")/2
    rows = {s: outer_channels(bench.pads, s, 3) for s in "WEN"}
    lanes = lanes_of(bench, routes)
    for key, nets in units.items():
        side = bench.ports[nets[0]]
        old = [c for c in routes if c.net in nets]
        rest = [c for c in routes if c.net not in nets]
        layer = old[-1].layer
        if len(nets) == 2:
            choices = pair_choices(key, [by_net[n] for n in nets], side, stack, mid, layout, access)
        else:
            choices = single_choices(by_net[key], side, stack, rows[side], None, layout, access)
        # Preserve the layer budget and guard capacity of the original assignment.
        options = [o for o in choices if o.copper[-1].layer == layer]
        others = [c for c in rest if c.layer and c.net in by_net]
        tree = sh.STRtree([c.shape for c in others])
        peers = {n: v for n, v in lanes.items() if bus(n) == bus(nets[0]) and n in targets}

        def score(items):
            positions = lanes_of(bench, items)
            wrong = sum(a in nets or b in nets for a, b in inversions({**peers, **positions}, targets))
            crosses = {(c.net, others[j].net) for c in items if c.layer
                       for j in tree.query(c.shape, predicate="intersects") if c.layer != others[j].layer}
            lengths = [sum(c.shape.length for c in items if c.net == n) for n in nets]
            return (wrong, len(crosses), round(max(lengths)-min(lengths), 4), round(sum(lengths), 4))

        candidates = feasible(options, Index(pads + rest), check_self=True)
        best = min([old, *(o.copper for o in candidates)], key=score)
        if best is not old:
            routes = rest + best
            lanes.update(lanes_of(bench, best))
    return routes
