"""Try single-hop power leads in adjacent BGA voids on a separate review copy."""

import argparse
from collections import Counter
from copy import deepcopy
import hashlib
from itertools import product
import json
from pathlib import Path
import zipfile

from pcb_grunt.adapters.jlc_escape import Bench, MIL, _json
from pcb_grunt.escape_audit import contacts, reachable
from pcb_grunt.escape_render import artwork
from pcb_grunt.escape_rules import TEMPLATE, _fields, jlc_bga_rules
from pcb_grunt.escape_standard import MilIndex, scale, select, via
from pcb_grunt.stage3_escape import Choice, Copper
from rk3576_jlc_rules import review
from rk3576_otg1 import write_archive


ROOT = Path("work/rk3576/jlc_escape")
SOURCE = ROOT / "ProPrj_RK3576_NoGNDTracks_Review_2026-12-14.epro2"
SOURCE_HASH = "dbe949587d695305e7cd87c50c2284d792e47c4397520ec39e1ec59c0b16dfb0"
BALLS = ("2A2", "2A4", "2A5", "2A7", "2A8", "2A10", "2B2", "2B10", "2C4", "2C9")
SAFE = '["RULE","SAFE","copperThickness1oz"]'


def pad_rule(board):
    """Restore only Hole -> SMD Pad from the user's template, not track, plane or via."""
    template = json.loads(TEMPLATE.read_bytes())
    strict, _ = jlc_bga_rules(board, template)
    config = deepcopy(strict)
    key = ("Hole", "SMD Pad")
    row, col = _fields(template)[0][key]
    gap = row[col]
    table = config["Spacing"]["Safe Spacing"]["copperThickness1oz"]
    i, j = table["row"].index(key[0]), table["column"].index(key[1])
    body, = [deepcopy(b) for h, b in board.pcb if h.get("id") == SAFE]
    native, = body["ruleContext"]["safeSpacing"]
    if not (native["content"][i][j] == table["tables"]["1"]["content"][i][j] == 7.874
            and gap == 6.9291 and body["ruleContext"]["unit"] == "mil"):
        raise ValueError("Unexpected drill-to-pad profile")
    native["content"][i][j] = table["tables"]["1"]["content"][i][j] = gap
    return strict, config, body, gap


def nearest(board, gap):
    pads = {p.ball: p for p in board.pads}
    nets = {pads[k].net for k in BALLS}
    if len(nets) != len(BALLS) or "" in nets or "GND" in nets:
        raise ValueError("Expected independent power nets")
    obstacles = [scale(c, 1/MIL) for c in artwork(board) if c.role == "pad" or c.net not in nets]
    fixed = MilIndex(obstacles)
    pitch = round((pads["2A3"].xy[0] - pads["2A2"].xy[0]) / MIL, 6)
    options = []
    for ball in BALLS:
        pad = pads[ball]
        x, y = (round(a/MIL, 6) for a in pad.xy)
        for dx, dy in product((-1, 1), repeat=2):
            hole = (round(x+dx*pitch/2, 6), round(y+dy*pitch/2, 6))
            lead = Copper(pad.net, 1, ((x, y), hole), 9, role="power_lead")
            copper = [lead, via(pad.net, hole, "power")]
            if not MilIndex(copper).clashes(fixed, hole_smd=gap):
                # Equal lengths: stay inside the array, then mirror left and right banks.
                cost = 2*(dy > 0) + (dx*x < 0)
                options.append(Choice(pad.net, cost, copper))
    routes = select(options, {}, {}) if options else []
    if {c.net for c in routes if c.drill} != nets:
        raise ValueError("Not all ten power balls have legal adjacent vias")
    if MilIndex(obstacles+routes).clashes(hole_smd=gap):
        raise ValueError("Adjacent vias violate the requested profile")
    return nets, routes


def replace_row(board, nets, routes, rule):
    rows = []
    records = board.copper_records([scale(c, MIL) for c in routes])
    ticket = max(h["ticket"] for h, _ in board.pcb)
    for i, (h, b) in enumerate(board.pcb, board.start):
        if h["type"] in ("LINE", "VIA") and b["netName"] in nets:
            continue
        if rule and h.get("id") == SAFE:
            rows.append(_json(h)+"||"+_json(rule)+"|")
            continue
        rows.append(board.rows[i])
    for kind, body in records:
        ticket += 1
        uid = hashlib.sha256(f"north:{ticket}:{_json(body)}".encode()).hexdigest()[:16]
        rows.append(_json(dict(type=kind, ticket=ticket, id=uid))+"||"+_json(body)+"|")
    return board.rows[:board.start] + rows + board.rows[board.stop:]


def metrics(board, nets):
    copper = [scale(c, 1/MIL) for c in artwork(board)]
    holes = [c for c in copper if c.net in nets and c.drill]
    pads = [c for c in copper if c.role == "pad"]
    lines = [c for c in copper if c.net in nets and len(c.points) > 1]
    for net in nets:
        group = [c for c in copper if c.net == net]
        if sum(bool(c.drill) for c in group) != 1 or len(reachable(contacts(group), 0, set())) != len(group):
            raise ValueError(f"Disconnected power escape: {net}")
    lengths = {n: round(sum(c.shape.length for c in lines if c.net == n), 5) for n in sorted(nets)}
    return dict(length=round(sum(c.shape.length for c in lines), 4),
                lengths=lengths, longest=max(lengths.values()), segments=len(lines),
                min_drill_to_foreign_pad=round(min(h.shape.distance(p.shape)-(h.drill+p.width)/2
                                                   for h in holes for p in pads if h.net != p.net), 4),
                min_ring_to_pad=round(min(h.shape.distance(p.shape)-(h.width+p.width)/2
                                          for h in holes for p in pads), 4),
                sites={c.net: [round(z, 5) for z in c.points[0]] for c in holes})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--strict-control", action="store_true",
                        help="Same short geometry, retain 7.874 mil for a negative control only")
    args = parser.parse_args()
    if hashlib.sha256(SOURCE.read_bytes()).hexdigest() != SOURCE_HASH:
        raise ValueError("Wrong input revision")
    source = Bench(SOURCE, expected_pairs=29)
    strict, config, rule, gap = pad_rule(source)
    nets, routes = nearest(source, gap)
    rows = replace_row(source, nets, routes, None if args.strict_control else rule)
    if not args.verify:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        write_archive(source, rows, args.output)
    with zipfile.ZipFile(args.output) as z:
        if z.testzip():
            raise ValueError("Archive CRC failure")
    board = Bench(args.output, expected_pairs=29)
    if board.rows != rows or board.pads != source.pads or board.pairs != source.pairs:
        raise ValueError("Archive readback mismatch")
    for field in ("id", "ticket"):
        if len({h.get(field) for h, b in board.pcb}) != len(board.pcb):
            raise ValueError(f"Duplicate {field}")
    def unchanged(b):
        return Counter(c for c in b.geometry() if c[0] not in nets)
    if (unchanged(source) != unchanged(board)
            or MilIndex([scale(c, 1/MIL) for c in artwork(board)]).clashes(hole_smd=gap)):
        raise ValueError("Unexpected copper or clearance change")
    audit = review(board, config)
    control = review(board, strict)
    strict_gap = control["limits"]["Hole/SMD Pad"]
    # At the top edge two of the diagonal sites have fewer than four neighbours.
    copper = [scale(c, 1/MIL) for c in artwork(board)]
    neighbours = sum(h.shape.distance(p.shape) - (h.drill+p.width)/2 < strict_gap
                     for h in copper if h.drill and h.net in nets
                     for p in copper if p.role == "pad" and h.net != p.net)
    if (audit["below_minimum"] != review(source, strict)["below_minimum"] or audit["rings_overlapping_pads"]
            or control["below_minimum"] != {**audit["below_minimum"], "Hole/SMD Pad": neighbours}):
        raise ValueError("Geometry regression")
    report = dict(unit="mil", source=SOURCE.name, before=metrics(source, nets),
                  after=metrics(board, nets), geometry=control if args.strict_control else audit,
                  strict_counts=control["below_minimum"], template_counts=audit["below_minimum"])
    if args.verify:
        args.output.with_suffix(".json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(len(rows), "records verified;", report["geometry"]["below_minimum"])
    print(report["before"], report["after"], sep="\n")


if __name__ == "__main__":
    main()
