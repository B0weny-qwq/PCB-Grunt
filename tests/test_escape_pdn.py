import hashlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pcb_grunt.adapters.jlc_escape import Bench, MIL
from pcb_grunt.cli import app
from pcb_grunt.escape_audit import readback
from pcb_grunt.escape_rules import NATIVE_NAME, TEMPLATE, experimental_config, process_snapshot
from pcb_grunt.escape_shields import merge_trunks, shared_path, shield_audit
from pcb_grunt.stage2_fab_bom import load_stackup_preset
from pcb_grunt.stage3_escape import Copper, Index, via


def test_drill_margin_only_applies_to_physical_drills():
    line = Copper("A", 1, ((0, 0), (1, 0)), 0.09)
    peer = Copper("B", 1, ((0, 0.185), (1, 0.185)), 0.09)
    assert Index([line, peer]).clashes()
    assert not Index([line, peer]).clashes(routing_margin=False)
    assert Index([line, via("B", (0.5, 0.265), "transition")]).clashes(routing_margin=False)
    pad = Copper("GND", 1, ((0, 0),), 0.24, role="pad")
    assert Index([pad, via("GND", (0.24, 0), "ground")]).clashes(routing_margin=False)
    assert Index([via("GND", (0, y), "stitch") for y in (0, 0.349)]).clashes(routing_margin=False)


def test_two_flanks_share_one_tail():
    a = Copper("GND", 1, ((-9, 0), (-8, 0), (-7, 0)), 0.1016, role="shield")
    b = Copper("GND", 1, ((-9, 1), (-8.02, 0.02), (-7.02, 0.02), (-7, 0)), 0.1016, role="shield")
    trunk, side = merge_trunks([a, b], Index([]))
    assert len(side.points) == 2 and side.points[-1] == pytest.approx((-8, 0), abs=1e-6)
    assert shared_path(side, [trunk, side]).points == (*side.points, (-7, 0))
    assert trunk.shape.intersection(side.shape).length == 0


@pytest.mark.skipif(not TEMPLATE.exists(), reason="User's original JLCEDA template required")
def test_mil_template_preserved():
    raw = TEMPLATE.read_bytes()
    template = json.loads(raw)
    stack = load_stackup_preset("jlc_6l_3313a")
    process = process_snapshot(stack, 2.45)
    config = experimental_config(template, process)
    assert template == json.loads(raw)
    assert config.keys() == template.keys()
    assert config["Plane"] == template["Plane"] and config["Expansion"] == template["Expansion"]
    spacing = config["Spacing"]["Safe Spacing"]
    assert spacing["copperThickness2oz"] == template["Spacing"]["Safe Spacing"]["copperThickness2oz"]
    matrix = spacing["copperThickness1oz"]["tables"]["1"]["content"]
    assert matrix[0][0]*MIL == pytest.approx(0.09)
    assert matrix[-1][5]*MIL == pytest.approx(0.15)
    assert matrix[7][0] == 10
    assert config["Spacing"]["Other Spacing"]["otherClearance"]["form"]["hole2Hole"]*MIL == pytest.approx(0.2)
    pair = config["Physics"]["Differential Pair"]["differentialPair"]["form"]
    assert pair["differentailPairLenTolerMax"] == 10
    assert pair["strokeWidthTables"]["data"]["1"]["minValue"]*MIL == pytest.approx(0.09)
    assert pair["diffPairSpacingTables"]["data"]["1"]["defaultValue"] == 6
    form = config["Physics"]["Via Size"]["viaSize"]["form"]
    assert form["viaInnerdiameterMin"]*MIL == pytest.approx(0.15)
    assert form["viaOuterdiameterDefault"]*MIL == pytest.approx(0.25)
    template["Physics"]["Via Size"]["viaSize"]["unit"] = "mm"
    with pytest.raises(ValueError, match="mil"):
        experimental_config(template, process)


def test_rk3576_pdn_export(tmp_path):
    root = Path(__file__).resolve().parents[1] / "work/rk3576"
    source = root / "jlc/rk3576_stage3_jlc.epro2"
    locked = root / "rk3576_pinmux_locked.json"
    ref = Path("D:/Hardware/ProPrj_RK3576_public_copy_2026-12-14.epro2")
    seed = root / "jlc_escape/dogbone_return"
    archive = "rk3576_dogbone_escape.epro2"
    inputs = [source, locked, ref, seed / archive, seed / "audit.json", seed / "geometry.json", TEMPLATE]
    if not all(p.is_file() for p in inputs):
        pytest.skip("Local return seed, reference and JLCEDA template required")
    before = [p.stat().st_mtime_ns for p in inputs]
    args = ["bga", "escape-jlc", "--pdn", "--source", str(source), "--locked", str(locked),
            "--rule-template", str(TEMPLATE), "--reference", str(ref), "--refine-from", str(seed),
            "--out-dir", str(tmp_path)]
    runner = CliRunner()
    result = runner.invoke(app, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert runner.invoke(app, args).exit_code != 0
    assert [p.stat().st_mtime_ns for p in inputs] == before
    report = json.loads((tmp_path / "audit.json").read_bytes())
    order = report["order"]
    assert order["inversions"] == 0 and order["projected_crossings"] <= 78
    a = report["grouped_to_exits"]
    assert a["endpoints"] == 210 and not a["open_nets"] and len(a["pairs"]) == 26
    assert a["pad_clearances"]["overlapping_rings"] == a["local_clearance_conflicts"] == 0
    assert a["via_count"]["signal"] == a["return_coverage"]["checked"] == 94
    assert a["power_vias"] == 90
    pdn = a["pdn"]
    assert pdn["seed"]["groups"] == 159 and pdn["pcb5"]["groups"] == 21
    assert pdn["candidate"]["groups"] <= 21 and pdn["candidate"]["pads_in_3plus"] >= 240
    assert pdn["candidate"]["fraction_8mil_or_wider"] > 0.8
    assert set(pdn["disputed_ground_balls"]) == {"1T1", "1T3", "2E6", "2E7", "1N21", "1N23"}
    power = pdn["power_by_function"]
    assert power["CPU_BIG_DVDD"]["locked_nets"] == 8
    assert power["LOGIC_DVDD"]["balls"]["2E6"]["width_mm"] == 0.16
    assert sum(b["width_mm"] == 0.2286 for r in power.values() for b in r["balls"].values()) == 89
    wrap = a["ddr_wrap"]
    assert wrap["rails"] == 54 and wrap["reached_within_pitch"] >= 32
    assert wrap["by_group"]["groups"] == 44
    assert wrap["by_group"]["both_within_pitch"] >= 10
    assert len(wrap["added_stitches"]) == a["via_count"]["ground"]-273 <= 5
    assert max(w["served_rails"] for w in wrap["added_stitches"]) >= 4
    flanks = {r["ball"]: r for r in wrap["rows"] if "ball" in r}
    for ball in ("1AB2", "1AC1", "1H1"):
        assert flanks[ball]["via_interval_mm"] <= 2.45
    process = json.loads((tmp_path / "process_rules.json").read_bytes())
    assert not process["release"]["fabrication_allowed"]
    assert json.loads((tmp_path / NATIVE_NAME).read_bytes()) == experimental_config(json.loads(TEMPLATE.read_bytes()), process)
    review = json.loads((tmp_path / "rule_review.json").read_bytes())
    assert review["sha256"] == hashlib.sha256(TEMPLATE.read_bytes()).hexdigest()
    assert review["original"]["below_minimum"]["via_drill"] == a["pad_clearances"]["vias"]
    assert not any(review["experimental"]["below_minimum"].values())
    board, old = Bench(tmp_path / archive), Bench(seed / archive)
    assert {v for v in old.geometry() if v[-1]} <= {v for v in board.geometry() if v[-1]}
    for net in ("LP4X_DQ8_A", "LP4X_DQ9_A", "LOGIC_DVDD_0"):
        assert [r for r in board.geometry() if r[0] == net] == [r for r in old.geometry() if r[0] == net]
    raw = json.loads((tmp_path / "geometry.json").read_bytes())
    copper = readback(board, [Copper(**dict(c, points=tuple(map(tuple, c["points"])))) for c in raw["routes"]])
    with pytest.raises(ValueError, match="Orphan"):
        shield_audit(Bench(source), copper + [via("GND", (12, 0), "shield_stitch")], 2.45)
