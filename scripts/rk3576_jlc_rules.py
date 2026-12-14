"""Export standard-tier mil rules without moving copper on the RK3576 bench."""

import argparse
import json
from pathlib import Path
import zipfile

import numpy as np

from pcb_grunt.adapters.jlc_escape import Bench, MIL
from pcb_grunt.escape_rules import TEMPLATE, TOL, _fields, jlc_bga_rules, native_geometry_report
from pcb_grunt.stage3_escape import Copper


def review(board, config):
    cells, other, _, via, _, _ = _fields(config)
    drill, outer = via["viaInnerdiameterMin"], via["viaOuterdiameterMin"]
    pads = [Copper(p.net, 1, (p.xy,), p.diameter, role="pad") for p in board.pads]
    screened = native_geometry_report(config, board, pads)
    holes = [d for h, d in board.pcb if h["type"] == "VIA"]
    if not holes or any(v["viaType"] != "NORMAL" for v in holes):
        raise ValueError("Expected mechanical through vias")
    pad_xy = np.array([p.xy for p in board.pads]) / MIL
    via_xy = np.array([(v["centerX"], v["centerY"]) for v in holes]) - board.center
    pad_r = np.array([p.diameter for p in board.pads]) / (2 * MIL)
    pad_dist = np.linalg.norm(via_xy[:, None] - pad_xy, axis=2) - pad_r
    foreign = np.not_equal.outer([v["netName"] for v in holes], [p.net for p in board.pads])
    hole_dist = np.linalg.norm(via_xy[:, None] - via_xy, axis=2)
    i, j = np.triu_indices(len(holes), 1)
    via_pad, col = cells["Via", "SMD Pad"]
    copper_gap = via_pad[col]
    tol = TOL / MIL
    # Diameter checks alone cannot enforce annular width for arbitrary drill sizes.
    rings = np.array([(v["viaDiameter"] - v["holeDiameter"]) / 2 for v in holes])
    ring_target = (outer - drill) / 2
    expanded_gap = pad_dist - outer / 2
    actual_gap = pad_dist - np.array([v["viaDiameter"] for v in holes])[:, None] / 2
    return dict(
        unit="mil", native_drc=False, fabrication_approved=False,
        scope="LINE, VIA and BGA pads; active all-layer table. Counts may overlap. No pours or netlist.",
        limits={k: round(v / MIL, 6) for k, v in screened["limits_mm"].items()},
        below_minimum=screened["below_minimum"],
        vias=len(holes), min_drill=min(v["holeDiameter"] for v in holes),
        min_outer=min(v["viaDiameter"] for v in holes),
        min_track=min(d["width"] for h, d in board.pcb if h["type"] == "LINE"),
        min_annular_ring=round(float(rings.min()), 6), ring_target=round(ring_target, 6),
        thin_rings=int((rings < ring_target - tol).sum()),
        min_via_pad_gap=round(float(actual_gap.min()), 6),
        rings_overlapping_pads=int((actual_gap < -tol).any(axis=1).sum()),
        fixed_centers_trial=dict(
            drill=drill, outer=outer, pad_gap_target=copper_gap,
            min_pad_gap=round(float(expanded_gap.min()), 6),
            vias_near_any_pad=int((expanded_gap < copper_gap - tol).any(axis=1).sum()),
            vias_near_foreign_pad=int(((expanded_gap < copper_gap - tol) & foreign).any(axis=1).sum()),
            rings_overlapping_pads=int((expanded_gap < -tol).any(axis=1).sum()),
            hole_gap_pairs_including_same_net=int(
                (hole_dist[i, j] - drill < other["hole2Hole"] - tol).sum())))


def rule_rows(board, rules):
    rows = board.rows.copy()
    pending = rules.copy()
    for index, (h, _) in enumerate(board.pcb, board.start):
        if h["type"] != "RULE":
            continue
        key = tuple(json.loads(h["id"])[1:])
        if key in pending:
            header, _ = rows[index].split("||", 1)
            body = json.dumps(pending.pop(key), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            rows[index] = header + "||" + body + "|"
    if pending:
        raise ValueError("Missing default rule records")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("dest", type=Path)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    board = Bench(args.source)
    config, rules = jlc_bga_rules(board, json.loads(TEMPLATE.read_bytes()))
    rows = rule_rows(board, rules)
    if not args.check_only:
        args.dest.parent.mkdir(parents=True, exist_ok=False)
        with zipfile.ZipFile(args.source) as src, zipfile.ZipFile(args.dest, "x", zipfile.ZIP_DEFLATED) as dst:
            for name in src.namelist():
                if name == board.member:
                    dst.writestr(args.dest.stem + ".epru", "\n".join(rows))
                elif name == "project2.json":
                    info = dict(json.loads(src.read(name)), title=args.dest.stem)
                    dst.writestr(name, json.dumps(info, ensure_ascii=False, indent=2))
                else:
                    dst.writestr(name, src.read(name))
        template = args.dest.parent / "Config_DesignRule_RK3576_6L_Standard_mil.json"
        template.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
    with zipfile.ZipFile(args.dest) as z:
        if z.testzip() is not None:
            raise ValueError("Corrupt rule archive")
    saved = Bench(args.dest)
    if saved.rows != rows:
        raise ValueError("Unexpected changes to engineering data")
    audit = review(saved, config)
    if not args.check_only:
        (args.dest.parent / "review_mil.json").write_text(
            json.dumps(audit, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps(audit, indent=2))
    print(args.dest, len(rows), "records checked;", sum(a != b for a, b in zip(rows, board.rows)),
          "rules changed;", len(list(saved.geometry())), "copper primitives unchanged")


if __name__ == "__main__":
    main()
