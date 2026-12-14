"""Entry point for the pcb-grunt skill. Explicit paths are relative to the caller."""

import argparse
import csv
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[1]
PINOUT = ROOT / "presets/chips/rk3576/pinout_v1.5.json"
FIELDS = ("ball", "net", "function", "tier", "voltage", "group", "notes")


def pin_inputs(path, chip):
    from pcb_grunt.ir import PinAssignment

    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            headers = reader.fieldnames or []
            if len(set(headers)) != len(headers) or not set(FIELDS[:3]) <= set(headers):
                raise ValueError("Expected unique CSV headers including ball,net,function")
            rows = []
            for row in reader:
                if None in row or None in row.values():
                    raise ValueError(f"CSV column count mismatch at line {reader.line_num}")
                rows.append({k: row[k].strip() for k in FIELDS if row.get(k, "").strip()})
    elif path.suffix.lower() == ".json":
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict) and raw.get("chip", chip) != chip:
            raise ValueError("Assignment and pinout refer to different chips")
        rows = raw["assignments"] if isinstance(raw, dict) else raw
    else:
        raise ValueError("Use a JSON or CSV assignment")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a non-empty assignment list")
    result = []
    for row in rows:
        item = PinAssignment.model_validate(row)
        item.ball = item.ball.strip().upper()
        if item.tier != "UNUSED" and (not item.function.strip() or not item.net.strip()):
            raise ValueError(f"Missing net or function on {item.ball}")
        result.append(item)
    return result


def ball_spec(pins, report):
    """Add the physical pin table to the proposal without inventing pad positions."""
    from pcb_grunt.ir import BgaBall

    if not pins or not all({"x_mm", "y_mm", "diameter_mm"} <= pin.keys() for pin in pins):
        return None
    assigned = {a.ball: a for a in report.assignments if a.tier != "UNUSED"}
    balls = []
    for pin in pins:
        ball = pin["ball"].upper()
        a = assigned.get(ball)
        tier = a.tier if a else "UNUSED"
        if tier == "PDN":
            tier = {"POWER": "PDN_PWR", "GND": "PDN_GND"}.get(a.group)
            if not tier:
                raise ValueError(f"Set group to POWER or GND for PDN ball {ball}")
        b = BgaBall(ball=ball, net=a.net if a else "", tier=tier,
                    x_mm=pin["x_mm"], y_mm=pin["y_mm"], diameter_mm=pin["diameter_mm"])
        if b.diameter_mm <= 0 or not all(map(math.isfinite, (b.x_mm, b.y_mm, b.diameter_mm))):
            raise ValueError(f"Invalid geometry on {ball}")
        balls.append(b.model_dump())
    if len({(b["x_mm"], b["y_mm"]) for b in balls}) != len(balls):
        raise ValueError("Duplicate ball coordinates in pinout")
    return {"chip": report.chip, "balls": balls}


def pins(args):
    from pcb_grunt.stage1_pinmux import load_pinout_table, validate_pinmux

    pinout = args.pinout
    db = json.loads(pinout.read_bytes()) if pinout.suffix.lower() == ".json" else {}
    raw_pins = db.get("pins", []) if isinstance(db, dict) else db
    name = db.get("chip") if isinstance(db, dict) else None
    if not (name or args.chip) or (name and args.chip and name != args.chip):
        raise ValueError("Specify --chip matching the pinout")
    chip = name or args.chip
    defs = load_pinout_table(pinout)
    if not defs or len({p.ball.upper() for p in defs}) != len(defs):
        raise ValueError("Empty pinout or duplicate ball identifiers")
    for pin in defs:
        if not pin.iomux_functions:
            pin.iomux_functions = [pin.pin_name]
    assignments = pin_inputs(args.assignment, chip)
    result = validate_pinmux(chip, defs, assignments)
    domains = {p.ball.upper(): p.power_domain.strip() for p in defs}
    active = [a for a in assignments if a.tier != "UNUSED" and a.ball in domains]
    coverage = {
        "unspecified_voltage": [a.ball for a in active if domains[a.ball] and not a.voltage],
        "missing_power_domain": [a.ball for a in active if a.tier != "PDN" and not domains[a.ball]],
    }
    spec = ball_spec(raw_pins, result) if result.ok else None
    out = args.out
    out.mkdir(parents=True, exist_ok=False)
    report = out / "pinmux.json"
    report.write_text(json.dumps({**result.model_dump(), **coverage}, ensure_ascii=False, indent=2),
                      encoding="utf-8")
    summary = result.model_dump(include={"chip", "ok", "total_balls", "assigned_count",
                                         "unused_count", "violations"})
    summary.update(coverage)
    summary["report"] = str(report)
    if not result.ok:
        return summary
    by_ball = {p["ball"].upper(): p for p in raw_pins}
    csv_path = out / "pinmap.csv"
    extras = ("edge", "x_mm", "y_mm")
    with csv_path.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS + extras)
        writer.writeheader()
        for a in assignments:
            pin = by_ball.get(a.ball, {})
            writer.writerow({**a.model_dump(), **{k: pin.get(k) for k in extras}})
    summary["pinmap"] = str(csv_path)
    if spec:
        target = out / "balls.json"
        target.write_text(json.dumps(spec, indent=2, ensure_ascii=False), encoding="utf-8")
        summary["sketch_input"] = str(target)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pin = commands.add_parser("pins", help="Validate a draft and export a pin map, never a full netlist")
    pin.add_argument("--pinout", type=Path, default=PINOUT)
    pin.add_argument("--chip", help="Required when the pin table has no chip field")
    pin.add_argument("--assignment", type=Path, required=True)
    pin.add_argument("--out", type=Path, required=True)
    for name in ("review", "rebuild"):
        cmd = commands.add_parser(name, help=f"{name.capitalize()} the fixed RK3576 CleanBGA study")
        cmd.add_argument("--workspace", type=Path, default=ROOT, help="Root containing work/rk3576")
        cmd.add_argument("--reference", type=Path, help="Optional PCB5 .epro2 for exit-order audit")
        if name == "review":
            cmd.add_argument("--board", type=Path, help="CleanBGA archive with sibling reports")
        else:
            cmd.add_argument("--out", type=Path, required=True, help="New folder; never reused")
            cmd.add_argument("--kicad", action="store_true", help="Export six layers and comparison HTML")
    commands.add_parser("cli", help="Forward remaining arguments to pcb-grunt; try cli --help")
    if sys.argv[1:2] == ["cli"]:
        from pcb_grunt.cli import app

        argv = sys.argv[2:]
        if (len(argv) >= 2 and argv[0] == "pinmux" and argv[1] in ("query", "summary", "render-ballmap")
                and not any(arg.split("=")[0] in ("-p", "--pinout") for arg in argv)):
            argv += ["--pinout", str(PINOUT)]
        app(args=argv, prog_name="pcb-grunt")
        return 0
    args = parser.parse_args()
    if hasattr(args, "out"):
        args.out = args.out.absolute()
    if args.command == "pins":
        summary = pins(args)
    else:
        from rk3576_workflow import run

        summary = run(args)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    # An installed local skill points to the editable project. A portable
    # distribution instead runs the bundled sources and its own environment.
    link = ROOT / "local-project.txt"
    repo = Path(link.read_text(encoding="utf-8").strip()) if link.exists() else ROOT
    entry = repo / "scripts/pcb_workflow.py"
    interpreter = repo / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if repo != ROOT or (interpreter.is_file() and Path(sys.prefix).resolve() != (repo / ".venv").resolve()):
        if not entry.is_file():
            sys.exit(f"Missing pcb-grunt checkout: {entry}")
        exe = interpreter if interpreter.is_file() else sys.executable
        sys.exit(subprocess.call([exe, "-B", entry, *sys.argv[1:]]))
    sys.path.insert(0, str(ROOT / "src"))
    try:
        sys.exit(main())
    except (OSError, ImportError, ValueError, KeyError, RuntimeError, zipfile.BadZipFile,
            subprocess.SubprocessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
