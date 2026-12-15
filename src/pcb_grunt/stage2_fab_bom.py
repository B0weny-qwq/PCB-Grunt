"""Stage 2: JLCPCB 3313/3313A stackup presets, BOM sourcing via @jlcpcb/cli, and EDA rule emission."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .adapters.jlc_cli import search_parts
from .adapters.jlceda import build_rules_js
from .adapters.kicad import emit_kicad_dru, emit_kicad_netclasses_json
from .ir import StackupPreset


def presets_root() -> Path:
    # Support editable install from repo root
    here = Path(__file__).resolve()
    for parent in (here.parents[2], Path.cwd()):
        cand = parent / "presets"
        if cand.is_dir():
            return cand
    raise FileNotFoundError("Cannot locate presets/ directory")


def list_stackup_presets() -> list[str]:
    sdir = presets_root() / "stackups"
    return sorted(p.stem for p in sdir.glob("*.json"))


def load_stackup_preset(stackup_id: str) -> StackupPreset:
    p = Path(stackup_id)
    if p.is_file():
        return StackupPreset.model_validate_json(p.read_text(encoding="utf-8"))
    cand = presets_root() / "stackups" / f"{stackup_id}.json"
    if not cand.is_file():
        raise FileNotFoundError(f"Unknown stackup preset '{stackup_id}'. Available: {list_stackup_presets()}")
    return StackupPreset.model_validate_json(cand.read_text(encoding="utf-8"))


def emit_fab_rules(stackup: StackupPreset, target: str, out_dir: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    artifacts: dict[str, str] = {}

    if target in ("kicad", "both"):
        dru = emit_kicad_dru(stackup, out_dir / f"{stackup.id}.kicad_dru")
        nc = emit_kicad_netclasses_json(stackup, out_dir / f"{stackup.id}_netclasses.json")
        artifacts["kicad_dru"] = str(dru)
        artifacts["kicad_netclasses"] = str(nc)

    if target in ("jlceda", "both"):
        js_code, payload = build_rules_js(stackup)
        js_path = out_dir / f"{stackup.id}_jlceda_rules.js"
        payload_path = out_dir / f"{stackup.id}_jlceda_rules_args.json"
        js_path.write_text(js_code, encoding="utf-8")
        payload_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        artifacts["jlceda_rules_js"] = str(js_path)
        artifacts["jlceda_rules_args"] = str(payload_path)

    delay_table = {
        layer.name: {
            "role": layer.role,
            "prop_delay_ps_per_mm": layer.prop_delay_ps_per_mm,
            "er_eff": layer.er_eff,
        }
        for layer in stackup.layers
    }
    return {
        "ok": True,
        "stackup": stackup.code,
        "pofv_free": stackup.pofv_free,
        "allow_via_in_pad": stackup.allow_via_in_pad,
        "layer_delays_ps_per_mm": delay_table,
        "artifacts": artifacts,
    }


def source_common_bom(queries: list[dict[str, Any]], out_json: Path | None = None) -> dict[str, Any]:
    """Query live JLCPCB/LCSC catalog via @jlcpcb/cli for a list of BOM requirements."""
    results: list[dict[str, Any]] = []
    for req in queries:
        q = req["query"]
        basic_only = bool(req.get("basic_only", True))
        economic_only = bool(req.get("economic_only", False))
        limit = int(req.get("limit", 3))
        hits = search_parts(q, limit=limit, in_stock=True, basic_only=basic_only, economic_only=economic_only)
        # Fallback to extended in-stock if basic returned empty
        used_fallback = False
        if basic_only and isinstance(hits, list) and len(hits) == 0:
            hits = search_parts(q, limit=limit, in_stock=True, basic_only=False, economic_only=economic_only)
            used_fallback = True
        results.append({
            "role": req.get("role", q),
            "query": q,
            "basic_fallback_used": used_fallback,
            "candidates": hits[:limit] if isinstance(hits, list) else hits,
        })

    summary = {"ok": True, "count": len(results), "items": results}
    if out_json:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary
