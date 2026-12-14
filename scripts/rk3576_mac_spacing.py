"""Read-only MAC clearance screen of the packed short escape, not an editor DRC."""

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path

import shapely as sh
from PIL import Image, ImageDraw, ImageFont

from pcb_grunt.adapters.jlc_escape import Bench, MIL
from pcb_grunt.escape_mac import mac_line
from pcb_grunt.escape_render import artwork, plot
from pcb_grunt.escape_rules import NATIVE_NAME, TEMPLATE, TOL
from rk3576_net_colors import BG


def limits(board, experimental):
    original = json.loads(TEMPLATE.read_bytes())["Spacing"]["Safe Spacing"]["copperThickness1oz"]
    experiment = json.loads(experimental.read_bytes())["Spacing"]["Safe Spacing"]["copperThickness1oz"]
    default, = [d["ruleContext"] for h, d in board.pcb if h["type"] == "RULE"
                and json.loads(h["id"])[1:] == ["SAFE", "copperThickness1oz"] and d["ruleState"] == "DEFAULT"]
    table, = default["safeSpacing"]
    if (default["isForAll"] != "ALL" or not table["isOpen"] or original["unit"] != "mil"
            or experiment["unit"] != "mil" or experiment["row"] != original["row"]
            or original["column"][0] != "Track"):
        raise ValueError("Unexpected safe spacing tables")
    # Internal EPRU geometry and matrix values are mil; 'unit' is the display setting.
    tables = {"embedded": table["content"], "template": original["tables"]["1"]["content"],
              "experiment": experiment["tables"]["1"]["content"]}
    if any(len(matrix) != len(original["row"]) for matrix in tables.values()):
        raise ValueError("Unrecognized rule matrix")
    return {kind: {name: round(matrix[original["row"].index(kind)][0] * MIL, 8)
                   for name, matrix in tables.items()} for kind in ("Track", "SMD Pad", "Via", "Hole")}


def measure(board, items):
    rows = defaultdict(list)
    balls = {p.xy: p.ball for p in board.pads}
    tracks = [c for c in items if c.role != "pad" and mac_line(c)]
    for i, line in enumerate(tracks):
        for other in items:
            if other.net == line.net or other.layer not in (0, line.layer):
                continue
            if other.role != "pad" and mac_line(other) and other in tracks[:i]:
                continue
            dist = line.shape.distance(other.shape)
            gap = dist - (line.width + other.width) / 2
            if gap > 0.4:
                continue
            kind = "Via" if other.drill else "SMD Pad" if other.role == "pad" else "Track"
            info = dict(net=line.net, other=other.net, ball=balls.get(other.points[0]) if kind == "SMD Pad" else None,
                        layer=line.layer, line_mm=line.points, obstacle_mm=other.points)
            rows[kind].append(dict(info, gap_mm=round(gap, 7)))
            if other.drill:
                rows["Hole"].append(dict(info, gap_mm=round(dist-(line.width+other.drill)/2, 7)))
    return {key: sorted(group, key=lambda row: row["gap_mm"]) for key, group in rows.items()}


def preview(board, items, rows, dest):
    colors = {json.loads(h["id"])[1]: d["specialColor"] for h, d in board.pcb
              if h["type"] == "NET" and d.get("specialColor")}
    sheet = Image.new("RGB", (1584, 568), "#14252d")
    draw = ImageDraw.Draw(sheet)
    title = ImageFont.truetype("msyhbd.ttc", 26)
    small = ImageFont.truetype("msyh.ttc", 20)
    for col, (kind, text) in enumerate([("Track", "线到线"), ("SMD Pad", "线到焊盘"), ("Hole", "线到钻孔边")]):
        row = rows[kind][0]
        a, = [c for c in items if c.net == row["net"] and c.points == row["line_mm"]]
        b, = [c for c in items if c.net == row["other"] and c.points == row["obstacle_mm"]]
        p, q = sh.shortest_line(a.shape, b.shape).coords
        dx, dy = q[0]-p[0], q[1]-p[1]
        distance = (dx**2+dy**2)**0.5
        u, v = dx/distance, dy/distance
        start = (p[0]+u*a.width/2, p[1]+v*a.width/2)
        end = (q[0]-u*(b.drill or b.width)/2, q[1]-v*(b.drill or b.width)/2)
        x, y = (start[0]+end[0])/2, (start[1]+end[1])/2
        panel = plot(items, a.layer, (x-.43, y-.32, x+.43, y+.32), width=516,
                     colors=colors, color_pads=True, background=BG, labels=False)
        mark = ImageDraw.Draw(panel)
        l, r = [(258+(px-x)*600, 192-(py-y)*600) for px, py in (start, end)]
        for color, weight in (("#091419", 6), ("white", 3)):
            mark.line((l, r), fill=color, width=weight)
            for xx, yy in (l, r):
                mark.line((xx-12*v, yy-12*u, xx+12*v, yy+12*u), fill=color, width=weight)
        left = col*528+6
        sheet.paste(panel, (left, 68))
        layer = "顶层" if a.layer == 1 else "底层"
        draw.text((left+12, 15), f"{layer}  {text}   {row['gap_mm']:.6f} mm", font=title, fill="white")
        draw.text((left+12, 460), a.net, font=small, fill=colors[a.net])
        other = (b.net or "未分配") + (f"  /  U1.{row['ball']}" if row["ball"] else "")
        draw.text((left+12, 490), other, font=small, fill=colors.get(b.net, "#ff8275"))
        if kind == "Hole":
            draw.text((left+12, 526), f"同一过孔的孔环净距  {row['gap_mm']-(b.width-b.drill)/2:.6f} mm",
                      font=small, fill="white")
    sheet.save(dest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("experimental", type=Path, help=f"Path to {NATIVE_NAME}")
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    board = Bench(args.archive)
    items = artwork(board)
    rules = limits(board, args.experimental)
    rows = measure(board, items)
    rules["Hole"]["JLCPCB_public_2026_12_14"] = 0.2
    report = dict(file=args.archive.name, sha256=hashlib.sha256(args.archive.read_bytes()).hexdigest(),
                  scope="MAC LINE vs foreign copper. Counts are primitive pairs, not DRC violations. "
                        "Embedded row order inferred from 1oz template. No mask, pours or SI.",
                  source="https://jlcpcb.com/capabilities/pcb-capabilities", checks={})
    for kind, thresholds in rules.items():
        checks = {}
        for key, threshold in thresholds.items():
            hits = [r for r in rows[kind] if r["gap_mm"] < threshold-TOL]
            checks[key] = dict(limit_mm=threshold, count=len(hits), tracks=sorted({r["net"] for r in hits}))
        affected = [r for r in rows[kind] if r["gap_mm"] < max(thresholds.values())-TOL]
        report["checks"][kind] = dict(minimum=rows[kind][0], checks=checks, flagged=affected)
        print(kind, rows[kind][0]["gap_mm"], {name: v["count"] for name, v in checks.items()})
    args.out.mkdir(parents=True, exist_ok=False)
    (args.out / "clearance.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    preview(board, items, rows, args.out / "minimum.png")


if __name__ == "__main__":
    main()
