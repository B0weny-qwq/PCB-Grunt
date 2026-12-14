from pathlib import Path
import hashlib
import json

import pytest
from PIL import Image, ImageColor
from typer.testing import CliRunner

from pcb_grunt.adapters.jlc_escape import BASE_SHA256, Bench, Pad
from pcb_grunt.cli import app
from pcb_grunt.escape_audit import audit_returns, check_guards, contacts, pad_clearances, reachable, signal_vias
from pcb_grunt.adapters.rk3576_reference import bus, reference_name
from pcb_grunt.escape_order import check_order, inversions, projected_crossings
from pcb_grunt.escape_returns import RETURN_MM, add_returns, uncovered
from pcb_grunt.escape_render import artwork, label_positions, plot_radius, signal_exits, signal_labels
from pcb_grunt.stage3_escape import (
    EDGE, Choice, Copper, Index, connect_returns, move_returns, ordered_groups, prune_stitches, strobe, via,
)


def test_signal_label_spacing_and_coverage():
    assert label_positions([0, 80, 80, 160], 32, 160) == [32, 64, 96, 128]
    with pytest.raises(ValueError, match="Insufficient"):
        label_positions([0, 80, 80, 160], 32, 159)
    ports = {"A": "E", "B": "E"}
    a, b = [Copper(n, layer, ((14, 0), (EDGE, 0)), 0.1) for layer, n in enumerate(ports, 1)]
    assert signal_exits([a, b], ports, 2400, 2)["E"] == [(1200, 2, "B")]
    with pytest.raises(ValueError, match="Missing.*B"):
        signal_exits([a], ports, 2400)
    with pytest.raises(ValueError, match="Multiple.*A"):
        signal_exits([a, a, b], ports, 2400)


def test_signal_leaders_touch_all_four_exits(tmp_path):
    ends = {"W": (-EDGE, 4), "E": (EDGE, -6), "N": (-3, EDGE), "S": (5, -EDGE)}
    items = [Copper(s, 1, ((0, 0), p), 0.1) for s, p in ends.items()]
    panel = Image.new("RGB", (1280, 1280))
    out = tmp_path / "labels.png"
    signal_labels(panel, items, {s: s for s in ends}, out)
    with Image.open(out) as img:
        center = img.width // 2
        for x, y in ends.values():
            pt = (center + round(x * 40), center - round(y * 40))
            assert img.getpixel(pt) == ImageColor.getrgb("#ff7971")


def test_independent_short_endpoints(tmp_path):
    ends = {"W": (-9.7, 4), "E": (10.45, -6), "N": (-3, 9.4), "S": (5, -10.3), "X": (9.1, 0)}
    items = [Copper(n, 1, ((0, 0), p), 0.1) for n, p in ends.items()]
    out = tmp_path / "short.png"
    assert plot_radius(items) == 11
    signal_labels(Image.new("RGB", (1320, 1320)), items, {n: n if n != "X" else "E" for n in ends},
                  out, radius=11)
    with Image.open(out) as img:
        center = img.width // 2
        for x, y in ends.values():
            assert img.getpixel((center+round(x*60), center-round(y*60))) == ImageColor.getrgb("#ff7971")


def test_order_keeps_interfaces_layers_and_functions_separate():
    assert reference_name("LP4X_DQ1_A") == "LP4X_DQA1"
    assert reference_name("LP4X_A3_A") == "LP4X_SAA3"
    assert reference_name("MIPI_DPHY_CSI3_RX_D0N") is None
    assert bus("ETH0_TXCLK_M0") == "ETH0_TX"
    assert bus("ETH1_RXCTL_M0") == "ETH1_RX"
    assert not bus("ETH1_MDIO_M0") and not bus("ZQ_A")
    nets = ["ETH0_TXD0_M0", "ETH0_TXD1_M0", "ETH0_TXCLK_M0", "ETH1_TXD0_M0", "ETH0_RXD0_M0"]
    lanes = {n: i for i, n in enumerate(nets)}
    targets = {n: dict(layer=16 if i == 2 else 1, lane_mm=-i) for i, n in enumerate(nets)}
    assert list(inversions(lanes, targets)) == [(nets[0], nets[1])]
    assert not list(inversions(lanes, {}))


def test_projection_is_distinct_from_short_circuit():
    a = Copper("A", 1, ((-1, 0), (1, 0)), 0.1)
    b = Copper("B", 2, ((0, -1), (0, 1)), 0.1)
    assert projected_crossings([a, b, Copper("A", 1, ((0, 0), (2, 0)), 0.1)]) == [("A", "B")]
    assert not Index([a, b]).clashes()
    c = Copper("C", 1, b.points, b.width)
    assert not projected_crossings([a, c])
    assert Index([a, c]).clashes()


def test_order_rejects_hidden_or_tied_exit():
    from types import SimpleNamespace

    bench = SimpleNamespace(ports={"LP4X_DQ4_A": "W", "LP4X_DQ5_A": "W"})
    targets = {n: dict(layer=1, lane_mm=i) for i, n in enumerate(bench.ports)}
    a = Copper("LP4X_DQ4_A", 1, ((-8, 0), (-9, 0)), 0.1)
    with pytest.raises(ValueError, match="Missing"):
        check_order(bench, [a], targets)
    for gap in (-0.3, 0.0, 0.09):
        b = Copper("LP4X_DQ5_A", 16, ((-8, gap), (-9, gap)), 0.1)
        with pytest.raises(ValueError, match="coincident"):
            check_order(bench, [a, b], targets)


def test_returns_share_and_reuse_without_touching_gnd_pad():
    holes = [via(n, (x, 0), "transition") for n, x in [("D", -0.45), ("E", 0.45)]]
    pad = Copper("GND", 1, ((0, 0),), 0.24, role="pad")
    assert uncovered(holes) == holes
    routes, missing = add_returns([pad], holes)
    assert not missing and len(routes) == 3 and routes[-1].role == "return"
    assert not Index([pad, *routes]).clashes()
    existing = via("GND", (0, 0.4), "ground")
    assert add_returns([pad], [*routes, existing]) == ([*holes, existing], [])


def test_rk3576_return_roundtrip(tmp_path):
    root = Path(__file__).resolve().parents[1] / "work/rk3576"
    source = root / "jlc/rk3576_stage3_jlc.epro2"
    locked = root / "rk3576_pinmux_locked.json"
    ref = Path("D:/Hardware/ProPrj_RK3576_public_copy_2026-12-14.epro2")
    seed = root / "jlc_escape/dogbone_bundle"
    archive = "rk3576_dogbone_escape.epro2"
    inputs = [source, locked, ref, seed / archive, seed / "audit.json", seed / "geometry.json"]
    if not all(p.is_file() for p in inputs):
        pytest.skip("Local RK3576 export and reference required")
    before = [p.stat().st_mtime_ns for p in inputs]
    args = ["bga", "escape-jlc", "--source", str(source), "--locked", str(locked),
            "--reference", str(ref), "--refine-from", str(seed), "--out-dir", str(tmp_path)]
    result = CliRunner().invoke(app, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert [p.stat().st_mtime_ns for p in inputs] == before
    report = json.loads((tmp_path / "audit.json").read_bytes())
    assert report["layout"] == "dogbone_return"
    order = report["order"]
    assert order["spacing"]["matched"] == 101 and order["spacing"]["min_gap_mm"] >= 0.1
    assert order["inversions"] == 0 and order["groups"]["CSI3"]["inversions"] is None
    assert order["projected_crossings"] <= 78
    checks = report["grouped_to_exits"]
    assert checks["endpoints"] == 210 and not checks["open_nets"] and len(checks["pairs"]) == 26
    assert not checks["pad_clearances"]["overlapping_rings"] and not checks["local_clearance_conflicts"]
    coverage = checks["return_coverage"]
    assert coverage["checked"] == len(coverage["witnesses"]) == checks["via_count"]["signal"] <= 94
    assert coverage["max_mm"] <= RETURN_MM and coverage["added"] <= 22
    assert not coverage["native_refill"] and coverage["modeled_planes"] == [15, 18]
    board = Bench(tmp_path / archive)
    assert any(lid == 16 and net == "GND" for net, lid, *_ in board.geometry())
    assert all((tmp_path / name).is_file() for name in ("signals_inner.png", "ddr_return.png"))
    routes = [Copper(*r) for r in board.geometry()]
    with pytest.raises(ValueError, match="No nearby"):
        audit_returns(board, routes, Bench(source).ports, 0.3)
    ground = next(d for h, d in board.pcb if h["type"] == "VIA" and d["netName"] == "GND")
    ground["unusedInnerLayers"] = [15]
    with pytest.raises(ValueError, match="span both"):
        audit_returns(board, routes, Bench(source).ports, RETURN_MM)


def test_indivisible_pair():
    tracks = [Copper(n, 1, ((0, y), (2, y)), 0.1) for y, n in enumerate(("A", "P", "N", "B", "C"))]
    pair = {"P": "CLK", "N": "CLK"}
    groups = ordered_groups(tracks, pair)
    assert [[c.net for c in group] for group in groups] == [["A"], ["P", "N"], ["B", "C"]]
    with pytest.raises(ValueError, match="Separated"):
        ordered_groups([tracks[1], tracks[3], tracks[2]], pair)


def test_via_redundancy_is_cumulative():
    traces = [Copper("D", layer, ((0, 0), (3, 0)), 0.1) for layer in (1, 2)]
    vias = [via("D", (x, 0), "signal") for x in (1, 2)]
    connected, roles = signal_vias(traces + vias)
    assert connected
    assert [v["role"] for v in roles] == ["alternate_path", "transition_required"]
    assert not signal_vias(traces)[0]
    assert signal_vias(traces + [via("D", (4, 0), "signal")])[1][0]["role"] == "open_review"


def test_guard_pruning_obeys_both_faces_and_path_length():
    guards = [Copper("GND", 1, ((0, 0), (3, 0)), 0.1, role="guard"),
              Copper("GND", 2, ((1, 0), (3, 0)), 0.1, role="guard")]
    holes = [via("GND", (x, 0), "stitch") for x in (0, 1, 2, 3)]
    kept = prune_stitches(guards, holes, 2)
    assert [c.points[0][0] for c in kept] == [0, 1, 3]
    assert check_guards(guards + kept, 2)["shared_holes"] == 2
    root = via("GND", (0, 0), "ground")
    assert prune_stitches(guards[:1], holes[1:], 2, [root]) == holes[2:]
    with pytest.raises(ValueError, match="Unstitched"):
        check_guards(guards + [holes[0], holes[-1]], 3)
    bent = Copper("GND", 1, ((0, 0), (1, 1), (2, 1)), 0.1, role="guard")
    with pytest.raises(ValueError, match="interval"):
        check_guards([bent, holes[0], via("GND", (2, 1), "stitch")], 2.3)


def test_ground_bridge_and_drill_clearance():
    pads = [Copper("GND", 1, ((x, 0),), 0.24) for x in (0, 0.6)]
    bridge = Copper("GND", 1, ((0, 0), (0.3, 0.3), (0.6, 0)), 0.16)
    hole = via("GND", (0.3, 0.3), "ground")
    assert reachable(contacts([*pads, bridge, hole]), 0, set()) == {0, 1, 2, 3}
    assert Index([hole, via("GND", (0.6, 0.3), "stitch")]).clashes()
    assert Index([hole, Copper("N", 2, ((0, 0.5), (1, 0.5)), 0.1)]).clashes()


@pytest.mark.parametrize("net", ["GND", "VDD", "DATA", ""])
def test_no_via_even_partially_on_own_pad(net):
    ball = Pad("A1", net, (0, 0), 0.24)
    pad = Copper(net, 1, (ball.xy,), ball.diameter, role="pad")
    for x in (0, 0.23, 0.30):
        hole = via(net, (x, 0), "ground")
        assert Index([pad, hole]).clashes()
        assert Index([hole]).clashes(Index([pad]))
        assert pad_clearances([ball], [hole])["overlapping_rings"] == int(x < 0.245)
    assert not Index([pad, via(net, (0.3, 0.3), "ground")]).clashes()


def test_return_move_cannot_trade_one_signal_for_another():
    selected = {"A": [via("GND", (0, 0), "ground")], "B": [via("GND", (4, 0), "ground")]}
    opts = [Choice("A", 0, [via("GND", xy, "ground")]) for xy in ((0.8, 0), (0, 0.4))]
    fixed = [via("D", (1.2, 0.6), "transition"), via("E", (-0.2, 0.8), "transition")]
    move_returns(selected, opts, fixed)
    assert selected["A"][0].points[0] == (0, 0.4)


def test_guard_reaches_only_clear_ground_returns():
    root = via("GND", (EDGE - 3, 0.25), "ground")
    guard = Copper("GND", 1, ((EDGE - 2, 0), (EDGE, 0)), 0.1, role="guard")
    holes = [via("GND", xy, "stitch") for xy in guard.points]
    extended = connect_returns([guard], [root], Index([root]), 2.45)
    assert extended[0].points[0] == root.points[0]
    assert check_guards(extended + [root, *holes], 2.45)["reused_returns"] == 1
    block = Copper("D", 1, ((EDGE - 2.5, -1), (EDGE - 2.5, 1)), 0.1)
    assert connect_returns([guard], [root], Index([root, block]), 2.45) == [guard]
    assert connect_returns([guard], [root], Index([root]), 0.8) == [guard]
    assert strobe("LP4X_DQ7_A") == "LP4X_DQS0_A"
    assert strobe("LP4X_DQ8_B") == strobe("LP4X_DMI1_B") == "LP4X_DQS1_B"
    assert strobe("LP4X_CLKP_A") is None


@pytest.mark.parametrize("style", ["short", "long", "near-bga", "reference"])
def test_rk3576_archive_roundtrip(tmp_path, style):
    root = Path(__file__).resolve().parents[1] / "work/rk3576"
    source = root / "jlc/rk3576_stage3_jlc.epro2"
    locked = root / "rk3576_pinmux_locked.json"
    if not source.exists() or not locked.exists():
        pytest.skip("Local JLCEDA benchmark and lock not supplied")
    args = ["bga", "escape-jlc", "--source", str(source), "--locked", str(locked), "--out-dir", str(tmp_path)]
    if style == "reference":
        reference = Path("D:/Hardware/ProPrj_RK3576_public_copy_2026-12-14.epro2")
        if not reference.exists():
            pytest.skip("Local RK3576 PCB5 not supplied")
        args.extend(["--reference", str(reference)])
    elif style != "short":
        args.append("--" + style)
    result = CliRunner().invoke(app, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    report = json.loads((tmp_path / "audit.json").read_text(encoding="utf-8"))
    old, new = report["original_to_dummy_pads"], report["grouped_to_exits"]
    assert hashlib.sha256(source.read_bytes()).hexdigest() == BASE_SHA256
    assert len(old["open_nets"]) == 6
    assert not new["open_nets"] and new["endpoints"] == 210
    assert new["direct_top"] > old["direct_top"]
    assert new["via_count"]["signal"] < old["via_count"]["signal"]
    assert new["ground_fanout_vias"] < new["ground_pads_to_via"] == 268
    assert new["power_vias"] == 90
    assert new["local_clearance_conflicts"] == 0
    assert len(new["pairs"]) == 26
    for name, pair in new["pairs"].items():
        assert pair["layer"] in (1, 2)
        assert pair["exit_gap_mm"] == (0.127 if name.startswith("USB") else 0.1524)
    assert new["stitching"]["shared_holes"] > 0
    board = Bench(tmp_path / "rk3576_dogbone_escape.epro2")
    rows = signal_exits(artwork(board), Bench(source).ports, 2800)
    assert {s: len(row) for s, row in rows.items()} == {"W": 71, "E": 47, "N": 59, "S": 33}
    for name in ("signals", "signals_top", "signals_bottom"):
        assert (tmp_path / f"{name}.png").stat().st_size > 10000
    clearance = new["pad_clearances"]
    assert clearance["pads"] == 698 and clearance["vias"] == sum(new["via_count"].values())
    assert clearance["overlapping_rings"] == 0
    assert clearance["min_ring_to_pad_mm"] >= 0.09 and clearance["min_drill_to_pad_mm"] >= 0.15
    assert new["ground_fanout_vias"] <= (161 if style == "reference" else 160)
    assert new["paired_ground_balls"] == 2 * (268 - new["ground_fanout_vias"])
    colors = json.loads((tmp_path / "power_colors.json").read_bytes())
    assert len(colors) == 90
    assert colors["CPU_BIG_DVDD_0"]["color"] == colors["GPU_DVDD_0"]["color"]
    assert colors["DDRPHY_DVDD_0"]["source"] == "domain_only"
    assert colors["VCCIO2_VCC"]["color"] != colors["PMUIO1_VCC"]["color"]
    with Image.open(tmp_path / "top.png") as img:
        radius = plot_radius(artwork(board))
        scale = img.width / (radius*2)
        for pad in board.pads:
            x, y = pad.xy
            assert img.getpixel((round((x+radius)*scale), round((radius-y)*scale))) == ImageColor.getrgb("#fa302a")
    if style == "near-bga":
        assert new["stitching"]["reused_returns"] > 0
        assert new["stitching"]["min_length_mm"] > 5
        assert sum(net == "GND" and layer in (1, 2) and min(xy[0] for xy in pts) <= -10 < max(xy[0] for xy in pts)
                   for net, layer, pts, *_ in board.geometry()) >= 35
    elif style == "long":
        assert new["via_count"]["signal"] <= 80
        assert new["via_count"]["ground"] <= 336
        assert new["stitching"]["guards"] >= 70
    else:
        assert new["exit_distance_mm"]["max"] <= 10.75
        assert new["signal_copper_mm"] < 700
        assert new["via_count"]["ground"] <= 255
        assert new["via_count"]["signal"] <= 90
        assert new["stitching"]["reused_returns"] > 0
    if style == "reference":
        ref, order = report["reference"], report["order"]
        assert ref["via_count"] == 1844 and len(ref["targets"]) == 101
        assert ref["excluded"]["LP4X_A3_A"]["reference"] == "GND"
        assert ref["excluded"]["LP4X_DQ1_A"]["reference"] == "LP4X_SAA3"
        assert order["groups"]["CSI3"]["inversions"] is None
        assert order["groups"]["CSI1"]["inversions"] == 0
        assert order["inversions"] <= 32 and order["projected_crossings"] <= 56
        assert new["via_count"]["signal"] <= 85
        assert order["groups"]["LPDDR4X"]["matched"] == 67
    if style == "short":
        assert report["order"]["inversions"] is None
        files = [board.path, tmp_path / "geometry.json", tmp_path / "audit.json"]
        before = [f.stat().st_mtime_ns for f in files]
        result = CliRunner().invoke(app, [*args, "--render-only"], catch_exceptions=False)
        assert result.exit_code == 0 and not json.loads(result.output)["solved"]
        assert [f.stat().st_mtime_ns for f in files] == before
    assert {d["layerId"] for h, d in board.pcb if h["type"] == "POUR"} == {15, 18}
    assert (tmp_path / "ddr_top.png").stat().st_size > 10000
