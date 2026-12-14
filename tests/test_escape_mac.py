from collections import defaultdict
from dataclasses import replace
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pcb_grunt.adapters.jlc_escape import Bench
from pcb_grunt.cli import app
from pcb_grunt.escape_mac import fit_launch, microstrip_estimate
from pcb_grunt.escape_rules import TEMPLATE
from pcb_grunt.stage2_fab_bom import load_stackup_preset
from pcb_grunt.stage3_escape import Copper, Index


def test_only_use_five_mil_in_constrained_corridor():
    neck = Copper("ETH0_TXD0_M0", 1, ((0, 7), (0, 9)), 0.09, role="neck")
    tail = Copper(neck.net, 1, ((0, 9), (0, 9.4)), 0.1377)
    pads = [Copper("GND", 1, ((x, 8),), 0.24, role="pad") for x in (-0.275, 0.275)]
    nominal = fit_launch(neck, tail, tail.width, Index([]))
    assert nominal.points == ((0, 7), (0, 9.4)) and nominal.width == tail.width
    shifted = fit_launch(neck, tail, tail.width, Index(pads[:1]))
    assert shifted.width == tail.width and shifted.points[-1][0] > 0
    narrow = fit_launch(neck, tail, tail.width, Index(pads))
    assert narrow.points == nominal.points and narrow.width == pytest.approx(0.127)
    with pytest.raises(ValueError, match="No continuous"):
        fit_launch(neck, tail, tail.width, Index([replace(p, width=0.25) for p in pads]))


def test_outer_estimate_is_symmetric_and_not_the_profile_target():
    stack = load_stackup_preset("jlc_6l_3313a")
    for layer in (1, 2):
        estimates = [microstrip_estimate(stack, layer, w) for w in (0.09, 0.127, 0.1377)]
        assert estimates == pytest.approx([63.55, 54.50, 52.25], abs=0.01)
    with pytest.raises(ValueError, match="outer"):
        microstrip_estimate(stack, 16, 0.1143)


def test_rk3576_mac_export(tmp_path):
    root = Path(__file__).resolve().parents[1] / "work/rk3576"
    source = root / "jlc/rk3576_stage3_jlc.epro2"
    locked = root / "rk3576_pinmux_locked.json"
    ref = Path("D:/Hardware/ProPrj_RK3576_public_copy_2026-12-14.epro2")
    seed = root / "jlc_escape/dogbone_pdn"
    archive = "rk3576_dogbone_escape.epro2"
    inputs = [source, locked, ref, seed / archive, seed / "audit.json", seed / "geometry.json", TEMPLATE]
    if not all(p.is_file() for p in inputs):
        pytest.skip("Local PDN seed, reference and JLCEDA template required")
    before = [p.stat().st_mtime_ns for p in inputs]
    args = ["bga", "escape-jlc", "--source", str(source), "--locked", str(locked),
            "--reference", str(ref), "--refine-from", str(seed), "--out-dir", str(tmp_path)]
    runner = CliRunner()
    result = runner.invoke(app, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert runner.invoke(app, args).exit_code != 0
    assert before == [p.stat().st_mtime_ns for p in inputs]
    prior, report = [json.loads((path / "audit.json").read_bytes()) for path in (seed, tmp_path)]
    assert report["layout"] == "dogbone_mac"
    assert report["order"]["inversions"] == 0
    assert report["order"]["crossing_nets"] == prior["order"]["crossing_nets"]
    checks = report["grouped_to_exits"]
    assert checks["ddr_wrap"] == prior["grouped_to_exits"]["ddr_wrap"]
    assert checks["return_coverage"] == prior["grouped_to_exits"]["return_coverage"]
    assert not checks["open_nets"] and not checks["local_clearance_conflicts"]
    assert checks["pad_clearances"]["overlapping_rings"] == 0
    mac = checks["mac"]
    assert mac["stepped_nets_before"] == 36 and mac["stepped_nets_after"] == 0
    assert mac["widths_mm"] == {"0.1377": 31, "0.127": 5}
    assert len(mac["projected_crossings"]) == 4
    old, new = [list(Bench(path / archive).geometry()) for path in (seed, tmp_path)]
    assert ([r for r in old if r[4] or not r[0].startswith("ETH")] ==
            [r for r in new if r[4] or not r[0].startswith("ETH")])
    widths = defaultdict(set)
    for net, layer, points, width, drill in new:
        if not drill and net.startswith("ETH"):
            widths[net].add(round(width, 7))
            assert layer in (1, 2)
            assert all(abs(y - 9) > 1e-6 for _, y in points)
    assert widths == {net: {row["width_mm"]} for net, row in mac["by_net"].items()}
