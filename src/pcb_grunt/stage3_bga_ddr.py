"""Stage 3: Mixed-pitch BGA analyzer, OR-Tools CP-SAT corner-first/PDN fanout solver, DDR cloner & visual diff renderer."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

from ortools.sat.python import cp_model

from .adapters.kicad import parse_kicad_pcb_geometry
from .ir import BgaBall, BgaFanoutResult, StackupPreset, TrackSegment, ViaItem


# ---------- Stage 3.0: Mixed-Pitch Channel Capacity Analyzer ----------

def analyze_bga_pitch(balls: list[BgaBall], stackup: StackupPreset) -> dict[str, Any]:
    """Detect local pitch per ball (e.g. RK3566 outer 0.4mm vs inner 0.65mm) & compute traces-per-channel capacity."""
    dr = stackup.design_rules
    w = dr.bga_neckdown_width_mm
    s = dr.bga_neckdown_clearance_mm
    coords = [(b.x_mm, b.y_mm) for b in balls]
    pitches: list[float] = []
    zone_counts = {"tight_le_0.45mm": 0, "mid_0.45_to_0.70mm": 0, "coarse_gt_0.70mm": 0}

    for i, (x1, y1) in enumerate(coords):
        min_d = min(
            (math.hypot(x1 - x2, y1 - y2) for j, (x2, y2) in enumerate(coords) if i != j),
            default=1.0,
        )
        pitches.append(round(min_d, 3))
        if min_d <= 0.45:
            zone_counts["tight_le_0.45mm"] += 1
        elif min_d <= 0.70:
            zone_counts["mid_0.45_to_0.70mm"] += 1
        else:
            zone_counts["coarse_gt_0.70mm"] += 1

    unique_pitches = sorted({round(p, 2) for p in pitches})
    cap_by_pitch = {}
    for p in unique_pitches:
        pad_d = 0.22 if p <= 0.45 else 0.28
        traces = max(0, int(math.floor((p - pad_d - s) / (w + s))))
        dogbone_ok = (p * math.sqrt(2) - pad_d - dr.recommended_via_pad_mm) >= 2 * s
        cap_by_pitch[f"{p:.2f}mm"] = {
            "traces_between_pads_on_L1": traces,
            "dogbone_through_via_ok": dogbone_ok,
            "pofv_via_in_pad_recommended": (not dogbone_ok) and stackup.pofv_free,
        }

    return {
        "ball_count": len(balls),
        "zone_counts": zone_counts,
        "pitch_capabilities": cap_by_pitch,
    }


# ---------- Stage 3.1: Corner-First + CP-SAT PDN/Via Fanout Solver MVP ----------

def solve_bga_fanout_mvp(
    chip: str,
    balls: list[BgaBall],
    stackup: StackupPreset,
    *,
    time_limit_s: float = 10.0,
) -> BgaFanoutResult:
    """
    Deterministic Stage 3 solver MVP:
      1) Corner & outer-ring balls escape directly on L1 radially outward;
      2) Inner PDN/signal balls use OR-Tools CP-SAT to choose non-colliding POFV / dogbone via sites
         and L1 same-net PDN shared bridges (minimizing total vias while preserving backside cap space).
    """
    dr = stackup.design_rules
    xs = [b.x_mm for b in balls]
    ys = [b.y_mm for b in balls]
    cx = (min(xs) + max(xs)) / 2.0
    cy = (min(ys) + max(ys)) / 2.0
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)

    segments: list[TrackSegment] = []
    vias: list[ViaItem] = []

    outer_balls: list[BgaBall] = []
    inner_balls: list[BgaBall] = []
    for b in balls:
        if b.tier == "UNUSED" or not b.net:
            continue
        on_edge = (
            abs(b.x_mm - min_x) < 0.05
            or abs(b.x_mm - max_x) < 0.05
            or abs(b.y_mm - min_y) < 0.05
            or abs(b.y_mm - max_y) < 0.05
        )
        if on_edge and b.tier not in ("PDN_GND", "PDN_PWR"):
            outer_balls.append(b)
        else:
            inner_balls.append(b)

    # Step 1: Corner-first & perimeter L1 direct radial breakout
    stub_len = 0.8
    for b in outer_balls:
        dx = -1.0 if abs(b.x_mm - min_x) < 0.05 else (1.0 if abs(b.x_mm - max_x) < 0.05 else 0.0)
        dy = -1.0 if abs(b.y_mm - min_y) < 0.05 else (1.0 if abs(b.y_mm - max_y) < 0.05 else 0.0)
        norm = math.hypot(dx, dy) or 1.0
        tx = b.x_mm + (dx / norm) * stub_len
        ty = b.y_mm + (dy / norm) * stub_len
        segments.append(
            TrackSegment(
                net=b.net,
                layer="F.Cu",
                x1_mm=round(b.x_mm, 4),
                y1_mm=round(b.y_mm, 4),
                x2_mm=round(tx, 4),
                y2_mm=round(ty, 4),
                width_mm=dr.bga_neckdown_width_mm,
            )
        )

    # Step 2: OR-Tools CP-SAT for inner balls (POFV vs 4-quadrant dogbone + same-net PDN sharing)
    model = cp_model.CpModel()
    via_pad = dr.pofv_via_pad_mm if stackup.pofv_free else dr.recommended_via_pad_mm
    via_drill = dr.pofv_via_drill_mm if stackup.pofv_free else dr.recommended_via_drill_mm
    min_via_cc = via_pad + dr.bga_neckdown_clearance_mm

    # Build candidate sites for each inner ball
    # Site 0: POFV (if free), Sites 1..4: diagonal dogbone NE/NW/SE/SW
    candidates: dict[int, list[tuple[str, float, float]]] = {}
    vars_choice: dict[tuple[int, int], cp_model.IntVar] = {}
    share_vars: dict[tuple[int, int], cp_model.IntVar] = {}

    for idx, b in enumerate(inner_balls):
        # Local pitch estimate
        local_p = min(
            (math.hypot(b.x_mm - o.x_mm, b.y_mm - o.y_mm) for o in balls if o.ball != b.ball),
            default=0.65,
        )
        off = local_p * 0.5
        cands: list[tuple[str, float, float]] = []
        if stackup.pofv_free:
            cands.append(("POFV", round(b.x_mm, 4), round(b.y_mm, 4)))
        for tag, sx, sy in (("NE", off, off), ("NW", -off, off), ("SE", off, -off), ("SW", -off, -off)):
            vx, vy = round(b.x_mm + sx, 4), round(b.y_mm + sy, 4)
            # Reject dogbone candidate if it collides with any OTHER ball pad of different net
            pad_clash = any(
                o.ball != b.ball
                and o.net != b.net
                and math.hypot(vx - o.x_mm, vy - o.y_mm) < (via_pad + o.diameter_mm) / 2.0 + dr.bga_neckdown_clearance_mm * 0.9
                for o in balls
            )
            if not pad_clash:
                cands.append((tag, vx, vy))
        if not cands:
            cands.append(("POFV", round(b.x_mm, 4), round(b.y_mm, 4)))
        candidates[idx] = cands
        for c_i in range(len(cands)):
            vars_choice[(idx, c_i)] = model.new_bool_var(f"v_{idx}_{c_i}")

    # Allow adjacent same-net PDN balls (<= 0.72mm apart) to share a via via L1 bridge
    pdn_neighbors: dict[int, list[int]] = {i: [] for i in range(len(inner_balls))}
    for i, bi in enumerate(inner_balls):
        if bi.tier not in ("PDN_GND", "PDN_PWR"):
            continue
        for j, bj in enumerate(inner_balls):
            if i == j or bj.net != bi.net:
                continue
            if math.hypot(bi.x_mm - bj.x_mm, bi.y_mm - bj.y_mm) <= 0.72:
                pdn_neighbors[i].append(j)
                share_vars[(i, j)] = model.new_bool_var(f"share_{i}_to_{j}")

    # Each inner ball either places its own via OR shares with a neighbor that places its own via
    has_own_via: dict[int, cp_model.IntVar] = {
        i: model.new_bool_var(f"own_{i}") for i in range(len(inner_balls))
    }
    for i in range(len(inner_balls)):
        own = has_own_via[i]
        model.add(sum(vars_choice[(i, c_i)] for c_i in range(len(candidates[i]))) == own)
        sh = [share_vars[(i, j)] for j in pdn_neighbors[i]]
        model.add(own + sum(sh) == 1)
        for j in pdn_neighbors[i]:
            model.add(share_vars[(i, j)] <= has_own_via[j])

    # Pairwise via-to-via clearance constraints for different nets (spatial pre-filter keeps 698-ball solve < 2s)
    n_inner = len(inner_balls)
    for i in range(n_inner):
        bi = inner_balls[i]
        for j in range(i + 1, n_inner):
            bj = inner_balls[j]
            if bi.net == bj.net:
                continue
            if abs(bi.x_mm - bj.x_mm) > 1.3 or abs(bi.y_mm - bj.y_mm) > 1.3:
                continue
            for ci, (_, xi, yi) in enumerate(candidates[i]):
                for cj, (_, xj, yj) in enumerate(candidates[j]):
                    if math.hypot(xi - xj, yi - yj) < min_via_cc:
                        model.add(vars_choice[(i, ci)] + vars_choice[(j, cj)] <= 1)

    # Objective: minimize total vias (frees backside cap room!) + slight preference for POFV on tight pitch & outward dogbone
    obj_terms = []
    for i, bi in enumerate(inner_balls):
        obj_terms.append(100 * has_own_via[i])
        for ci, (tag, vx, vy) in enumerate(candidates[i]):
            if tag == "POFV":
                obj_terms.append(10 * vars_choice[(i, ci)])
            else:
                # Prefer fanning outward away from BGA center
                outward = math.hypot(vx - cx, vy - cy) - math.hypot(bi.x_mm - cx, bi.y_mm - cy)
                cost = 20 if outward >= 0 else 35
                obj_terms.append(cost * vars_choice[(i, ci)])
        for j in pdn_neighbors[i]:
            # Limit chain / prefer short L1 bridge
            obj_terms.append(15 * share_vars[(i, j)])

    model.minimize(sum(obj_terms))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_s
    status = solver.solve(model)

    placed_vias = 0
    shared_bridges = 0
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        for i, bi in enumerate(inner_balls):
            if solver.value(has_own_via[i]) == 1:
                for ci, (tag, vx, vy) in enumerate(candidates[i]):
                    if solver.value(vars_choice[(i, ci)]) == 1:
                        vias.append(
                            ViaItem(
                                net=bi.net,
                                x_mm=vx,
                                y_mm=vy,
                                drill_mm=via_drill,
                                pad_mm=via_pad,
                                via_type="POFV" if tag == "POFV" else "THROUGH",
                            )
                        )
                        placed_vias += 1
                        if tag != "POFV":
                            segments.append(
                                TrackSegment(
                                    net=bi.net,
                                    layer="F.Cu",
                                    x1_mm=bi.x_mm,
                                    y1_mm=bi.y_mm,
                                    x2_mm=vx,
                                    y2_mm=vy,
                                    width_mm=dr.bga_neckdown_width_mm,
                                )
                            )
                        break
            else:
                for j in pdn_neighbors[i]:
                    if solver.value(share_vars[(i, j)]) == 1:
                        bj = inner_balls[j]
                        segments.append(
                            TrackSegment(
                                net=bi.net,
                                layer="F.Cu",
                                x1_mm=bi.x_mm,
                                y1_mm=bi.y_mm,
                                x2_mm=bj.x_mm,
                                y2_mm=bj.y_mm,
                                width_mm=dr.safe_trace_width_mm,
                            )
                        )
                        shared_bridges += 1
                        break

    metrics = {
        "solver_status": solver.status_name(status),
        "total_active_balls": len(outer_balls) + len(inner_balls),
        "l1_direct_escapes": len(outer_balls),
        "vias_placed": placed_vias,
        "pdn_shared_bridges": shared_bridges,
        "via_reduction_pct": round(100.0 * shared_bridges / max(1, len(inner_balls)), 1),
    }
    return BgaFanoutResult(chip=chip, stackup_id=stackup.id, balls=balls, vias=vias, segments=segments, metrics=metrics)


# ---------- Stage 3.2: Official Reference DDR Sub-Layout Extractor ----------

def extract_ddr_snippet_from_kicad(
    ref_pcb: Path,
    soc_refdes: str,
    ddr_refdes: str,
    out_json: Path,
    *,
    ddr_net_prefixes: tuple[str, ...] = ("DDR", "LPDDR", "DRAM", "VCC_DDR"),
) -> dict[str, Any]:
    """Extract SoC-relative DDR placement, tracks, and vias from an official reference .kicad_pcb."""
    geom = parse_kicad_pcb_geometry(ref_pcb)
    fps = geom["footprints"]
    if soc_refdes not in fps:
        raise ValueError(f"SoC footprint '{soc_refdes}' not found in {ref_pcb}. Found: {list(fps.keys())[:20]}")
    soc = fps[soc_refdes]
    sx, sy = soc["x_mm"], soc["y_mm"]

    ddr_fp = fps.get(ddr_refdes)
    ddr_rel = (
        {"refdes": ddr_refdes, "dx_mm": round(ddr_fp["x_mm"] - sx, 4), "dy_mm": round(ddr_fp["y_mm"] - sy, 4), "rotation": ddr_fp["rotation"]}
        if ddr_fp
        else None
    )

    def _is_ddr(net: str) -> bool:
        up = net.upper()
        return any(up.startswith(p) or f"_{p}" in up for p in ddr_net_prefixes)

    rel_segments = [
        {
            "net": s["net"],
            "layer": s["layer"],
            "x1_mm": round(s["x1_mm"] - sx, 4),
            "y1_mm": round(s["y1_mm"] - sy, 4),
            "x2_mm": round(s["x2_mm"] - sx, 4),
            "y2_mm": round(s["y2_mm"] - sy, 4),
            "width_mm": s["width_mm"],
        }
        for s in geom["segments"]
        if _is_ddr(s["net"])
    ]
    rel_vias = [
        {
            "net": v["net"],
            "x_mm": round(v["x_mm"] - sx, 4),
            "y_mm": round(v["y_mm"] - sy, 4),
            "drill_mm": v["drill_mm"],
            "pad_mm": v["pad_mm"],
            "layers": v["layers"],
        }
        for v in geom["vias"]
        if _is_ddr(v["net"])
    ]

    snippet = {
        "source_pcb": str(ref_pcb),
        "soc_refdes": soc_refdes,
        "ddr_relative": ddr_rel,
        "segment_count": len(rel_segments),
        "via_count": len(rel_vias),
        "segments": rel_segments,
        "vias": rel_vias,
    }
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(snippet, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"ok": True, "output": str(out_json), "segment_count": len(rel_segments), "via_count": len(rel_vias)}


# ---------- Stage 3.3: Visual Benchmark Renderer (Screenshot-Style Comparison) ----------

def render_bga_comparison(
    panels: list[tuple[str, BgaFanoutResult]],
    out_png: Path,
    title: str = "BGA L1 Fanout: PDN & Signal Breakout Comparison",
) -> Path:
    """Render side-by-side color-coded L1 BGA fanout panels (GND=green, Core PWR=red, HS Diff=magenta, Signal=gray)."""
    if not os.environ.get("MPLCONFIGDIR"):
        mpl_dir = out_png.parent / ".mplcache"
        mpl_dir.mkdir(parents=True, exist_ok=True)
        os.environ["MPLCONFIGDIR"] = str(mpl_dir)
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Circle

    n = max(1, len(panels))
    fig, axes = plt.subplots(1, n, figsize=(5.8 * n, 6.0), dpi=180, squeeze=False)
    fig.suptitle(title, fontsize=12, fontweight="bold")

    tier_colors = {
        "PDN_GND": "#1f9d55",
        "PDN_PWR": "#e03131",
        "DDR_CLONE": "#1971c2",
        "HS_DIFF": "#d6336c",
        "HS_SE": "#f08c00",
        "LS": "#495057",
        "UNUSED": "#ced4da",
    }

    for idx, (label, res) in enumerate(panels):
        ax = axes[0][idx]
        ax.set_title(label, fontsize=10)
        ax.set_aspect("equal")
        ax.grid(True, linestyle=":", alpha=0.3)

        ball_color = {b.net: tier_colors.get(b.tier, "#495057") for b in res.balls if b.net}

        for seg in res.segments:
            if seg.layer != "F.Cu":
                continue
            col = ball_color.get(seg.net, "#495057")
            ax.plot([seg.x1_mm, seg.x2_mm], [seg.y1_mm, seg.y2_mm], color=col, linewidth=1.6, zorder=2)

        for b in res.balls:
            col = tier_colors.get(b.tier, "#495057")
            ax.add_patch(Circle((b.x_mm, b.y_mm), b.diameter_mm / 2.0, facecolor=col, edgecolor="#212529", linewidth=0.35, zorder=3))

        for v in res.vias:
            col = ball_color.get(v.net, "#212529")
            ax.add_patch(Circle((v.x_mm, v.y_mm), v.pad_mm / 2.0, facecolor="none", edgecolor=col, linewidth=0.9, zorder=4))
            ax.add_patch(Circle((v.x_mm, v.y_mm), v.drill_mm / 2.0, facecolor="#ffffff", edgecolor="#212529", linewidth=0.4, zorder=5))

        xs = [b.x_mm for b in res.balls]
        ys = [b.y_mm for b in res.balls]
        if xs and ys:
            pad_margin = 1.4
            ax.set_xlim(min(xs) - pad_margin, max(xs) + pad_margin)
            ax.set_ylim(min(ys) - pad_margin, max(ys) + pad_margin)

        m = res.metrics
        subtitle = f"L1={m.get('l1_direct_escapes', 0)} | Vias={m.get('vias_placed', 0)} | Shared={m.get('pdn_shared_bridges', 0)}"
        ax.set_xlabel(subtitle, fontsize=8.5)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(out_png, bbox_inches="tight")
    plt.close(fig)
    return out_png
