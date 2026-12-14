"""Transfer the local RK3576 short escape into KiCad for inspection and photography."""

import argparse
from base64 import b64encode
from collections import Counter
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import xml.etree.ElementTree as ET

from pcb_grunt.adapters.env import find_kicad_cli
from pcb_grunt.adapters.jlc_escape import Bench, COPPER, MIL
from pcb_grunt.adapters.kicad import parse_kicad_pcb_geometry
from pcb_grunt.adapters.kicad_export import _emit_gnd_zone, _esc
from pcb_grunt.escape_render import artwork
from pcb_grunt import escape_standard as solver
from rk3576_ground_mesh import MESH, measure
from rk3576_ground_share import GROUND, holes, mil
from rk3576_power_quadrants import EDGE, ROOT, SOURCE, supplies


SRC = MESH
LEGACY = ROOT/"ProPrj_RK3576_PDN_MAC_2026-12-14.epro2"
OUT = Path("work/rk3576/promo/kicad")
LAYERS = dict(zip(COPPER, ("F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu")))
ORIGIN = 100


def at(x, y):
    return f"{ORIGIN+x:.6f} {ORIGIN-y:.6f}"


def rect(path, center):
    x, y, line, x0, v, u, v0, u0, y0, x1, y1 = path
    if line != "L" or (x0, v0, u0, y0, x1, y1) != (x, v, u, y, x, y):
        raise ValueError("Expected the rectangular RK3576 test board")
    cx, cy = center
    return (ORIGIN + (x-cx)*MIL, ORIGIN - (v-cy)*MIL,
            ORIGIN + (u-cx)*MIL, ORIGIN - (y-cy)*MIL)


def stack(board, mask):
    physical = {json.loads(h["id"])[1]: b for h, b in board.pcb if h["type"] == "LAYER_PHYS"}
    for side, name in (("F", "Top"), ("B", "Bottom")):
        film = [
            f'(layer "{side}.SilkS" (type "{name} Silk Screen") (color "White"))',
            f'(layer "{side}.Paste" (type "{name} Solder Paste"))',
            f'(layer "{side}.Mask" (type "{name} Solder Mask") (color "{mask}") (thickness 0.01))',
        ]
        if side == "F":
            yield from film
            for i, lid in enumerate(COPPER):
                if i:
                    d = physical[360+i]
                    kind = "prepreg" if i % 2 else "core"
                    yield (f'(layer "dielectric {i}" (type "{kind}") (thickness {d["thickness"]*MIL:.6f})'
                           f' (material "{_esc(d["material"])}") (epsilon_r {d["permittivity"]}))')
                yield f'(layer "{LAYERS[lid]}" (type "copper") (thickness {physical[lid]["thickness"]*MIL:.6f}))'
        else:
            yield from reversed(film)


def screen():
    """Silkscreen on the photographic copy only, outside the routed area."""
    def line(x, y, u, v, w=0.065):
        return (f'(gr_line (start {at(x,y)}) (end {at(u,v)})'
                f' (stroke (width {w}) (type solid)) (layer "F.SilkS"))')

    def text(label, x, y, size, weight, align):
        return (f'(gr_text "{label}" (at {at(x,y)}) (layer "F.SilkS")'
                f' (effects (font (size {size} {size}) (thickness {weight})) (justify {align})))')

    for a in (1, -1):
        for b in (1, -1):
            yield line(a*10.65, b*10.65, a*9.95, b*10.65)
            yield line(a*10.65, b*10.65, a*10.65, b*9.95)
        for k in range(-18, 19):
            end = 10.63 if k % 4 == 0 else 10.45
            yield line(10.34*a, k/2, end*a, k/2, 0.05)
    yield text("PCB-GRUNT", -9.0, 10.45, 0.52, 0.093, "left")
    yield text("RK3576", 9.0, 10.45, 0.52, 0.093, "right")
    yield line(-3.95, 10.45, 5.25, 10.45, 0.045)
    yield text("U1   /   BGA 698", -9, -10.45, 0.36, 0.061, "left")
    yield text("06 L   /   ESCAPE STUDY", 9, -10.45, 0.36, 0.061, "right")
    for i in range(6):
        yield line(-0.86+i*0.31, -10.69, -0.62+i*0.31, -10.21, 0.14)


def write_board(board, dest, mask, exhibit):
    rows = ["""(kicad_pcb (version 20250513) (generator "pcb_grunt")
    (general (thickness 1.6)) (paper "A4")
    (title_block (title "RK3576 / short escape study")
     (comment 1 "Visualization only. Incomplete routing. Do not fabricate."))
    (layers (0 "F.Cu" signal) (4 "In1.Cu" power) (6 "In2.Cu" signal)
     (8 "In3.Cu" signal) (10 "In4.Cu" power) (2 "B.Cu" signal)
     (1 "F.Mask" user) (3 "B.Mask" user) (5 "F.SilkS" user) (7 "B.SilkS" user)
     (13 "F.Paste" user) (15 "B.Paste" user) (25 "Edge.Cuts" user) (35 "F.Fab" user))
    (setup (stackup""", *stack(board, mask), '(copper_finish "ENIG")) (pad_to_mask_clearance 0))']
    names = sorted({p.net for p in board.pads} | {g[0] for g in board.geometry()} | {""})
    ids = {n: i for i, n in enumerate(names)}
    rows.extend(f'(net {i} "{_esc(n)}")' for n, i in ids.items())
    outline, = [b for h, b in board.pcb if h["type"] == "POLY" and b["layerId"] == 11]
    x, y, u, v = rect(outline["path"], board.center)
    rows.append(f'(gr_rect (start {x} {y}) (end {u} {v}) (stroke (width 0.1) (type solid))'
                ' (fill none) (layer "Edge.Cuts"))')
    for h, b in board.pcb:
        if h["type"] == "POUR":
            rows.append(_emit_gnd_zone(LAYERS[b["layerId"]], ids[b["netName"]],
                                       *rect(b["path"][0], board.center)))
    rows.append(f'''(footprint "pcb_grunt:RK3576_BGA698" (layer "F.Cu") (at {at(0,0)})
      (property "Reference" "U1" (at 0 -11.5) (layer "F.Fab") (hide yes))
      (property "Value" "RK3576" (at 0 11.5) (layer "F.Fab") (hide yes)) (attr smd)''')
    finish = '"F.Cu" "F.Mask"' if exhibit else '"F.Cu" "F.Mask" "F.Paste"'
    for p in board.pads:
        x, y = p.xy
        rows.append(f'(pad "{p.ball}" smd circle (at {x:.6f} {-y:.6f})'
                    f' (size {p.diameter:.6f} {p.diameter:.6f}) (layers {finish})'
                    f' (net {ids[p.net]} "{_esc(p.net)}"))')
    rows.append(")")
    for net, lid, pts, w, drill in board.geometry():
        start = at(*pts[0])
        if drill:
            rows.append(f'(via (at {start}) (size {w:.6f}) (drill {drill:.6f})'
                        f' (layers "F.Cu" "B.Cu") (net {ids[net]}))')
        else:
            path = f"(start {start}) (end {at(*pts[1])})"
            rows.append(f'(segment {path} (width {w:.6f}) (layer "{LAYERS[lid]}") (net {ids[net]}))')
            if exhibit:
                layer = {1: "F.Mask", 2: "B.Mask"}[lid]
                rows.append(f'(gr_line {path} (stroke (width {w+0.012:.6f}) (type solid)) (layer "{layer}"))')
    if exhibit:
        rows.extend(screen())
    rows.append(")")
    dest.write_text("\n".join(rows), encoding="utf-8")


def verify(board, dest):
    data = parse_kicad_pcb_geometry(dest)
    pads = data["footprints"]["U1"]["pads"]
    tracks, vias = data["segments"], data["vias"]
    def point(x, y):
        return round(x, 6), round(y, 6)
    def world(p):
        return point(ORIGIN+p[0], ORIGIN-p[1])
    def xy(item, i=""):
        return point(item[f"x{i}_mm"], item[f"y{i}_mm"])
    # The repository reader normalizes only pad centers to five decimal places.
    expected = Counter((p.ball, p.net, tuple(round(v, 5) for v in world(p.xy)),
                        round(p.diameter, 6)) for p in board.pads)
    actual = Counter((p["pad"], p["net"], xy(p), p["width_mm"]) for p in pads)
    if expected != actual:
        raise ValueError("Pad mismatch")
    expected = Counter((net, LAYERS.get(lid, "via"), tuple(map(world, pts)), round(w, 6), round(d, 6))
                       for net, lid, pts, w, d in board.geometry())
    actual = Counter((s["net"], s["layer"], (xy(s, 1), xy(s, 2)), s["width_mm"], 0) for s in tracks)
    actual.update((v["net"], "via", (xy(v),), v["pad_mm"], v["drill_mm"]) for v in vias)
    if expected != actual:
        raise ValueError(f"Copper mismatch: {(expected-actual).most_common(1)}")
    print(dest, len(pads), "pads,", len(tracks), "tracks,", len(vias), "vias: match")


def kicad(*args):
    result = subprocess.run([find_kicad_cli(), "pcb", *args], capture_output=True)
    if result.returncode:
        raise RuntimeError((result.stdout + result.stderr).decode("utf-8", "replace"))


def csi_trial(board):
    """Remove one pair in memory and solve again with the board's via diameter."""
    pair = tuple(board.pairs["MIPI_DPHY_CSI3_RX_CLK"][leg] for leg in ("p", "n"))
    base = Bench(Path("work/rk3576/jlc/rk3576_stage3_jlc.epro2"))
    side = base.ports[pair[0]]
    pads = [replace(p, xy=tuple(v/MIL for v in p.xy), diameter=p.diameter/MIL) for p in board.pads]
    items = [solver.scale(c, 1/MIL) for c in artwork(board)]
    (outer, drill), = {(round(c.width, 6), round(c.drill, 6)) for c in items if c.drill}
    if drill != solver.DRILL:
        raise ValueError("CSI replay requires the standard drill")
    fixed = solver.MilIndex([c for c in items if c.role == "pad"])
    rest = solver.MilIndex([c for c in items if c.role != "pad" and c.net not in pair])
    tree, lanes = solver.sites(pads, outer=outer), solver.channels(pads, side)
    top, access = {}, {}
    for p in pads:
        if p.net not in pair:
            continue
        top[p.net] = solver.top_paths(p, side, lanes, True, fixed)
        access[p.net] = solver.leads(p, tree, fixed, "transition", [5], 62, 14, outer=outer)
        if len(access[p.net]) < 4 or not top[p.net]:
            direct, vias = solver.search_gaps(p, fixed, 5, side, True, outer=outer)
            top[p.net].extend(direct)
            access[p.net].extend(vias)
    # The reference has no lane targets for these two pins.
    options = solver.pairs(pair, side, top, access, fixed, {})
    valid = list(solver.legal(options, rest))
    chosen = solver.select(valid, base.ports, {})
    if not chosen:
        raise ValueError("No CSI3 solution")

    def signature(copper):
        for c in copper:
            pts = tuple(tuple(round(x, 5) for x in p) for p in c.points)
            for a, b in zip(pts, pts[1:] if not c.drill else pts):
                yield c.net, c.layer, a, b, round(c.width, 5), round(c.drill, 5)

    actual = [c for c in items if c.net in pair and c.role != "pad"]
    if Counter(signature(chosen)) != Counter(signature(actual)):
        raise ValueError("Local optimum differs from board")
    trials = []
    for o in options:
        clashes = solver.MilIndex(o.copper).clashes(rest)
        trials.append(dict(layer=COPPER.index(o.copper[-1].layer)+1, cost=o.cost,
                           conflicts=sorted({rest.items[j].net for i, j in clashes}),
                           selected=o.copper == chosen,
                           copper=[dict(net=c.net, layer=c.layer, width=c.width, drill=c.drill, pts=c.points)
                                   for c in o.copper]))
    print(f"CSI3 local solve: {len(options)} candidates, {len(valid)} legal, {len(list(signature(chosen)))} objects match")
    return dict(units="mil", origin="U1, Y up", candidates=trials)


def annotate(board, path, lid):
    """Map KiCad plot objects to nets by position, never by the SVG draw order."""
    plot = ET.parse(path).getroot()
    _, _, width, height = map(float, plot.get("viewBox").split())
    def coord(p):
        return width/2+p[0], height/2-p[1]
    segments = [(n, (*coord(pts[0]), *coord(pts[1]))) for n, l, pts, _, _ in board.geometry()
                if l == lid]
    centers = [(p.net, p.ball, coord(p.xy), p.diameter, 0) for p in board.pads] if lid == 1 else []
    vias = [(n, "", coord(pts[0]), w, d) for n, _, pts, w, d in board.geometry() if d]
    centers.extend(vias)
    seen = Counter()
    for group in plot.findall("{*}g"):
        for node in group:
            if node.tag.endswith("circle"):
                center = float(node.get("cx")), float(node.get("cy"))
                # A via-in-pad can share the exact pad center in the top plot.
                diameter = float(node.get("r"))*2
                (net, ball, (x, y), outer, drill), = (entry for entry in centers
                    if abs(entry[2][0]-center[0])+abs(entry[2][1]-center[1]) < 0.0002
                    and min(abs(diameter-entry[3]), abs(diameter-entry[4])) < 0.00011)
                kind = "pad" if ball else "hole" if abs(diameter-drill) < 0.00011 else "ring"
                if kind != "hole" and abs(diameter-outer) >= 0.00011:
                    raise ValueError(f"KiCad size mismatch: {net} {kind}")
                if ball:
                    node.set("data-ball", ball)
                elif kind == "ring":
                    node.set("data-size", f"{round(outer/MIL, 3):g}/{round(drill/MIL, 3):g}")
                    if net == "GND":
                        node.set("data-site", json.dumps(mil((x-width/2, height/2-y))))
            elif node.tag.endswith("path") and "L" in node.get("d"):
                line = tuple(map(float, node.get("d").replace("M", "").replace("L", " ").split()))
                idx, = (i for i, (_, pts) in enumerate(segments)
                        if all(abs(a-b) < 0.00011 for a, b in zip(pts, line, strict=True)))
                net, _ = segments.pop(idx)
                kind = "trace"
                node.set("pathLength", "1")
            elif "evenodd" in node.get("style", ""):
                net, kind = "GND", "zone"
            else:
                continue
            seen[kind] += 1
            node.set("class", kind)
            node.set("data-net", net)
    if (segments or seen["hole"] != len(vias) or seen["ring"] != len(vias)
            or (lid == 1 and seen["pad"] != len(board.pads)) or (lid in (15, 18) and not seen["zone"])):
        raise ValueError(f"Incomplete KiCad layer: {lid} {seen}")
    print(LAYERS[lid], dict(seen))
    ET.register_namespace("", "http://www.w3.org/2000/svg")
    return "".join(ET.tostring(group, encoding="unicode") for group in plot.findall("{*}g"))


def comparison_plots(out, args, compare_mesh):
    # Keep comparison geometry in separate KiCad files and separate SVG groups.
    legacy = Bench(LEGACY)
    data = {n for key, pair in legacy.pairs.items() if key.startswith("UFS_") for n in pair.values()}
    legacy.pcb = [(h, b) for h, b in legacy.pcb if h["type"] not in ("LINE", "VIA") or b["netName"] in data]
    if len(data) != 8 or {n for n, *_ in legacy.geometry()} != data:
        raise ValueError("Missing legacy UFS pairs")
    boards = {"prior": Bench(GROUND, expected_pairs=29), "before": Bench(SOURCE, expected_pairs=29),
              "edge": Bench(EDGE, expected_pairs=29), "legacy": legacy}
    if compare_mesh:
        boards["mesh"] = Bench(MESH, expected_pairs=29)
    for key, board in boards.items():
        dest = out/f"RK3576_{key}.kicad_pcb"
        write_board(board, dest, "#0B1720DA", False)
        verify(board, dest)
        kicad(*args, "--layers", "F.Cu,B.Cu", "-o", out/"layers", dest)
        for i, lid in ((1, 1), (6, 2)):
            path = out/"layers"/f"{dest.stem}-{LAYERS[lid].replace('.', '_')}.svg"
            yield f'<g id="{key}{i}" class="layer l{i}">{annotate(board, path, lid)}</g>'
        if key == "mesh":
            kicad(*args, "--layers", "In1.Cu,In4.Cu", "--check-zones", "-o", out/"filled", dest)
            for i, lid in ((2, 15), (5, 18)):
                path = out/"filled"/f"{dest.stem}-{LAYERS[lid].replace('.', '_')}.svg"
                yield f'<g id="{key}{i}" class="layer l{i}">{annotate(board, path, lid)}</g>'


def review(board, out):
    dest = out/"RK3576_review.kicad_pcb"
    args = ("export", "svg", "--mode-multi", "--exclude-drawing-sheet", "--page-size-mode", "2",
            "--common-layers", "Edge.Cuts")
    kicad(*args, "--layers", ",".join(LAYERS.values()), "-o", out/"layers", dest)
    kicad(*args, "--layers", "In1.Cu,In4.Cu", "--check-zones", "-o", out/"filled", dest)
    groups = []
    for i, (lid, name) in enumerate(LAYERS.items(), 1):
        folder = "filled" if lid in (15, 18) else "layers"
        svg = out / folder / f"RK3576_review-{name.replace('.', '_')}.svg"
        groups.append(f'<g id="l{i}" class="layer l{i}">{annotate(board, svg, lid)}</g>')
    groups.extend(comparison_plots(out, args, board.path.resolve() != MESH.resolve()))
    photo = out/"hero-3k.png"
    display = out/"RK3576_display_only.kicad_pcb"
    stamp = photo.with_suffix(".sha256")
    key = sha256(display.read_bytes()).hexdigest()
    if not photo.exists() or not stamp.exists() or key != stamp.read_text():
        kicad("render", "-w", "3008", "--height", "1696", "--zoom", "3.38", "--rotate",
              "-47,0,21", "--perspective", "--use-board-stackup-colors", "--quality", "high",
              "--light-top", "0.34,0.25,0.22", "--light-side", "0.14,0.12,0.14",
              "--light-camera", "0.31,0.25,0.26", "-o", photo, display)
        stamp.write_text(key)
    template = Path(__file__).with_name("rk3576_layers.html").read_text(encoding="utf-8")
    trial = csi_trial(board)
    (out/"csi3_trial.json").write_text(json.dumps(trial, indent=2), encoding="utf-8")
    html = template.replace("<!--plots-->", "".join(groups)).replace("PHOTO_DATA", b64encode(photo.read_bytes()).decode())
    html = html.replace("/*TRIAL*/null", json.dumps(trial, separators=(",", ":")))
    nets = supplies(board)
    prior = Bench(GROUND, expected_pairs=29)
    ground = measure(board, holes(prior))
    previous = measure(prior, holes(prior))
    ground["prior"] = [ball for group in previous["groups"] for ball in group["balls"]]
    if board.path.resolve() != MESH.resolve():
        baseline = measure(Bench(MESH, expected_pairs=29), holes(prior))
        if baseline["groups"] != ground["groups"]:
            raise ValueError("Via comparison requires identical ground paths")
    html = html.replace("/*GROUND*/null", json.dumps(ground, separators=(",", ":")))
    colors = {json.loads(h["id"])[1]: b["specialColor"] for h, b in board.pcb if h["type"] == "NET"}
    html = html.replace("/*POWER*/null", json.dumps({n: colors[n] for n in sorted(nets)}))
    (out/"RK3576_layers.html").write_text(html, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=SRC)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--mask", default="#0B1720DA")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    board = Bench(args.source, expected_pairs=29)
    for name, exhibit in (("RK3576_review", False), ("RK3576_display_only", True)):
        dest = args.out / f"{name}.kicad_pcb"
        write_board(board, dest, args.mask, exhibit)
        verify(board, dest)
    review(board, args.out)


if __name__ == "__main__":
    main()
