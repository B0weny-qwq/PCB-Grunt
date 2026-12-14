"""Layer plots drawn from the exported JLCEDA primitives. Green is canvas, not copper."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path

import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont

from .stage2_fab_bom import presets_root
from .escape_audit import physical_exits
from .stage3_escape import Copper, frame

LAYERS = {1: "#fa302a", 2: "#4180ff", 16: "#fb9c32"}
PDN_COLORS = {
    "GND": "#c3d2d1", "0.6V": "#00e8fa", "0.75V": "#ffca36", "0.85V": "#bc90ff",
    "1.1V": "#ffa26b", "1.2V": "#82aaff", "1.8V": "#9cf55d", "3.3V": "#ff7bd7",
    "DDRPHY_DVDD": "#63baff", "DDRPHY_PLL_DVDD": "#ede0b5",
    "LOGIC_MEM_DVDD": "#ff9744", "MIPI_DCPHY_AVDD": "#a4f1d5", "MIPI_DCPHY_VREG": "#f6a5ab",
}


def power_groups(locked):
    """Visual classification only. Never merge nets with the same nominal voltage."""
    pinout = presets_root() / "chips/rk3576/pinout_v1.5.json"
    pins = {p["ball"]: p for p in json.loads(pinout.read_bytes())["pins"]}
    groups = {}
    for a in json.loads(locked.read_bytes())["assignments"]:
        if a["group"] != "POWER":
            continue
        net = a["net"]
        allowed = pins[a["ball"]]["allowed_voltages"]
        name = re.sub(r"_\d+$", "", net)
        nominal = re.search(r"(\d)V(\d+)$", name)
        if a["voltage"]:
            label, source = a["voltage"], "locked"
        elif len(allowed) == 1:
            label, source = allowed[0], "pinout"
        elif nominal:
            label, source = ".".join(nominal.groups()) + "V", "net_name"
        else:
            label, source = name, "domain_only"
        groups[net] = dict(ball=a["ball"], label=label, source=source, color=PDN_COLORS[label])
    return groups


def font(size):
    try:
        return ImageFont.truetype("arialbd.ttf", size)
    except OSError:
        return ImageFont.load_default(size=size)


def _strokes(items):
    """Rejoin contiguous exported LINEs, preserving actual changes of width and layer."""
    previous = None
    for c in items:
        if previous is not None:
            if (len(previous.points) > 1 and len(c.points) > 1 and
                    (previous.net, previous.layer, previous.width, previous.points[-1]) ==
                    (c.net, c.layer, c.width, c.points[0])):
                previous = replace(previous, points=previous.points + c.points[1:])
                continue
            yield previous
        previous = c
    if previous is not None:
        yield previous


def plot(items, layer, box, width=1600, rotate=False, labels=True, *, colors=None, background="#006841",
         via_labels=None, color_pads=False):
    from matplotlib.backends.backend_agg import RendererAgg
    from matplotlib.path import Path as Stroke
    from matplotlib.transforms import Affine2D

    left, bottom, right, top = box
    scale = width * 2 / (right - left)
    height = round((top - bottom) * scale / 2)
    # At 72 dpi the vector stroke width equals the pixel width. Keep fractional
    # coordinates through rasterization; no extra integer discs at vertices.
    canvas = RendererAgg(2 * width, 2 * height, 72)
    np.asarray(canvas.buffer_rgba())[:] = ImageColor.getcolor(background, "RGBA")
    gc = canvas.new_gc()
    gc.set_snap(False)
    gc.set_capstyle("round")
    gc.set_joinstyle("round")
    flip_y = Affine2D().scale(1, -1).translate(0, 2 * height)
    holes = []
    pads = []
    texts = {}
    colors = {"GND": PDN_COLORS["GND"], **(colors or {})}

    def xy(p):
        x, y = p
        if rotate:
            x, y = -x, -y
        return (x - left) * scale, (top - y) * scale

    def disc(center, diameter, color):
        x, y = center
        r = diameter * scale / 2
        draw.ellipse((x-r, y-r, x+r, y+r), fill=color)

    for c in _strokes(items):
        if layer is not None and c.layer not in (0, layer):
            continue
        pts = [xy(p) for p in c.points]
        if c.drill:
            holes.append((pts[0], c))
            continue
        if len(pts) == 1:
            pads.append((pts[0], c))
            continue
        gc.set_foreground(colors.get(c.net, LAYERS[c.layer]))
        gc.set_linewidth(scale * c.width)
        canvas.draw_path(gc, Stroke(pts), flip_y)
        if not labels:
            continue
        for (x, y), (u, v) in zip(pts, pts[1:]):
            if abs(y - v) > 1 or not 0 <= y < 2 * height:
                continue
            x, u = max(0, min(x, u)), min(2 * width, max(x, u))
            label = c.net.replace("LP4X_", "").replace("MIPI_DPHY_", "")
            size = round(c.width * scale * 0.80)
            if size < 14 or not label:
                continue
            key = (label, y) if label == "GND" else label
            if u - x > max(texts.get(key, (0,))[0], size * (0.68 * len(label) + 1)):
                texts[key] = (u-x, (x+u)//2, y, size, label)

    img = Image.frombuffer("RGBA", (2 * width, 2 * height), canvas.buffer_rgba()).convert("RGB")
    del canvas
    draw = ImageDraw.Draw(img)
    for span, x, y, size, label in texts.values():
        if label == "GND" and span > scale * 1.5:
            x += round(0.48 * scale)
        if any(abs(x - a) < (size * len(label) * 0.31 + scale * 0.15) and
               abs(y - b) < scale * 0.18 for (a, b), _ in holes):
            continue
        draw.text((x, y), label, fill="#263431" if label == "GND" else "white",
                  font=font(size), anchor="mm")
    for p, c in pads:
        disc(p, c.width, colors.get(c.net, LAYERS[c.layer]) if color_pads else LAYERS[c.layer])
    for p, c in holes:
        disc(p, c.width, colors.get(c.net, "#ffc975"))
        disc(p, c.drill, "#272920")
        if via_labels and c.points[0] in via_labels:
            draw.text(p, via_labels[c.points[0]], anchor="mm", fill="white", font=font(round(scale * 0.079)))
        elif labels and c.net == "GND" and scale > 260:
            draw.text(p, "G", anchor="mm", fill="#f8d788", font=font(round(scale * 0.083)))
    return img.resize((width, height), Image.Resampling.LANCZOS)


def artwork(board):
    pads = [Copper(p.net, 1, (p.xy,), p.diameter, role="pad") for p in board.pads]
    return [*pads, *(Copper(*record) for record in board.geometry())]


def label_positions(positions, pitch, limit):
    """Pool colliding labels in order and center each pool over the actual exits."""
    blocks = []
    for i, pos in enumerate(positions):
        blocks.append((pos - i*pitch, 1))
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            b, n = blocks.pop()
            a, m = blocks.pop()
            blocks.append(((a*m + b*n)/(m+n), m+n))
    room = limit - len(positions)*pitch
    if room < pitch:
        raise ValueError("Insufficient room for exit labels")
    offsets = [min(room, max(pitch, x)) for x, n in blocks for _ in range(n)]
    return [round(offset + i*pitch) for i, offset in enumerate(offsets)]


def signal_exits(items, ports, size, layer=None, *, radius=16, gaps=None):
    """Read each individual endpoint from the exported copper."""
    rows = {s: [] for s in "WENS"}
    scale = size / (2*radius)
    for net, exit_ in physical_exits(items, ports).items():
        if layer is not None and exit_["layer"] != layer:
            continue
        side = ports[net]
        u, v = frame(side, exit_["xy"])
        pos = (radius + v if side in "NS" else radius - v) * scale
        rows[side].append((size - 1 - pos if side == "S" else pos, exit_["layer"], net))
        if gaps is not None:
            gaps[net] = round((radius-u)*scale)
    return rows


def signal_labels(image, items, ports, out, layer=None, *, radius=16, net_colors=None, inline_south=()):
    size, margin = image.width, 560
    gaps = {}
    rows = signal_exits(items, ports, size, layer, radius=radius, gaps=gaps)
    bg = "#0c211f"
    ink = {1: "#ff7971", 2: "#79b4ff", 16: "#ffbb59"}
    width = size + 2*margin
    sheet = Image.new("RGB", (width, width), bg)
    sheet.paste(image, (margin, margin))
    text = font(25)
    for side, entries in rows.items():
        # A short south-facing exit on the east edge would drag a leader across other buses.
        row = sorted(entry for entry in entries if entry[2] not in inline_south)
        for pos, lid, name in entries:
            if name in inline_south:
                if side != "S":
                    raise ValueError("Only south-facing inline labels are supported")
                color = net_colors[name] if net_colors else ink[lid]
                label = inline_south[name]
                tag = Image.new("RGBA", (round(text.getlength(label))+8, 32))
                ImageDraw.Draw(tag).text((2,16), label, font=text, fill=color, anchor="lm")
                tag = tag.transpose(Image.Transpose.ROTATE_270)
                sheet.paste(tag, (margin+size-1-round(pos)-16, margin+size-gaps[name]+16), tag)
        labels = label_positions([p for p, _, _ in row], 32, size)
        west = side == "W"
        # Overlay only the leaders and text, all the way to the copper endpoints.
        gap = max((gaps[n] for _, _, n in row), default=0)
        strip = Image.new("RGBA", (margin+gap+1, size))
        d = ImageDraw.Draw(strip)
        origin = strip.width-1 if west else 0
        sign = -1 if west else 1
        for (pos, lid, name), y in zip(row, labels):
            x = origin + sign*(gap+120)
            color = net_colors[name] if net_colors else ink[lid]
            start = origin + sign*(gap-gaps[name])
            d.line([(start, round(pos)), (origin+sign*(gap+12), round(pos)), (x, y), (x+sign*18, y)],
                   fill=color, width=3)
            d.text((x+sign*30, y), name, font=text, fill=color, anchor="rm" if west else "lm")
        if side in "NS":
            strip = strip.transpose(Image.Transpose.ROTATE_90 if side == "N" else Image.Transpose.ROTATE_270)
            offset = (margin, 0 if side == "N" else margin+size-gap)
        else:
            offset = (0 if west else margin+size-gap, margin)
        sheet.paste(strip, offset, strip)
    d = ImageDraw.Draw(sheet)
    d.text((62, 80), "RK3576", font=font(78), fill="white")
    d.text((66, 195), f"{sum(map(len, rows.values()))} SIGNALS", font=font(40), fill="#bad1cd")
    for i, (lid, title) in enumerate(((1, "TOP"), (2, "BOTTOM"), (16, "INNER"))):
        count = sum(l == lid for row in rows.values() for _, l, _ in row)
        if count:
            d.text((66, 300 + i*60), f"{title}   {count}", font=font(38),
                   fill="#bad1cd" if net_colors else ink[lid])
    for s, title, x, y, anchor in [
        ("N", "ETH0   /   ETH1   /   SDIO   /   BT", margin+20, 110, "lm"),
        ("W", "LPDDR4X", 62, width-288, "lm"),
        ("E", "MIPI CSI   /   PMIC   /   UART", width-65, 110, "rm"),
        ("S", "UFS   /   USB   /   HDMI", width-65, width-288, "rm"),
    ]:
        d.text((x, y), f"{s}   {len(rows[s])}    |    {title}", fill="#d0e5df", font=font(40), anchor=anchor)
    sheet.save(out)


def power_sheet(items, groups, colors, out):
    visible = [c for c in items if c.role == "pad" or c.net in colors]
    panel = plot(visible, 1, (-8.9, -9.1, 8.9, 9.1), 2260, labels=False,
                 colors=colors, background="#004c39")
    image = Image.new("RGB", (panel.width + 700, panel.height), "#102421")
    image.paste(panel)
    draw = ImageDraw.Draw(image)
    x = panel.width + 58

    def line(y, text, size, color="#f1f7f6"):
        draw.text((x, y), text, fill=color, font=font(size), anchor="lm")

    counts = Counter(v["label"] for v in groups.values())
    counts["GND"] = sum(c.role == "pad" and c.net == "GND" for c in items)
    line(112, "RK3576", 72)
    line(198, "U1   /   POWER + GND", 39)
    line(300, "698 TOP PADS", 39, LAYERS[1])
    line(418, "LEADS + VIAS", 32, "#91b4ae")
    draw.text((x+578, 418), "BALLS", fill="#91b4ae", font=font(32), anchor="rm")
    for i, (label, color) in enumerate(PDN_COLORS.items()):
        y = 510 + i * 108
        draw.line((x, y, x+75, y), fill=color, width=19)
        draw.ellipse((x+51, y-22, x+95, y+22), fill="#102421", outline=color, width=9)
        draw.text((x+131, y), label, fill=color, font=font(34), anchor="lm")
        draw.text((x+578, y), str(counts[label]), fill="white", font=font(38), anchor="rm")
    line(2010, "Nominal voltage or rail name", 34, "#bfd0cd")
    line(2075, "Same color does not join nets.", 32, "#91b4ae")
    line(2188, "TOP VIEW    /    17.8 x 18.2 mm", 30, "#91b4ae")
    image.save(out / "power_ground.png")
    image.resize((1480, image.height//2), Image.Resampling.LANCZOS).save(out / "power_preview.png")


def plot_radius(items):
    extent = max(abs(x) for c in items for p in c.points for x in p)
    return math.ceil((extent + 0.5 - 1e-6)*4)/4


def ddr_return_detail(items, colors, out):
    """Identify the closest through GND to the two DDR transitions on actual L2 artwork."""
    grounds = [c.points[0] for c in items if c.drill and c.net == "GND"]
    names = {"LP4X_DQ11_B": "D", "LP4X_DQS1P_B": "P", "LP4X_DQS1N_B": "N"}
    marks = {}
    for c in items:
        if c.drill and c.net in names:
            pt = c.points[0]
            marks[pt] = names[c.net]
            nearest = min(grounds, key=lambda g: math.dist(g, pt))
            marks[nearest] = "G+"
    plot(items, 2, (-10.05, 6.69, -5.95, 9.12), width=1360, colors=colors,
         via_labels=marks).save(out / "ddr_return.png")


def pdn_comparison(template, seed, board, out):
    from .escape_ground import PACKAGE, local_copper

    original, current = artwork(seed), artwork(board)
    names = ("PCB5   /   U38", "RETURN   /   U1", "PDN   /   U1")
    bg = "#071117"

    def sheet(panels, name):
        w, h = panels[0].size
        result = Image.new("RGB", (3*w + 16, h+54), "#14252c")
        for i, panel in enumerate(panels):
            result.paste(panel, ((w+8)*i, 54))
            ImageDraw.Draw(result).text(((w+8)*i+18, 27), names[i], font=font(24), anchor="lm", fill="white")
        result.save(out / name)

    sources = [template, original, current]
    sheet([plot(local_copper(data), 1, PACKAGE, 800, labels=False, background=bg)
           for data in sources], "ground_compare.png")
    colors = {"VDD_CPU_BIG": "#00e8fa", "VDD_CPU_LIT": "#ffbb4f", "VDD_GPU": "#c394ff",
              "VDD_NPU": "#a4ec68", "VDD_LOGIC": "#ff89c7", "VDD_DDR_S0": "#79b5ff",
              "VDDQ_DDR_S0": "#ff8752", "GND": PDN_COLORS["GND"]}
    aliases = {"CPU_BIG_DVDD": "VDD_CPU_BIG", "CPU_LIT_DVDD": "VDD_CPU_LIT",
               "GPU_DVDD": "VDD_GPU", "NPU_DVDD": "VDD_NPU", "LOGIC_DVDD": "VDD_LOGIC",
               "LOGIC_MEM_DVDD": "VDD_LOGIC", "DDRPHY_DVDD": "VDD_DDR_S0", "DDRPHY_VDDQ": "VDDQ_DDR_S0",
               "DDRPHY_CK_VDDQ": "VDDQ_DDR_S0"}
    for c in current:
        domain = re.sub(r"_\d+$", "", c.net)
        if domain in aliases:
            colors[c.net] = colors[aliases[domain]]
    box = (-4.05, -2.7, 2.65, 3.15)
    sheet([plot([c for c in data if c.net in colors], 1, box, 800, colors=colors, labels=False,
                background=bg) for data in sources], "core_compare.png")
    for layer, suffix in [(1, "top"), (2, "bottom"), (16, "inner")]:
        plot(current, layer, (-10.0, -8.35, -5.55, 9.9), 990, colors=colors, background=bg).save(
            out / f"ddr_wrap_{suffix}.png")
    plot(current, 1, (-10, -6.76, -5.75, -4.79), 1260, background=bg).save(out / "ddr_dq8_9.png")


def render(board, original, out: Path, locked: Path):
    items = artwork(board)
    groups = power_groups(locked)
    colors = {net: spec["color"] for net, spec in groups.items()}
    colors["GND"] = PDN_COLORS["GND"]
    (out / "power_colors.json").write_text(json.dumps(groups, indent=2), encoding="utf-8")
    power_sheet(items, groups, colors, out)
    ordered = sorted(items, key=lambda c: {2: 0, 16: 1, 1: 2, 0: 3}[c.layer])
    r = plot_radius(items)
    window = (-r, -r, r, r)
    overall = plot(ordered, None, window, width=2800, labels=False, colors=colors)
    overall.save(out / "all.png")
    overall.resize((1200, 1200), Image.Resampling.LANCZOS).save(out / "preview.png")
    signal_labels(overall, items, original.ports, out / "signals.png", radius=r)
    layers = [(1, "top"), (2, "bottom")]
    if any(c.layer == 16 for c in items):
        layers.append((16, "inner"))
        ddr_return_detail(items, colors, out)
    # Rotate the west edge towards the right to match the user's DDR example.
    for layer, name in layers:
        plot(items, layer, (6.2, -4.95, r-0.15, 1.95), rotate=True, colors=colors).save(out / f"ddr_{name}.png")
        panel = plot(items, layer, window, width=2400, labels=False, colors=colors)
        panel.save(out / f"{name}.png")
        signal_labels(panel, items, original.ports, out / f"signals_{name}.png", layer, radius=r)
    plot(items, 1, (6.2, -8.5, r-0.15, -3.1), colors=colors).save(out / "mipi.png")
    plot(items, 1, (6.1, -10.85, r-0.15, -3.7), rotate=True, colors=colors).save(out / "ddr_dq.png")
    box = (6.3, -5.1, r-0.1, 2.4)
    panels = [plot(data, 1, box, 1000, rotate=True, colors=colors) for data in (artwork(original), items)]
    sheet = Image.new("RGB", (2012, panels[0].height + 64), "#101e1d")
    for i, title in enumerate(("01    Original breakout   /   L1", "02    Off-pad breakout   /   L1")):
        sheet.paste(panels[i], (i * 1012, 64))
        ImageDraw.Draw(sheet).text((i * 1012 + 24, 32), title, font=font(25), anchor="lm", fill="white")
    sheet.save(out / "comparison.png")
