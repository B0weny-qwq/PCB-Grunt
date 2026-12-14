"""Solve, export and audit the separate 12/18 mil short-fanout study."""

import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from pcb_grunt.adapters.jlc_escape import Bench, MIL
from pcb_grunt.adapters.rk3576_reference import extract, pdn_artwork
from pcb_grunt.escape_audit import audit_archive, contacts, physical_exits, reachable
from pcb_grunt.escape_ground import components
from pcb_grunt.escape_order import inversions, projected_crossings
from pcb_grunt.escape_render import artwork, font, plot, plot_radius, signal_labels
from pcb_grunt.escape_standard import DRILL, HOLE_CU, HOLE_GAP, OUTER, PAD_GAP, MilIndex, scale, solve
from pcb_grunt.stage2_fab_bom import load_stackup_preset
from pcb_grunt.stage3_escape import Copper, frame
from rk3576_net_colors import BG, check_archive, copy_archive, palette


ROOT = Path("work/rk3576")
LOCK = ROOT/"rk3576_pinmux_locked.json"


def reference_centers(board, example, nets):
    """A pad-only sensitivity test; not a remapping or a DRC of PCB5."""
    local = [c for c in example if c.drill and abs(c.points[0][0])<=8.05 and abs(c.points[0][1])<=8.6]
    centers = np.array([c.points[0] for c in local])/MIL
    pads = np.array([p.xy for p in board.pads])/MIL
    gap = np.linalg.norm(centers[:,None]-pads, axis=2)-np.array([p.diameter for p in board.pads])/(2*MIL)
    foreign = np.not_equal.outer([c.net for c in local], [nets[p.ball] for p in board.pads])
    drill_ok = ~((gap-DRILL/2 < HOLE_CU) & foreign).any(axis=1)
    a, b = np.triu_indices(len(centers), 1)
    distances = np.linalg.norm(centers[a]-centers[b],axis=1)
    return dict(centers=len(centers), drill=DRILL, pad_clearance=PAD_GAP,
                foreign_drill_clearance=HOLE_CU,
                scope="Fixed PCB5 centres on U1 pads, PCB5 net identities, no tracks. Not DRC of PCB5.",
                pad_pass_by_outer={str(x):int(((gap.min(axis=1)>=x/2+PAD_GAP)&drill_ok).sum())
                                   for x in (15.7, 16, OUTER)},
                hole_gap_bad_pairs=int((distances-DRILL<HOLE_GAP).sum()))


def check(saved, board, targets):
    items = artwork(saved)
    if board.pads != saved.pads or board.pairs != saved.pairs or saved.ports:
        raise ValueError("Invalid ball or pair map")
    if MilIndex([scale(c, 1/MIL) for c in items]).clashes():
        raise ValueError("Spacing problem after export")
    copper = defaultdict(list)
    for c in items:
        copper[c.net].append(c)
        if c.drill and (abs(c.drill/MIL-DRILL) > 1e-5 or abs(c.width/MIL-OUTER) > 1e-5):
            raise ValueError(c.net)
    used = {n for n in copper if any(c.role != "pad" for c in copper[n])}
    ports = {n: side for n, side in board.ports.items() if n in used}
    terminal = physical_exits(items, ports)
    proof = audit_archive(saved, terminal)
    if proof["open_nets"] or set(proof["signal_via_roles"])-{"transition_required"}:
        raise ValueError(proof["open_nets"])
    for net in used-{"GND"}:
        if len(reachable(contacts(copper[net]), 0, set())) != len(copper[net]):
            raise ValueError(f"Detached segment: {net}")
        if len({c.width for c in copper[net] if len(c.points) > 1}) != 1:
            raise ValueError(f"Width step: {net}")
    doubles, missing = {}, []
    for key, pair in board.pairs.items():
        p, n = pair["p"], pair["n"]
        if p not in used and n not in used:
            missing.append(key)
            continue
        if p not in ports or n not in ports or terminal[p]["layer"] != terminal[n]["layer"]:
            raise ValueError(f"Split differential pair {key}")
        lengths = [sum(c.shape.length/MIL for c in copper[k]) for k in (p,n)]
        doubles[key] = dict(layer=terminal[p]["layer"], skew=round(abs(lengths[0]-lengths[1]), 4))
    ground = [c for c in copper["GND"] if c.layer in (0,1)]
    balls = {p.xy:p.ball for p in saved.pads}
    islands, groups = [], []
    for group in components(ground):
        pins = sorted(balls[ground[i].points[0]] for i in group if ground[i].role == "pad")
        if pins:
            groups.append(len(pins))
            if not any(ground[i].drill for i in group):
                islands.append(pins)
    refs = {n: frame(ports[n], s["xy"])[1] for n, s in terminal.items() if n in targets}
    crossings = projected_crossings([c for c in items if c.net in refs and len(c.points)>1])
    power = {p.net:p.ball for p in board.pads if p.net and p.net != "GND" and p.net not in board.ports}
    signals = {p.net:p.ball for p in board.pads if p.net in board.ports}
    holes = [c for c in items if c.drill]
    gap = min(math.dist(a.points[0], b.points[0]) for i,a in enumerate(holes) for b in holes[:i])
    returns = {v.net:round(min(math.dist(v.points[0], g.points[0]) for g in holes if g.net=="GND")/MIL,4)
               for v in holes if v.net in ports}
    return dict(unit="mil", status="PARTIAL - not for fabrication", signal_exits=len(ports),
                nearest_gnd_via=returns,
                signal_layers=dict(Counter(v["layer"] for v in terminal.values())),
                open_routed_signals=proof["open_nets"], via_count=proof["via_count"],
                via_drill=DRILL, via_outer=OUTER, min_hole_edge_gap=round(gap/MIL-DRILL,4),
                pads_hit=proof["pad_clearances"]["overlapping_rings"],
                paired=doubles, missing_pairs=missing,
                missing_signals={n:signals[n] for n in sorted(signals.keys()-used)},
                missing_power={n:power[n] for n in sorted(power.keys()-used)},
                ground=dict(pads=sum(groups), groups=len(groups), largest=max(groups),
                            pads_without_via=sum(map(len,islands)), groups_without_via=islands),
                reference_nets=len(refs), inverted=list(inversions(refs, targets)),
                projected_crossings_on_reference_subset=crossings), ports


def render(saved, ports, colors, example, nets, out, *, total=210, inline=()):
    items = sorted(artwork(saved), key=lambda c: {2:0, 16:1, 1:2, 0:3}[c.layer])
    r = plot_radius(items)
    opts = dict(colors=colors, color_pads=True, background=BG, labels=False)
    panel = plot(items, None, (-r,-r,r,r), width=2800, **opts)
    panel.save(out/"all.png")
    signal_labels(panel, items, ports, out/"signals.png", radius=r, net_colors=colors, inline_south=inline)
    preview = panel.resize((1200,1200), Image.Resampling.LANCZOS)
    d = ImageDraw.Draw(preview)
    d.text((18,4), f"12/18 mil    |    PARTIAL    |    {len(ports)} / {total} signals", font=font(21), fill="white")
    preview.save(out/"preview.png")
    for lid, name in [(1,"top"),(2,"bottom"),(16,"inner")]:
        if any(c.layer == lid for c in items):
            plot(items, lid, (-r,-r,r,r), width=2000, **opts).save(out/f"{name}.png")
    example_colors = {nets[p.ball]:colors[p.net] for p in saved.pads if p.net and nets[p.ball]}
    box = (-8.9, 6.85, -5.45, 8.92)
    sheet = Image.new("RGB", (1660, 628), "#152329")
    d = ImageDraw.Draw(sheet)
    for i, (copper, palette_, label, caption) in enumerate([
            (example, example_colors, "PCB5  /  12 x 15.7 mil", "A3, B3: drill centers inside pads"),
            (items, colors, "12 x 18 mil  /  partial", "A3, B3: DQS1_B pair pending")]):
        x = 12+824*i
        d.text((x+8,15), label, fill="white", font=font(30))
        img = plot(copper, 1, box, width=810, **dict(opts, colors=palette_))
        d2 = ImageDraw.Draw(img)
        for p in (p for p in saved.pads if p.ball in ("A3","B3")):
            cx, cy = (p.xy[0]-box[0])*810/(box[2]-box[0]), (box[3]-p.xy[1])*img.height/(box[3]-box[1])
            d2.ellipse((cx-58,cy-58,cx+58,cy+58), outline="#ffe66e", width=3)
            d2.text((cx+61,cy-52), p.ball, fill="#ffe66e", font=font(20), stroke_width=2, stroke_fill=BG)
        sheet.paste(img, (x,68))
        d.text((x+8,573), caption, fill="#ffe66e", font=font(24))
    sheet.save(out/"dqs_compare.png")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    board = Bench(ROOT/"jlc/rk3576_stage3_jlc.epro2")
    board.check_inputs(LOCK)
    targets = extract(args.reference, board)["targets"]
    out = args.out
    out.mkdir(parents=True, exist_ok=False)
    routes = solve(board, targets)
    board.export(out/"geometry.epro2", routes, load_stackup_preset("jlc_6l_3313a"))
    draft = Bench(out/"geometry.epro2")
    colors, _ = palette(LOCK)
    path = out/"colored.epro2"
    copy_archive(draft, path, colors, partial=True)
    saved = check_archive(draft, path, colors)
    report, ports = check(saved, board, targets)
    example, nets = pdn_artwork(args.reference)
    report["reference_centers_trial"] = reference_centers(saved, example, nets)
    report["guards"] = sum(c.role == "guard" for c in routes)
    (out/"coverage_mil.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print({k: v for k,v in report.items() if k not in ("missing_signals", "missing_power","ground")})
    print("GND without anchored top copper", report["ground"]["pads_without_via"])
    render(saved, ports, colors, example, nets, out)


if __name__ == "__main__":
    main()
