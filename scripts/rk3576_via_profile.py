"""Apply the PCB5 15.7/12 mil profile to GroundMesh without moving any copper centers."""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import zipfile

from pcb_grunt.adapters.jlc_escape import Bench, MIL, _json
from pcb_grunt.escape_ground import components
from pcb_grunt.escape_render import artwork
from pcb_grunt.escape_standard import MilIndex, scale
from rk3576_ground_mesh import MESH, measure
from rk3576_ground_share import GROUND, RULE_SEED, SAFE, holes, pad_rule
from rk3576_jlc_rules import review
from rk3576_otg1 import write_archive
from rk3576_power_quadrants import supplies


SOURCE_HASH = "611d38c540f391db044a96c1a4b073a8b7b554e8c6943925d64e962310c11f02"
RADIUS = '["RULE","RADIUS","viaSize"]'
OUTER, DRILL = 15.7, 12


def profile(board):
    _, config, spacing, gap = pad_rule(Bench(RULE_SEED, expected_pairs=29))
    if [b for h, b in board.pcb if h.get("id") == SAFE] != [spacing]:
        raise ValueError("Unexpected clearance profile")
    form = config["Physics"]["Via Size"]["viaSize"]["form"]
    form.update(viaOuterdiameterMin=OUTER, viaOuterdiameterDefault=OUTER,
                viaInnerdiameterMin=DRILL, viaInnerdiameterDefault=DRILL)
    rows = board.rows.copy()
    counts = Counter()
    power = supplies(board)
    for index, (h, body) in enumerate(board.pcb, board.start):
        if h["type"] == "VIA":
            if (body["viaType"], body["viaDiameter"], body["holeDiameter"]) != ("NORMAL", 18, DRILL):
                raise ValueError("Unexpected input via")
            net = body["netName"]
            counts["ground" if net == "GND" else "power" if net in power else "signal"] += 1
            body = dict(body, viaDiameter=OUTER)
        elif h.get("id") == RADIUS:
            # EPRU uses radii; the JSON rule form and actual via records use diameters.
            ctx = body["ruleContext"]
            if ctx["unit"] != "mil" or body["ruleState"] != "DEFAULT":
                raise ValueError("Unexpected via rule")
            body = dict(body, ruleContext=dict(ctx, minRadius=OUTER/2, defRadius=OUTER/2,
                                               minInner=DRILL/2, defInner=DRILL/2))
        else:
            continue
        rows[index] = rows[index].split("||", 1)[0] + "||" + _json(body) + "|"
    if counts.total() != 190 or sum(x != y for x, y in zip(rows, board.rows)) != 191:
        raise ValueError("Expected 190 via edits and one rule edit")
    return rows, config, gap, counts


def connectivity(board):
    # Compare component membership, not just component counts. Through vias
    # participate in both routed layers, never join tracks by XY projection.
    groups = defaultdict(list)
    for c in artwork(board):
        for layer in ((1, 2) if c.drill else (c.layer,)):
            groups[c.net, layer].append(c)
    return {key: list(components(items)) for key, items in groups.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if sha256(MESH.read_bytes()).hexdigest() != SOURCE_HASH:
        raise ValueError("Unexpected GroundMesh revision")
    board = Bench(MESH, expected_pairs=29)
    rows, config, gap, counts = profile(board)
    if not args.verify:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        write_archive(board, rows, args.output)
    with zipfile.ZipFile(args.output) as archive:
        if archive.testzip():
            raise ValueError("Archive CRC failure")
    saved = Bench(args.output, expected_pairs=29)
    if saved.rows != rows or saved.pads != board.pads or saved.pairs != board.pairs:
        raise ValueError("Archive readback mismatch")
    audit = review(saved, config)
    if (audit["rings_overlapping_pads"] or audit["thin_rings"]
            or audit["below_minimum"] != review(board, config)["below_minimum"]
            or MilIndex([scale(c, 1/MIL) for c in artwork(saved)]).clashes(hole_smd=gap)
            or connectivity(saved) != connectivity(board)):
        raise ValueError("Clearance or connectivity regression")
    original = holes(Bench(GROUND, expected_pairs=29))
    ground = measure(saved, original)
    if ground != measure(board, original):
        raise ValueError("Ground paths changed")
    used = {p for group in ground["groups"] for p in group["sites"]}
    report = dict(unit="mil", source=MESH.name, via_counts=counts, geometry=audit,
                  same_routed_layer_components=True, ground=ground,
                  ground_sites=dict(reused=sorted(used & original), added=sorted(used-original),
                                    no_top_lead=sorted(original-used)))
    if args.verify:
        for suffix, data in ((".json", report), (".rules.json", config)):
            args.output.with_suffix(suffix).write_text(
                json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
    print(len(rows), "records;", dict(counts), "outer/drill", OUTER, DRILL)
    print("min via-pad gap", audit["min_via_pad_gap"], "GND", ground["connected"], "/", ground["total"])


if __name__ == "__main__":
    main()
