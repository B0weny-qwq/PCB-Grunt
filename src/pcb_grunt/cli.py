"""Unified CLI entry point for pcb-grunt (compact JSON stdout for Agent Skill + human use)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer

from .adapters.env import probe_environment
from .adapters.jlc_cli import get_part_info, search_parts
from .adapters.kicad import import_reference_board, run_kicad_drc
from .chips.rk3576_importer import import_rk3576_pinout_xlsx, query_chip_pinout, render_chip_ballmap
from .ir import BgaBall, PinAssignment, TimingGroupSpec
from .fab_profiles import active_file
from .stage1_pinmux import load_pinout_table, validate_pinmux
from .stage2_fab_bom import emit_fab_rules, list_stackup_presets, load_stackup_preset
from .stage3_bga_ddr import (
    analyze_bga_pitch,
    extract_ddr_snippet_from_kicad,
    render_bga_comparison,
    solve_bga_fanout_mvp,
)
from .stage4_timing import (
    audit_true_delay_kicad,
    build_default_guardrail_notes,
    inject_pin_delays,
    stamp_notes_on_kicad,
)

app = typer.Typer(help="Local cyber-grunt PCB engineering CLI for high-density BGA SoCs (RK3566).")
pinmux_app = typer.Typer(help="Stage 1: Pinmux truth-table lookup & VCCIO voltage-domain checks.")
fab_app = typer.Typer(help="Stage 2: JLC BOM sourcing & 3313/3313A stackup/impedance rules.")
bga_app = typer.Typer(help="Stage 3: BGA fanout solver, DDR snippet cloner & visual diff.")
timing_app = typer.Typer(help="Stage 4: Pin Delay injection, canvas guardrail notes & ps true-delay audit.")

app.add_typer(pinmux_app, name="pinmux")
app.add_typer(fab_app, name="fab")
app.add_typer(bga_app, name="bga")
app.add_typer(timing_app, name="timing")


def _print_json(data: object) -> None:
    typer.echo(json.dumps(data, indent=2, ensure_ascii=False))


@app.command("doctor")
def cmd_doctor() -> None:
    """Check KiCad 10 CLI, JLCEDA Pro CLI bridge, @jlcpcb/cli, and stackup presets."""
    report = probe_environment()
    report["stackup_presets"] = list_stackup_presets()
    _print_json(report)


# ---------- Stage 1 ----------

@pinmux_app.command("import-rk3576")
def cmd_pinmux_import_rk3576(
    xlsx: Path = typer.Argument(..., help="Official RK3576_Pinout_V1.5.xlsx path"),
    out: Path = typer.Option(Path("presets/chips/rk3576/pinout_v1.5.json"), "--out", "-o"),
) -> None:
    """Import RK3576 official Excel into verified 698-ball JSON with exact 3-ring FCCSP698L coordinates."""
    res = import_rk3576_pinout_xlsx(xlsx, out)
    _print_json(res)
    if not res["ok"]:
        raise typer.Exit(code=1)


@pinmux_app.command("summary")
def cmd_pinmux_summary(
    pinout: Path = typer.Option(Path("presets/chips/rk3576/pinout_v1.5.json"), "--pinout", "-p"),
) -> None:
    """Show compact chip overview: ball counts, edge floorplan, power domains, and muxable buses."""
    db = json.loads(pinout.read_text(encoding="utf-8"))
    _print_json({
        "chip": db.get("chip"),
        "package": db.get("package"),
        "geometry_check": db.get("geometry_check"),
        "categories": db.get("summary", {}).get("categories"),
        "tiers": db.get("summary", {}).get("tiers"),
        "edge_distribution": db.get("summary", {}).get("edge_distribution"),
        "power_domains": db.get("power_domains"),
        "available_buses": sorted(db.get("interfaces_index", {}).keys()),
    })


@pinmux_app.command("query")
def cmd_pinmux_query(
    keyword: str = typer.Argument(..., help="Bus/signal/GPIO/ball keyword e.g. ETH0, UART2, EMMC, UFS, 2J2"),
    pinout: Path = typer.Option(Path("presets/chips/rk3576/pinout_v1.5.json"), "--pinout", "-p"),
    edge: Optional[str] = typer.Option(None, help="Filter by chip edge: NORTH|SOUTH|EAST|WEST|CORE"),
    mux: Optional[str] = typer.Option(None, help="Filter by IOMUX group: M0|M1|M2|M3"),
) -> None:
    """Query chip PinOut truth database by peripheral, signal, GPIO, or ball."""
    _print_json(query_chip_pinout(pinout, keyword, edge=edge, mux=mux))


@pinmux_app.command("render-ballmap")
def cmd_pinmux_render_ballmap(
    pinout: Path = typer.Option(Path("presets/chips/rk3576/pinout_v1.5.json"), "--pinout", "-p"),
    out: Path = typer.Option(Path("work/rk3576/rk3576_ballmap.png"), "--out", "-o"),
) -> None:
    """Render high-DPI Top-View functional ball map at exact physical coordinates."""
    png = render_chip_ballmap(pinout, out)
    _print_json({"ok": True, "ballmap_png": str(png)})


@pinmux_app.command("validate")
def cmd_pinmux_validate(
    chip: str = typer.Option("RK3566", help="Chip name"),
    pinout: Path = typer.Option(..., help="Official PinOut file (.json/.csv/.xlsx)"),
    assignment: Path = typer.Option(..., help="Draft pin assignments JSON"),
    out: Optional[Path] = typer.Option(None, help="Output locked pinmux JSON path"),
) -> None:
    """Validate IOMUX conflicts and VCCIO mixed-voltage domains against official PinOut table."""
    defs = load_pinout_table(pinout)
    raw_asns = json.loads(assignment.read_text(encoding="utf-8"))
    asn_items = raw_asns.get("assignments", raw_asns) if isinstance(raw_asns, dict) else raw_asns
    asns = [PinAssignment.model_validate(item) for item in asn_items]
    report = validate_pinmux(chip, defs, asns)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    _print_json({
        "ok": report.ok,
        "chip": report.chip,
        "total_balls": report.total_balls,
        "assigned_count": report.assigned_count,
        "unused_count": report.unused_count,
        "domain_voltages": report.domain_voltages,
        "violations": [v.model_dump() for v in report.violations],
        "output": str(out) if out else None,
    })
    if not report.ok:
        raise typer.Exit(code=1)


# ---------- Stage 2 ----------

@fab_app.command("stackups")
def cmd_list_stackups() -> None:
    """List available JLCPCB stackup presets."""
    _print_json({"presets": list_stackup_presets()})


@fab_app.command("ui")
def cmd_fab_ui(
    port: int = typer.Option(8765, min=0, max=65535),
    browser: bool = typer.Option(True, "--open/--no-open"),
) -> None:
    """Open the local process editor, profile library and BGA trial solver."""
    from .fab_ui import serve

    serve(port, browser)


@fab_app.command("bom-search")
def cmd_bom_search(
    query: str = typer.Argument(..., help="Search query e.g. '100nF 0402'"),
    limit: int = typer.Option(5, "--limit", "-l"),
    in_stock: bool = typer.Option(True, "--in-stock/--all-stock"),
    basic_only: bool = typer.Option(False, "--basic-only"),
    economic_only: bool = typer.Option(False, "--economic-only"),
) -> None:
    """Search live LCSC/JLCPCB parts via @jlcpcb/cli."""
    hits = search_parts(query, limit=limit, in_stock=in_stock, basic_only=basic_only, economic_only=economic_only)
    _print_json(hits)


@fab_app.command("bom-info")
def cmd_bom_info(lcsc_id: str = typer.Argument(..., help="LCSC part ID e.g. C1525")) -> None:
    """Inspect real-time stock, pricing tiers, and Basic/Extended status of an LCSC part."""
    _print_json(get_part_info(lcsc_id))


@fab_app.command("emit-rules")
def cmd_emit_rules(
    stackup: Optional[str] = typer.Option(None, help="Override active process with preset ID or JSON path"),
    target: str = typer.Option("both", help="kicad | jlceda | both"),
    out_dir: Path = typer.Option(Path("work/rules"), help="Output directory"),
) -> None:
    """Emit JLCPCB 3313/3313A impedance rules (.kicad_dru / NetClass JSON / JLCEDA invoke JS)."""
    preset = load_stackup_preset(stackup or str(active_file() or "jlc_6l_3313a"))
    _print_json(emit_fab_rules(preset, target, out_dir))


# ---------- Stage 3 ----------

@bga_app.command("import-ref")
def cmd_import_ref(
    src: Path = typer.Argument(..., help="Reference PCB file (PADS / Altium / Eagle / etc.)"),
    out: Path = typer.Option(..., "--out", "-o", help="Destination .kicad_pcb path"),
    fmt: str = typer.Option("auto", "--format", help="auto|pads|altium|eagle|cadstar|fabmaster|pcad|solidworks"),
) -> None:
    """Headlessly convert PADS/Altium reference boards to .kicad_pcb via KiCad 10 CLI."""
    res = import_reference_board(src, out, fmt=fmt)
    _print_json(res)
    if not res["ok"]:
        raise typer.Exit(code=1)


@bga_app.command("extract-ddr")
def cmd_extract_ddr(
    ref: Path = typer.Option(..., help="Reference .kicad_pcb file"),
    soc: str = typer.Option("U1", help="SoC reference designator"),
    ddr: str = typer.Option("U2", help="DDR IC reference designator"),
    out: Path = typer.Option(Path("work/ddr_snippet.json"), help="Output snippet JSON"),
) -> None:
    """Extract SoC-relative DDR tracks, vias, and placement from an official reference .kicad_pcb."""
    _print_json(extract_ddr_snippet_from_kicad(ref, soc, ddr, out))


@bga_app.command("solve")
def cmd_bga_solve(
    spec: Path = typer.Option(..., help="BGA balls JSON file"),
    stackup: Optional[str] = typer.Option(None, help="Override active process with preset ID or JSON path"),
    allow_via_in_pad: Optional[bool] = typer.Option(None, "--allow-via-in-pad/--no-via-in-pad"),
    out_dir: Path = typer.Option(Path("work/stage3"), help="Output directory"),
) -> None:
    """Analyze mixed-pitch capacity, run OR-Tools CP-SAT BGA fanout MVP, and render L1 PNG."""
    raw = json.loads(spec.read_text(encoding="utf-8"))
    chip = raw.get("chip", "RK3566")
    balls = [BgaBall.model_validate(b) for b in raw["balls"]]
    preset = load_stackup_preset(stackup or str(active_file() or "jlc_6l_3313a"))
    if allow_via_in_pad is not None:
        preset = type(preset).model_validate({**preset.model_dump(), "allow_via_in_pad": allow_via_in_pad})

    pitch_info = analyze_bga_pitch(balls, preset)
    result = solve_bga_fanout_mvp(chip, balls, preset)

    out_dir.mkdir(parents=True, exist_ok=True)
    res_json = out_dir / "fanout_result.json"
    res_json.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    png = render_bga_comparison([(f"{chip} Solver ({preset.code})", result)], out_dir / "l1_fanout.png")

    solved = result.metrics["solver_status"] in ("OPTIMAL", "FEASIBLE")
    _print_json({
        "ok": solved,
        "profile": preset.id,
        "pitch_analysis": pitch_info,
        "metrics": result.metrics,
        "result_json": str(res_json),
        "comparison_png": str(png),
    })
    if not solved:
        raise typer.Exit(1)


@bga_app.command("escape-jlc")
def cmd_escape_jlc(
    source: Path = typer.Option(Path("work/rk3576/jlc/rk3576_stage3_jlc.epro2")),
    locked: Path = typer.Option(Path("work/rk3576/rk3576_pinmux_locked.json")),
    out_dir: Optional[Path] = typer.Option(None, help="Separate directory per escape style"),
    near_bga: bool = typer.Option(False, "--near-bga", help="Open guard lanes earlier and reuse BGA returns"),
    long: bool = typer.Option(False, "--long", help="Legacy 15.5 mm grouped outlets"),
    reference: Optional[Path] = typer.Option(None, help="Read PCB5 order from RK3576_public_copy"),
    refine_from: Optional[Path] = typer.Option(None, help="Refine ordered, bundle, return or PDN (MAC widths only) exports"),
    pdn: bool = typer.Option(False, "--pdn", help="Reinforce top GND and supply leads on a verified return seed"),
    rule_template: Optional[Path] = typer.Option(None, help="Read-only JLCEDA 1oz mil JSON template for PDN or MAC"),
    render_only: bool = typer.Option(False, "--render-only", help="Redraw existing archive without solving"),
    guard_pitch: float = typer.Option(2.45, min=0.5, max=2.5, help="Maximum guard stitch spacing in mm"),
) -> None:
    """Build a separate local fanout with all vias outside U1 pads."""
    from dataclasses import asdict
    from tempfile import TemporaryDirectory

    from .adapters.jlc_escape import Bench
    from .escape_audit import audit_archive, readback, verify
    from .escape_render import render
    from .stage3_escape import GROUPED, GUARDED, SHORT, Copper, solve
    from .adapters.rk3576_reference import extract
    from .escape_order import metrics

    if sum((long, near_bga, reference is not None)) > 1:
        raise typer.BadParameter("Choose at most one of --long, --near-bga, --reference")
    if refine_from and (not reference or render_only):
        raise typer.BadParameter("--refine-from requires --reference and cannot be combined with --render-only")
    if pdn and not refine_from:
        raise typer.BadParameter("--pdn requires --refine-from and --reference")
    bench = Bench(source)
    bench.check_inputs(locked)
    layout, style = SHORT, "dogbone_ordered" if reference else "dogbone_short"
    if refine_from:
        prior = json.loads((refine_from / "audit.json").read_bytes())
        styles = {"dogbone_ordered": "dogbone_bundle", "dogbone_bundle": "dogbone_return",
                  "dogbone_return": "dogbone_smooth", "dogbone_pdn": "dogbone_mac"}
        if prior["layout"] not in styles:
            raise typer.BadParameter(f"Expected a seed from {', '.join(styles)}")
        if pdn and prior["layout"] != "dogbone_return":
            raise typer.BadParameter("--pdn needs an unchanged dogbone_return seed")
        style = "dogbone_pdn" if pdn else styles[prior["layout"]]
    elif near_bga:
        layout, style = GUARDED, "dogbone_near"
    elif long:
        layout, style = GROUPED, "dogbone"
    mac = style == "dogbone_mac"
    if rule_template and not (pdn or mac):
        raise typer.BadParameter("--rule-template requires --pdn or a PDN seed")
    if out_dir is None:
        out_dir = Path("work/rk3576/jlc_escape") / style
    filename = "rk3576_dogbone_escape.epro2"
    if render_only:
        board = Bench(out_dir / filename)
        if board.pads != bench.pads or board.pairs != bench.pairs or board.ports:
            raise ValueError("Expected an exported copy of this benchmark")
        render(board, bench, out_dir, locked)
        _print_json(dict(rendered=str(out_dir / "signals.png"), solved=False))
        return
    stack = load_stackup_preset("jlc_6l_3313a")
    ref = extract(reference, bench) if reference else {}
    targets = ref.get("targets", {})
    if refine_from:
        if out_dir.resolve() == refine_from.resolve() or (out_dir / filename).exists():
            raise typer.BadParameter("Use a new output directory to preserve earlier exports")
        seed = json.loads((refine_from / "geometry.json").read_bytes())
        if (prior["reference"]["targets"] != targets or len(targets) != 101
                or seed["stackup"] != stack.id or seed["max_pitch_mm"] != guard_pitch):
            raise ValueError("Expected a matching PCB5 reference, stackup and guard pitch")
        routes = [Copper(**dict(c, points=tuple(map(tuple, c["points"])))) for c in seed["routes"]]
        seed_board = Bench(refine_from / filename)
        verify(bench, seed_board, routes, guard_pitch, layout.edge)
        pads = [Copper(p.net, 1, (p.xy,), p.diameter, role="pad") for p in bench.pads]
        if pdn or mac:
            from .escape_rules import NATIVE_NAME, TEMPLATE, check_process, export_rules, process_snapshot
            from .escape_shields import shield_audit

            rule_template = rule_template or TEMPLATE
            if not rule_template.is_file():
                raise typer.BadParameter("Provide a JLCEDA JSON using --rule-template")
            if rule_template.resolve().parent == out_dir.resolve():
                raise typer.BadParameter("Keep the rule template outside the output directory")
            process = process_snapshot(stack, guard_pitch)
            original_routes = readback(seed_board, routes)
        if mac:
            from .escape_mac import audit_mac, refit_mac

            process["routing"] = dict(process["routing"], preserve_signal_endpoints_lengths_layers_widths=False,
                                      exception="MAC only: continuous width and local lane refit; layers and vias fixed")
            routes = refit_mac(pads, routes, stack)
        elif pdn:
            from .adapters.rk3576_reference import pdn_artwork
            from .escape_ground import clear_shield_sites, reinforce, verify_pdn
            from .escape_shields import extend

            template, names = pdn_artwork(reference)
            routes = reinforce(bench, pads, [clear_shield_sites(c) for c in routes], names)
            routes = extend(bench, pads, routes, names, guard_pitch)
        elif style == "dogbone_smooth":
            from .escape_smooth import smooth

            routes = smooth(bench, pads, routes, targets, stack)
        elif style == "dogbone_return":
            from .escape_reflow import reflow

            routes = reflow(bench, pads, routes, targets, stack)
        else:
            from .escape_bundle import optimize

            routes = optimize(bench, pads, routes, targets, guard_pitch)
    else:
        _, routes = solve(bench, stack, guard_pitch, layout=layout, targets=targets)
    out_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out_dir) as staging:
        tmp = Path(staging)
        bench.export(tmp / filename, routes, stack)
        board = Bench(tmp / filename)
        result = verify(bench, board, routes, guard_pitch, layout.edge)
        copper = readback(board, routes)
        order = metrics(bench, copper, targets)
        if style in ("dogbone_return", "dogbone_smooth", "dogbone_pdn", "dogbone_mac"):
            from .escape_audit import audit_returns
            from .escape_order import check_order
            from .escape_returns import RETURN_MM

            order["spacing"] = check_order(bench, copper, targets)
            result["return_coverage"] = audit_returns(board, copper, bench.ports, RETURN_MM)
        if pdn or mac:
            check_process(copper)
            if mac:
                result["mac"] = audit_mac(original_routes, copper, stack)
            else:
                result["pdn"] = verify_pdn(bench, pads, original_routes, copper, template, names)
            result["ddr_wrap"] = shield_audit(bench, copper, guard_pitch)
            if (order["inversions"] or any(list(pair) not in prior["order"]["crossing_nets"]
                                           for pair in order["crossing_nets"])):
                raise ValueError("Additional signal crossings after PDN or MAC refinement")
            result["template_violations"] = export_rules(rule_template, tmp, board, pads, process)
        if style == "dogbone_smooth":
            from .escape_smooth import signal_quality

            quality = signal_quality(copper)
            if quality["width_steps"] or order["projected_crossings"] > prior["order"]["projected_crossings"]:
                raise ValueError("Width step or increased projected crossings after refit")
            result["signal_quality"] = quality
        audit = dict(layout=style, scope="Local ball-to-exit only. Planes not filled. Native DRC and timing pending.",
                     pin_review="1T1/1T2/1T3, 2E6/2E7 and 1N21/1N23 differ from PCB5. Lock unchanged. Do not fabricate.",
                     original_to_dummy_pads=audit_archive(bench), grouped_to_exits=result,
                     order=order, reference=ref)
        geometry = dict(units="mm", origin="U1, Y up", stackup=stack.id, max_pitch_mm=guard_pitch,
                        routes=[asdict(c) for c in routes])
        for name, obj in (("audit", audit), ("geometry", geometry)):
            (tmp / f"{name}.json").write_text(json.dumps(obj, indent=2, allow_nan=False), encoding="utf-8")
        render(board, bench, tmp, locked)
        if pdn:
            from .escape_render import pdn_comparison

            pdn_comparison(template, seed_board, board, tmp)
        for artifact in tmp.iterdir():
            dest = out_dir / artifact.name
            if dest.resolve() in (p.resolve() for p in (source, locked, reference, rule_template) if p):
                raise ValueError("Output cannot replace an input")
            artifact.replace(dest)
    extra = {}
    if pdn or mac:
        stats = result["ddr_wrap"]
        extra = dict(experimental_rules=str(out_dir / NATIVE_NAME), template_review=str(out_dir / "rule_review.json"),
                     rails=stats["rails"], reached_within_pitch=stats["reached_within_pitch"],
                     groups=stats["by_group"]["groups"], both_within_pitch=stats["by_group"]["both_within_pitch"])
        if mac:
            extra.update(mac_widths_mm=result["mac"]["widths_mm"], review_nets=result["mac"]["review_nets"])
    _print_json(dict(archive=str(out_dir / filename), pairs=len(result["pairs"]),
                     endpoints=result["endpoints"], direct_top=result["direct_top"],
                     vias=result["via_count"], stitching=result["stitching"], scope=audit["scope"],
                     exit_mm=result["exit_distance_mm"], pin_review=audit["pin_review"],
                     matched=len(targets), inversions=order["inversions"], crossings=order["projected_crossings"], **extra))


@bga_app.command("drc")
def cmd_kicad_drc(
    pcb: Path = typer.Argument(..., help=".kicad_pcb file"),
    out: Path = typer.Option(Path("work/drc_report.json"), "--out", "-o"),
    refill_zones: bool = typer.Option(True, "--refill-zones/--no-refill-zones"),
) -> None:
    """Run headless KiCad 10 DRC and print concise violation summary."""
    res = run_kicad_drc(pcb, out, refill_zones=refill_zones)
    _print_json({
        "ok": res["violations"] == 0,
        "violations": res["violations"],
        "unconnected_items": res["unconnected_items"],
        "report_path": res["report_path"],
    })
    if res["violations"] > 0:
        raise typer.Exit(code=1)


# ---------- Stage 4 ----------

@timing_app.command("inject-delay")
def cmd_inject_delay(
    soc_delay: Path = typer.Option(..., help="SoC Pin Delay CSV"),
    ic_delay: Optional[Path] = typer.Option(None, help="DDR/eMMC IC Package Delay CSV"),
    pcb: Optional[Path] = typer.Option(None, help="Input .kicad_pcb to inject die_length"),
    out_pcb: Optional[Path] = typer.Option(None, help="Output .kicad_pcb with die_length"),
    out_jlceda_csv: Optional[Path] = typer.Option(None, help="Output JLCEDA Pro Pin Delay CSV"),
    soc_refdes: str = typer.Option("U1"),
    ic_refdes: str = typer.Option("U2"),
) -> None:
    """Inject dual-end chip internal Pin Delays into KiCad die_length and/or JLCEDA Pro CSV."""
    res = inject_pin_delays(
        soc_delay_csv=soc_delay,
        ic_delay_csv=ic_delay,
        kicad_pcb=pcb,
        out_kicad_pcb=out_pcb,
        out_jlceda_csv=out_jlceda_csv,
        soc_refdes=soc_refdes,
        ic_refdes=ic_refdes,
    )
    _print_json(res)


@timing_app.command("stamp-notes")
def cmd_stamp_notes(
    pcb: Path = typer.Option(..., help="Input .kicad_pcb"),
    out: Path = typer.Option(..., help="Output .kicad_pcb"),
    stackup: str = typer.Option("jlc_6l_3313a"),
    anchor_x: float = typer.Option(10.0),
    anchor_y: float = typer.Option(10.0),
) -> None:
    """Stamp DDR/eMMC/HS-Diff engineering guardrail reminders onto KiCad User.Comments layer."""
    preset = load_stackup_preset(stackup)
    notes = build_default_guardrail_notes(preset, anchor_x=anchor_x, anchor_y=anchor_y)
    _print_json(stamp_notes_on_kicad(pcb, out, notes))


@timing_app.command("audit")
def cmd_timing_audit(
    pcb: Path = typer.Option(..., help="Routed .kicad_pcb to verify"),
    groups: Path = typer.Option(..., help="Timing groups JSON"),
    stackup: str = typer.Option("jlc_6l_3313a", help="Stackup preset ID"),
    soc_delay: Optional[Path] = typer.Option(None, help="SoC Pin Delay CSV"),
    ic_delay: Optional[Path] = typer.Option(None, help="DDR/eMMC IC Package Delay CSV"),
    out: Optional[Path] = typer.Option(None, help="Save full JSON report"),
) -> None:
    """Run independent layer-aware ps true-delay timing audit (DDR / eMMC HS400)."""
    preset = load_stackup_preset(stackup)
    raw_groups = json.loads(groups.read_text(encoding="utf-8"))
    g_items = raw_groups.get("groups", raw_groups) if isinstance(raw_groups, dict) else raw_groups
    group_specs = [TimingGroupSpec.model_validate(g) for g in g_items]

    report = audit_true_delay_kicad(
        pcb,
        preset,
        group_specs,
        soc_delay_csv=soc_delay,
        ic_delay_csv=ic_delay,
    )
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    _print_json(report.model_dump())
    if not report.passed:
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
