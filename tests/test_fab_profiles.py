import json

import pytest
from typer.testing import CliRunner

from pcb_grunt.cli import app
from pcb_grunt.fab_profiles import Process, active_file, catalog, native_dimensions, save_profile
from pcb_grunt.fab_ui import demo_spec, library, trial
from pcb_grunt.ir import BgaBall
from pcb_grunt.stage2_fab_bom import emit_fab_rules, load_stackup_preset
from pcb_grunt.stage3_bga_ddr import solve_bga_fanout_mvp


def profile(**changes):
    args = dict(name="常规", count=6, thickness=1.6, outer=1, inner=.5, code="JLC06161H-3313A",
                vip=False, width=.1016, gap=.1016, normal=.127, drill=.3048, pad=.4572,
                holes=.3048, copper=.2032, vip_drill=.3048, vip_pad=.4572)
    return Process(**(args | changes))


def test_separate_apply_and_restore(tmp_path):
    assert active_file(tmp_path) is None
    initial = save_profile(tmp_path, profile(), True)
    other = profile(name="试验", count=8, code="CUSTOM", inner=1, outer=2, width=.2, normal=.2, gap=.2)
    alt = save_profile(tmp_path, other, False)
    assert active_file(tmp_path) == initial
    assert len(library(tmp_path)["saved"]) == 2
    assert save_profile(tmp_path, other, True) == alt
    assert active_file(tmp_path) == alt
    assert library(tmp_path)["problems"] == []
    edited = json.loads(alt.read_bytes())
    edited["allow_via_in_pad"] = True
    alt.write_text(json.dumps(edited))
    with pytest.raises(ValueError):
        active_file(tmp_path)


def test_catalog_and_units():
    for spec in catalog():
        proc = profile(code=spec["code"], count=spec["count"])
        stack = proc.stackup()
        assert len(stack.layers) == len(spec["dielectrics"]) + 1
        assert stack.layers[-1].dielectric_above_mm == stack.layers[1].dielectric_above_mm
        assert stack.design_rules.min_trace_width_mil == 4
        assert Process.from_stackup(stack) == proc
        assert not stack.impedance_profiles and stack.pofv_free is None
    assert profile().stackup().layers[3].dielectric_above_mm == .1088


@pytest.mark.parametrize("bad", [
    {"pad": .3048}, {"holes": .19}, {"drill": .1}, {"normal": .09}, {"gap": .05},
    {"vip": True, "vip_drill": .5, "vip_pad": .4}, {"outer": 2}, {"width": float("nan")},
    {"count": 4}, {"thickness": 1.2}, {"vip": "false"},
])
def test_invalid_settings(bad):
    with pytest.raises(ValueError):
        profile(**bad).stackup()


def test_vip_only_with_permission_and_correct_dimensions():
    proc = profile(width=.09, gap=.09, drill=.2, pad=.35, holes=.2,
                   copper=.17, vip_drill=.15, vip_pad=.25)
    closed = proc.stackup()
    closed.pofv_free = True
    blocked = trial(None, closed)
    assert blocked["solver_status"] == "INFEASIBLE"
    assert set(blocked["no_site_balls"]) == {"B9", "B10", "B11", "B12", "B13"}
    assert blocked["via_in_pad_count"] == 0
    proc.vip = True
    spec = demo_spec()
    balls = [BgaBall.model_validate(b) for b in spec["balls"]]
    solved = solve_bga_fanout_mvp(spec["chip"], balls, proc.stackup())
    assert solved.metrics["solver_status"] == "OPTIMAL"
    assert solved.metrics["via_in_pad_count"] == 5
    assert {(v.via_type, v.drill_mm, v.pad_mm) for v in solved.vias} == {
        ("THROUGH", .2, .35), ("POFV", .15, .25)}
    for via in solved.vias:
        if via.via_type == "POFV":
            assert any((b.x_mm, b.y_mm, b.net) == (via.x_mm, via.y_mm, via.net) for b in balls)


def test_holes_on_same_net_still_require_drill_clearance():
    balls = [BgaBall(ball=str(i), x_mm=i, y_mm=0, net="GND", tier="PDN_GND") for i in range(2)]
    result = solve_bga_fanout_mvp("pair", balls, profile(holes=2.5).stackup())
    assert result.metrics["solver_status"] == "INFEASIBLE"
    assert len(solve_bga_fanout_mvp("pair", balls, profile().stackup()).vias) == 2


def test_gui_drives_cli_and_rule_generation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    saved = save_profile(tmp_path / "output/fab-profiles", profile(), True)
    spec = {"chip":"pair", "balls":[dict(ball="A1", net="VDD", x_mm=0, y_mm=0, tier="PDN_PWR")]}
    (tmp_path / "balls.json").write_text(json.dumps(spec))
    result = CliRunner().invoke(app, ["bga", "solve", "--spec", "balls.json", "--out-dir", "calculation"])
    assert result.exit_code == 0, result.output
    sketch = json.loads((tmp_path / "calculation/fanout_result.json").read_bytes())
    assert sketch["stackup_id"] == saved.stem
    assert sketch["vias"][0]["drill_mm"] == .3048
    assert sketch["segments"][0]["width_mm"] == .1016
    fired = emit_fab_rules(load_stackup_preset(str(saved)), "both", tmp_path / "rules")
    dru = (tmp_path / "rules" / (saved.stem + ".kicad_dru")).read_text()
    assert "hole_to_hole (min 0.304800mm)" in dru and "DIFF_100" not in dru
    with open(fired["artifacts"]["jlceda_rules_args"], encoding="utf-8") as stream:
        assert json.load(stream)["geometryMm"]["recommended_via_pad_mm"] == .4572


def test_jlc_import_conservative_l1():
    safe = dict(unit="mil", row=["Track","SMD Pad","Via","Hole"], column=["Track","SMD Pad","Via"],
                tables={"1":{"content":[[4], [4,4], [5,4,4], [7,7,8]]}})
    track = dict(unit="mil", form={"data":{"1":{"minValue":4, "defaultValue":6}}})
    via = dict(unit="mil", form={"viaInnerdiameterDefault":12.0078, "viaOuterdiameterDefault":20})
    rules = {"Physics":{"Track":{"copperThickness1oz":track}, "Via Size":{"viaSize":via}},
             "Spacing":{"Safe Spacing":{"copperThickness1oz":safe},
                        "Other Spacing":{"otherClearance":{"unit":"mil", "form":{"hole2Hole":12}}}}}
    parsed = native_dimensions(rules, 1)
    assert parsed["gap"] == .127 and parsed["copper"] == .2032
    assert parsed["drill"] == pytest.approx(12.0078 * .0254)
    assert "vip" not in parsed
    safe["unit"] = "mm"
    with pytest.raises(ValueError):
        native_dimensions(rules, 1)
