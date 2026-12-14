"""Route the RK3576 regular supply grid by physical quadrant, in mil."""

import argparse
from collections import Counter
import hashlib
from itertools import product
import json
from pathlib import Path
import zipfile

from pcb_grunt.adapters.jlc_escape import Bench, MIL
from pcb_grunt.escape_render import artwork
from pcb_grunt.escape_standard import MilIndex, REVIEW, scale, select, via
from pcb_grunt.stage3_escape import Choice, Copper
from rk3576_jlc_rules import review
from rk3576_otg1 import write_archive
from rk3576_power_row import ROOT, SOURCE as RULE_SEED, SAFE, metrics, pad_rule, replace_row


SOURCE = ROOT / "ProPrj_RK3576_PowerNear_Review_2026-12-14.epro2"
SOURCE_HASH = "403da9c5a7ea283afeb91ca437c57f09393d90d018c6d7525234f44776a87e5a"
LOCK = ROOT / "otg1_no_gnd_tracks/pinmux_otg1_trial.json"
MAIN = ROOT / "ProPrj_RK3576_PowerOut_Review_2026-12-14.epro2"
EDGE = ROOT / "ProPrj_RK3576_PowerEdge_Review_2026-12-14.epro2"


def supplies(board):
    locked = json.loads(LOCK.read_bytes())
    by_ball = {p.ball: p.net for p in board.pads}
    power = {a["net"]: a["ball"] for a in locked["assignments"] if a["group"] == "POWER"}
    if (not locked["ok"] or len(power) != 90 or any(not n or n == "GND" or by_ball[k] != n
                                                    for n, k in power.items())):
        raise ValueError("Unexpected power ball map")
    return power


def direction(x, y):
    # The central row is within 0.01 mil of Y=0; break ties towards the top.
    return (1 if x > 0 else -1, 1 if y >= -0.01 else -1)


def candidates(pads, fixed, half_pitch, gap, allow_edge):
    for p in pads:
        start = x, y = tuple(round(z/MIL, 6) for z in p.xy)
        sx, sy = direction(x, y)
        for dx, dy in product((-1, 1), repeat=2):
            if (dx, dy) != (sx, sy) and (not allow_edge or (dx, dy) == (-sx, -sy)):
                continue
            end = (round(x+dx*half_pitch, 6), round(y+dy*half_pitch, 6))
            # 8 mil keeps 7.874 mil drill-to-track even between adjacent parallel leads.
            copper = [Copper(p.net, 1, (start, end), 8, role="power_lead"), via(p.net, end, "power")]
            if not MilIndex(copper).clashes(fixed, hole_smd=gap):
                cost = 100*(dx != sx) + (1 if abs(y) < 0.01 else 101)*(dy != sy)
                yield Choice(p.net, cost, copper)


def solve(board, power, gap, allow_edge):
    # The 1-series perimeter has a different pitch. Keep its two short escapes and
    # leave the one blocked ball unconnected rather than routing it back inside.
    nets = {n for n, k in power.items() if k.startswith("2") and k not in REVIEW}
    pads = {p.ball: p for p in board.pads}
    step = round((pads["2A3"].xy[0]-pads["2A2"].xy[0])/(2*MIL), 6)
    fixed = MilIndex([scale(c, 1/MIL) for c in artwork(board) if c.role == "pad" or c.net not in nets])
    regular = [p for p in board.pads if p.net in nets]
    options = list(candidates(regular, fixed, step, gap, allow_edge))
    routes = select(options, {}, {})
    chosen = {c.net for c in routes if c.drill}
    original = {n for n, *_ in board.geometry() if n in nets}
    if not original <= chosen or (allow_edge and chosen != nets):
        raise ValueError("Lost an existing connection or incomplete edge trial")
    if MilIndex(fixed.items+routes).clashes(hole_smd=gap):
        raise ValueError("Power escape clearance error")
    return nets, routes


def measure(board, power, regular, allow_edge):
    copper = [scale(c, 1/MIL) for c in artwork(board) if c.net in power and c.role != "pad"]
    done = {c.net for c in copper}
    result = metrics(board, done)
    pads = {p.net: p for p in board.pads if p.net in power}
    rows = {}
    for n in sorted(done & regular):
        lead, = [c for c in copper if c.net == n and not c.drill]
        hole, = [c for c in copper if c.net == n and c.drill]
        (x, y), (u, v) = lead.points
        dx, dy = u-x, v-y
        expected = direction(x, y)
        actual = direction(dx, dy)
        if (lead.layer != 1 or abs(lead.width-8) > 1e-5
                or abs(abs(dx)-12.795) > 1e-5 or abs(abs(dy)-12.795) > 1e-5
                or any(abs(a-b/MIL) > 1e-5 for a, b in zip((x, y), pads[n].xy))
                or hole.points[0] != (u, v) or abs(hole.drill-12)+abs(hole.width-18) > 1e-5
                or (not allow_edge and expected != actual) or all(a != b for a, b in zip(actual, expected))):
            raise ValueError(f"Unexpected lead: {n}")
        rows[power[n]] = dict(net=n, target=expected, direction=actual, width=8,
                              length=round(lead.shape.length, 5))
    result.update(regular=len(rows), connected=len(done), balls=rows,
                  exceptions=[k for k, r in rows.items() if r["target"] != r["direction"]],
                  kept_perimeter=sorted(power[n] for n in done-regular),
                  unresolved={power[n]: n for n in sorted(power.keys()-done)})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--allow-edge", action="store_true", help="Allow one axis to turn in congested banks")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if hashlib.sha256(SOURCE.read_bytes()).hexdigest() != SOURCE_HASH:
        raise ValueError("Unexpected input revision")
    board = Bench(SOURCE, expected_pairs=29)
    _, config, rule, gap = pad_rule(Bench(RULE_SEED, expected_pairs=29))
    if [b for h, b in board.pcb if h.get("id") == SAFE] != [rule]:
        raise ValueError("Expected PowerNear rules")
    power = supplies(board)
    regular, routes = solve(board, power, gap, args.allow_edge)
    rows = replace_row(board, regular, routes, None)
    if not args.verify:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        write_archive(board, rows, args.output)
    with zipfile.ZipFile(args.output) as z:
        if z.testzip():
            raise ValueError("Archive CRC mismatch")
    saved = Bench(args.output, expected_pairs=29)
    if saved.rows != rows or saved.pads != board.pads or saved.pairs != board.pairs:
        raise ValueError("Readback mismatch")
    for field in ("id", "ticket"):
        if len({h.get(field) for h, _ in saved.pcb}) != len(saved.pcb):
            raise ValueError(f"Duplicate {field}")
    def fixed(b):
        return Counter(c for c in b.geometry() if c[0] not in regular)
    audit = review(saved, config)
    if (fixed(saved) != fixed(board) or audit["rings_overlapping_pads"]
            or audit["below_minimum"] != review(board, config)["below_minimum"]
            or MilIndex([scale(c, 1/MIL) for c in artwork(saved)]).clashes(hole_smd=gap)):
        raise ValueError("Geometry or rule regression")
    previous = {n for n, *_ in board.geometry() if n in power}
    after = measure(saved, power, regular, args.allow_edge)
    report = dict(unit="mil", reference="U1, Y up", source=SOURCE.name,
                  allow_edge=args.allow_edge, before=metrics(board, previous),
                  same_nets_after=metrics(saved, previous), after=after, geometry=audit)
    if args.verify:
        args.output.with_suffix(".json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(len(rows), "records checked;", audit["vias"], "vias;", audit["below_minimum"])
    print({k: after[k] for k in ("regular", "connected", "exceptions", "unresolved", "longest",
                                  "min_ring_to_pad", "min_drill_to_foreign_pad")})
    print("Previous 15 leads:", report["before"]["length"], "->", report["same_nets_after"]["length"])


if __name__ == "__main__":
    main()
