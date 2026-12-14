"""Top-side GND breakout, measured without relying on pours or plane connectivity."""

from collections import Counter, defaultdict
from dataclasses import replace
import math
import re

import shapely as sh

from .escape_audit import reachable
from .escape_rules import PDN
from .stage3_escape import Copper, Index


PACKAGE = (-8.05, -8.6, 8.05, 8.6)
LEADS = ("bridge", "ground_lead", "power_lead")
WIDE = PDN["ground_and_supply_lead_mm"]


def local_copper(items, net="GND"):
    """Clip line centrelines to the same package window for both boards."""
    window = sh.box(*PACKAGE)
    for c in items:
        if c.net != net or c.layer not in (0, 1):
            continue
        if window.covers(c.shape):
            yield c
        elif len(c.points) > 1 and window.intersects(c.shape):
            for part in sh.get_parts(window.intersection(c.shape)):
                if part.length > 1e-6:
                    yield replace(c, points=tuple(part.coords))


def components(items):
    """Physical copper contact, including T junctions in the middle of a LINE."""
    if not items:
        return
    idx = Index(items)
    graph = [set() for _ in items]
    a, b = idx.tree.query(idx.shapes, predicate="dwithin", distance=idx.r + idx.r.max() + 1e-6)
    keep = (a < b) & (sh.distance(idx.shapes[a], idx.shapes[b]) <= idx.r[a] + idx.r[b] + 1e-6)
    for i, j in zip(a[keep].tolist(), b[keep].tolist()):
        graph[i].add(j)
        graph[j].add(i)
    seen = set()
    for i in range(len(graph)):
        if i not in seen:
            group = reachable(graph, i, set())
            seen.update(group)
            yield group


def ground_stats(items):
    copper = list(local_copper(items))
    sizes, widths = Counter(), Counter()
    via_count = orphan = attached = 0
    for group in components(copper):
        pads = sum(copper[i].role == "pad" for i in group)
        holes = sum(bool(copper[i].drill) for i in group)
        via_count += holes
        if not pads:
            continue
        sizes[pads] += 1
        attached += holes
        if not holes:
            orphan += pads
        for i in group:
            c = copper[i]
            if len(c.points) > 1:
                widths[round(c.width, 5)] += c.shape.length
    total = sum(widths.values())
    return dict(pads=sum(k*v for k, v in sizes.items()), groups=sizes.total(),
                largest=max(sizes, default=0), pad_group_sizes=dict(sorted(sizes.items())),
                pads_in_3plus=sum(k*v for k, v in sizes.items() if k >= 3),
                vias=via_count, attached_vias=attached, pads_without_local_via=orphan,
                track_mm=round(total, 3),
                length_by_width_mm={k: round(v, 3) for k, v in sorted(widths.items())},
                fraction_8mil_or_wider=round(sum(v for k, v in widths.items() if k >= 0.2032) / total, 4)
                if total else 0)


def pin_conflicts(bench, reference):
    return {p.ball: dict(locked=p.net, pcb5=reference[p.ball]) for p in bench.pads
            if (p.net == "GND") != (reference[p.ball] == "GND")}


def power_audit(bench, routes, reference, template):
    """Group by function for review only. Never use a suffix or voltage as a net tie."""
    groups = defaultdict(list)
    for p in bench.pads:
        if p.net and p.net not in bench.ports and p.net != "GND":
            groups[re.sub(r"_\d+$", "", p.net)].append(p)
    leads = {c.net: c for c in routes if c.role == "power_lead"}
    holes = {c.net: c for c in routes if c.role == "power"}
    grounds = [c.points[0] for c in routes if c.net == "GND" and c.drill]
    result = {}
    for domain, pads in sorted(groups.items()):
        pins = {}
        for p in pads:
            xy = holes[p.net].points[0]
            pins[p.ball] = dict(net=p.net, pcb5=reference[p.ball], via_mm=xy,
                                width_mm=round(leads[p.net].width, 5),
                                nearest_ground_mm=round(min(math.dist(xy, g) for g in grounds), 5))
        names = sorted({p["pcb5"] for p in pins.values()})
        entry = dict(balls=pins, pcb5_nets=names, locked_nets=len({p.net for p in pads}))
        if len(names) == 1 and names[0] not in ("", "GND"):
            actual = list(local_copper(template, names[0]))
            entry["pcb5_package_vias"] = sum(bool(c.drill) for c in actual)
            entry["pcb5_connected_pad_groups"] = sorted(
                (n for g in components(actual) if (n := sum(actual[i].role == "pad" for i in g))), reverse=True)
        result[domain] = entry
    return result


def link_paths(a, b):
    """Octilinear links only. Ignore sub-micron grid rounding, never add tiny jogs."""
    dx, dy = b[0]-a[0], b[1]-a[1]
    rise, run = min(abs(dx), abs(dy)), abs(abs(dx)-abs(dy))
    if min(rise, run) < 0.0005:
        yield (a, b)
    elif min(rise, run) >= 0.14:
        sx, sy = math.copysign(rise, dx), math.copysign(rise, dy)
        yield (a, (a[0]+sx, a[1]+sy), b)
        yield (a, (b[0]-sx, b[1]-sy), b)
        if run >= 0.36:
            x, y = (dx-sx)/2, (dy-sy)/2
            yield (a, (a[0]+x, a[1]+y), (b[0]-x, b[1]-y), b)


def direction(a, b):
    return round(math.atan2(b[1]-a[1], b[0]-a[0])*4/math.pi) % 8


def mesh_links(nodes, leads, fixed):
    """Extend straight branches first, then close short grid cells and join islands."""
    directions = defaultdict(set)
    parent = {p: p for p in nodes}

    def root(p):
        while parent[p] != p:
            parent[p] = parent[parent[p]]
            p = parent[p]
        return p

    def join(points):
        a, b = points[0], points[-1]
        parent[root(b)] = root(a)
        directions[a].add(direction(a, points[1]))
        directions[b].add(direction(b, points[-2]))

    for c in leads:
        for a, b in zip(c.points, c.points[1:]):
            if a in parent and b in parent:
                join((a, b))
    tree = sh.STRtree(sh.points(nodes))
    paths = []
    for i, a in enumerate(nodes):
        for j in tree.query(tree.geometries[i], predicate="dwithin", distance=PDN["mesh_link_radius_mm"]):
            b = nodes[j]
            if j <= i or root(a) == root(b):
                continue
            for path in link_paths(a, b):
                c = Copper("GND", 1, path, WIDE, role="mesh")
                # Split a run at intervening pads/vias instead of grazing them.
                if len(tree.query(c.shape, predicate="dwithin", distance=0.27)) == 2:
                    paths.append(c)

    legal = []
    for width in PDN["ground_mesh_widths_mm"]:
        trials = [replace(c, width=width) for c in paths]
        blocked = {i for i, _ in Index(trials).clashes(fixed)}
        paths = [trials[i] for i in sorted(blocked)]
        for i, c in enumerate(trials):
            if i not in blocked:
                cost = c.shape.length + 0.5*(len(c.points)-2) + 7*(WIDE-width)
                legal.append((round(cost, 4), c.points, c))
    legal.sort()
    for close_grid in (False, True):
        for _, p, c in legal:
            a, b = p[0], p[-1]
            if (root(a) == root(b)) != close_grid:
                continue
            if close_grid and (len(p) != 2 or c.width < 0.2032 or c.shape.length > 0.94):
                continue
            ends = [(directions[a], direction(a, p[1])), (directions[b], direction(b, p[-2]))]
            if any(used.intersection({(d-1) % 8, d, (d+1) % 8}) for used, d in ends):
                continue
            if close_grid and not any((d+4) % 8 in used for used, d in ends):
                continue
            join(p)
            yield c


def reinforce(bench, pads, routes, reference):
    """Preserve every via and every signal. No supply aliasing, including same-voltage rails."""
    disputed = pin_conflicts(bench, reference)
    skip = {p.xy for p in bench.pads if p.ball in disputed}
    keep = [c for c in routes if c.role in LEADS and skip.intersection(c.points)]
    skip.update(p for c in keep for p in c.points)
    wide = [replace(c, width=WIDE) if c.role in LEADS and c not in keep else c for c in routes]
    if Index(pads + wide).clashes():
        raise ValueError("Cannot widen this seed to 9 mil with existing lead and hole locations")
    leads = [c for c in wide if c.role in ("bridge", "ground_lead")]
    nodes = sorted(c.points[0] for c in pads + wide if c.net == "GND"
                   and c.role in ("pad", "ground", "return") and c.points[0] not in skip)
    # Treat unresolved ground assignments as obstacles even though locally named GND.
    obstacles = [replace(c, net="") if skip.intersection(c.points) else c for c in pads + wide
                 if c.net != "GND" or skip.intersection(c.points)]
    return wide + list(mesh_links(nodes, leads, Index(obstacles)))


def clear_shield_sites(c):
    """Slide complete elbows on this return seed. Keep both DQS legs in lockstep."""
    fit = PDN["return_seed_adjustments_mm"]
    if c.net in fit["top_elbow_dx"] and c.role == "signal" and c.layer == 1:
        start, dx = 1, fit["top_elbow_dx"][c.net]
    elif c.net == "LP4X_DQ0_B" and c.role in ("neck", "signal") and c.layer == 2:
        pts = list(c.points)
        i = -1 if c.role == "neck" else 0
        x, y = pts[i]
        pts[i] = (x+fit["LP4X_DQ0_B_width_joint_dx"], y)
        return replace(c, points=tuple(pts))
    elif c.net in ("LP4X_DQS1P_A", "LP4X_DQS1N_A") and c.role == "pair" and c.layer == 2:
        start, dx = len(c.points)-4, fit["LP4X_DQS1_A_both_elbows_dx"]
    elif c.net == "LP4X_A4_B" and c.role == "neck" and c.layer == 2:
        # Split the original diagonal into two, straddling the common GND site under 1G3.
        a, (x, y), b = c.points
        dy, end = fit["LP4X_A4_B_shoulder_dy"], fit["LP4X_A4_B_shoulder_end_x"]
        return replace(c, points=(a, (x+dy, y+dy), (end, y+dy), (end-dy, y), b))
    else:
        return c
    moved = tuple((x+dx, y) for x, y in c.points[start:-1])
    return replace(c, points=c.points[:start]+moved+c.points[-1:])


def verify_pdn(bench, pads, seed, copper, template, reference):
    """Validate the approved elbow changes, widened leads and grounded additions."""
    base = [c for c in copper if c.role not in ("mesh", "shield", "shield_stitch")]
    extra = [c for c in copper if c.role == "shield_stitch"]
    if any(c.net != "GND" or c.layer or not c.drill for c in extra):
        raise ValueError("Invalid additional DDR stitch")
    disputed = pin_conflicts(bench, reference)
    # LINE endpoints round-trip through absolute mil coordinates; pads are footprint-relative.
    reserved = [p.xy for p in bench.pads if p.ball in disputed]
    protected = [c for c in seed if c.role in LEADS and
                 any(math.dist(a, b) < 1e-6 for a in reserved for b in c.points)]
    skip = set(reserved) | {pt for c in protected for pt in c.points}
    shifted = []
    for old, new in zip(seed, base, strict=True):
        target = clear_shield_sites(old)
        if target != old:
            if (replace(new, points=old.points) != old
                    or any(math.dist(p, q) > 1e-6 for p, q in zip(new.points, target.points, strict=True))):
                raise ValueError(f"Unexpected DDR elbow at {old.net}")
            shifted.append(old.net)
            continue
        if old.role in LEADS and old not in protected:
            if replace(new, width=old.width) != old or abs(new.width-WIDE) > 1e-6:
                raise ValueError(f"Unexpected width or position for {old.net} {old.role}")
        elif old != new:
            raise ValueError(f"Unexpected change to {old.net} {old.role}")
    for net in set(shifted):
        before, after = [[c for c in items if c.net == net and c.layer] for items in (seed, base)]
        if (before[0].points[0] != after[0].points[0] or before[-1].points[-1] != after[-1].points[-1]
                or abs(sum(c.shape.length for c in before)-sum(c.shape.length for c in after)) > 1e-6):
            raise ValueError(f"DDR signal moved or length changed: {net}")
    links = [c for c in copper if c.role == "mesh"]
    keepout = Index([replace(c, net="reserved") for c in pads + base if skip.intersection(c.points)])
    if Index(links + extra + [c for c in copper if c.role == "shield"]).clashes(keepout, routing_margin=False):
        raise ValueError("Added ground copper too close to a disputed ball or its escape")
    anchors = sh.STRtree([c.shape for c in pads + base if c.net == "GND" and
                          (c.role == "pad" or c.drill) and c.points[0] not in skip])
    for c in links:
        if (c.net != "GND" or c.layer != 1 or c.drill or len(c.points) < 2 or
                any(not anchors.query(sh.Point(p), predicate="dwithin", distance=1e-6).size
                    for p in (c.points[0], c.points[-1]))):
            raise ValueError("Invalid GND mesh endpoint")
    before, after = (ground_stats(pads + r) for r in (seed, copper))
    if not links or after["groups"] >= before["groups"]:
        raise ValueError("No improvement in top GND connectivity")
    return dict(package_mm=PACKAGE, measurement="Top LINE + VIA + ball pads only, clipped to package",
                refitted_signals=sorted(set(shifted)),
                seed=before, candidate=after, pcb5=ground_stats(template), links=len(links),
                disputed_ground_balls=disputed, added_guard_vias=len(extra),
                power_by_function=power_audit(bench, copper, reference, template))
