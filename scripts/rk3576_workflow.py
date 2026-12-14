"""Read back or reproduce the fixed CleanBGA study, never a user's live board."""

from collections import Counter
from contextlib import chdir, redirect_stdout
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

from pcb_grunt.adapters.env import find_kicad_cli
from pcb_grunt.adapters.jlc_escape import BASE_SHA256, Bench
from pcb_grunt.adapters.rk3576_reference import extract
from pcb_grunt.escape_audit import audit_archive, physical_exits
from pcb_grunt.escape_order import inversions, projected_crossings
from pcb_grunt.escape_otg1 import USB
from pcb_grunt.escape_render import artwork
from pcb_grunt.stage3_escape import frame
from rk3576_clean_bga import SOURCE, build_report, hole, solve, verified_report, write_archive
from rk3576_power_quadrants import ROOT, LOCK, supplies


STAGE = ROOT.parent / "jlc/rk3576_stage3_jlc.epro2"
FINAL = ROOT / "ProPrj_RK3576_CleanBGA_2026-12-14.epro2"
PACKER = ROOT / "check_import.cjs"
RULES_HASH = "f4d7033a6d4620cd66fd17970714964cb13aad8f2c01179b3580d7543e5081e8"


def check_file(path, digest):
    if sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f"Unexpected RK3576 input revision: {path}")


def inputs(reference):
    check_file(SOURCE, "537fb919372f319c98f152878f707cc4c670b747befe8cc5ad581300798ca1ab")
    check_file(SOURCE.with_suffix(".rules.json"), RULES_HASH)
    check_file(LOCK, "18be7d28a23279ae878785a3fb82cbebe9e00df9586b88d616a6365e7c55d842")
    check_file(STAGE, BASE_SHA256)
    seed = Bench(SOURCE, expected_pairs=29)
    stage = Bench(STAGE)
    lock = json.loads(LOCK.read_bytes())
    nets = {a["ball"]: "GND" if a["group"] == "GND" else a["net"] for a in lock["assignments"]}
    if not lock["ok"] or nets != {p.ball: p.net for p in seed.pads if p.net}:
        raise ValueError("Direct R3 and the OTG1 lock do not match")
    ports = stage.ports | {net: "S" for net, _ in USB.values()}
    if ports.keys() != set(nets.values()) - supplies(seed).keys() - {"GND"}:
        raise ValueError("OTG1 signal set mismatch")
    targets = extract(reference, stage)["targets"] if reference else {}
    return seed, ports, targets


def read_back(path, seed):
    with zipfile.ZipFile(path) as archive:
        if archive.testzip():
            raise ValueError("Archive CRC failure")
    board = Bench(path, expected_pairs=29)
    if board.pads != seed.pads or board.pairs != seed.pairs:
        raise ValueError("Changed pad or pair assignment")
    rules = json.loads(path.with_suffix(".rules.json").read_bytes())
    if rules != json.loads(SOURCE.with_suffix(".rules.json").read_bytes()):
        raise ValueError("CleanBGA and Direct R3 rules differ")
    report = json.loads(path.with_suffix(".json").read_bytes())
    # Ground via ownership is not in the EDA archive. Read only these labels
    # from the companion report and recompute its geometry and connectivity.
    earth = {v["ball"]: [hole("GND", tuple(v["xy"]))] for v in report["vias"] if v["kind"] == "ground"}
    power = supplies(board)
    sites = {power[n] for n, _, _, _, d in board.geometry() if d and n in power}
    actual = build_report(seed, board, sites, earth, rules)
    if json.loads(json.dumps(actual)) != report:
        raise ValueError("CleanBGA report and copper differ; verify the companion JSON")
    return board, report


def summary(path, board, report, ports, targets):
    items = artwork(board)
    traces = [c for c in items if c.net in ports and len(c.points) > 1]
    active = {c.net: ports[c.net] for c in traces}
    exits = physical_exits(items, active)
    proof = audit_archive(board, exits)
    if proof["open_nets"] or len(exits) != report["signals"]["connected"]:
        raise ValueError(f"Signal exit mismatch: {proof['open_nets']}")
    lanes = {net: frame(ports[net], end["xy"])[1] for net, end in exits.items() if net in targets}
    ground = report["ground"]
    return dict(
        ok=True, scope="RK3576 local escape only", fabrication_approved=False, native_drc=False,
        board=str(path.absolute()), report=str(path.with_suffix(".json").absolute()),
        pads=len(board.pads), tracks=sum(len(c.points) > 1 for c in items), vias=len(report["vias"]),
        signals=report["signals"], exits_by_layer=Counter(end["layer"] for end in exits.values()),
        direct_top=proof["direct_top"], via_roles=proof["signal_via_roles"],
        projected_crossings=projected_crossings(traces),
        reference_nets=len(lanes), inversions=list(inversions(lanes, targets)) if lanes else None,
        power=report["power"], ground={k: ground[k] for k in ("connected", "total", "vias", "held")},
        via_in_pad=report["via_in_pad"], min_hole_edge_mil=report["geometry"]["min_hole_edge_gap"],
        rule_issues={k: v for k, v in report["geometry"]["below_minimum"].items() if v},
    )


def rebuild(seed, out, kicad):
    check_file(PACKER, "97d057e1a050ffdadb28732bbd5048e604709b74bf536bce81f94ce6535199e2")
    if not shutil.which("node"):
        raise RuntimeError("Node.js required for the local JLC archive packer")
    if kicad and not find_kicad_cli():
        raise RuntimeError("Set KICAD_CLI_PATH or omit --kicad")
    out.mkdir(parents=True, exist_ok=False)
    path = out / FINAL.name
    rows, sites, earth = solve(seed)
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        raw = Path(tmp) / "CleanBGA.epro2"
        write_archive(seed, rows, raw)
        subprocess.run(["node", PACKER, "--pack", raw, path, "RK3576_CleanBGA"],
                       check=True, stdout=sys.stderr, timeout=90)
    report, _ = verified_report(path, seed, rows, sites, earth)
    path.with_suffix(".json").write_text(json.dumps(report, indent=2, allow_nan=False,
                                                   ensure_ascii=False), encoding="utf-8")
    shutil.copyfile(SOURCE.with_suffix(".rules.json"), path.with_suffix(".rules.json"))
    return path


def run(args):
    ref = args.reference.absolute() if args.reference else None
    board_path = args.board.absolute() if getattr(args, "board", None) else FINAL
    with chdir(args.workspace), redirect_stdout(sys.stderr):
        seed, ports, targets = inputs(ref)
        if args.command == "rebuild":
            board_path = rebuild(seed, args.out, args.kicad)
        board, report = read_back(board_path, seed)
        result = summary(board_path, board, report, ports, targets)
        if args.command == "rebuild":
            if args.kicad:
                from rk3576_vip_view import export_views

                export_views(board_path, SOURCE, args.out / "kicad")
                result["viewer"] = str(args.out / "kicad/RK3576_layers.html")
                result["kicad"] = str(args.out / "kicad/RK3576_review.kicad_pcb")
            (args.out / "summary.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        return result
