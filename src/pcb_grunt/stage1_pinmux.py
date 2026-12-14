"""Stage 1: Official PinOut truth-table loader + deterministic IOMUX & VCCIO voltage-domain validator."""

from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

import openpyxl

from .ir import PinAssignment, PinDefinition, PinmuxLockReport, PinmuxViolation


def load_pinout_table(path: Path) -> list[PinDefinition]:
    """Load chip PinOut from JSON, CSV, or official Excel (.xlsx)."""
    suffix = path.suffix.lower()
    if suffix == ".json":
        raw = json.loads(path.read_text(encoding="utf-8"))
        items = raw.get("pins", raw) if isinstance(raw, dict) else raw
        return [PinDefinition.model_validate(item) for item in items]

    rows: list[dict[str, Any]] = []
    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
    elif suffix in (".xlsx", ".xlsm"):
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb.active
        header: list[str] = []
        for idx, row in enumerate(ws.iter_rows(values_only=True)):
            vals = [str(c).strip() if c is not None else "" for c in row]
            if idx == 0:
                header = vals
                continue
            if not any(vals):
                continue
            rows.append(dict(zip(header, vals)))
    else:
        raise ValueError(f"Unsupported pinout format: {path}")

    defs: list[PinDefinition] = []
    for r in rows:
        norm = {k.lower().strip(): v for k, v in r.items() if k}
        ball = str(norm.get("ball") or norm.get("pin") or norm.get("pad") or "").strip().upper()
        if not ball:
            continue
        pin_name = str(norm.get("pin_name") or norm.get("name") or norm.get("signal") or ball).strip()
        domain = str(norm.get("power_domain") or norm.get("vccio") or norm.get("domain") or "").strip().upper()
        volt_raw = str(norm.get("allowed_voltages") or norm.get("voltage") or "").strip()
        allowed_v = [v.strip().upper() for v in volt_raw.replace("/", ",").split(",") if v.strip()]
        mux_raw = str(norm.get("iomux_functions") or norm.get("iomux") or norm.get("functions") or "").strip()
        mux_list = [m.strip() for m in mux_raw.replace(";", ",").replace("/", ",").split(",") if m.strip()]
        if pin_name and pin_name not in mux_list:
            mux_list.insert(0, pin_name)
        delay_ps = float(norm.get("die_delay_ps") or norm.get("pin_delay_ps") or 0.0)
        die_mm = float(norm.get("die_length_mm") or 0.0)
        defs.append(
            PinDefinition(
                ball=ball,
                pin_name=pin_name,
                power_domain=domain,
                allowed_voltages=allowed_v,
                iomux_functions=mux_list,
                die_delay_ps=delay_ps,
                die_length_mm=die_mm,
            )
        )
    return defs


def validate_pinmux(
    chip: str,
    pin_defs: list[PinDefinition],
    assignments: list[PinAssignment],
) -> PinmuxLockReport:
    """Run deterministic Stage 1 checks: duplicate ball conflict, IOMUX validity, and VCCIO mixed-voltage detection."""
    by_ball = {p.ball.upper(): p for p in pin_defs}
    violations: list[PinmuxViolation] = []
    seen_balls: dict[str, PinAssignment] = {}
    domain_voltages: dict[str, set[str]] = defaultdict(set)
    domain_balls_by_v: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))

    for asn in assignments:
        ball = asn.ball.upper()
        if ball not in by_ball:
            violations.append(
                PinmuxViolation(
                    kind="UNKNOWN_BALL",
                    detail=f"Ball {ball} (net={asn.net}) does not exist in {chip} PinOut table.",
                    balls=[ball],
                )
            )
            continue

        if ball in seen_balls:
            prev = seen_balls[ball]
            violations.append(
                PinmuxViolation(
                    kind="BALL_CONFLICT",
                    detail=f"Ball {ball} assigned twice: '{prev.net}' ({prev.function}) vs '{asn.net}' ({asn.function}).",
                    balls=[ball],
                )
            )
            continue
        seen_balls[ball] = asn

        pdef = by_ball[ball]
        if asn.tier != "UNUSED" and pdef.iomux_functions and asn.function:
            if asn.function not in pdef.iomux_functions and asn.function != pdef.pin_name:
                violations.append(
                    PinmuxViolation(
                        kind="INVALID_IOMUX",
                        detail=f"Ball {ball} ({pdef.pin_name}) does not support function '{asn.function}'. Allowed: {pdef.iomux_functions}",
                        balls=[ball],
                    )
                )

        if asn.tier != "UNUSED" and pdef.power_domain and asn.voltage:
            v_norm = asn.voltage.strip().upper()
            if pdef.allowed_voltages and v_norm not in pdef.allowed_voltages:
                violations.append(
                    PinmuxViolation(
                        kind="VCCIO_VOLTAGE_MISMATCH",
                        detail=f"Ball {ball} in {pdef.power_domain} requests {v_norm}, allowed: {pdef.allowed_voltages}",
                        balls=[ball],
                    )
                )
            domain_voltages[pdef.power_domain].add(v_norm)
            domain_balls_by_v[pdef.power_domain][v_norm].append(f"{ball}:{asn.net}")

    # Hard check: a single VCCIO domain cannot run 1.8V and 3.3V simultaneously!
    for domain, vset in sorted(domain_voltages.items()):
        if len(vset) > 1:
            detail_parts = [f"{v}({', '.join(domain_balls_by_v[domain][v][:4])})" for v in sorted(vset)]
            involved = [item.split(":")[0] for v in vset for item in domain_balls_by_v[domain][v]]
            violations.append(
                PinmuxViolation(
                    kind="VCCIO_VOLTAGE_MISMATCH",
                    detail=f"Power domain {domain} has mixed IO voltages: {' vs '.join(detail_parts)}!",
                    balls=involved,
                )
            )

    # Hard check: same peripheral controller cannot select two different Mx mux groups simultaneously (e.g. I2C4_M0 + I2C4_M1)
    ctrl_muxes: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for asn in assignments:
        if asn.tier == "UNUSED" or not asn.function:
            continue
        fn_up = asn.function.upper()
        m_mux = re.match(
            r"^(UART\d+|I2C\d+|I3C\d+|SPI\d+|FSPI\d+|CAN\d+|ETH\d+|SDMMC\d+|SAI\d+|PDM\d+)_([A-Z0-9]+)_M(\d)$",
            fn_up,
        )
        if m_mux:
            ctrl, sig_part, mux_id = m_mux.group(1), m_mux.group(2), f"M{m_mux.group(3)}"
            # Allow multi-channel signals on different muxes only if not conflicting signal? No: in Rockchip, a controller's signal pin cannot appear on M0 & M1 simultaneously.
            ctrl_muxes[f"{ctrl}_{sig_part}"][mux_id].append(f"{asn.ball}:{asn.net}")
            ctrl_muxes[ctrl][mux_id].append(f"{asn.ball}:{asn.net}")

    reported_ctrls: set[str] = set()
    for ctrl_key, mux_map in sorted(ctrl_muxes.items()):
        if "_" in ctrl_key:
            continue  # check controller level first
        if len(mux_map) > 1 and ctrl_key not in reported_ctrls:
            reported_ctrls.add(ctrl_key)
            summary = ", ".join(f"{m}({', '.join(bs[:3])})" for m, bs in sorted(mux_map.items()))
            involved = [item.split(":")[0] for bs in mux_map.values() for item in bs]
            violations.append(
                PinmuxViolation(
                    kind="MUX_CONTROLLER_CONFLICT",
                    detail=f"Controller {ctrl_key} cannot use multiple mux groups simultaneously: {summary}",
                    balls=involved,
                )
            )

    used_balls = {b for b, a in seen_balls.items() if a.tier != "UNUSED"}
    unused_balls = sorted(b for b in by_ball if b not in used_balls)

    return PinmuxLockReport(
        chip=chip,
        ok=len([v for v in violations if v.severity == "ERROR"]) == 0,
        total_balls=len(by_ball),
        assigned_count=len(used_balls),
        unused_count=len(unused_balls),
        domain_voltages={k: sorted(v) for k, v in sorted(domain_voltages.items())},
        violations=violations,
        assignments=assignments,
        unused_balls=unused_balls,
    )
