"""Build a separate, partial USB3/PCB5 trial, or audit the repacked JLCEDA archive."""

import argparse
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

from PIL import Image, ImageDraw

from pcb_grunt.adapters.jlc_escape import Bench, MIL, _json
from pcb_grunt.adapters.rk3576_reference import extract, pdn_artwork
from pcb_grunt.escape_otg1 import USB, USB_PAIRS, reference_sites, reroute, variant
from pcb_grunt.escape_render import artwork, font, plot
from pcb_grunt.escape_rules import TEMPLATE, jlc_bga_rules
from pcb_grunt.escape_standard import PAIR_GAP, scale
from rk3576_jlc_rules import review
from rk3576_net_colors import BG, palette
from rk3576_standard_escape import LOCK, ROOT, check, render


SEED = ROOT / "jlc_escape/ProPrj_RK3576_12x18_DDR_Partial_2026-12-14.epro2"
SEED_HASH = "1fd2bf259b1a106cfb097af9ef66b4569b7d4307cc72705c37b8340b5251e5e3"


def records(seed, sites, colors, ground="keep"):
    remove, routes = reroute(seed, sites, legacy_guard=ground=="legacy")
    rows = seed.rows[:seed.start]
    ticket = max(h["ticket"] for h, _ in seed.pcb)
    copper = -1
    for i, (h, b) in enumerate(seed.pcb, seed.start):
        if h["type"] in ("LINE", "VIA"):
            copper += 1
            if copper in remove or (ground == "no-tracks" and h["type"]=="LINE" and b["netName"]=="GND"):
                continue
        if h["type"] == "PAD_NET" and (ball := json.loads(h["id"])[2]) in USB:
            if b["padNet"]:
                raise ValueError(f"Occupied seed pad: {ball}")
            rows.append(_json(h)+"||"+_json(dict(b, padNet=USB[ball][0]))+"|")
        else:
            rows.append(seed.rows[i])

    def append(kind, data, key=None):
        nonlocal ticket
        ticket += 1
        uid = _json([kind,key]) if key else hashlib.sha256(f"otg1:{ticket}:{_json(data)}".encode()).hexdigest()[:16]
        rows.append(_json(dict(type=kind, ticket=ticket, id=uid))+"||"+_json(data)+"|")

    pair_names = {net: (pair, leg == "p") for pair, legs in USB_PAIRS.items() for leg,net in legs.items()}
    for net, _ in USB.values():
        pair, positive = pair_names.get(net, (None, False))
        append("NET", dict(netType=None, specialColor=colors[net], retLine=True,
               differentialName=pair, isPositiveNet=positive, equalLengthGroupName=None), net)
    for pair in USB_PAIRS:
        append("RULE_SELECTOR", dict(ruleOrder=4, ruleKeyValue={}, copperValue={},
               innerPlaneValue={}, parent=None), ["DIFF_PAIR", pair])
    for kind, body in seed.copper_records(routes):
        # Keep the original IDs of all remaining primitives on this hash-locked seed.
        if ground != "legacy" and ticket == 12175:
            ticket += 3  # Deleted USB3 stitch / line / stitch.
        if ground == "no-tracks" and kind == "LINE" and body["netName"] == "GND":
            ticket += 1
            continue
        append(kind, body)
    return rows + seed.rows[seed.stop:]


def write_archive(seed, rows, path):
    with zipfile.ZipFile(seed.path) as src, zipfile.ZipFile(path, "x", zipfile.ZIP_DEFLATED) as dst:
        for name in src.namelist():
            if name == seed.member:
                dst.writestr(path.stem+".epru", "\n".join(rows))
            elif name == "project2.json":
                info = dict(json.loads(src.read(name)), title=path.stem,
                            description="Partial OTG1 study. Differential width errors. Not for fabrication.")
                dst.writestr(name, json.dumps(info, ensure_ascii=False, indent=2))
            else:
                dst.writestr(name, src.read(name))


def verify(saved, rows, source, lock, colors, sites, targets):
    if saved.rows != rows:
        raise ValueError("Changed EPRU records")
    for field in ("id", "ticket"):
        if len({h.get(field) for h,_ in saved.pcb}) != len(saved.pcb):
            raise ValueError(f"Duplicate {field}")
    names = {a.ball: "GND" if a.group=="GND" else a.net for a in lock.assignments}
    expected = SimpleNamespace(
        pads=[replace(p, net=names.get(p.ball,"")) for p in source.pads],
        ports=source.ports | {n: "S" for n,_ in USB.values()},
        pairs=source.pairs | USB_PAIRS)
    actual = {json.loads(h["id"])[1]: b["specialColor"] for h,b in saved.pcb if h["type"]=="NET"}
    actual.pop("", None)
    selectors = {json.loads(h["id"])[1][1] for h,b in saved.pcb if h["type"]=="RULE_SELECTOR"}
    if colors != actual or selectors != expected.pairs.keys():
        raise ValueError("Color or differential selector mismatch")
    report, ports = check(saved, expected, targets)
    items = [scale(c, 1/MIL) for c in artwork(saved)]
    holes = {(c.net,tuple(round(v,6) for v in c.points[0])) for c in items if c.drill}
    if not set(sites.items()) <= holes or report["inverted"] or report["pads_hit"]:
        raise ValueError("Reference transfer failed")
    report.update(reference_via_centres=sites, signal_count=len(expected.ports), pair_count=len(expected.pairs),
                  usb3_phy_power_unrouted=[n for n in report["missing_power"] if "USB3_OTG1" in n])
    for pair, legs in USB_PAIRS.items():
        groups = [[c for c in items if c.net==net and c.role!="pad"] for net in legs.values()]
        if any(not group or {c.layer for c in group} != {1} for group in groups):
            raise ValueError(f"Not a complete top pair: {pair}")
        gap = min(a.shape.distance(b.shape)-(a.width+b.width)/2 for a in groups[0] for b in groups[1])
        pad_gap = min(a.shape.distance(b.shape)-(a.width+b.width)/2 for group in groups for a in group
                      for b in items if b.role=="pad" and a.net!=b.net)
        lengths = [sum(c.shape.length for c in group) for group in groups]
        ends = [min((p for c in group for p in c.points), key=lambda pt: pt[1]) for group in groups]
        if abs(ends[0][1]-ends[1][1]) > 1e-5 or abs(lengths[0]-lengths[1]) > 10:
            raise ValueError(f"Staggered or mismatched USB exits: {pair}")
        if gap < PAIR_GAP-1e-5 or not set(legs.values()) <= ports.keys():
            raise ValueError(f"USB clearance or port failure: {pair}")
        stats = report["paired"][pair]
        stats.update(min_track_gap=round(gap,5), min_pad_gap=round(pad_gap,5),
                     lengths_p_n=[round(x,5) for x in lengths], width=round(groups[0][0].width,5))
        stats.update(ends_p_n=[[round(v,5) for v in pt] for pt in ends])
    config, _ = jlc_bga_rules(saved, json.loads(TEMPLATE.read_bytes()))
    report["geometry"] = review(saved, config)
    bad = report["geometry"]["below_minimum"]
    if any(count for name,count in bad.items() if name != "pair_width"):
        raise ValueError(bad)
    return report, ports


def closeups(saved, example, nets, colors, out):
    items = artwork(saved)
    ref_colors = {nets[p.ball]:colors[p.net] for p in saved.pads if p.net and nets[p.ball]}
    def panel(copper, box, palette_, layer=1, width=1100):
        return plot(copper, layer, tuple(v*MIL for v in box), width=width, colors=palette_,
                    color_pads=True, background=BG, labels=False)

    box = (267, 13, 400, 103)
    img = panel(items, box, colors)
    draw = ImageDraw.Draw(img)
    px = img.width/(box[2]-box[0])
    for ball in ("M28", "M29", "N28", "N29"):
        name = USB[ball][0]
        x,y = min((p for c in items if c.net == name for p in c.points), key=lambda p:p[1])
        draw.text(((x/MIL-box[0])*px, (box[3]-y/MIL+6)*px), name[-3:-1]+("+" if ball.endswith("8") else "-"),
                  font=font(26), fill=colors[name], anchor="mm")
        pad = next(p for p in saved.pads if p.ball == ball)
        draw.text(((pad.xy[0]/MIL-box[0])*px, (box[3]-pad.xy[1]/MIL)*px), ball,
                  font=font(24), fill=BG, anchor="mm")
    draw.text((18,15), "USB 3.0   /   OTG1    |    TOP    |    4.08 mil", font=font(24), fill="white")
    if any(c.net=="GND" and c.drill and abs(c.points[0][0]/MIL-357.4)<1e-5 for c in items):
        draw.text(((357.4-box[0])*px,(box[3]-16)*px), "GND", font=font(22), fill=colors["GND"], anchor="mm")
    img.save(out/"usb3.png")
    panel(items, (-128,-375,70,-167), colors).save(out/"usb2.png")
    for filename, box in [("usb3_compare", (265,17,398,117)), ("ddr_compare", (-394,274,-208,405))]:
        left = panel(example, box, ref_colors, width=780)
        right = panel(items, box, colors, width=780)
        sheet = Image.new("RGB", (1596, left.height+75), "#152329")
        d = ImageDraw.Draw(sheet)
        for x, im, title in [(12,left,"PCB5   /   U38"),(804,right,"OTG1   /   U1")]:
            d.text((x+10,15), title+"    |    TOP", fill="white", font=font(26))
            sheet.paste(im, (x,60))
        sheet.save(out/(filename+".png"))
    panel(items, (-394,274,-208,405), colors, layer=2).save(out/"ddr_bottom.png")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--verify", type=Path)
    parser.add_argument("--ground", choices=("keep","no-tracks","legacy"), default="keep",
                        help="Keep other ground routing, omit all GND lines for review, or reproduce the old USB guard")
    args = parser.parse_args()
    source = Bench(ROOT/"jlc/rk3576_stage3_jlc.epro2")
    source.check_inputs(LOCK)
    if hashlib.sha256(SEED.read_bytes()).hexdigest() != SEED_HASH:
        raise ValueError("Expected the reviewed standard DDR partial archive")
    seed = Bench(SEED)
    if seed.pads != source.pads or seed.pairs != source.pairs:
        raise ValueError("Unexpected seed ball map")
    example, names = pdn_artwork(args.reference)
    targets = extract(args.reference, source)["targets"]
    sites = reference_sites(seed, example, names)
    lock = variant(source, LOCK, names)
    out = args.out
    derived = out/"pinmux_otg1_trial.json"
    path = args.verify or out/"RK3576_USB3_Partial.epro2"
    if not args.verify:
        out.mkdir(parents=True, exist_ok=False)
        derived.write_text(lock.model_dump_json(indent=2), encoding="utf-8")
    if json.loads(derived.read_bytes()) != lock.model_dump(mode="json"):
        raise ValueError("Derived pinmux differs")
    colors, _ = palette(derived)
    rows = records(seed, sites, colors, args.ground)
    if not args.verify:
        write_archive(seed, rows, path)
    with zipfile.ZipFile(path) as z:
        if z.testzip():
            raise ValueError("Failed CRC")
    saved = Bench(path, expected_pairs=len(source.pairs)+len(USB_PAIRS))
    report, ports = verify(saved, rows, source, lock, colors, sites, targets)
    print(len(rows), "records checked;", len(ports), "signals;", report["via_count"])
    print(report["paired"], report["geometry"]["below_minimum"])
    print(report["ground"], report["projected_crossings_on_reference_subset"])
    if not args.verify:
        (out/"coverage_mil.json").write_text(json.dumps(report,indent=2,allow_nan=False), encoding="utf-8")
        closeups(saved, example, names, colors, out)
        inline = {n: n[-5:-1]+("+" if n.endswith("P") else "-") for n,_ in USB.values() if n.startswith("USB3")}
        render(saved, ports, colors, example, names, out, total=report["signal_count"], inline=inline)
    elif json.loads((out/"coverage_mil.json").read_bytes()) != json.loads(json.dumps(report)):
        raise ValueError("Changed readback results")


if __name__ == "__main__":
    main()
