"""Compare two RK3576 escape revisions using KiCad copper plots."""

import argparse
from collections import Counter
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from pcb_grunt.adapters.jlc_escape import Bench, MIL
from rk3576_kicad_view import LAYERS, annotate, kicad, verify, write_board
from rk3576_quadrant_vip import FINAL, SOURCE, supplies


def layer_group(board, path, lid, name, vias):
    svg = ET.fromstring(f'<g id="{name}" class="layer">{annotate(board, path, lid)}</g>')
    size = float(ET.parse(path).getroot().get("viewBox").split()[2])
    if size != 64.008:
        raise ValueError("Unexpected outline for the fixed inspection views")
    positions = {(round(size/2+v["xy"][0]*MIL, 3), round(size/2-v["xy"][1]*MIL, 3)): v for v in vias}
    counts = Counter()
    for el in svg.iter():
        kind = el.get("class")
        if not vias or kind not in ("ring", "hole"):
            continue
        x, y = float(el.get("cx")), float(el.get("cy"))
        v = positions.get((round(x, 3), round(y, 3)))
        if not v:
            v, = (v for (a, b), v in positions.items() if abs(x-a)+abs(y-b) < 0.0012)
        if v["net"] != el.get("data-net"):
            raise ValueError("Via identity mismatch")
        el.set("data-owner", v["ball"])
        el.set("data-class", "vip" if v["via_in_pad"] else v["quadrant"])
        counts[kind] += 1
    if counts["ring"] != len(vias) or counts["hole"] != len(vias):
        raise ValueError("Missing via annotations")
    return ET.tostring(svg, encoding="unicode")


def revision(src):
    return src.stem.removeprefix("ProPrj_RK3576_").split("_2026-")[0].removesuffix("_Review")


def plot(src, out, prefix, groups):
    board = Bench(src, expected_pairs=29)
    audit = json.loads(src.with_suffix(".json").read_bytes())
    path = out / ("RK3576_review.kicad_pcb" if prefix == "new" else f"RK3576_{revision(src)}.kicad_pcb")
    write_board(board, path, "#0B1720DA", False)
    verify(board, path)
    args = ("export", "svg", "--mode-multi", "--exclude-drawing-sheet", "--page-size-mode", "2",
            "--common-layers", "Edge.Cuts", "--check-zones")
    kicad(*args, "--layers", ",".join(LAYERS.values()), "-o", out/"layers", path)
    vias = audit.get("vias", [])
    for i, (lid, name) in reversed(list(enumerate(LAYERS.items(), 1))):
        svg = out / "layers" / f"{path.stem}-{name.replace('.', '_')}.svg"
        groups.append(layer_group(board, svg, lid, prefix+str(i), vias))
    power = supplies(board)
    nets = {n for n, *_ in board.geometry()}
    ground = audit["ground"]
    return dict(revision=revision(src), skew=len(audit.get("signals", {}).get("skew_over_10", {})),
                connected=[k for g in ground["groups"] for k in g["balls"]],
                signals=len(nets-power.keys()-{"GND"}), power=len(nets & power.keys()),
                outward=audit.get("outward"), vip=audit.get("via_in_pad"), outer=ground["outer"],
                colors={json.loads(h["id"])[1]: b["specialColor"] for h, b in board.pcb if h["type"] == "NET"},
                powerNets=list(power))


def export_views(source, previous, out):
    out.mkdir(parents=True, exist_ok=True)
    groups = []
    data = {key: plot(src, out, key, groups) for key, src in (("old", previous), ("new", source))}
    template = Path(__file__).with_name("rk3576_vip_layers.html").read_text(encoding="utf-8")
    html = template.replace("<!--plots-->", "".join(groups)).replace("/*DATA*/null", json.dumps(data))
    (out / "RK3576_layers.html").write_text(html, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=FINAL)
    parser.add_argument("--previous", type=Path, default=SOURCE)
    parser.add_argument("--out", type=Path, default=Path("work/rk3576/promo/kicad_vip"))
    args = parser.parse_args()
    export_views(args.source, args.previous, args.out)


if __name__ == "__main__":
    main()
