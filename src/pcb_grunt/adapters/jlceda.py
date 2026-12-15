"""JLCEDA Pro (4.1.126+) adapter: Windows-safe CLI bridge, batch invoke JS generator, and Pin Delay CSV emitter."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from ..ir import CanvasNote, PinDelayEntry, StackupPreset, TrackSegment, ViaItem
from .env import find_lceda_cli, run_lceda_capture

MM_TO_MIL = 1000.0 / 25.4


class JlcEdaError(RuntimeError):
    pass


def _lceda_exe() -> Path:
    exe = find_lceda_cli()
    if not exe:
        raise JlcEdaError("lceda-pro executable not found. Set LCEDA_CLI_PATH or install JLCEDA Pro >= 4.1.70.")
    return exe


def run_lceda(args: list[str], timeout: int = 30) -> dict[str, Any]:
    """Run lceda-pro with captured stdout (avoids Windows GUI-subsystem empty stdout)."""
    res = run_lceda_capture(_lceda_exe(), args, timeout=timeout)
    raw = res.stdout.strip()
    if not raw:
        return {"ok": False, "returncode": res.returncode, "error": res.stderr.strip() or "Empty stdout"}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"ok": res.returncode == 0, "returncode": res.returncode, "text": raw, "stderr": res.stderr.strip()}


def doctor() -> dict[str, Any]:
    return run_lceda(["doctor"])


def list_sessions() -> dict[str, Any]:
    return run_lceda(["session", "list"])


def open_project(project_path: Path, *, headless: bool = True) -> dict[str, Any]:
    # Official cli-for-ai rule: always use forward slashes in paths
    fwd = str(project_path.resolve()).replace("\\", "/")
    args = ["open", "--path", fwd]
    if headless:
        args.extend(["--headless", "true"])
    return run_lceda(args, timeout=60)


def close_session(session_id: str, *, destroy: bool = False) -> dict[str, Any]:
    args = ["session", "close", "--session", session_id]
    if destroy:
        args.append("--destroy")
    return run_lceda(args, timeout=30)


def invoke(session_id: str, code: str, args_payload: dict[str, Any] | None = None, timeout: int = 60) -> dict[str, Any]:
    cmd = ["invoke", "--session", session_id, "--code", code]
    if args_payload is not None:
        cmd.extend(["--args", json.dumps(args_payload, ensure_ascii=False)])
    return run_lceda(cmd, timeout=timeout)


def validate_eprj3_file(file_path: Path) -> dict[str, Any]:
    fwd = str(file_path.resolve()).replace("\\", "/")
    return run_lceda(["format", "validate", fwd], timeout=30)


# ---------- Single-Shot Batch JS Generators (with Undo Command Group) ----------

def build_batch_primitives_js(
    segments: list[TrackSegment],
    vias: list[ViaItem],
    notes: list[CanvasNote],
    layer_map: dict[str, int] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build a single-shot invoke script + payload (mm -> mil) wrapped in beginCommandGroup/commitCommandGroup."""
    lmap = layer_map or {
        "F.Cu": 1,
        "B.Cu": 2,
        "In1.Cu": 3,
        "In2.Cu": 4,
        "In3.Cu": 5,
        "In4.Cu": 6,
        "Cmts.User": 12,
        "User.Comments": 12,
    }

    payload = {
        "lines": [
            {
                "net": s.net,
                "layer": lmap.get(s.layer, 1),
                "x1": round(s.x1_mm * MM_TO_MIL, 3),
                "y1": round(s.y1_mm * MM_TO_MIL, 3),
                "x2": round(s.x2_mm * MM_TO_MIL, 3),
                "y2": round(s.y2_mm * MM_TO_MIL, 3),
                "width": round(s.width_mm * MM_TO_MIL, 3),
            }
            for s in segments
        ],
        "vias": [
            {
                "net": v.net,
                "x": round(v.x_mm * MM_TO_MIL, 3),
                "y": round(v.y_mm * MM_TO_MIL, 3),
                "drill": round(v.drill_mm * MM_TO_MIL, 3),
                "pad": round(v.pad_mm * MM_TO_MIL, 3),
            }
            for v in vias
        ],
        "notes": [
            {
                "text": n.text,
                "layer": lmap.get(n.layer, 12),
                "x": round(n.x_mm * MM_TO_MIL, 3),
                "y": round(n.y_mm * MM_TO_MIL, 3),
                "size": round(n.font_size_mm * MM_TO_MIL, 2),
            }
            for n in notes
        ],
    }

    js_code = """
const { lines, vias, notes } = __CLI__.args;
await eda.pcb_Document.beginCommandGroup();
let createdLines = 0, createdVias = 0, createdNotes = 0;
try {
  for (const l of lines) {
    await eda.pcb_PrimitiveLine.create(l.net, l.layer, l.x1, l.y1, l.x2, l.y2, l.width, false);
    createdLines++;
  }
  for (const v of vias) {
    await eda.pcb_PrimitiveVia.create(v.net, v.x, v.y, v.drill, v.pad);
    createdVias++;
  }
  for (const n of notes) {
    await eda.pcb_PrimitiveString.create(n.layer, n.x, n.y, n.text, undefined, n.size);
    createdNotes++;
  }
  await eda.pcb_Document.commitCommandGroup();
  return { ok: true, createdLines, createdVias, createdNotes };
} catch (err) {
  await eda.pcb_Document.rollbackCommandGroup();
  throw err;
}
""".strip()
    return js_code, payload


def build_rules_js(
    stackup: StackupPreset,
    diff_pairs: list[tuple[str, str, str]] | None = None,
    equal_groups: dict[str, list[str]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build single-shot invoke script to create NetClasses, Differential Pairs, and Equal-Length Groups."""
    payload = {
        "stackupCode": stackup.code,
        "geometryMm": {k: v for k, v in stackup.design_rules.model_dump().items() if k.endswith("_mm")},
        "allowViaInPad": stackup.allow_via_in_pad,
        "netClasses": [
            {"name": "SE_50", "color": {"r": 0, "g": 180, "b": 255, "alpha": 1}},
            {"name": "DIFF_90_USB", "color": {"r": 255, "g": 165, "b": 0, "alpha": 1}},
            {"name": "DIFF_100_HS", "color": {"r": 220, "g": 0, "b": 220, "alpha": 1}},
        ] if stackup.impedance_profiles else [],
        "diffPairs": [{"name": n, "p": p, "n": neg} for (n, p, neg) in (diff_pairs or [])],
        "equalGroups": [{"name": k, "nets": v} for k, v in (equal_groups or {}).items()],
    }
    js_code = """
const { netClasses, diffPairs, equalGroups } = __CLI__.args;
const stackupInfo = await eda.pcb_Layer.getStackup?.() ?? null;
for (const nc of netClasses) {
  await eda.pcb_Drc.createNetClass(nc.name, [], nc.color);
}
for (const dp of diffPairs) {
  await eda.pcb_Drc.createDifferentialPair(dp.name, dp.p, dp.n);
}
for (const eg of equalGroups) {
  await eda.pcb_Drc.createEqualLengthNetGroup(eg.name, eg.nets, { r: 0, g: 220, b: 120, alpha: 1 });
}
return { ok: true, stackupInfo, createdNetClasses: netClasses.length, createdDiffPairs: diffPairs.length, createdEqualGroups: equalGroups.length };
""".strip()
    return js_code, payload


def export_pin_delay_csv(entries: list[PinDelayEntry], out_csv: Path) -> Path:
    """Export JLCEDA Pro Pin Delay Manager compatible CSV (ps + mm)."""
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["Designator", "Pin", "Net", "Delay(ps)", "Length(mm)"])
        for e in entries:
            writer.writerow([
                e.refdes,
                e.ball,
                e.net,
                f"{e.delay_ps:.3f}",
                f"{(e.length_mm if e.length_mm is not None else e.delay_ps / 6.85):.4f}",
            ])
    return out_csv
