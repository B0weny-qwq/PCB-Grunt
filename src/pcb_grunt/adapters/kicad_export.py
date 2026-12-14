"""KiCad 10 (.kicad_pcb / .kicad_pro / .kicad_dru) full project exporter for solved BGA fanout + backside PDN caps."""

from __future__ import annotations

import json
import math
import uuid
from pathlib import Path
from typing import Any

from ..ir import BgaBall, CanvasNote, StackupPreset, TrackSegment, ViaItem
from .kicad import emit_kicad_dru


# Exact IPC-7351 / JLCPCB pad & courtyard geometry for backside decoupling caps (mm)
CAP_FOOTPRINT_SPEC: dict[str, dict[str, float]] = {
    "0402": {
        "pad_x": 0.48, "pad_w": 0.50, "pad_h": 0.54,
        "body_l": 1.00, "body_w": 0.50,
        "crtyd_l": 1.56, "crtyd_w": 0.72,
    },
    "0201": {
        "pad_x": 0.28, "pad_w": 0.30, "pad_h": 0.32,
        "body_l": 0.60, "body_w": 0.30,
        "crtyd_l": 0.94, "crtyd_w": 0.48,
    },
    "01005": {
        "pad_x": 0.19, "pad_w": 0.20, "pad_h": 0.22,
        "body_l": 0.40, "body_w": 0.20,
        "crtyd_l": 0.64, "crtyd_w": 0.34,
    },
}


def _uid() -> str:
    return str(uuid.uuid4())


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _pad_world_xy(cx: float, cy: float, angle_deg: float, local_x: float, local_y: float) -> tuple[float, float]:
    # KiCad footprint rotation is counter-clockwise in Y-down screen space:
    # x' = cx + lx*cos(a) + ly*sin(a), y' = cy - lx*sin(a) + ly*cos(a)
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    return (cx + local_x * ca + local_y * sa, cy - local_x * sa + local_y * ca)


def choose_cap_rotation(cx: float, cy: float, angle_base: int, pwr_via: tuple[float, float], gnd_via: tuple[float, float]) -> int:
    """Choose 0/180 (horizontal) or 90/270 (vertical) so Pad 1 (PWR, -pad_x) faces pwr_via and Pad 2 (GND, +pad_x) faces gnd_via."""
    cands = (0, 180) if angle_base in (0, 180) else (90, 270)
    best_ang = cands[0]
    best_d = 1e9
    for ang in cands:
        p1 = _pad_world_xy(cx, cy, ang, -0.3, 0.0)
        p2 = _pad_world_xy(cx, cy, ang, +0.3, 0.0)
        d = math.hypot(p1[0] - pwr_via[0], p1[1] - pwr_via[1]) + math.hypot(p2[0] - gnd_via[0], p2[1] - gnd_via[1])
        if d < best_d:
            best_d = d
            best_ang = ang
    return best_ang


def _emit_cap_footprint(
    *,
    refdes: str,
    value: str,
    lcsc: str,
    pkg: str,
    wx: float,
    wy: float,
    angle: int,
    pwr_net_id: int,
    pwr_net: str,
    gnd_net_id: int,
) -> tuple[str, tuple[float, float], tuple[float, float]]:
    sp = CAP_FOOTPRINT_SPEC[pkg]
    px, pw, ph = sp["pad_x"], sp["pad_w"], sp["pad_h"]
    bl, bw = sp["body_l"] / 2.0, sp["body_w"] / 2.0
    cl, cw = sp["crtyd_l"] / 2.0, sp["crtyd_w"] / 2.0

    # Pad 1 at (-px, 0) = PWR, Pad 2 at (+px, 0) = GND
    p1_world = _pad_world_xy(wx, wy, angle, -px, 0.0)
    p2_world = _pad_world_xy(wx, wy, angle, +px, 0.0)

    fp_str = f"""\t(footprint "Capacitor_SMD:C_{pkg}_Backside"
\t\t(layer "B.Cu")
\t\t(uuid "{_uid()}")
\t\t(at {wx:.4f} {wy:.4f} {angle})
\t\t(property "Reference" "{_esc(refdes)}"
\t\t\t(at 0 {-cw - 0.35:.3f} {angle})
\t\t\t(layer "B.SilkS")
\t\t\t(hide yes)
\t\t\t(uuid "{_uid()}")
\t\t\t(effects (font (size 0.5 0.5) (thickness 0.1)) (justify mirror))
\t\t)
\t\t(property "Value" "{_esc(value)}"
\t\t\t(at 0 {cw + 0.35:.3f} {angle})
\t\t\t(layer "B.Fab")
\t\t\t(hide yes)
\t\t\t(uuid "{_uid()}")
\t\t\t(effects (font (size 0.4 0.4) (thickness 0.08)) (justify mirror))
\t\t)
\t\t(property "LCSC" "{_esc(lcsc)}"
\t\t\t(at 0 0 0)
\t\t\t(layer "B.Fab")
\t\t\t(hide yes)
\t\t\t(uuid "{_uid()}")
\t\t\t(effects (font (size 0.4 0.4) (thickness 0.08)))
\t\t)
\t\t(attr smd)
\t\t(fp_rect (start {-bl:.4f} {-bw:.4f}) (end {bl:.4f} {bw:.4f}) (stroke (width 0.06) (type solid)) (fill none) (layer "B.Fab") (uuid "{_uid()}"))
\t\t(fp_rect (start {-cl:.4f} {-cw:.4f}) (end {cl:.4f} {cw:.4f}) (stroke (width 0.05) (type solid)) (fill none) (layer "B.CrtYd") (uuid "{_uid()}"))
\t\t(pad "1" smd roundrect (at {-px:.4f} 0 {angle}) (size {pw:.4f} {ph:.4f}) (layers "B.Cu" "B.Mask" "B.Paste") (roundrect_rratio 0.2) (net {pwr_net_id} "{_esc(pwr_net)}") (uuid "{_uid()}"))
\t\t(pad "2" smd roundrect (at {px:.4f} 0 {angle}) (size {pw:.4f} {ph:.4f}) (layers "B.Cu" "B.Mask" "B.Paste") (roundrect_rratio 0.2) (net {gnd_net_id} "GND") (uuid "{_uid()}"))
\t)"""
    return fp_str, p1_world, p2_world


def _emit_bga_footprint(
    *,
    refdes: str,
    chip_name: str,
    package_name: str,
    body_x: float,
    body_y: float,
    origin_x: float,
    origin_y: float,
    balls: list[BgaBall],
    net_to_id: dict[str, int],
    pad_diameter_mm: float = 0.25,
) -> str:
    hx, hy = body_x / 2.0, body_y / 2.0
    cx, cy = hx + 0.5, hy + 0.5

    lines = [
        f'\t(footprint "Package_BGA:{_esc(chip_name)}_{_esc(package_name)}"',
        '\t\t(layer "F.Cu")',
        f'\t\t(uuid "{_uid()}")',
        f'\t\t(at {origin_x:.4f} {origin_y:.4f})',
        f'\t\t(property "Reference" "{_esc(refdes)}" (at 0 {-hy - 1.5:.3f} 0) (layer "F.SilkS") (uuid "{_uid()}") (effects (font (size 1.2 1.2) (thickness 0.2))))',
        f'\t\t(property "Value" "{_esc(chip_name)}" (at 0 {hy + 1.5:.3f} 0) (layer "F.Fab") (uuid "{_uid()}") (effects (font (size 1.0 1.0) (thickness 0.15))))',
        '\t\t(attr smd)',
        # Silkscreen body outline + Pin 1 chamfer marker
        f'\t\t(fp_rect (start {-hx - 0.15:.4f} {-hy - 0.15:.4f}) (end {hx + 0.15:.4f} {hy + 0.15:.4f}) (stroke (width 0.15) (type solid)) (fill none) (layer "F.SilkS") (uuid "{_uid()}"))',
        f'\t\t(fp_line (start {-hx - 0.5:.4f} {-hy + 1.0:.4f}) (end {-hx - 0.5:.4f} {-hy - 0.5:.4f}) (stroke (width 0.25) (type solid)) (layer "F.SilkS") (uuid "{_uid()}"))',
        f'\t\t(fp_line (start {-hx - 0.5:.4f} {-hy - 0.5:.4f}) (end {-hx + 1.0:.4f} {-hy - 0.5:.4f}) (stroke (width 0.25) (type solid)) (layer "F.SilkS") (uuid "{_uid()}"))',
        f'\t\t(fp_rect (start {-hx:.4f} {-hy:.4f}) (end {hx:.4f} {hy:.4f}) (stroke (width 0.1) (type solid)) (fill none) (layer "F.Fab") (uuid "{_uid()}"))',
        f'\t\t(fp_rect (start {-cx:.4f} {-cy:.4f}) (end {cx:.4f} {cy:.4f}) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd") (uuid "{_uid()}"))',
    ]

    for b in balls:
        nid = net_to_id.get(b.net, 0) if b.net else 0
        net_expr = f'(net {nid} "{_esc(b.net)}")' if nid > 0 else '(net 0 "")'
        lines.append(
            f'\t\t(pad "{_esc(b.ball)}" smd circle (at {b.x_mm:.4f} {b.y_mm:.4f}) '
            f'(size {pad_diameter_mm:.4f} {pad_diameter_mm:.4f}) '
            f'(layers "F.Cu" "F.Mask" "F.Paste") {net_expr} (uuid "{_uid()}"))'
        )
    lines.append("\t)")
    return "\n".join(lines)


def _emit_gnd_zone(layer: str, gnd_net_id: int, x0: float, y0: float, x1: float, y1: float) -> str:
    return f"""\t(zone
\t\t(net {gnd_net_id})
\t\t(net_name "GND")
\t\t(layer "{layer}")
\t\t(uuid "{_uid()}")
\t\t(hatch edge 0.5)
\t\t(connect_pads yes (clearance 0.12))
\t\t(min_thickness 0.12)
\t\t(filled_areas_thickness no)
\t\t(fill yes (thermal_gap 0.2) (thermal_bridge_width 0.25))
\t\t(polygon
\t\t\t(pts
\t\t\t\t(xy {x0:.4f} {y0:.4f}) (xy {x1:.4f} {y0:.4f}) (xy {x1:.4f} {y1:.4f}) (xy {x0:.4f} {y1:.4f})
\t\t\t)
\t\t)
\t)"""


def _emit_kicad_pro(stackup: StackupPreset, out_pro: Path) -> Path:
    dr = stackup.design_rules
    se50 = stackup.impedance_profiles["SE_50"]
    d90 = stackup.impedance_profiles["DIFF_90_USB"]
    d100 = stackup.impedance_profiles["DIFF_100_HS"]

    pro_data = {
        "board": {
            "3dviewports": [],
            "design_settings": {
                "defaults": {
                    "board_outline_line_width": 0.15,
                    "copper_line_width": dr.safe_trace_width_mm,
                },
                "diff_pair_dimensions": [],
                "drc_exclusions": [],
                "rules": {
                    "min_clearance": dr.min_clearance_mm,
                    "min_copper_edge_clearance": 0.3,
                    "min_hole_clearance": 0.15,
                    "min_hole_to_hole": 0.2,
                    "min_microvia_diameter": 0.2,
                    "min_microvia_drill": 0.1,
                    "min_resolved_spokes": 1,
                    "min_silk_clearance": 0.0,
                    "min_text_height": 0.4,
                    "min_text_thickness": 0.08,
                    "min_through_hole_diameter": dr.min_via_drill_mm,
                    "min_track_width": dr.min_trace_width_mm,
                    "min_via_annular_width": 0.05,
                    "min_via_diameter": dr.pofv_via_pad_mm if stackup.pofv_free else dr.recommended_via_pad_mm,
                    "solder_mask_clearance": 0.04,
                    "solder_mask_min_width": 0.0,
                    "solder_mask_to_copper_clearance": 0.0,
                    "use_height_for_length_calcs": True,
                },
                "teardrop_options": [],
                "teardrop_parameters": [],
                "track_widths": [0.0, dr.bga_neckdown_width_mm, dr.safe_trace_width_mm, se50.outer_width_mm, 0.25, 0.5],
                "via_dimensions": [
                    {"diameter": 0.0, "drill": 0.0},
                    {"diameter": dr.pofv_via_pad_mm, "drill": dr.pofv_via_drill_mm},
                    {"diameter": dr.recommended_via_pad_mm, "drill": dr.recommended_via_drill_mm},
                ],
            },
            "layer_presets": [],
        },
        "meta": {"filename": out_pro.name, "version": 3},
        "net_settings": {
            "classes": [
                {
                    "bus_width": 12,
                    "clearance": dr.min_clearance_mm,
                    "diff_pair_gap": d100.outer_gap_mm or 0.1524,
                    "diff_pair_via_gap": 0.25,
                    "diff_pair_width": d100.outer_width_mm,
                    "line_style": 0,
                    "microvia_diameter": 0.2,
                    "microvia_drill": 0.1,
                    "name": "Default",
                    "pcb_color": "rgba(0, 0, 0, 0.000)",
                    "priority": 2147483647,
                    "schematic_color": "rgba(0, 0, 0, 0.000)",
                    "track_width": dr.safe_trace_width_mm,
                    "via_diameter": dr.pofv_via_pad_mm if stackup.pofv_free else dr.recommended_via_pad_mm,
                    "via_drill": dr.pofv_via_drill_mm if stackup.pofv_free else dr.recommended_via_drill_mm,
                    "wire_width": 6,
                },
                {
                    "clearance": dr.min_clearance_mm,
                    "name": "SE_50",
                    "track_width": se50.outer_width_mm,
                    "via_diameter": dr.pofv_via_pad_mm,
                    "via_drill": dr.pofv_via_drill_mm,
                },
                {
                    "clearance": dr.min_clearance_mm,
                    "diff_pair_gap": d90.outer_gap_mm or 0.127,
                    "diff_pair_width": d90.outer_width_mm,
                    "name": "DIFF_90_USB",
                    "track_width": d90.outer_width_mm,
                    "via_diameter": dr.pofv_via_pad_mm,
                    "via_drill": dr.pofv_via_drill_mm,
                },
                {
                    "clearance": dr.min_clearance_mm,
                    "diff_pair_gap": d100.outer_gap_mm or 0.1524,
                    "diff_pair_width": d100.outer_width_mm,
                    "name": "DIFF_100_HS",
                    "track_width": d100.outer_width_mm,
                    "via_diameter": dr.pofv_via_pad_mm,
                    "via_drill": dr.pofv_via_drill_mm,
                },
            ],
            "meta": {"version": 4},
            "net_colors": None,
            "netclass_assignments": None,
            "netclass_patterns": [
                {"netclass": "DIFF_100_HS", "pattern": "*HDMI_TX_D*"},
                {"netclass": "DIFF_100_HS", "pattern": "*MIPI_DPHY_CSI*"},
                {"netclass": "DIFF_100_HS", "pattern": "*UFS_*X_D*"},
                {"netclass": "DIFF_90_USB", "pattern": "*USB2_OTG*"},
                {"netclass": "SE_50", "pattern": "*ETH*"},
                {"netclass": "SE_50", "pattern": "*SDMMC*"},
                {"netclass": "SE_50", "pattern": "*LP4X_*"},
            ],
        },
        "pcbnew": {"last_paths": {}, "page_layout_descr_file": ""},
        "text_variables": {},
    }
    out_pro.parent.mkdir(parents=True, exist_ok=True)
    out_pro.write_text(json.dumps(pro_data, indent=2, ensure_ascii=False), encoding="utf-8")
    return out_pro


def export_bga_project_to_kicad10(
    *,
    out_dir: Path,
    project_name: str,
    chip_name: str,
    package_name: str,
    body_x_mm: float,
    body_y_mm: float,
    stackup: StackupPreset,
    balls: list[BgaBall],
    vias: list[ViaItem],
    segments: list[TrackSegment],
    backside_caps: list[dict[str, Any]],
    notes: list[CanvasNote],
    origin_x: float = 100.0,
    origin_y: float = 100.0,
    board_w: float = 64.0,
    board_h: float = 64.0,
    pad_diameter_mm: float = 0.25,
) -> dict[str, Any]:
    """Generate a complete KiCad 10 project (.kicad_pro + .kicad_pcb + .kicad_dru) ready to open & DRC."""
    out_dir.mkdir(parents=True, exist_ok=True)
    pro_path = out_dir / f"{project_name}.kicad_pro"
    pcb_path = out_dir / f"{project_name}.kicad_pcb"
    dru_path = out_dir / f"{project_name}.kicad_dru"

    _emit_kicad_pro(stackup, pro_path)
    emit_kicad_dru(stackup, dru_path)

    # Collect unique sorted net names
    net_set = {"GND"}
    for b in balls:
        if b.net:
            net_set.add(b.net)
    for v in vias:
        if v.net:
            net_set.add(v.net)
    for s in segments:
        if s.net:
            net_set.add(s.net)
    for c in backside_caps:
        if c.get("rail"):
            net_set.add(c["rail"])

    sorted_nets = ["GND"] + sorted(n for n in net_set if n != "GND")
    net_to_id = {n: idx + 1 for idx, n in enumerate(sorted_nets)}
    gnd_id = net_to_id["GND"]

    bx0, by0 = origin_x - board_w / 2.0, origin_y - board_h / 2.0
    bx1, by1 = origin_x + board_w / 2.0, origin_y + board_h / 2.0

    # Header + 6-layer JLC06161H-3313A stackup
    parts: list[str] = [
        f"""(kicad_pcb
\t(version 20250513)
\t(generator "pcb_grunt")
\t(generator_version "0.1.0")
\t(general
\t\t(thickness {stackup.board_thickness_mm:.3f})
\t\t(legacy_teardrops no)
\t)
\t(paper "A4")
\t(title_block
\t\t(title "{_esc(chip_name)} Stage 3 Fanout & Backside CPU PDN ({_esc(stackup.code)})")
\t\t(comment 1 "Generated by pcb-grunt | 6L Free POFV (0.15/0.25mm)")
\t)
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
\t\t(7 "B.SilkS" user "B.Silkscreen")
\t\t(13 "F.Paste" user)
\t\t(15 "B.Paste" user)
\t\t(17 "Dwgs.User" user "User.Drawings")
\t\t(19 "Cmts.User" user "User.Comments")
\t\t(25 "Edge.Cuts" user)
\t\t(31 "F.CrtYd" user "F.Courtyard")
\t\t(29 "B.CrtYd" user "B.Courtyard")
\t\t(35 "F.Fab" user)
\t\t(33 "B.Fab" user)
\t)
\t(setup
\t\t(stackup
\t\t\t(layer "F.SilkS" (type "Top Silk Screen"))
\t\t\t(layer "F.Paste" (type "Top Solder Paste"))
\t\t\t(layer "F.Mask" (type "Top Solder Mask") (thickness 0.015))
\t\t\t(layer "F.Cu" (type "copper") (thickness 0.035))
\t\t\t(layer "dielectric 1" (type "prepreg") (thickness 0.0994) (material "FR4 3313") (epsilon_r 4.1) (loss_tangent 0.02))
\t\t\t(layer "In1.Cu" (type "copper") (thickness 0.0152))
\t\t\t(layer "dielectric 2" (type "core") (thickness 0.20) (material "FR4") (epsilon_r 4.5) (loss_tangent 0.02))
\t\t\t(layer "In2.Cu" (type "copper") (thickness 0.0152))
\t\t\t(layer "dielectric 3" (type "prepreg") (thickness 0.80) (material "FR4") (epsilon_r 4.6) (loss_tangent 0.02))
\t\t\t(layer "In3.Cu" (type "copper") (thickness 0.0152))
\t\t\t(layer "dielectric 4" (type "core") (thickness 0.20) (material "FR4") (epsilon_r 4.5) (loss_tangent 0.02))
\t\t\t(layer "In4.Cu" (type "copper") (thickness 0.0152))
\t\t\t(layer "dielectric 5" (type "prepreg") (thickness 0.0994) (material "FR4 3313") (epsilon_r 4.1) (loss_tangent 0.02))
\t\t\t(layer "B.Cu" (type "copper") (thickness 0.035))
\t\t\t(layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.015))
\t\t\t(layer "B.Paste" (type "Bottom Solder Paste"))
\t\t\t(layer "B.SilkS" (type "Bottom Silk Screen"))
\t\t\t(copper_finish "ENIG")
\t\t\t(dielectric_constraints yes)
\t\t)
\t\t(pad_to_mask_clearance 0.04)
\t\t(allow_soldermask_bridges_in_footprints no)
\t\t(pcbplotparams
\t\t\t(layerselection 0x00000000_00000000_55555555_5755f5ff)
\t\t\t(outputformat 1)
\t\t)
\t)"""
    ]

    # Net declarations
    parts.append('\t(net 0 "")')
    for net_name, nid in net_to_id.items():
        parts.append(f'\t(net {nid} "{_esc(net_name)}")')

    # Board outline (Edge.Cuts)
    parts.append(
        f'\t(gr_rect (start {bx0:.4f} {by0:.4f}) (end {bx1:.4f} {by1:.4f}) '
        f'(stroke (width 0.15) (type solid)) (fill none) (layer "Edge.Cuts") (uuid "{_uid()}"))'
    )

    # U1 BGA Footprint
    parts.append(
        _emit_bga_footprint(
            refdes="U1",
            chip_name=chip_name,
            package_name=package_name,
            body_x=body_x_mm,
            body_y=body_y_mm,
            origin_x=origin_x,
            origin_y=origin_y,
            balls=balls,
            net_to_id=net_to_id,
            pad_diameter_mm=pad_diameter_mm,
        )
    )

    # Backside Decoupling Capacitors (C101..C1xx) + direct B.Cu hookup traces to their PWR & GND vias!
    bcu_segments: list[str] = []
    for idx, cap in enumerate(backside_caps, start=1):
        ref = f"C{100 + idx}"
        wx = origin_x + float(cap["x_mm"])
        wy = origin_y + float(cap["y_mm"])
        pv = (origin_x + float(cap["pwr_via"][0]), origin_y + float(cap["pwr_via"][1]))
        gv = (origin_x + float(cap["gnd_via"][0]), origin_y + float(cap["gnd_via"][1]))
        ang = choose_cap_rotation(wx, wy, int(cap["angle"]), pv, gv)
        rail = cap["rail"]
        pwr_nid = net_to_id[rail]
        fp_s, p1_xy, p2_xy = _emit_cap_footprint(
            refdes=ref,
            value=f"{cap['value']}_{cap['package']}",
            lcsc=cap.get("lcsc", ""),
            pkg=cap["package"],
            wx=wx,
            wy=wy,
            angle=ang,
            pwr_net_id=pwr_nid,
            pwr_net=rail,
            gnd_net_id=gnd_id,
        )
        parts.append(fp_s)
        # Connect Pad 1 -> PWR via and Pad 2 -> GND via on B.Cu
        w_hook = 0.12 if cap["package"] in ("0201", "01005") else 0.18
        if math.hypot(p1_xy[0] - pv[0], p1_xy[1] - pv[1]) > 0.02:
            bcu_segments.append(
                f'\t(segment (start {p1_xy[0]:.4f} {p1_xy[1]:.4f}) (end {pv[0]:.4f} {pv[1]:.4f}) '
                f'(width {w_hook:.4f}) (layer "B.Cu") (net {pwr_nid}) (uuid "{_uid()}"))'
            )
        if math.hypot(p2_xy[0] - gv[0], p2_xy[1] - gv[1]) > 0.02:
            bcu_segments.append(
                f'\t(segment (start {p2_xy[0]:.4f} {p2_xy[1]:.4f}) (end {gv[0]:.4f} {gv[1]:.4f}) '
                f'(width {w_hook:.4f}) (layer "B.Cu") (net {gnd_id}) (uuid "{_uid()}"))'
            )

    # All Vias (POFV + Through)
    for v in vias:
        nid = net_to_id.get(v.net, 0)
        parts.append(
            f'\t(via (at {origin_x + v.x_mm:.4f} {origin_y + v.y_mm:.4f}) '
            f'(size {v.pad_mm:.4f}) (drill {v.drill_mm:.4f}) '
            f'(layers "{v.start_layer}" "{v.end_layer}") (net {nid}) (uuid "{_uid()}"))'
        )

    # All L1 Segments
    for s in segments:
        nid = net_to_id.get(s.net, 0)
        parts.append(
            f'\t(segment (start {origin_x + s.x1_mm:.4f} {origin_y + s.y1_mm:.4f}) '
            f'(end {origin_x + s.x2_mm:.4f} {origin_y + s.y2_mm:.4f}) '
            f'(width {s.width_mm:.4f}) (layer "{s.layer}") (net {nid}) (uuid "{_uid()}"))'
        )

    # Backside cap hookup segments on B.Cu
    parts.extend(bcu_segments)

    # Solid GND reference planes on In1.Cu (L2) and In4.Cu (L5)
    parts.append(_emit_gnd_zone("In1.Cu", gnd_id, bx0 + 0.5, by0 + 0.5, bx1 - 0.5, by1 - 0.5))
    parts.append(_emit_gnd_zone("In4.Cu", gnd_id, bx0 + 0.5, by0 + 0.5, bx1 - 0.5, by1 - 0.5))

    # Guardrail & Floorplan Notes on Cmts.User
    for note in notes:
        canonical_layer = "Cmts.User" if note.layer == "User.Comments" else note.layer
        parts.append(
            f'\t(gr_text "{_esc(note.text)}" (at {note.x_mm:.4f} {note.y_mm:.4f} 0) '
            f'(layer "{canonical_layer}") (uuid "{_uid()}") '
            f'(effects (font (size {note.font_size_mm:.2f} {note.font_size_mm:.2f}) (thickness 0.15)) (justify left)))'
        )

    parts.append(")")
    pcb_path.write_text("\n".join(parts) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "kicad_pro": str(pro_path),
        "kicad_pcb": str(pcb_path),
        "kicad_dru": str(dru_path),
        "nets": len(net_to_id),
        "vias": len(vias),
        "l1_segments": len(segments),
        "bcu_cap_segments": len(bcu_segments),
        "backside_caps": len(backside_caps),
    }
