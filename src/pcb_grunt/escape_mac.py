"""Continuous single-ended MAC escapes on the verified RK3576 PDN seed."""

from collections import Counter, defaultdict
from dataclasses import replace
import math

from .adapters.jlc_escape import MIL
from .escape_order import projected_crossings
from .escape_rules import TOL
from .escape_smooth import simplify
from .stage3_escape import Index


# Between 0.24 mm pads at 0.55 mm pitch, two 0.09 mm gaps leave at most 0.13 mm.
CHANNEL = 5 * MIL
# Clear the bottom drill keepouts without projecting onto the next top launch.
LANE_SHIFT = 0.022


def mac_line(c):
    return c.net.startswith("ETH") and c.layer in (1, 2) and not c.drill


def fit_launch(neck, tail, nominal, obstacles):
    """Keep the ball/via anchor, launch angle and exit depth. Never add a width joint."""
    (x, y), (lane, stop) = neck.points[0], tail.points[-1]
    if (neck.layer != tail.layer or neck.points[-1] != tail.points[0]
            or neck.points[-1][0] != lane or len(tail.points) != 2
            or len(neck.points) > 3 or stop <= neck.points[-1][1]):
        raise ValueError(f"Unexpected north launch: {neck.net}")
    choices = []
    for dx in (0, -LANE_SHIFT, LANE_SHIFT):
        target = lane + dx
        bend = y + abs(target - x)
        if bend >= stop:
            continue
        points = simplify(((x, y), (target, bend), (target, stop)))
        choices.append(replace(tail, points=points, width=nominal))
    if neck.layer == 1 and CHANNEL < nominal:
        choices.append(replace(tail, points=simplify(neck.points + tail.points[1:]), width=CHANNEL))
    blocked = {i for i, _ in Index(choices).clashes(obstacles, routing_margin=False)}
    for i, c in enumerate(choices):
        if i not in blocked:
            return c
    raise ValueError(f"No continuous MAC lane for {neck.net}")


def refit_mac(pads, routes, stack):
    nominal = stack.impedance_profiles["SE_50"].outer_width_mm
    # Reserve nominal width on neighboring lanes while testing each candidate.
    obstacles = Index(pads + [replace(c, width=nominal) if mac_line(c) else c for c in routes])
    necks = {c.net: c for c in routes if mac_line(c) and c.role == "neck"}
    result = []
    for c in routes:
        if not mac_line(c):
            result.append(c)
        elif c.role == "signal":
            result.append(fit_launch(necks.pop(c.net), c, nominal, obstacles))
        elif c.role == "transition_lead":
            result.append(replace(c, width=nominal))
        elif c.role != "neck":
            raise ValueError(f"Unknown MAC copper: {c.net} {c.role}")
    if necks or Index(pads + result).clashes(routing_margin=False):
        raise ValueError("Incomplete or conflicting MAC refit")
    return result


def microstrip_estimate(stack, layer, width):
    """Isolated uncoated microstrip only, not a field solve or impedance signoff."""
    if layer not in (1, 2):
        raise ValueError("Expected an outer microstrip")
    dielectric = stack.layers[1 if layer == 1 else -1]
    t = stack.layers[0 if layer == 1 else -1].thickness_mm
    h, er = dielectric.dielectric_above_mm, dielectric.dielectric_above_er
    return round(87 / math.sqrt(er + 1.41) * math.log(5.98 * h / (0.8 * width + t)), 2)


def audit_mac(seed, copper, stack):
    """Compare serialized copper, including pad-to-via leads and management signals."""
    if [c for c in seed if not mac_line(c)] != [c for c in copper if not mac_line(c)]:
        raise ValueError("Changed a via or non-MAC trace")
    old, new = ([c for c in items if mac_line(c)] for items in (seed, copper))
    crossings = projected_crossings(new)
    if set(crossings) - set(projected_crossings(old)):
        raise ValueError("New projected crossing in the MAC group")
    profile = stack.impedance_profiles["SE_50"]
    before, after = defaultdict(list), defaultdict(list)
    for traces, groups in ((old, before), (new, after)):
        for c in traces:
            groups[c.net].append(c)
    if before.keys() != after.keys() or len(after) != 36:
        raise ValueError("Incomplete MAC group")
    rows = {}
    for name, traces in sorted(after.items()):
        original = before[name]
        prior, = [c for c in original if c.role == "signal"]
        final, = [c for c in traces if c.role == "signal"]
        dx, dy = (a-b for a, b in zip(final.points[-1], prior.points[-1]))
        widths = {round(c.width, 7) for c in traces}
        if len(widths) != 1:
            raise ValueError(f"MAC width step at {name}")
        width = widths.pop()
        if (width not in (profile.outer_width_mm, CHANNEL) or final.layer != prior.layer
                or abs(dx) > LANE_SHIFT + TOL or abs(dy) > TOL
                or final.points[0] != next(c.points[0] for c in original if c.role == "neck")
                or [c.points for c in traces if c.role == "transition_lead"] !=
                   [c.points for c in original if c.role == "transition_lead"]):
            raise ValueError(f"Unexpected MAC launch or width: {name}")
        rows[name] = dict(layer=final.layer, width_mm=width, dx_mm=round(dx, 6),
                          length_mm=round(sum(c.shape.length for c in traces), 6),
                          isolated_estimate_ohm=microstrip_estimate(stack, final.layer, width))
    return dict(nets=len(rows), target_ohm=profile.target_ohm, nominal_mm=profile.outer_width_mm,
                widths_mm=dict(Counter(r["width_mm"] for r in rows.values())),
                review_nets=[n for n, r in rows.items() if r["width_mm"] != profile.outer_width_mm],
                stepped_nets_before=sum(len({c.width for c in g}) > 1 for g in before.values()),
                stepped_nets_after=0, projected_crossings=crossings, by_net=rows,
                scope="Short escapes only. Isolated microstrip estimate excludes mask, etch, "
                      "pads, vias, neighbors and plane voids. No impedance signoff.")
