"""Shorten the QuadrantVIP launches, keeping the old board as a comparison."""

import argparse
from collections import defaultdict
from hashlib import sha256
import json
from math import dist
from pathlib import Path
import zipfile

from pcb_grunt.adapters.jlc_escape import Bench, MIL, _json
from pcb_grunt.escape_audit import physical_exits
from pcb_grunt.escape_order import projected_crossings
from pcb_grunt.escape_standard import HOLE_GAP, MilIndex, scale
from pcb_grunt.stage3_escape import Copper, frame
from rk3576_quadrant_vip import (
    FINAL, audit, conflicts, direction, hole, local, mil, point, reference, supplies, write_archive,
)


SEED_HASH = "b39d9fe47f2ef8af41fbe91c83dbf602acb06814f729ab1c9e7d94c265174432"
OTHER = '["RULE","OTHER","otherClearance"]'


def power_paths(board, dense):
    pads = {p.ball: p for p in board.pads}
    for ball in ["2A7", "2A8"]:
        p = pads[ball]
        x, y = start = mil(p.xy)
        end = point((x+12.795, y+12.795))
        yield hole(p.net, end)
        yield Copper(p.net, 1, (start, end), 8)
    if not dense:
        return
    # The irregular 1-series pitch rules out the outermost dogbones. Keep
    # their via centres inside the ball and offset the adjacent launch in-pad.
    for row, cols in [("D", (1, 2, 11, 12)), ("E", (1, 2, 11, 12)),
                      ("F", (1, 2, 3, 11, 12)), ("G", (1, 2, 3, 11)), ("H", (1, 2))]:
        for col in cols:
            p = pads[f"2{row}{col}"]
            x, y = mil(p.xy)
            sx, sy = direction(x, y)
            if col in (1, 12):
                yield hole(p.net, point((x+sx*4.63, y)))
                continue
            start = point((x-sx*.53, y)) if col in (2, 11) else (x, y)
            end = point((start[0]+sx*12.795, y+sy*12.795))
            yield hole(p.net, end)
            yield Copper(p.net, 1, (start, end), 7.5 if col in (2, 11) else 8)
    p = pads["2J2"]
    yield hole(p.net, (-127.951, -63.969))
    yield Copper(p.net, 1, (mil(p.xy), (-127.951, -63.969)), 7.5)


def lanes(board):
    """Local breakouts, not length tuning. All coordinates are U1-relative mil."""
    pads = {p.ball: p for p in board.pads}
    old = defaultdict(list)
    for c in local(board):
        if c.role != "pad":
            old[c.net].append(c)

    def run(ball, *tail, start=None, via=False):
        p = pads[ball]
        width = next(c.width for c in old[p.net] if c.layer)
        if via:
            if start is None:
                start, = [c.points[0] for c in old[p.net] if c.drill]
            yield hole(p.net, start)
        yield Copper(p.net, 2 if via else 1, (start or mil(p.xy), *tail), width)

    # HDMI: AL27 is vacant. Fold AK26 into that space and keep AL26 straight.
    yield from run("AK26", (250, -314.96), (250, -388))
    yield from run("AL26", (238, -388), start=(238, -324.804))
    yield from run("1AE2", (-249.011, -294.289), (-249.011, -332), (-261.011, -344), (-261.011, -388))
    yield from run("1AD6", (-158, -266.19), (-158, -388), via=True)
    yield from run("1E15", (65.254, 208.476), (65.254, 388), start=(47.254, 190.476), via=True)
    yield from run("1D13", (19.004, 231.596), (19.004, 388), via=True)
    yield from run("F28", (299, 216.526), (305, 222.526), (370, 222.526))

    # Clock pairs converge immediately behind the second barrel.
    yield from run("1H23", (244.604, 118.106), (309.604, 183.106), (370, 183.106), via=True)
    yield from run("1AC22", (229.604, -253.224), (263, -253.224),
                   (280.224, -236), (370, -236), via=True)
    yield from run("1AC23", (263, -236.224), (275.224, -224), (370, -224), via=True)
    yield from run("1AB3", (-238.612, -215), (-370, -215), via=True)

    # Both legs fit in the empty outer rows on L1.
    yield from run("1K1", (-290.59, 78), (-370, 78))
    yield from run("N1", (-370, 66), start=(-303.146, 66))
    yield from run("1U1", (-287.576, -98.614), (-370, -98.614))
    yield from run("Y1", (-370, -86.614))
    yield from run("1E9", (-102.486, 196.976), (-102.486, 388), start=(-96.486, 190.976), via=True)
    yield from run("E28", (293.318, 250), (370, 250))
    yield from run("B29", (331.154, 331.146), (331.154, 388))
    yield from run("C29", (348.154, 326.496), (348.154, 388))

    # NW bay: maintain the PCB5 lane order, not the arbitrary old stub ends.
    yield from run("B2", (-292.321, 313.971), (-292.321, 330),
                   (-327.2133, 364.8923), (-370, 364.8923))
    yield from run("A2", (-282.1, 350.887), start=(-282.1, 324.796))
    yield from run("A2", (-370, 350.887), via=True)
    yield from run("A3", (-272.986, 314.45), (-370, 314.45), start=(-259.836, 327.6), via=True)
    yield from run("B3", (-370, 303.3), start=(-260.836, 303.3), via=True)
    yield from run("B4", (-269.146, 269.4), (-370, 269.4), via=True)
    yield from run("B1", (-313.5, 313.5), (-370, 313.5))
    yield from run("1A1", (-292.321, 292.321), (-308, 292.321),
                   (-318.379, 302.7), (-370, 302.7))
    yield from run("1B1", (-294.286, 270.666), (-370, 270.666))
    yield from run("D1", (-370, 259.836))


def grounds(board, owners, dense):
    xy = {p.ball: mil(p.xy) for p in board.pads if p.net == "GND"}
    moves = {
        "A1": [(-312.842, 324.796), (-319.146, 331.1)],
        "C1": [(-322.746, 281.496), (-327.996, 286.746)],
        "A4": [(-238.186, 339.796), (-241.186, 342.796)],
    }
    remove = set()
    new = []

    def drop(ball):
        remove.add((owners.pop(ball),))

    def land(ball, site):
        owners[ball] = site
        new.append(hole("GND", site))

    def unlink(*points):
        for a, b in zip(points, points[1:]):
            remove.add((a, b))
            remove.add((b, a))

    def bar(*points, width=8):
        new.append(Copper("GND", 1, points, width))

    # Move the return to the next ball on the same continuous ground bar.
    drop("1AB2")
    land("1AC2", xy["1AC2"])
    drop("A29")
    unlink(xy["A29"], (303.154, 328.796), (320.154, 345.796), (344.154, 345.796))
    land("A29", (312.154, 342.796))
    bar(xy["A29"], (303.154, 333.796), owners["A29"])
    drop("2A9")
    drop("1E16")
    unlink(xy["1E16"], (86.874, 204.976))
    unlink(xy["2A9"], (63.984, 182.086), xy["1E16"])
    land("2A9", (76.779, 166.341))
    bar(xy["2A9"], owners["2A9"], (76.779, 183.071), xy["1E16"])
    land("2B8", (51.189, 140.751))
    unlink(xy["2B8"], xy["2A9"])
    bar(xy["2B8"], owners["2B8"], xy["2A9"])
    # Place a shared return at the fork instead of threading the R5-U5 gap.
    unlink(xy["2U5"], (-38.386, -246.904), (-51.386, -233.904), (-51.386, -225.904),
           (-42.386, -216.904), (-42.386, -208.724), xy["2R5"])
    unlink(xy["2R4"], (-57.976, -210.724), (-44.386, -210.724), xy["2R5"])
    land("2R5", (-51.181, -217.519))
    bar(xy["2R4"], owners["2R5"], xy["2R5"])
    bar(xy["2U5"], (-38.386, -247.114), (-51.181, -234.319), owners["2R5"], width=6)
    unlink(xy["2J5"], (-44.386, -45.174), (-44.386, -31.584), xy["2H5"])
    land("2H5", (-51.181, -38.379))
    bar(xy["2J5"], owners["2H5"], xy["2H5"])
    land("2K2", (-127.951, -89.569))
    bar(xy["2K2"], owners["2K2"])
    if dense:
        drop("2C1")
        drop("1N6")
        drop("1M20")
        land("1N6", (-168.146, -.004))
        land("1M20", (168.164, 23.616))
        land("2D3", (-102.361, 89.571))
        unlink(xy["2C2"], xy["2D3"])
        bar(xy["2C2"], owners["2D3"], xy["2D3"], width=7.5)
        for left, right in [("2C1", "2C2"), ("2C11", "2C12")]:
            x, y = xy[left]
            u, v = xy[right]
            unlink(xy[left], xy[right])
            bar(xy[left], point((x+6, y+6)), point((u-6, v+6)), xy[right], width=7.5)
        for ball in ["2C10", "2B11"]:
            unlink(xy[ball], xy["2C11"])
            bar(xy[ball], xy["2C11"], width=7.5)
        unlink(xy["1P6"], (-165.346, -26.574), xy["2J1"])
        bar(xy["1P6"], (-165.346, -30.074), (-144.246, -51.174), xy["2J1"], width=6)
        land("2G10", (102.369, 12.801))
        bar(xy["2G10"], owners["2G10"])
        land("2H3", (-102.361, -38.379))
        bar(xy["2H3"], owners["2H3"])
    old = local(board)
    for ball, path in moves.items():
        src = xy[ball]
        prev = owners[ball]
        drop(ball)
        unlink(src, next(c.points[0] for c in old if c.layer and c.points[-1] == prev), prev)
        land(ball, path[-1])
        bar(src, *path)
    return remove, new


def solve(board, dense=False):
    prior = json.loads(FINAL.with_suffix(".json").read_bytes())
    owners = {v["ball"]: tuple(v["xy"]) for v in prior["vias"] if v["kind"] == "ground"}
    changes = [*power_paths(board, dense), *lanes(board)]
    changed = {c.net for c in changes}
    remove, more = grounds(board, owners, dense)
    changes.extend(more)
    rows = []
    kept = []
    copper = iter(c for c in local(board) if c.role != "pad")
    for i, (h, b) in enumerate(board.pcb, board.start):
        if h["type"] in ("LINE", "VIA"):
            c = next(copper)
            if c.net in changed or c.net == "GND" and c.points in remove:
                continue
            kept.append(c)
        if dense and h.get("id") == OTHER:
            if b["ruleContext"]["holeClearance"] != HOLE_GAP:
                raise ValueError("Unexpected spacing profile")
            rows.append(_json(h)+"||"+_json(dict(b, ruleContext=dict(b["ruleContext"], holeClearance=10)))+"|")
            continue
        rows.append(board.rows[i])
    idx = MilIndex([*(c for c in local(board) if c.role == "pad"), *kept, *changes])
    if bad := conflicts(idx, hole_gap=10 if dense else HOLE_GAP):
        for i, j in bad[:25]:
            a, b = idx.items[i], idx.items[j]
            print(a.net, a.points, b.net, b.points, round(a.shape.distance(b.shape), 5))
        raise ValueError(f"{len(bad)} conflicts")
    ticket = max(h["ticket"] for h, _ in board.pcb)
    for kind, body in board.copper_records([scale(c, MIL) for c in changes]):
        ticket += 1
        uid = sha256(f"direct:{ticket}:{_json(body)}".encode()).hexdigest()[:16]
        rows.append(_json(dict(type=kind, ticket=ticket, id=uid))+"||"+_json(body)+"|")
    return board.rows[:board.start]+rows+board.rows[board.stop:], owners


def inspect(board, ports):
    items = local(board)
    active = {c.net: ports[c.net] for c in items if c.role != "pad" and c.net in ports}
    ends = physical_exits(items, active)
    traces = [c for c in items if c.net in active and c.layer and c.role != "pad"]
    metrics = {}
    for p in board.pads:
        if p.net not in active:
            continue
        net, side = p.net, active[p.net]
        path = [c for c in traces if c.net == net]
        length = sum(c.shape.length for c in path)
        end = ends[net]["xy"]
        moves = [(frame(side, c.points[0]), frame(side, c.points[1])) for c in path]
        turns = sum(a.layer == b.layer for a, b in zip(path, path[1:]))
        lateral = sum(abs(a[1]-b[1]) for a, b in moves)
        drift = abs(moves[0][0][1]-moves[-1][1][1])
        metrics[net] = dict(ball=p.ball, end=end, length=round(length, 4), bends=turns,
                            vias=sum(1 for c in items if c.net == net and c.drill),
                            lateral_reversal=round((lateral-drift)/2, 4),
                            detour=round(length-dist(mil(p.xy), end), 4))
    return dict(nets=metrics, crossings=projected_crossings(traces),
                length=round(sum(c.shape.length for c in traces), 4),
                bends=sum(m["bends"] for m in metrics.values()),
                reversals=sum(m["lateral_reversal"] > .01 for m in metrics.values()))


def verify(board, saved, owners, config):
    power = supplies(saved)
    power_sites = {power[c.net]: [c] for c in local(saved) if c.drill and c.net in power}
    earth = {k: [hole("GND", pos)] for k, pos in owners.items()}
    report = audit(saved, board, power_sites, earth, config, breakout=True)
    report["source"] = FINAL.name
    ports, _ = reference()
    before, after = (inspect(b, ports) for b in (board, saved))
    report["comparison"] = dict(before=before, after=after)
    if (before["nets"].keys() != after["nets"].keys() or after["bends"] >= before["bends"]
            or after["reversals"] >= before["reversals"] or after["length"] >= before["length"]):
        raise ValueError("No overall improvement")
    for n, stats in after["nets"].items():
        old = before["nets"][n]
        if stats["vias"] > old["vias"] or stats["lateral_reversal"] > old["lateral_reversal"] + .01:
            raise ValueError(f"More vias or new reversal on {n}")
    for name, delta in report["signals"]["skew_over_10"].items():
        nets = saved.pairs[name].values()
        if delta > 35 or sum(after["nets"][n]["length"]-before["nets"][n]["length"] for n in nets) >= 0:
            raise ValueError(f"Review launch mismatch: {name}, {delta}")
    for tag, data in [("before", before), ("after", after)]:
        print(tag, data["length"], "mil,", data["bends"], "bends,", data["reversals"],
              "lateral reversals,", len(data["crossings"]), "crossings")
    for key in ("power", "ground", "signals"):
        print(key, report[key]["connected"], "/", report[key]["total"])
    print("mismatches > 10 mil", report["signals"]["skew_over_10"])
    print("hole gap", report["geometry"]["min_hole_edge_gap"], "mil; VIP", report["via_in_pad"])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--dense", action="store_true", help="Separate 10 mil drill-edge trial")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if sha256(FINAL.read_bytes()).hexdigest() != SEED_HASH:
        raise ValueError("Expected QuadrantVIP")
    board = Bench(FINAL, expected_pairs=29)
    rows, owners = solve(board, args.dense)
    if not args.verify:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        write_archive(board, rows, args.output)
    with zipfile.ZipFile(args.output) as archive:
        if archive.testzip():
            raise ValueError("Archive CRC mismatch")
    saved = Bench(args.output, expected_pairs=29)
    if saved.rows != rows or saved.pads != board.pads or saved.pairs != board.pairs:
        raise ValueError("Readback mismatch")
    for field in ("ticket", "id"):
        if len({h.get(field) for h, _ in saved.pcb}) != len(saved.pcb):
            raise ValueError(f"Duplicate {field}")
    config = json.loads(FINAL.with_suffix(".rules.json").read_bytes())
    form = config["Spacing"]["Other Spacing"]["otherClearance"]["form"]
    if args.dense:
        form["hole2Hole"] = 10
    if [b["ruleContext"]["holeClearance"] for h, b in saved.pcb if h.get("id") == OTHER] != [form["hole2Hole"]]:
        raise ValueError("Mismatched rule")
    report = verify(board, saved, owners, config)
    if args.verify:
        for suffix, data in [(".json", report), (".rules.json", config)]:
            args.output.with_suffix(suffix).write_text(
                json.dumps(data, indent=2, allow_nan=False, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
