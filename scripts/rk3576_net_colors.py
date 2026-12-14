"""Apply display-only network colors to a new RK3576 short-escape archive."""

import argparse
from collections import Counter
import json
from pathlib import Path
import zipfile

from PIL import Image, ImageDraw

from pcb_grunt.adapters.jlc_escape import Bench
from pcb_grunt.escape_render import artwork, font, plot, plot_radius, power_groups, signal_labels


PALETTE = {
    "GND": ("GND", "#a1a6ae"),
    "LPDDR4X": ("LPDDR4X", "#419aff"),
    "UFS_2.0": ("UFS", "#ff55ad"),
    "ETH0_YT8531": ("MAC 0", "#72e543"),
    "ETH1_YT8531": ("MAC 1", "#ff9833"),
    "MIPI_CSI_CAM0": ("CSI 1", "#ffdf36"),
    "MIPI_CSI_CAM1": ("CSI 3", "#b488ff"),
    "HDMI_2.1": ("HDMI", "#1edeea"),
    "USB2": ("USB 2.0", "#ff765e"),
    "SD_CARD_SDMMC0": ("SDMMC", "#40e7ac"),
    "AP6275S_WIFI_BLE": ("Wi-Fi / BT", "#e87eff"),
    "SYS_PMIC_BOOT": ("SYS / PMIC", "#e2edf7"),
    "USB3_OTG1": ("USB 3.0", "#16ffd2"),
}
BG = "#091419"
MAC_TOP = (-3.96, 7.03, 2.36, 9.65)
MAC_BOTTOM = (-4.22, 4.71, 3.62, 9.65)


def palette(locked):
    power = power_groups(locked)
    colors = {n: p["color"] for n, p in power.items()}
    labels = {n: p["label"] for n, p in power.items()}
    for a in json.loads(locked.read_bytes())["assignments"]:
        group = a["group"]
        if group == "POWER":
            continue
        net = "GND" if group == "GND" else a["net"]
        if group == "SYS_PMIC_BOOT" and net.startswith("USB2_"):
            group = "USB2"
        labels[net], colors[net] = PALETTE[group]
    return colors, labels


def copy_archive(board, dest, colors, *, partial=False):
    routed = {n for n, *_ in board.geometry()}
    if board.ports or not routed <= colors.keys() or (not partial and routed != colors.keys()):
        raise ValueError("Expected the complete RK3576 short escape matching the lock")
    rows = board.rows.copy()
    changed = set()
    for i, (header, body) in enumerate(board.pcb, board.start):
        if header["type"] != "NET":
            continue
        _, net = json.loads(header["id"])
        if not net:
            continue
        changed.add(net)
        prefix, _ = rows[i].split("||", 1)
        record = dict(body, specialColor=colors[net])
        rows[i] = prefix + "||" + json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "|"
    if changed != colors.keys():
        raise ValueError("Incomplete NET records")
    with zipfile.ZipFile(board.path) as src, zipfile.ZipFile(dest, "x", zipfile.ZIP_DEFLATED) as dst:
        for name in src.namelist():
            if name == board.member:
                dst.writestr(dest.stem + ".epru", "\n".join(rows))
            elif name == "project2.json":
                info = json.loads(src.read(name))
                info["title"] = dest.stem
                dst.writestr(name, json.dumps(info, ensure_ascii=False, indent=2))
            else:
                dst.writestr(name, src.read(name))


def check_archive(board, dest, colors):
    with zipfile.ZipFile(dest) as z:
        if z.testzip() is not None:
            raise ValueError("Invalid archive checksum")
    saved = Bench(dest)
    if board.start != saved.start or board.stop != saved.stop:
        raise ValueError("PCB boundaries changed")
    for i, (old, new) in enumerate(zip(board.rows, saved.rows, strict=True)):
        if board.start <= i < board.stop:
            h, b = board.pcb[i - board.start]
            if h["type"] == "NET":
                name = json.loads(h["id"])[1]
                if name and saved.pcb[i - board.start] == (h, dict(b, specialColor=colors[name])):
                    continue
                if name:
                    raise ValueError(f"Unexpected net record for {name}")
        if old != new:
            raise ValueError(f"Unexpected change to record {i}")
    return saved


def previews(board, ports, colors, labels, out):
    items = sorted(artwork(board), key=lambda c: {2: 0, 16: 1, 1: 2, 0: 3}[c.layer])
    r = plot_radius(items)
    options = dict(colors=colors, color_pads=True, background=BG, labels=False)
    panel = plot(items, None, (-r, -r, r, r), width=2800, **options)
    panel.save(out / "all.png")
    signal_labels(panel, items, ports, out / "signals.png", radius=r, net_colors=colors)
    plot(items, 1, MAC_TOP, width=1520, **options).save(out / "mac_top.png")
    plot(items, 2, MAC_BOTTOM, width=1886, **options).save(out / "mac_bottom.png")
    counts = Counter(labels.values())
    domains = list(dict.fromkeys((labels[n], colors[n]) for n in colors if n not in ports and n != "GND"))
    sheet = Image.new("RGB", (3510, 2800), "#101f26")
    sheet.paste(panel)
    d = ImageDraw.Draw(sheet)
    d.text((2860, 93), "RK3576", font=font(76), fill="white")
    for start, heading, swatches in [(290, "NET GROUPS", PALETTE.values()), (1480, "POWER", domains)]:
        d.text((2860, start), heading, font=font(33), fill="#b4c7d0", anchor="lm")
        d.text((3450, start), "NETS", font=font(32), fill="#b4c7d0", anchor="rm")
        for i, (label, color) in enumerate(s for s in swatches if counts[s[0]]):
            y = start + 87 + i*89
            d.rounded_rectangle((2860, y-11, 2930, y+11), radius=11, fill=color)
            d.text((2960, y), label, fill=color, font=font(33), anchor="lm")
            d.text((3450, y), str(counts[label]), fill="white", font=font(36), anchor="rm")
    d.text((2860, 2650), "UNASSIGNED PADS", fill="#fa302a", font=font(33))
    sheet.save(out / "net_groups.png")
    sheet.resize((1755, 1400), Image.Resampling.LANCZOS).save(out / "preview.png")


def compare_mac(before, after, colors, out):
    if before.pads != after.pads or before.ports or after.ports:
        raise ValueError("Expected matching RK3576 short escapes")
    panels = []
    for board in (before, after):
        items = artwork(board)
        panels.append([plot(items, layer, box, width=1120, colors=colors, color_pads=True,
                            background=BG, labels=False)
                       for layer, box in enumerate((MAC_TOP, MAC_BOTTOM), 1)])
    sheet = Image.new("RGB", (2276, sum(img.height for img in panels[0]) + 152), "#14252d")
    d = ImageDraw.Draw(sheet)
    for i, (column, version) in enumerate(zip(panels, ("BEFORE", "AFTER"))):
        x, y = 12 + i*1132, 0
        for img, layer in zip(column, ("TOP", "BOTTOM")):
            d.text((x + 10, y + 32), f"{layer}   /   {version}", anchor="lm", font=font(28), fill="white")
            sheet.paste(img, (x, y + 64))
            y += img.height + 76
    sheet.save(out / "mac_compare.png")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("dest", type=Path)
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--compare-mac", type=Path, help="Previous short escape for the MAC comparison")
    parser.add_argument("--locked", type=Path, default=Path("work/rk3576/rk3576_pinmux_locked.json"))
    parser.add_argument("--baseline", type=Path, default=Path("work/rk3576/jlc/rk3576_stage3_jlc.epro2"))
    args = parser.parse_args()
    board, baseline = Bench(args.source), Bench(args.baseline)
    baseline.check_inputs(args.locked)
    if board.pads != baseline.pads or board.pairs != baseline.pairs:
        raise ValueError("Unexpected pads or pair mapping")
    colors, labels = palette(args.locked)
    if not args.check_only:
        if args.dest.parent.resolve() == args.source.parent.resolve() or any(
                args.dest.parent.glob("*.png")):
            raise ValueError("Use a separate output directory without existing previews")
        args.dest.parent.mkdir(parents=True, exist_ok=True)
        copy_archive(board, args.dest, colors)
    saved = check_archive(board, args.dest, colors)
    if not args.check_only:
        previews(saved, baseline.ports, colors, labels, args.dest.parent)
        if args.compare_mac:
            compare_mac(Bench(args.compare_mac), saved, colors, args.dest.parent)
    print(args.dest, len(colors), "colored nets;", len(board.rows), "records checked")


if __name__ == "__main__":
    main()
