"""KiCad 10 adapter: S-expr .kicad_pcb parser/injector, .kicad_dru/.kicad_pro emitter, and kicad-cli DRC/import."""

from __future__ import annotations

import json
import math
import re
import uuid
from pathlib import Path
from typing import Any

from ..ir import CanvasNote, StackupPreset
from .env import find_kicad_cli, run_capture


class KiCadAdapterError(RuntimeError):
    pass


def _kicad_exe() -> str:
    exe = find_kicad_cli()
    if not exe:
        raise KiCadAdapterError("kicad-cli not found. Set KICAD_CLI_PATH or install KiCad 10.")
    return str(exe)


# ---------- Minimal, KiCad 7/8/9/10-proof S-Expression Parser ----------

_TOKEN_RE = re.compile(r'\s*(?:(\()|(\))|("(?:\\.|[^"\\])*")|([^\s()]+))')


def parse_sexpr(text: str) -> list[Any]:
    """Parse a KiCad S-expression document into nested Python lists/strings."""
    stack: list[list[Any]] = [[]]
    pos = 0
    n = len(text)
    while pos < n:
        m = _TOKEN_RE.match(text, pos)
        if not m:
            break
        pos = m.end()
        lp, rp, qstr, atom = m.groups()
        if lp:
            node: list[Any] = []
            stack[-1].append(node)
            stack.append(node)
        elif rp:
            if len(stack) == 1:
                raise KiCadAdapterError("Unbalanced ')' in S-expression")
            stack.pop()
        elif qstr is not None:
            stack[-1].append(qstr[1:-1].replace(r'\"', '"').replace(r"\\", "\\"))
        elif atom is not None:
            stack[-1].append(atom)
    return stack[0][0] if stack[0] else []


def _find_child(node: list[Any], key: str) -> list[Any] | None:
    for item in node[1:]:
        if isinstance(item, list) and item and item[0] == key:
            return item
    return None


def _find_children(node: list[Any], key: str) -> list[list[Any]]:
    return [item for item in node[1:] if isinstance(item, list) and item and item[0] == key]


def _fp_refdes(fp_node: list[Any]) -> str:
    # KiCad 8/9/10: (property "Reference" "U1" ...)
    for prop in _find_children(fp_node, "property"):
        if len(prop) >= 3 and prop[1] == "Reference":
            return str(prop[2])
    # Legacy KiCad 6/7: (fp_text reference "U1" ...)
    for fpt in _find_children(fp_node, "fp_text"):
        if len(fpt) >= 3 and fpt[1] == "reference":
            return str(fpt[2])
    return ""


def parse_kicad_pcb_geometry(pcb_path: Path) -> dict[str, Any]:
    """Extract nets, footprints/pads (world coords + die_length), segments, and vias from .kicad_pcb."""
    tree = parse_sexpr(pcb_path.read_text(encoding="utf-8"))
    if not tree or tree[0] != "kicad_pcb":
        raise KiCadAdapterError(f"{pcb_path} is not a valid kicad_pcb file")

    net_id_to_name: dict[int, str] = {}
    for net_node in _find_children(tree, "net"):
        if len(net_node) >= 3:
            net_id_to_name[int(net_node[1])] = str(net_node[2])

    footprints: dict[str, dict[str, Any]] = {}
    for fp in _find_children(tree, "footprint"):
        ref = _fp_refdes(fp)
        at = _find_child(fp, "at")
        fx = float(at[1]) if at and len(at) >= 3 else 0.0
        fy = float(at[2]) if at and len(at) >= 3 else 0.0
        frot = float(at[3]) if at and len(at) >= 4 else 0.0
        rad = math.radians(-frot)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        layer_node = _find_child(fp, "layer")
        fp_layer = str(layer_node[1]) if layer_node and len(layer_node) >= 2 else "F.Cu"

        pads: list[dict[str, Any]] = []
        for pad in _find_children(fp, "pad"):
            pad_num = str(pad[1]) if len(pad) >= 2 else ""
            pat = _find_child(pad, "at")
            px = float(pat[1]) if pat and len(pat) >= 3 else 0.0
            py = float(pat[2]) if pat and len(pat) >= 3 else 0.0
            wx = fx + px * cos_a - py * sin_a
            wy = fy + px * sin_a + py * cos_a
            pnet_node = _find_child(pad, "net")
            pnet = ""
            if pnet_node and len(pnet_node) >= 3:
                pnet = str(pnet_node[2])
            elif pnet_node and len(pnet_node) == 2:
                pnet = net_id_to_name.get(int(pnet_node[1]), "")
            psize = _find_child(pad, "size")
            pw = float(psize[1]) if psize and len(psize) >= 3 else 0.25
            ph = float(psize[2]) if psize and len(psize) >= 3 else pw
            die_len_node = _find_child(pad, "die_length")
            die_length_mm = _parse_length_mm(die_len_node[1]) if die_len_node and len(die_len_node) >= 2 else 0.0
            pads.append({
                "pad": pad_num,
                "x_mm": round(wx, 5),
                "y_mm": round(wy, 5),
                "width_mm": pw,
                "height_mm": ph,
                "net": pnet,
                "die_length_mm": die_length_mm,
            })

        if ref:
            footprints[ref] = {"refdes": ref, "x_mm": fx, "y_mm": fy, "rotation": frot, "layer": fp_layer, "pads": pads}

    segments: list[dict[str, Any]] = []
    for seg in _find_children(tree, "segment"):
        start = _find_child(seg, "start")
        end = _find_child(seg, "end")
        width = _find_child(seg, "width")
        layer = _find_child(seg, "layer")
        net = _find_child(seg, "net")
        if not (start and end and layer and net):
            continue
        x1, y1 = float(start[1]), float(start[2])
        x2, y2 = float(end[1]), float(end[2])
        net_name = net_id_to_name.get(int(net[1]), str(net[1]))
        segments.append({
            "net": net_name,
            "layer": str(layer[1]),
            "x1_mm": x1,
            "y1_mm": y1,
            "x2_mm": x2,
            "y2_mm": y2,
            "width_mm": float(width[1]) if width else 0.1,
            "length_mm": math.hypot(x2 - x1, y2 - y1),
        })

    vias: list[dict[str, Any]] = []
    for via in _find_children(tree, "via"):
        at = _find_child(via, "at")
        size = _find_child(via, "size")
        drill = _find_child(via, "drill")
        layers = _find_child(via, "layers")
        net = _find_child(via, "net")
        if not (at and net):
            continue
        net_name = net_id_to_name.get(int(net[1]), str(net[1]))
        vias.append({
            "net": net_name,
            "x_mm": float(at[1]),
            "y_mm": float(at[2]),
            "pad_mm": float(size[1]) if size else 0.35,
            "drill_mm": float(drill[1]) if drill else 0.2,
            "layers": [str(x) for x in layers[1:]] if layers else ["F.Cu", "B.Cu"],
        })

    return {
        "nets": net_id_to_name,
        "footprints": footprints,
        "segments": segments,
        "vias": vias,
    }


def _parse_length_mm(raw: str) -> float:
    s = str(raw).strip().lower()
    if s.endswith("mm"):
        return float(s[:-2])
    if s.endswith("mil"):
        return float(s[:-3]) * 0.0254
    if s.endswith("in"):
        return float(s[:-2]) * 25.4
    return float(s)


# ---------- kicad-cli DRC & Importer ----------

def run_kicad_drc(pcb_path: Path, out_json: Path, *, refill_zones: bool = True) -> dict[str, Any]:
    out_json.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _kicad_exe(),
        "pcb",
        "drc",
        "--format",
        "json",
        "--units",
        "mm",
        "--all-track-errors",
        "--output",
        str(out_json),
    ]
    if refill_zones:
        cmd.append("--refill-zones")
    cmd.append(str(pcb_path))

    res = run_capture(cmd, timeout=120)
    if not out_json.is_file():
        raise KiCadAdapterError(f"kicad-cli DRC produced no JSON (rc={res.returncode}): {res.stderr.strip()}")
    data = json.loads(out_json.read_text(encoding="utf-8"))
    return {
        "returncode": res.returncode,
        "violations": len(data.get("violations", [])),
        "unconnected_items": len(data.get("unconnected_items", [])),
        "report_path": str(out_json),
        "raw": data,
    }


def import_reference_board(src_file: Path, out_pcb: Path, fmt: str = "auto") -> dict[str, Any]:
    out_pcb.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        _kicad_exe(),
        "pcb",
        "import",
        "--format",
        fmt,
        "--output",
        str(out_pcb),
        str(src_file),
    ]
    res = run_capture(cmd, timeout=180)
    return {
        "ok": res.returncode == 0 and out_pcb.is_file(),
        "returncode": res.returncode,
        "output": str(out_pcb),
        "stdout": res.stdout.strip(),
        "stderr": res.stderr.strip(),
    }


# ---------- Rule / Comment / Die-Length Emitters ----------

def emit_kicad_dru(stackup: StackupPreset, out_dru: Path, *, bga_area_name: str = "BGA_SOC_AREA") -> Path:
    dr = stackup.design_rules
    content = f"""(version 1)

# Auto-generated by pcb-grunt for {stackup.vendor} {stackup.code} ({stackup.copper_layers}L, POFV allowed={stackup.allow_via_in_pad})

(rule "Fab_Global_Min_Clearance"
  (constraint clearance (min {dr.min_clearance_mm:.6f}mm))
  (constraint track_width (min {dr.min_trace_width_mm:.6f}mm))
  (constraint hole_size (min {dr.min_via_drill_mm:.6f}mm))
  (constraint hole_to_hole (min {dr.min_hole_gap_mm:.6f}mm))
  (constraint hole_clearance (min {dr.min_hole_to_copper_mm:.6f}mm))
)

(rule "BGA_Neckdown_Region"
  (constraint track_width (min {dr.bga_neckdown_width_mm:.6f}mm))
  (constraint clearance (min {dr.bga_neckdown_clearance_mm:.6f}mm))
  (condition "A.intersectsArea('{bga_area_name}')")
)
"""
    if stackup.impedance_profiles:
        se50 = stackup.impedance_profiles["SE_50"]
        diff100 = stackup.impedance_profiles["DIFF_100_HS"]
        diff90 = stackup.impedance_profiles["DIFF_90_USB"]
        content += f"""

(rule "SE_50_Outer_Width"
  (constraint track_width (opt {se50.outer_width_mm:.4f}mm))
  (layer outer)
  (condition "A.NetClass == 'SE_50' && !A.intersectsArea('{bga_area_name}')")
)

(rule "DIFF_100_HS_Skew"
  (constraint diff_pair_gap (opt {diff100.outer_gap_mm or 0.1524:.4f}mm))
  (constraint skew (max 0.10mm))
  (condition "A.NetClass == 'DIFF_100_HS' && A.IsDifferentialPair()")
)

(rule "DIFF_90_USB_Skew"
  (constraint diff_pair_gap (opt {diff90.outer_gap_mm or 0.1270:.4f}mm))
  (constraint skew (max 0.15mm))
  (condition "A.NetClass == 'DIFF_90_USB' && A.IsDifferentialPair()")
)
"""
    out_dru.parent.mkdir(parents=True, exist_ok=True)
    out_dru.write_text(content, encoding="utf-8")
    return out_dru


def emit_kicad_netclasses_json(stackup: StackupPreset, out_json: Path) -> Path:
    dr = stackup.design_rules
    payload = {
        "stackup_code": stackup.code,
        "net_settings_classes": [
            {
                "name": "Default",
                "clearance": dr.min_clearance_mm,
                "track_width": dr.safe_trace_width_mm,
                "via_diameter": dr.recommended_via_pad_mm,
                "via_drill": dr.recommended_via_drill_mm,
            }
        ],
    }
    if stackup.impedance_profiles:
        se50 = stackup.impedance_profiles["SE_50"]
        diff90 = stackup.impedance_profiles["DIFF_90_USB"]
        diff100 = stackup.impedance_profiles["DIFF_100_HS"]
        payload["net_settings_classes"].extend([
            {
                "name": "SE_50",
                "clearance": dr.min_clearance_mm,
                "track_width": se50.outer_width_mm,
                "via_diameter": dr.recommended_via_pad_mm,
                "via_drill": dr.recommended_via_drill_mm,
            },
            {
                "name": "DIFF_90_USB",
                "clearance": dr.min_clearance_mm,
                "track_width": diff90.outer_width_mm,
                "diff_pair_width": diff90.outer_width_mm,
                "diff_pair_gap": diff90.outer_gap_mm or 0.127,
                "via_diameter": dr.recommended_via_pad_mm,
                "via_drill": dr.recommended_via_drill_mm,
            },
            {
                "name": "DIFF_100_HS",
                "clearance": dr.min_clearance_mm,
                "track_width": diff100.outer_width_mm,
                "diff_pair_width": diff100.outer_width_mm,
                "diff_pair_gap": diff100.outer_gap_mm or 0.1524,
                "via_diameter": dr.recommended_via_pad_mm,
                "via_drill": dr.recommended_via_drill_mm,
            },
        ])
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return out_json


def stamp_canvas_notes_kicad(pcb_path: Path, out_path: Path, notes: list[CanvasNote]) -> int:
    """Append User.Comments text annotations into a .kicad_pcb file cleanly."""
    raw = pcb_path.read_text(encoding="utf-8")
    last_paren = raw.rfind(")")
    if last_paren == -1:
        raise KiCadAdapterError(f"Malformed .kicad_pcb (missing closing paren): {pcb_path}")

    blocks: list[str] = []
    for note in notes:
        escaped = note.text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        uid = str(uuid.uuid4())
        canonical_layer = "Cmts.User" if note.layer == "User.Comments" else note.layer
        blocks.append(
            f'\n\t(gr_text "{escaped}"\n'
            f'\t\t(at {note.x_mm:.4f} {note.y_mm:.4f} 0)\n'
            f'\t\t(layer "{canonical_layer}")\n'
            f'\t\t(uuid "{uid}")\n'
            f'\t\t(effects (font (size {note.font_size_mm:.2f} {note.font_size_mm:.2f}) (thickness 0.15)) (justify left))\n'
            f'\t)'
        )

    updated = raw[:last_paren] + "".join(blocks) + "\n)\n"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(updated, encoding="utf-8")
    return len(blocks)


def inject_die_lengths_kicad(
    pcb_path: Path,
    out_path: Path,
    refdes: str,
    ball_to_die_length_mm: dict[str, float],
) -> dict[str, Any]:
    """Surgically inject or replace `(die_length <mm>)` on matching pads of target footprint."""
    raw = pcb_path.read_text(encoding="utf-8")
    # Locate the target footprint block by scanning balanced parens around (footprint ...)
    fp_starts = [m.start() for m in re.finditer(r"\(footprint\b", raw)]
    target_span: tuple[int, int] | None = None

    for start in fp_starts:
        end = _find_matching_paren(raw, start)
        block = raw[start:end]
        if (
            re.search(rf'\(property\s+"Reference"\s+"{re.escape(refdes)}"', block)
            or re.search(rf'\(fp_text\s+reference\s+"?{re.escape(refdes)}"?', block)
        ):
            target_span = (start, end)
            break

    if not target_span:
        raise KiCadAdapterError(f"Footprint '{refdes}' not found in {pcb_path}")

    fp_start, fp_end = target_span
    fp_block = raw[fp_start:fp_end]

    updated_count = 0
    matched_balls: list[str] = []
    # Walk each (pad "<ball>" ...) inside fp_block from back to front so offsets stay valid
    pad_matches = list(re.finditer(r'\(pad\s+"([^"]+)"', fp_block))
    new_fp = fp_block
    for m in reversed(pad_matches):
        ball = m.group(1)
        if ball not in ball_to_die_length_mm:
            continue
        val_mm = ball_to_die_length_mm[ball]
        p_start = m.start()
        p_end = _find_matching_paren(new_fp, p_start)
        pad_str = new_fp[p_start:p_end]
        die_token = f"(die_length {val_mm:.4f})"
        if re.search(r"\(die_length\s+[^)]+\)", pad_str):
            pad_str_new = re.sub(r"\(die_length\s+[^)]+\)", die_token, pad_str, count=1)
        else:
            pad_str_new = pad_str[:-1] + f" {die_token})"
        new_fp = new_fp[:p_start] + pad_str_new + new_fp[p_end:]
        updated_count += 1
        matched_balls.append(ball)

    final_text = raw[:fp_start] + new_fp + raw[fp_end:]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(final_text, encoding="utf-8")
    missing = sorted(set(ball_to_die_length_mm.keys()) - set(matched_balls))
    return {"refdes": refdes, "updated_pads": updated_count, "missing_balls": missing, "output": str(out_path)}


def _find_matching_paren(text: str, open_idx: int) -> int:
    depth = 0
    in_str = False
    escape = False
    for i in range(open_idx, len(text)):
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
    raise KiCadAdapterError(f"Unbalanced '(' starting at offset {open_idx}")
