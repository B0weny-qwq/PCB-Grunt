"""End-to-end smoke tests for Stages 1-4 plus live KiCad 10 DRC validation."""

from __future__ import annotations

import csv
from pathlib import Path

from pcb_grunt.adapters.env import find_kicad_cli
from pcb_grunt.adapters.kicad import parse_kicad_pcb_geometry, run_kicad_drc
from pcb_grunt.ir import BgaBall, PinAssignment, PinDefinition, TimingGroupSpec
from pcb_grunt.stage1_pinmux import validate_pinmux
from pcb_grunt.stage2_fab_bom import emit_fab_rules, load_stackup_preset
from pcb_grunt.stage3_bga_ddr import analyze_bga_pitch, render_bga_comparison, solve_bga_fanout_mvp
from pcb_grunt.stage4_timing import (
    audit_true_delay_kicad,
    build_default_guardrail_notes,
    inject_pin_delays,
    stamp_notes_on_kicad,
)


MINIMAL_KICAD_PCB = """(kicad_pcb
\t(version 20250513)
\t(generator "pcb_grunt_test")
\t(generator_version "0.1")
\t(general
\t\t(thickness 1.6)
\t)
\t(paper "A4")
\t(layers
\t\t(0 "F.Cu" signal)
\t\t(4 "In1.Cu" power)
\t\t(6 "In2.Cu" signal)
\t\t(8 "In3.Cu" signal)
\t\t(10 "In4.Cu" power)
\t\t(2 "B.Cu" signal)
\t\t(1 "F.Mask" user)
\t\t(3 "B.Mask" user)
\t\t(5 "F.SilkS" user "F.Silkscreen")
\t\t(13 "F.Paste" user)
\t\t(19 "Cmts.User" user "User.Comments")
\t\t(25 "Edge.Cuts" user)
\t)
\t(setup
\t\t(pad_to_mask_clearance 0.05)
\t)
\t(net 0 "")
\t(net 1 "EMMC_CLK")
\t(net 2 "EMMC_D0")
\t(net 3 "EMMC_D1")
\t(gr_rect (start 0 0) (end 50 50) (stroke (width 0.15) (type solid)) (fill none) (layer "Edge.Cuts"))
\t(footprint "Package_BGA:Test_BGA"
\t\t(layer "F.Cu")
\t\t(at 15 15)
\t\t(property "Reference" "U1" (at 0 -2 0) (layer "F.SilkS"))
\t\t(pad "A1" smd circle (at 0 0) (size 0.25 0.25) (layers "F.Cu" "F.Mask" "F.Paste") (net 1 "EMMC_CLK"))
\t\t(pad "A2" smd circle (at 1 0) (size 0.25 0.25) (layers "F.Cu" "F.Mask" "F.Paste") (net 2 "EMMC_D0"))
\t\t(pad "A3" smd circle (at 2 0) (size 0.25 0.25) (layers "F.Cu" "F.Mask" "F.Paste") (net 3 "EMMC_D1"))
\t)
\t(segment (start 15 15) (end 25 15) (width 0.14) (layer "F.Cu") (net 1))
\t(segment (start 16 15) (end 26 15) (width 0.14) (layer "F.Cu") (net 2))
\t(segment (start 17 15) (end 27 15) (width 0.12) (layer "In2.Cu") (net 3))
\t(via (at 17 15) (size 0.35) (drill 0.2) (layers "F.Cu" "B.Cu") (net 3))
)
"""


def test_stage1_pinmux_catches_vccio_voltage_conflict() -> None:
    defs = [
        PinDefinition(ball="A1", pin_name="GPIO3_A0", power_domain="VCCIO4", allowed_voltages=["1.8V", "3.3V"], iomux_functions=["GPIO3_A0", "GMAC1_TXD0"]),
        PinDefinition(ball="A2", pin_name="GPIO3_A1", power_domain="VCCIO4", allowed_voltages=["1.8V", "3.3V"], iomux_functions=["GPIO3_A1", "UART4_TX"]),
        PinDefinition(ball="B1", pin_name="GPIO0_A0", power_domain="VCCIO1", allowed_voltages=["3.3V"], iomux_functions=["GPIO0_A0"]),
    ]
    bad = [
        PinAssignment(ball="A1", net="GMAC1_TXD0", function="GMAC1_TXD0", tier="HS_SE", voltage="1.8V"),
        PinAssignment(ball="A2", net="UART4_TX", function="UART4_TX", tier="LS", voltage="3.3V"),
    ]
    report = validate_pinmux("RK3566", defs, bad)
    assert not report.ok
    assert any(v.kind == "VCCIO_VOLTAGE_MISMATCH" for v in report.violations)
    assert "B1" in report.unused_balls

    good = [
        PinAssignment(ball="A1", net="GMAC1_TXD0", function="GMAC1_TXD0", tier="HS_SE", voltage="1.8V"),
        PinAssignment(ball="A2", net="UART4_TX", function="UART4_TX", tier="LS", voltage="1.8V"),
    ]
    report_ok = validate_pinmux("RK3566", defs, good)
    assert report_ok.ok

    # Verify controller-mux conflict (e.g. I2C4_M0 + I2C4_M1 enabled simultaneously) is caught
    mux_defs = [
        PinDefinition(ball="1C5", pin_name="GPIO4_A4", iomux_functions=["I2C4_SCL_M1", "GPIO4_A4"]),
        PinDefinition(ball="1Y22", pin_name="GPIO0_D2", iomux_functions=["I2C4_SCL_M0", "GPIO0_D2"]),
    ]
    mux_bad = [
        PinAssignment(ball="1C5", net="CAM1_SCL", function="I2C4_SCL_M1", tier="LS"),
        PinAssignment(ball="1Y22", net="CAM3_SCL", function="I2C4_SCL_M0", tier="LS"),
    ]
    mux_rep = validate_pinmux("RK3576", mux_defs, mux_bad)
    assert not mux_rep.ok
    assert any(v.kind == "MUX_CONTROLLER_CONFLICT" for v in mux_rep.violations)


def test_stage2_3313a_rules_and_safe_100ohm_width(tmp_path: Path) -> None:
    preset = load_stackup_preset("jlc_6l_3313a")
    assert preset.pofv_free is True
    # 100 ohm diff pair width must stay >= 3.5 mil JLCPCB limit
    assert preset.impedance_profiles["DIFF_100_HS"].outer_width_mil >= 3.5
    # Inner stripline must propagate slower (higher ps/mm) than outer microstrip
    assert preset.layer_delay_ps_per_mm("In2.Cu") > preset.layer_delay_ps_per_mm("F.Cu")

    res = emit_fab_rules(preset, "both", tmp_path / "rules")
    assert Path(res["artifacts"]["kicad_dru"]).is_file()
    assert Path(res["artifacts"]["jlceda_rules_js"]).is_file()


def test_stage3_mixed_pitch_bga_cp_sat_and_render(tmp_path: Path) -> None:
    preset = load_stackup_preset("jlc_6l_3313a")
    balls: list[BgaBall] = []
    # Outer 0.4mm ring (8x8 perimeter)
    coords_outer = [round(-1.4 + i * 0.4, 3) for i in range(8)]
    idx = 0
    for r, y in enumerate(coords_outer):
        for c, x in enumerate(coords_outer):
            if r in (0, 7) or c in (0, 7):
                tier = "HS_DIFF" if (r == 0 and c in (2, 3, 4, 5)) else "LS"
                balls.append(BgaBall(ball=f"O{idx}", x_mm=x, y_mm=y, diameter_mm=0.22, net=f"SIG_{idx}", tier=tier))
                idx += 1
    # Inner 0.65mm core (3x3 GND + VDD_CPU cluster)
    for r, y in enumerate((-0.65, 0.0, 0.65)):
        for c, x in enumerate((-0.65, 0.0, 0.65)):
            is_pwr = (r == 1 and c in (0, 1))
            balls.append(
                BgaBall(
                    ball=f"C{r}{c}",
                    x_mm=x,
                    y_mm=y,
                    diameter_mm=0.26,
                    net="VDD_CPU" if is_pwr else "GND",
                    tier="PDN_PWR" if is_pwr else "PDN_GND",
                )
            )

    pitch = analyze_bga_pitch(balls, preset)
    assert pitch["zone_counts"]["tight_le_0.45mm"] > 0
    assert pitch["zone_counts"]["mid_0.45_to_0.70mm"] > 0

    solved = solve_bga_fanout_mvp("RK3566_MINI", balls, preset, time_limit_s=5.0)
    assert solved.metrics["solver_status"] in ("OPTIMAL", "FEASIBLE")
    assert solved.metrics["l1_direct_escapes"] == idx
    assert solved.metrics["pdn_shared_bridges"] >= 1

    png = render_bga_comparison([("Mini RK3566 Solver", solved)], tmp_path / "mini_fanout.png")
    assert png.is_file() and png.stat().st_size > 5000


def test_stage4_pin_delay_notes_true_delay_audit_and_kicad10_drc(tmp_path: Path) -> None:
    preset = load_stackup_preset("jlc_6l_3313a")
    pcb = tmp_path / "emmc_test.kicad_pcb"
    pcb.write_text(MINIMAL_KICAD_PCB, encoding="utf-8")

    delay_csv = tmp_path / "rk3566_delay.csv"
    with delay_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["refdes", "ball", "net", "delay_ps"])
        w.writerow(["U1", "A1", "EMMC_CLK", "25.0"])
        w.writerow(["U1", "A2", "EMMC_D0", "26.5"])
        w.writerow(["U1", "A3", "EMMC_D1", "30.0"])

    out_pcb = tmp_path / "emmc_with_delay.kicad_pcb"
    out_jlc_csv = tmp_path / "jlceda_pin_delay.csv"
    inj = inject_pin_delays(
        soc_delay_csv=delay_csv,
        ic_delay_csv=None,
        kicad_pcb=pcb,
        out_kicad_pcb=out_pcb,
        out_jlceda_csv=out_jlc_csv,
    )
    assert inj["kicad_soc"]["updated_pads"] == 3
    assert out_jlc_csv.is_file()

    # Confirm KiCad S-expr parser reads back injected die_lengths
    geom = parse_kicad_pcb_geometry(out_pcb)
    pads = {p["pad"]: p["die_length_mm"] for p in geom["footprints"]["U1"]["pads"]}
    assert pads["A1"] > 3.0

    # Stamp guardrail notes onto User.Comments
    noted_pcb = tmp_path / "emmc_noted.kicad_pcb"
    notes = build_default_guardrail_notes(preset, anchor_x=5.0, anchor_y=30.0)
    st = stamp_notes_on_kicad(out_pcb, noted_pcb, notes)
    assert st["stamped_notes"] == 3

    # Run independent layer-aware ps true-delay audit:
    # EMMC_CLK (F.Cu 10mm + 25ps) vs EMMC_D0 (F.Cu 10mm + 26.5ps -> PASS within 3.5ps)
    # vs EMMC_D1 (In2.Cu 10mm slower + 1 via + 30ps -> MUST FAIL despite identical 10mm PCB length!)
    groups = [
        TimingGroupSpec(
            name="EMMC_HS400",
            kind="BUS_TO_REF",
            reference_net="EMMC_CLK",
            nets=["EMMC_CLK", "EMMC_D0", "EMMC_D1"],
            max_skew_ps=3.5,
        )
    ]
    audit = audit_true_delay_kicad(noted_pcb, preset, groups, soc_delay_csv=delay_csv)
    assert audit.passed is False
    by_net = {n.net: n for n in audit.groups[0].nets}
    assert by_net["EMMC_D0"].passed is True
    assert by_net["EMMC_D1"].passed is False
    assert by_net["EMMC_D1"].delta_to_ref_ps > 15.0  # slower stripline + via + extra pin delay!

    # Live KiCad 10.0.7 DRC parse & check on our modified .kicad_pcb
    if find_kicad_cli():
        drc = run_kicad_drc(noted_pcb, tmp_path / "drc.json", refill_zones=False)
        assert Path(drc["report_path"]).is_file()


def test_rk3576_official_pinout_database_integrity() -> None:
    from pcb_grunt.chips.rk3576_importer import query_chip_pinout

    db_path = Path(__file__).resolve().parents[1] / "presets" / "chips" / "rk3576" / "pinout_v1.5.json"
    if not db_path.is_file():
        return
    import json
    db = json.loads(db_path.read_text(encoding="utf-8"))
    assert db["geometry_check"]["total_balls"] == 698
    assert db["geometry_check"]["collision_free"] is True
    assert db["geometry_check"]["min_center_to_center_mm"] >= 0.49
    by_ball = {p["ball"]: p for p in db["pins"]}
    # Verify PDF p.36 fix on 2J2
    assert by_ball["2J2"]["full_pin_name"] == "DDRPHY_VDDQ_5"
    # Verify bus query finds EMMC, UFS, ETH0
    assert query_chip_pinout(db_path, "EMMC")["count"] >= 10
    assert query_chip_pinout(db_path, "UFS")["count"] >= 10
    assert query_chip_pinout(db_path, "ETH0")["count"] >= 15
