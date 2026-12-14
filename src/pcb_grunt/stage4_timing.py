"""Stage 4: Dual-end Pin Delay aggregator, EDA injector, canvas note stamper & layer-aware ps true-delay auditor."""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from .adapters.jlceda import export_pin_delay_csv
from .adapters.kicad import inject_die_lengths_kicad, parse_kicad_pcb_geometry, stamp_canvas_notes_kicad
from .ir import (
    CanvasNote,
    GroupTimingAudit,
    NetTimingAudit,
    PinDelayEntry,
    StackupPreset,
    TimingAuditReport,
    TimingGroupSpec,
)

MM_PER_MIL = 0.0254


def load_pin_delay_csv(csv_path: Path, default_refdes: str = "U1", default_ps_per_mm: float = 6.85) -> list[PinDelayEntry]:
    """Load Pin Delay CSV supporting columns: (refdes/designator, ball/pin, net, delay_ps, length_mm/length_mil)."""
    entries: list[PinDelayEntry] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            norm = {k.lower().strip(): (v or "").strip() for k, v in row.items() if k}
            ref = norm.get("refdes") or norm.get("designator") or default_refdes
            ball = (norm.get("ball") or norm.get("pin") or "").upper()
            net = norm.get("net") or norm.get("signal") or ""
            if not (ball or net):
                continue

            delay_ps: float | None = None
            length_mm: float | None = None

            if norm.get("delay_ps") or norm.get("delay(ps)") or norm.get("pin_delay_ps"):
                delay_ps = float(norm.get("delay_ps") or norm.get("delay(ps)") or norm.get("pin_delay_ps"))
            if norm.get("length_mm") or norm.get("length(mm)") or norm.get("die_length_mm"):
                length_mm = float(norm.get("length_mm") or norm.get("length(mm)") or norm.get("die_length_mm"))
            elif norm.get("length_mil") or norm.get("length(mil)"):
                length_mm = float(norm.get("length_mil") or norm.get("length(mil)")) * MM_PER_MIL

            if delay_ps is None and length_mm is not None:
                delay_ps = length_mm * default_ps_per_mm
            elif length_mm is None and delay_ps is not None:
                length_mm = delay_ps / default_ps_per_mm
            else:
                delay_ps = delay_ps or 0.0
                length_mm = length_mm or 0.0

            entries.append(PinDelayEntry(refdes=ref, ball=ball, net=net, delay_ps=delay_ps, length_mm=length_mm))
    return entries


def inject_pin_delays(
    *,
    soc_delay_csv: Path,
    ic_delay_csv: Path | None,
    kicad_pcb: Path | None,
    out_kicad_pcb: Path | None,
    out_jlceda_csv: Path | None,
    soc_refdes: str = "U1",
    ic_refdes: str = "U2",
) -> dict[str, Any]:
    soc_entries = load_pin_delay_csv(soc_delay_csv, default_refdes=soc_refdes)
    ic_entries = load_pin_delay_csv(ic_delay_csv, default_refdes=ic_refdes) if ic_delay_csv else []
    all_entries = soc_entries + ic_entries

    result: dict[str, Any] = {"ok": True, "soc_entries": len(soc_entries), "ic_entries": len(ic_entries)}

    if out_jlceda_csv:
        export_pin_delay_csv(all_entries, out_jlceda_csv)
        result["jlceda_pin_delay_csv"] = str(out_jlceda_csv)

    if kicad_pcb and out_kicad_pcb:
        # Inject SoC pad die_lengths first, then optionally IC pad die_lengths
        soc_map = {e.ball: (e.length_mm or 0.0) for e in soc_entries if e.ball}
        res_soc = inject_die_lengths_kicad(kicad_pcb, out_kicad_pcb, soc_refdes, soc_map)
        result["kicad_soc"] = res_soc
        if ic_entries:
            ic_map = {e.ball: (e.length_mm or 0.0) for e in ic_entries if e.ball}
            res_ic = inject_die_lengths_kicad(out_kicad_pcb, out_kicad_pcb, ic_refdes, ic_map)
            result["kicad_ic"] = res_ic

    return result


def build_default_guardrail_notes(stackup: StackupPreset, anchor_x: float = 10.0, anchor_y: float = 10.0) -> list[CanvasNote]:
    se50 = stackup.impedance_profiles["SE_50"]
    d100 = stackup.impedance_profiles["DIFF_100_HS"]
    d90 = stackup.impedance_profiles["DIFF_90_USB"]
    return [
        CanvasNote(
            text=(
                f"[DDR LPDDR4X | {stackup.code}] SE=50R(L1 {se50.outer_width_mil:.2f}mil) "
                f"DIFF=100R({d100.outer_width_mil:.1f}/{d100.outer_gap_mil:.1f}mil) | "
                f"CK/DQS intra<=+-2mil(0.5ps) | DQ/DM vs DQS(incl PinDelay)<=+-10mil(2.0ps) | "
                f"CA vs CK<=+-50mil | Layer change MUST add GND via <=1.5mm"
            ),
            x_mm=anchor_x,
            y_mm=anchor_y,
        ),
        CanvasNote(
            text=(
                f"[eMMC HS400 | {stackup.code}] SE=50R(L1 {se50.outer_width_mil:.2f}mil) | "
                f"22R/33R series R <=5mm from SoC | DAT0-7+CMD+DS vs CLK(incl PinDelay)<=+-20mil(3.5ps) | "
                f"CLK full GND shielding, NO plane split!"
            ),
            x_mm=anchor_x,
            y_mm=anchor_y + 4.0,
        ),
        CanvasNote(
            text=(
                f"[HS DIFF | {stackup.code}] HDMI/MIPI/PCIe=100R({d100.outer_width_mil:.1f}/{d100.outer_gap_mil:.1f}mil) "
                f"USB=90R({d90.outer_width_mil:.2f}/{d90.outer_gap_mil:.1f}mil) | "
                f"Keepaway >=3W from DC-DC inductors!"
            ),
            x_mm=anchor_x,
            y_mm=anchor_y + 8.0,
        ),
    ]


def stamp_notes_on_kicad(pcb_path: Path, out_path: Path, notes: list[CanvasNote]) -> dict[str, Any]:
    count = stamp_canvas_notes_kicad(pcb_path, out_path, notes)
    return {"ok": True, "stamped_notes": count, "output": str(out_path)}


def audit_true_delay_kicad(
    pcb_path: Path,
    stackup: StackupPreset,
    groups: list[TimingGroupSpec],
    *,
    soc_delay_csv: Path | None = None,
    ic_delay_csv: Path | None = None,
    default_tune_layer: str = "F.Cu",
) -> TimingAuditReport:
    """
    Independent layer-aware true-delay (ps) timing auditor:
      T_total(net) = T_soc_pin_delay + T_ic_pin_delay + sum(L_layer * ps_per_mm(layer)) + via_count * T_via
    """
    geom = parse_kicad_pcb_geometry(pcb_path)
    soc_delay_by_net: dict[str, float] = {}
    ic_delay_by_net: dict[str, float] = {}

    if soc_delay_csv:
        for e in load_pin_delay_csv(soc_delay_csv):
            if e.net:
                soc_delay_by_net[e.net] = e.delay_ps
    if ic_delay_csv:
        for e in load_pin_delay_csv(ic_delay_csv):
            if e.net:
                ic_delay_by_net[e.net] = e.delay_ps

    # Also pick up any (die_length ...) already embedded in KiCad pads if CSV not provided
    if not soc_delay_csv:
        for fp in geom["footprints"].values():
            for pad in fp["pads"]:
                if pad["net"] and pad["die_length_mm"] > 0:
                    soc_delay_by_net[pad["net"]] = soc_delay_by_net.get(pad["net"], 0.0) + pad["die_length_mm"] * 6.85

    seg_len_by_net_layer: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for seg in geom["segments"]:
        seg_len_by_net_layer[seg["net"]][seg["layer"]] += seg["length_mm"]

    via_count_by_net: dict[str, int] = defaultdict(int)
    for v in geom["vias"]:
        via_count_by_net[v["net"]] += 1

    via_delay_each = stackup.board_thickness_mm * stackup.design_rules.via_z_delay_ps_per_mm
    tune_ps_per_mm = stackup.layer_delay_ps_per_mm(default_tune_layer)

    def _compute_net(net: str) -> tuple[float, float, float, float, int, float, float, dict[str, float]]:
        soc_ps = soc_delay_by_net.get(net, 0.0)
        ic_ps = ic_delay_by_net.get(net, 0.0)
        layer_lens = dict(seg_len_by_net_layer.get(net, {}))
        pcb_len = sum(layer_lens.values())
        pcb_ps = sum(length * stackup.layer_delay_ps_per_mm(layer) for layer, length in layer_lens.items())
        vcnt = via_count_by_net.get(net, 0)
        v_ps = vcnt * via_delay_each
        total_ps = soc_ps + ic_ps + pcb_ps + v_ps
        return soc_ps, ic_ps, pcb_len, pcb_ps, vcnt, v_ps, total_ps, layer_lens

    group_audits: list[GroupTimingAudit] = []
    failed_groups = 0

    for g in groups:
        raw_nets = {net: _compute_net(net) for net in g.nets}
        if g.reference_net and g.reference_net in raw_nets:
            ref_name = g.reference_net
            ref_ps = raw_nets[ref_name][6]
        elif g.reference_net:
            ref_name = g.reference_net
            ref_ps = _compute_net(ref_name)[6]
        else:
            # Use max delay net as target reference (meander shorter traces up to longest)
            ref_name = max(raw_nets, key=lambda n: raw_nets[n][6])
            ref_ps = raw_nets[ref_name][6]

        net_audits: list[NetTimingAudit] = []
        worst_delta = 0.0
        group_pass = True

        for net in g.nets:
            soc_ps, ic_ps, pcb_len, pcb_ps, vcnt, v_ps, total_ps, layer_lens = raw_nets[net]
            delta = total_ps - ref_ps
            worst_delta = max(worst_delta, abs(delta))
            ok = abs(delta) <= g.max_skew_ps
            if not ok:
                group_pass = False
            # Positive suggested_adjust_mil means ADD trace length; negative means SHORTEN
            adjust_mm = -delta / tune_ps_per_mm
            adjust_mil = adjust_mm / MM_PER_MIL
            net_audits.append(
                NetTimingAudit(
                    net=net,
                    soc_delay_ps=round(soc_ps, 3),
                    ic_delay_ps=round(ic_ps, 3),
                    pcb_length_mm=round(pcb_len, 4),
                    pcb_delay_ps=round(pcb_ps, 3),
                    via_count=vcnt,
                    via_delay_ps=round(v_ps, 3),
                    total_delay_ps=round(total_ps, 3),
                    delta_to_ref_ps=round(delta, 3),
                    suggested_adjust_mil=round(adjust_mil, 2),
                    passed=ok,
                    layer_lengths_mm={k: round(v, 4) for k, v in layer_lens.items()},
                )
            )

        if not group_pass:
            failed_groups += 1

        group_audits.append(
            GroupTimingAudit(
                group=g.name,
                kind=g.kind,
                reference_net=ref_name,
                reference_delay_ps=round(ref_ps, 3),
                max_skew_ps=g.max_skew_ps,
                worst_delta_ps=round(worst_delta, 3),
                passed=group_pass,
                nets=net_audits,
            )
        )

    return TimingAuditReport(
        pcb_file=str(pcb_path),
        stackup_id=stackup.id,
        passed=failed_groups == 0,
        failed_groups=failed_groups,
        groups=group_audits,
    )
