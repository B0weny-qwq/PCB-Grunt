"""Official Rockchip RK3576 (Rev 1.5, FCCSP698L) 698-ball PinOut & exact 3-ring geometry importer."""

from __future__ import annotations

import collections
import json
import math
import os
import re
from pathlib import Path
from typing import Any

import openpyxl

# Exact FCCSP698L mechanical parameters from RK3576 Datasheet Rev 1.5, Fig.2-3 ~ Fig.2-6 (pages 25-27)
RK3576_PACKAGE = {
    "package": "FCCSP698L",
    "datasheet_rev": "1.5",
    "body_x_mm": 16.10,
    "body_y_mm": 17.20,
    "ball_diameter_mm": 0.30,
    "ball_count": 698,
    "msl": 3,
    "zones": {
        "outer": {"pitch_mm": 0.55, "rows": 31, "cols": 29, "center_col": 15.0, "center_row_idx": 15.0},
        "zone_1": {"pitch_mm": 0.60, "rows": 25, "cols": 24, "center_col": 13.0, "center_row_idx": 12.0},
        "zone_2": {"pitch_mm": 0.65, "rows": 18, "cols": 12, "center_col": 6.5, "center_row_idx": 6.0},
    },
}

# JEDEC BGA alphabet (skips I, O, Q, S, X, Z)
_BGA_LETTERS = [
    "A", "B", "C", "D", "E", "F", "G", "H", "J", "K", "L", "M",
    "N", "P", "R", "T", "U", "V", "W", "Y",
    "AA", "AB", "AC", "AD", "AE", "AF", "AG", "AH", "AJ", "AK", "AL",
]
_ROW_INDEX = {let: idx for idx, let in enumerate(_BGA_LETTERS)}

# Authoritative voltage rules from RK3576 Datasheet Rev 1.5 Table 3-1 & Table 3-2 (pages 40-42)
RK3576_POWER_DOMAINS = {
    "PMUIO0_VCC1V8": {"allowed_voltages": ["1.8V"], "min_v": 1.65, "max_v": 1.95, "note": "Fixed 1.8V ONLY (NEVER connect 3.3V!)"},
    "VCCIO0_VCC1V8": {"allowed_voltages": ["1.8V"], "min_v": 1.65, "max_v": 1.95, "note": "Fixed 1.8V ONLY (NEVER connect 3.3V!)"},
    "PMUIO1_VCC": {"allowed_voltages": ["1.8V", "3.3V"], "min_v": 1.65, "max_v": 3.60, "note": "Always-on domain GPIO (1.8V or 3.3V)"},
    "VCCIO1_VCC": {"allowed_voltages": ["1.8V", "3.3V"], "min_v": 1.65, "max_v": 3.60, "note": "Selectable 1.8V or 3.3V"},
    "VCCIO2_VCC": {"allowed_voltages": ["1.8V", "3.3V"], "min_v": 1.65, "max_v": 3.60, "note": "Selectable 1.8V or 3.3V"},
    "VCCIO3_VCC": {"allowed_voltages": ["1.8V", "3.3V"], "min_v": 1.65, "max_v": 3.60, "note": "Selectable 1.8V or 3.3V"},
    "VCCIO4_VCC": {"allowed_voltages": ["1.8V", "3.3V"], "min_v": 1.65, "max_v": 3.60, "note": "Selectable 1.8V or 3.3V"},
    "VCCIO5_VCC": {"allowed_voltages": ["1.8V", "3.3V"], "min_v": 1.65, "max_v": 3.60, "note": "Selectable 1.8V or 3.3V (2 balls)"},
    "VCCIO6_VCC": {"allowed_voltages": ["1.8V", "3.3V"], "min_v": 1.65, "max_v": 3.60, "note": "Selectable 1.8V or 3.3V"},
    "VCCIO7_VCC": {"allowed_voltages": ["1.2V", "1.8V"], "min_v": 1.08, "max_v": 1.95, "note": "1.2V or 1.8V ONLY (NEVER connect 3.3V!)"},
    "OSC_UFS_AVDD": {"allowed_voltages": ["1.2V", "1.8V"], "min_v": 1.08, "max_v": 1.95, "note": "UFS oscillator 1.2V or 1.8V ONLY"},
    "DDRPHY_VDDQ": {"allowed_voltages": ["0.5V", "0.6V"], "min_v": 0.47, "max_v": 0.65, "note": "LPDDR4/4X: 0.6V; LPDDR5/5X: 0.5V"},
    "DDRPHY_CKE_VDDQ": {"allowed_voltages": ["1.05V", "1.1V"], "min_v": 1.01, "max_v": 1.17, "note": "LPDDR4/4X: 1.1V; LPDDR5/5X: 1.05V"},
    "CPU_BIG_DVDD": {"allowed_voltages": ["0.75V"], "min_v": 0.675, "max_v": 1.00, "note": "A72 BigCore DVFS (8 balls)"},
    "CPU_LIT_DVDD": {"allowed_voltages": ["0.75V"], "min_v": 0.675, "max_v": 1.00, "note": "A53 LitCore+CCI DVFS (5 balls)"},
    "GPU_DVDD": {"allowed_voltages": ["0.75V"], "min_v": 0.675, "max_v": 0.918, "note": "GPU DVFS (5 balls)"},
    "NPU_DVDD": {"allowed_voltages": ["0.75V"], "min_v": 0.675, "max_v": 0.918, "note": "NPU DVFS (5 balls)"},
    "LOGIC_DVDD": {"allowed_voltages": ["0.75V"], "min_v": 0.675, "max_v": 0.825, "note": "Main Logic (7 balls)"},
}

_DIFF_PATTERN = re.compile(
    r"(DQS\d+[PN]|WCK\d+[PN]|CK[PN]|TX\d*[PN]|RX\d*[PN]|CLK[PN]|D\d+[PN]|DP\d*$|DM\d*$|AUX[PN]|SBU\d|"
    r"REFCLK[PN]|MIPICSI.*_[PN]$|MIPI.*D\d[PN]|HDMI.*_[PN]$|EDP.*_[PN]$|UFS_.*_[PN]$|PCIE.*_[PN]$|SATA.*_[PN]$|"
    r"USB.*_D[PM]$|USB.*_[TR]X\d*[PN]$)",
    re.I,
)


def ball_to_top_view_xy(ball: str) -> tuple[str, float, float, float]:
    """Return (zone_name, x_mm, y_mm, nominal_pitch_mm) in Top-View coordinates (center = 0,0; +X right, +Y down)."""
    m = re.match(r"^([12]?)([A-Z]+)(\d+)$", ball.strip().upper())
    if not m:
        raise ValueError(f"Invalid RK3576 FCCSP698L ball designator: {ball}")
    prefix, row_let, col_str = m.groups()
    col = int(col_str)
    row_idx = _ROW_INDEX[row_let]
    zone = "outer" if prefix == "" else f"zone_{prefix}"
    zspec = RK3576_PACKAGE["zones"][zone]
    p = zspec["pitch_mm"]
    x_mm = round((col - zspec["center_col"]) * p, 4)
    y_mm = round((row_idx - zspec["center_row_idx"]) * p, 4)
    return zone, x_mm, y_mm, p


def _edge_region(x_mm: float, y_mm: float, zone: str) -> str:
    if zone == "zone_2":
        return "CORE"
    if abs(x_mm) >= abs(y_mm):
        return "EAST" if x_mm > 0 else "WEST"
    return "SOUTH" if y_mm > 0 else "NORTH"


def _classify_tier(category: str, full_name: str) -> str:
    if category == "Ground":
        return "PDN_GND"
    if category == "Power":
        return "PDN_PWR"
    if category == "DDR PHY":
        return "DDR_CLONE"
    if category in ("MIPI CSI", "MIPI DSI", "HDMI / eDP", "USB / DP", "PCIe / SATA / USB3", "UFS"):
        tokens = [t.strip() for t in full_name.split("/") if t.strip()]
        if any(_DIFF_PATTERN.search(t) for t in tokens):
            return "HS_DIFF"
        return "HS_SE"
    if category == "GPIO / Mux":
        up = full_name.upper()
        if any(k in up for k in ("EMMC_", "ETH0_", "ETH1_", "SDMMC", "FSPI", "DSMC_", "VO_LCDC")):
            return "HS_SE"
        return "LS"
    return "LS"


def _clean_full_name(raw: str) -> str:
    s = raw.strip()
    # Fix spreadsheet note on 2J2 ("DDRPHY_VDDQ_5 / (See Datasheet p.36)" -> verified on PDF p.36 as DDRPHY_VDDQ_5)
    s = re.sub(r"\s*/\s*\(See Datasheet[^)]*\)", "", s).strip()
    return s


def import_rk3576_pinout_xlsx(xlsx_path: Path, out_json: Path) -> dict[str, Any]:
    """Import RK3576_Pinout_V1.5.xlsx into a verified 698-ball JSON database with exact 3-ring coordinates."""
    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    ws_all = wb["All_Pins_698"]

    # Also read GPIO_Mux_筛选表 for clean per-bus breakdown
    ws_mux = wb["GPIO_Mux_筛选表"]
    mux_headers = [str(ws_mux.cell(1, c).value or "").strip() for c in range(1, ws_mux.max_column + 1)]
    mux_by_ball: dict[str, dict[str, list[str]]] = {}
    for r in range(2, ws_mux.max_row + 1):
        pin = str(ws_mux.cell(r, 3).value or "").strip().upper()
        if not pin:
            continue
        bus_map: dict[str, list[str]] = {}
        for c_idx in range(4, 13):  # UART .. SAI/PDM/SPDIF
            val = str(ws_mux.cell(r, c_idx).value or "").strip()
            if val:
                bus_map[mux_headers[c_idx - 1]] = [x.strip() for x in val.split(",") if x.strip()]
        mux_by_ball[pin] = bus_map

    pins: list[dict[str, Any]] = []
    seen_balls: set[str] = set()
    category_counts: collections.Counter[str] = collections.Counter()
    tier_counts: collections.Counter[str] = collections.Counter()
    edge_by_cat: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    power_rails: collections.defaultdict[str, list[str]] = collections.defaultdict(list)
    interface_index: collections.defaultdict[str, list[dict[str, Any]]] = collections.defaultdict(list)

    for r in range(2, ws_all.max_row + 1):
        ball = str(ws_all.cell(r, 1).value or "").strip().upper()
        if not ball:
            continue
        if ball in seen_balls:
            raise ValueError(f"Duplicate ball in spreadsheet: {ball}")
        seen_balls.add(ball)

        category = str(ws_all.cell(r, 2).value or "").strip()
        gpio = str(ws_all.cell(r, 3).value or "").strip()
        pull = str(ws_all.cell(r, 4).value or "").strip()
        full_name = _clean_full_name(str(ws_all.cell(r, 5).value or ""))
        detected_if_raw = str(ws_all.cell(r, 6).value or "").strip()
        detected_ifs = [x.strip() for x in detected_if_raw.split(",") if x.strip()]

        zone, x_mm, y_mm, pitch_mm = ball_to_top_view_xy(ball)
        edge = _edge_region(x_mm, y_mm, zone)
        tier = _classify_tier(category, full_name)

        iomux_funcs = [tok.strip() for tok in full_name.split("/") if tok.strip()]
        # Strip trailing _u/_d/_z on GPIO alias token to keep clean function name too
        if gpio and gpio not in iomux_funcs:
            iomux_funcs.append(gpio)

        # Assign explicit power_domain for Power rails themselves
        power_domain = ""
        allowed_voltages: list[str] = []
        if category == "Power":
            rail_base = re.sub(r"_\d+$", "", full_name)
            power_rails[rail_base].append(ball)
            if rail_base in RK3576_POWER_DOMAINS:
                power_domain = rail_base
                allowed_voltages = RK3576_POWER_DOMAINS[rail_base]["allowed_voltages"]

        entry = {
            "ball": ball,
            "pin_name": gpio or full_name,
            "full_pin_name": full_name,
            "category": category,
            "tier": tier,
            "gpio": gpio,
            "default_pull": pull,
            "zone": zone,
            "pitch_mm": pitch_mm,
            "x_mm": x_mm,
            "y_mm": y_mm,
            "diameter_mm": RK3576_PACKAGE["ball_diameter_mm"],
            "edge": edge,
            "power_domain": power_domain,
            "allowed_voltages": allowed_voltages,
            "iomux_functions": iomux_funcs,
            "detected_interfaces": detected_ifs,
            "bus_mux": mux_by_ball.get(ball, {}),
            "die_delay_ps": 0.0,
            "die_length_mm": 0.0,
        }
        pins.append(entry)

        category_counts[category] += 1
        tier_counts[tier] += 1
        edge_by_cat[category][edge] += 1

        # Build peripheral controller index (e.g., UART0..11, ETH0/1, I2C0..8, SPI0..4, CAN0/1, EMMC, SDMMC0/1, SAI0..4, PWM0..2, UFS, PCIE0/1, HDMI, MIPI...)
        for fn in iomux_funcs:
            m_bus = re.match(
                r"^(UART\d+|ETH\d+|I2C\d+|I3C\d+|SPI\d+|FSPI\d+|CAN\d+|PWM\d+|SAI\d+|PDM\d+|SPDIF\d+|"
                r"SDMMC\d+|EMMC|UFS|HDMI|EDP|PCIE\d+|SATA\d+|USB\d*|DP|MIPI_DPHY_CSI\d+|MIPI_CSI\d+|MIPI_DSI\d+|"
                r"VO_LCDC|VI_CIF|DSMC|FLEXBUS\d+|SARADC|LP4X?|LP5)",
                fn.upper(),
            )
            if m_bus:
                bus_key = m_bus.group(1)
                m_mux = re.search(r"_M(\d)$", fn.upper())
                mux_sel = f"M{m_mux.group(1)}" if m_mux else "FIXED"
                interface_index[bus_key].append({
                    "ball": ball,
                    "signal": fn,
                    "mux": mux_sel,
                    "gpio": gpio,
                    "edge": edge,
                    "x_mm": x_mm,
                    "y_mm": y_mm,
                })

    # Geometry sanity verification across all 698 balls
    min_pair_dist = 999.0
    closest_pair: tuple[str, str] = ("", "")
    for i in range(len(pins)):
        xi, yi = pins[i]["x_mm"], pins[i]["y_mm"]
        for j in range(i + 1, len(pins)):
            d = math.hypot(xi - pins[j]["x_mm"], yi - pins[j]["y_mm"])
            if d < min_pair_dist:
                min_pair_dist = d
                closest_pair = (pins[i]["ball"], pins[j]["ball"])

    db = {
        "chip": "RK3576",
        "source_file": str(xlsx_path.name),
        "package": RK3576_PACKAGE,
        "geometry_check": {
            "total_balls": len(pins),
            "min_center_to_center_mm": round(min_pair_dist, 4),
            "min_pad_edge_clearance_mm": round(min_pair_dist - RK3576_PACKAGE["ball_diameter_mm"], 4),
            "closest_pair": list(closest_pair),
            "collision_free": min_pair_dist > RK3576_PACKAGE["ball_diameter_mm"] + 0.10,
        },
        "summary": {
            "categories": dict(category_counts.most_common()),
            "tiers": dict(tier_counts.most_common()),
            "edge_distribution": {cat: dict(cnt) for cat, cnt in sorted(edge_by_cat.items())},
            "power_rail_ball_counts": {k: len(v) for k, v in sorted(power_rails.items())},
            "power_rails": {k: sorted(v) for k, v in sorted(power_rails.items())},
        },
        "power_domains": RK3576_POWER_DOMAINS,
        "interfaces_index": {k: v for k, v in sorted(interface_index.items())},
        "pins": pins,
    }

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(db, indent=2, ensure_ascii=False), encoding="utf-8")
    return {
        "ok": db["geometry_check"]["collision_free"] and len(pins) == 698,
        "output": str(out_json),
        "geometry_check": db["geometry_check"],
        "categories": db["summary"]["categories"],
        "tiers": db["summary"]["tiers"],
        "indexed_buses": len(db["interfaces_index"]),
    }


def query_chip_pinout(db_path: Path, keyword: str, *, edge: str | None = None, mux: str | None = None) -> dict[str, Any]:
    """Query RK3576 (or any chip DB) by bus name, signal keyword, GPIO, or ball designator."""
    db = json.loads(db_path.read_text(encoding="utf-8"))
    kw = keyword.strip().upper()
    hits: list[dict[str, Any]] = []

    for p in db["pins"]:
        hay = " ".join([
            p["ball"],
            p.get("gpio", ""),
            p.get("full_pin_name", ""),
            p.get("category", ""),
            " ".join(p.get("detected_interfaces", [])),
        ]).upper()
        if kw not in hay:
            continue
        if edge and p.get("edge", "").upper() != edge.upper():
            continue
        matched_funcs = [f for f in p.get("iomux_functions", []) if kw in f.upper()]
        if mux:
            mux_up = mux.upper()
            matched_funcs = [f for f in matched_funcs if f.upper().endswith(f"_{mux_up}")]
            if not matched_funcs:
                continue
        hits.append({
            "ball": p["ball"],
            "gpio": p.get("gpio", ""),
            "category": p.get("category", ""),
            "tier": p.get("tier", ""),
            "zone": p.get("zone", ""),
            "edge": p.get("edge", ""),
            "xy_mm": [p["x_mm"], p["y_mm"]],
            "matched_functions": matched_funcs or [p.get("full_pin_name", "")],
            "other_functions_count": max(0, len(p.get("iomux_functions", [])) - len(matched_funcs)),
            "pull": p.get("default_pull", ""),
        })

    return {
        "chip": db.get("chip"),
        "query": keyword,
        "count": len(hits),
        "hits": hits,
    }


def render_chip_ballmap(db_path: Path, out_png: Path) -> Path:
    """Render high-DPI Top-View functional ball map of all 698 balls at exact 3-ring FCCSP698L coordinates."""
    if not os.environ.get("MPLCONFIGDIR"):
        mpl_dir = out_png.parent / ".mplcache"
        mpl_dir.mkdir(parents=True, exist_ok=True)
        os.environ["MPLCONFIGDIR"] = str(mpl_dir)
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Circle, Rectangle

    db = json.loads(db_path.read_text(encoding="utf-8"))
    pkg = db["package"]
    pins = db["pins"]

    cat_colors = {
        "Ground": "#2f9e44",
        "Power": "#e03131",
        "DDR PHY": "#1971c2",
        "GPIO / Mux": "#495057",
        "MIPI CSI": "#0c8599",
        "MIPI DSI": "#f08c00",
        "HDMI / eDP": "#d6336c",
        "USB / DP": "#9c36b5",
        "PCIe / SATA / USB3": "#6741d9",
        "UFS": "#e8590c",
        "SARADC": "#74b816",
        "Clock / System": "#fab005",
    }

    fig, ax = plt.subplots(figsize=(11.5, 11.8), dpi=200)
    bx, by = pkg["body_x_mm"], pkg["body_y_mm"]
    ax.add_patch(Rectangle((-bx / 2, -by / 2), bx, by, facecolor="#f8f9fa", edgecolor="#212529", linewidth=1.6, zorder=1))

    # Pin 1 corner marker (top-left in Top View)
    ax.plot([-bx / 2 + 0.3, -bx / 2 + 1.2], [-by / 2 + 0.3, -by / 2 + 0.3], color="#e03131", linewidth=2.2, zorder=6)
    ax.plot([-bx / 2 + 0.3, -bx / 2 + 0.3], [-by / 2 + 0.3, -by / 2 + 1.2], color="#e03131", linewidth=2.2, zorder=6)
    ax.text(-bx / 2 + 0.1, -by / 2 - 0.35, "A1 (PIN 1 CORNER)", color="#e03131", fontsize=8.5, fontweight="bold")

    # Centerlines
    ax.axhline(0, color="#adb5bd", linestyle="--", linewidth=0.7, zorder=1)
    ax.axvline(0, color="#adb5bd", linestyle="--", linewidth=0.7, zorder=1)

    for p in pins:
        col = cat_colors.get(p["category"], "#868e96")
        r = p["diameter_mm"] / 2.0
        # Slight black ring for outer 0.55mm, blue tint edge for mid 0.60mm, dark for core 0.65mm
        edge_col = "#212529"
        ax.add_patch(Circle((p["x_mm"], p["y_mm"]), r, facecolor=col, edgecolor=edge_col, linewidth=0.3, zorder=3))

    # Add edge orientation labels
    ax.text(0, -by / 2 - 0.85, "NORTH (Top / Row A)", ha="center", va="center", fontsize=10, fontweight="bold", color="#343a40")
    ax.text(0, by / 2 + 0.85, "SOUTH (Bottom / Row AL)", ha="center", va="center", fontsize=10, fontweight="bold", color="#343a40")
    ax.text(-bx / 2 - 0.9, 0, "WEST (Col 1)", ha="center", va="center", rotation=90, fontsize=10, fontweight="bold", color="#343a40")
    ax.text(bx / 2 + 0.9, 0, "EAST (Col 29)", ha="center", va="center", rotation=90, fontsize=10, fontweight="bold", color="#343a40")

    # Legend with exact ball counts
    handles = []
    counts = db["summary"]["categories"]
    for cat, col in cat_colors.items():
        if cat in counts:
            handles.append(
                plt.Line2D(
                    [0], [0], marker="o", color="w", label=f"{cat} ({counts[cat]})",
                    markerfacecolor=col, markeredgecolor="#212529", markersize=8
                )
            )
    ax.legend(handles=handles, loc="upper left", bbox_to_anchor=(1.02, 1.0), frameon=True, fontsize=8.5, title="RK3576 698 Balls")

    ax.set_xlim(-bx / 2 - 1.5, bx / 2 + 1.5)
    ax.set_ylim(by / 2 + 1.5, -by / 2 - 1.5)  # Top-View: Row A at top (-Y), Row AL at bottom (+Y)
    ax.set_aspect("equal")
    ax.set_xlabel("X (mm) — Outer 0.55mm | Zone1 0.60mm | Core Zone2 0.65mm", fontsize=9.5)
    ax.set_ylabel("Y (mm)", fontsize=9.5)
    ax.set_title(
        f"RK3576 ({pkg['package']} {bx}x{by}mm, 698 Balls) — Top-View Functional Pinout Map",
        fontsize=12,
        fontweight="bold",
        pad=14,
    )

    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(out_png, bbox_inches="tight")
    plt.close(fig)
    return out_png
