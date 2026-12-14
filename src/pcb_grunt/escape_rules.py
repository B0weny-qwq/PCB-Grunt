"""Local breakout constraints; independent of vendor order options such as POFV."""

from collections import Counter
from copy import deepcopy
import hashlib
import json

import shapely as sh

from .adapters.jlc_escape import MIL
from .stage2_fab_bom import presets_root


RULES = json.loads((presets_root() / "rules/rk3576_escape.json").read_bytes())
LIMITS = RULES["geometry_limits"]
PDN = RULES["pdn_experiment"]
CLEARANCE = LIMITS["min_copper_gap_mm"]
DRILL_COPPER = LIMITS["min_drill_to_foreign_copper_mm"]
DRILL_GAP = LIMITS["min_drill_edge_gap_mm"]
TOL = LIMITS["tolerance_mm"]
NATIVE_NAME = "Config_DesignRule_RK3576_Experimental.json"
TEMPLATE = presets_root().parent / "Config_DesignRule_PCB1_2026-12-14.json"
TYPES = ("Track", "SMD Pad", "Via")


def process_snapshot(stack, pitch):
    if (RULES["units"] != "mm" or stack.id != RULES["stackup"]["preset"]
            or pitch != PDN["guard_pitch_max_mm"] or LIMITS["via_in_pad_allowed"]
            or RULES["release"]["fabrication_allowed"]):
        raise ValueError("Incompatible breakout rules or stackup")
    return dict(RULES, experimental_design_rule_file=NATIVE_NAME, impedance_targets_not_verified={
        name: value.model_dump(mode="json") for name, value in stack.impedance_profiles.items()
    })


def check_process(copper):
    for c in copper:
        if c.drill:
            if (abs(c.width-LIMITS["via_pad_mm"]) > TOL or
                    abs(c.drill-LIMITS["via_drill_mm"]) > TOL):
                raise ValueError(f"Unexpected through via on {c.net}")
        elif c.width < LIMITS["min_track_mm"]-TOL:
            raise ValueError(f"Undersize trace on {c.net}")
        elif c.layer not in RULES["stackup"]["escape_signal_layers"]:
            raise ValueError(f"Unexpected signal layer on {c.net}")
        elif c.role in ("guard", "shield") and abs(c.width-PDN["guard_width_mm"]) > TOL:
            raise ValueError("Unexpected shield width")


def _fields(config):
    spacing, physics = config["Spacing"], config["Physics"]
    safe = spacing["Safe Spacing"]["copperThickness1oz"]
    other = spacing["Other Spacing"]["otherClearance"]
    track = physics["Track"]["copperThickness1oz"]
    pair = physics["Differential Pair"]["differentialPair"]
    via = physics["Via Size"]["viaSize"]
    if not all(r["unit"] == "mil" and r["isSetDefault"] for r in (safe, other, track, pair, via)):
        raise ValueError("Expected default 1oz JLCEDA rules in mil")
    table = safe["tables"]["1"]["content"]
    cells = {}
    for i, name in enumerate((*TYPES, "Hole")):
        for col in TYPES[:i+1]:
            row, j = safe["row"].index(name), safe["column"].index(col)
            if j >= len(table[row]) or safe["row"][j] != col:
                raise ValueError("Unexpected JLCEDA spacing matrix")
            cells[name, col] = (table[row], j)
    return (cells, other["form"], track["form"]["data"]["1"], via["form"],
            pair["form"]["strokeWidthTables"]["data"]["1"],
            pair["form"]["diffPairSpacingTables"]["data"]["1"])


def experimental_config(template, process):
    """Patch the active geometry fields only. Keep the vendor's spelling and inactive profiles."""
    config = deepcopy(template)
    cells, other, track, via, width, gap = _fields(config)
    limits = process["geometry_limits"]
    profile = process["impedance_targets_not_verified"]["DIFF_100_HS"]

    def mil(key):
        return round(limits[key] / MIL, 6)

    for (name, _), (row, j) in cells.items():
        row[j] = mil("min_drill_to_foreign_copper_mm" if name == "Hole" else "min_copper_gap_mm")
    other["hole2Hole"] = mil("min_drill_edge_gap_mm")
    track.update(minValue=mil("min_track_mm"),
                 defaultValue=process["impedance_targets_not_verified"]["SE_50"]["outer_width_mil"])
    width.update(minValue=mil("min_track_mm"), defaultValue=profile["outer_width_mil"])
    gap.update(minValue=mil("min_copper_gap_mm"), defaultValue=profile["outer_gap_mil"])
    for suffix in ("Min", "Default"):
        via["viaOuterdiameter"+suffix] = mil("via_pad_mm")
        via["viaInnerdiameter"+suffix] = mil("via_drill_mm")
    return config


def jlc_bga_rules(board, template):
    """Standard drill tier for the RK3576 6L bench. Values in both file formats are mil."""
    from .adapters.jlc_escape import COPPER

    layers = {json.loads(h["id"])[1]: d["thickness"] * MIL for h, d in board.pcb
              if h["type"] == "LAYER_PHYS" and 1000 <= d["zIndex"] <= 9000
              and d["zIndex"] % 2 == 0}
    if (board.ports or set(layers) != set(COPPER) or
            any(abs(layers[lid] - (0.035 if lid in (1, 2) else 0.0152)) > TOL for lid in COPPER)
            or any(abs(p.diameter-0.24) > 0.001 for p in board.pads)
            or any(h["type"] == "PAD" for h, _ in board.pcb)):
        raise ValueError("Expected only the 698-ball BGA on the six-layer 1oz escape")
    config = deepcopy(template)
    cells, other, track, via, _, _ = _fields(config)
    via.update(viaInnerdiameterMin=11.811, viaOuterdiameterMin=17.7165)
    if (via["viaInnerdiameterDefault"] < via["viaInnerdiameterMin"]
            or via["viaOuterdiameterDefault"] < via["viaOuterdiameterMin"]
            or via["viaOuterdiameterDefault"] - via["viaInnerdiameterDefault"] < 5.9055
            or other["hole2Hole"] < 11.811 or track["minValue"] < 4):
        raise ValueError("Unexpected default dimensions for standard six-layer rules")
    for (a, _), (row, j) in cells.items():
        row[j] = max(row[j], 7.874 if a == "Hole" else 4)
    inner_safe = config["Spacing"]["Safe Spacing"]["copperThicknessInner0.5oz"]
    inner_track = config["Physics"]["Track"]["copperThickness0.5oz"]
    if (inner_safe["unit"] != "mil" or inner_track["unit"] != "mil"
            or inner_safe["row"][0] != "Track" or inner_safe["column"][0] != "Track"):
        raise ValueError("Unexpected inner layer rules")
    inner_matrix = inner_safe["tables"]["1"]["content"]
    inner_matrix[0][0] = max(inner_matrix[0][0], 4)
    inner_line = inner_track["form"]["data"]["1"]
    inner_line["minValue"] = max(inner_line["minValue"], 4)
    for col in TYPES:
        j = inner_safe["column"].index(col)
        row = inner_matrix[inner_safe["row"].index("Hole")]
        row[j] = max(row[j], 7.874)

    # Unit is display metadata, including on inactive profiles. No numeric scaling.
    rules = {tuple(json.loads(h["id"])[1:]): deepcopy(d) for h, d in board.pcb
             if h["type"] == "RULE" and "unit" in d["ruleContext"]}
    for rule in rules.values():
        ctx = rule["ruleContext"]
        for key in ("unit", "toleranceUnit"):
            if ctx.get(key) == "mm":
                ctx[key] = "mil"

    for safe_name, track_name in (("copperThickness1oz", "copperThickness1oz"),
                                  ("copperThicknessInner0.5oz", "copperThickness0.5oz")):
        spacing = rules["SAFE", safe_name]["ruleContext"]
        line = rules["TRACK", track_name]["ruleContext"]["track"]
        table, = spacing["safeSpacing"]
        stroke, = line["content"]
        safe = config["Spacing"]["Safe Spacing"][safe_name]
        matrix = safe["tables"]["1"]["content"]
        if (spacing["isForAll"] != "ALL" or not table["isOpen"] or table["layerId"] != 1
                or stroke["layerId"] != 1 or not line["isOpen"]
                or list(map(len, table["content"])) != list(map(len, matrix))):
            raise ValueError("Unexpected spacing or width table")
        # The original board has stricter clearances for unrelated object types.
        for a, b in cells:
            i, j = safe["row"].index(a), safe["column"].index(b)
            table["content"][i][j] = matrix[i][j]
        stroke["stroMin"] = config["Physics"]["Track"][track_name]["form"]["data"]["1"]["minValue"]

    rules["OTHER", "otherClearance"]["ruleContext"]["holeClearance"] = other["hole2Hole"]
    radius = rules["RADIUS", "viaSize"]["ruleContext"]
    # In the packed EPRU, RADIUS minima are radii, not the JSON template's diameters.
    radius["minRadius"] = via["viaOuterdiameterMin"] / 2
    radius["minInner"] = via["viaInnerdiameterMin"] / 2
    return config, rules


def native_geometry_report(config, board, pads):
    """Screen the default table using exported LINE/VIA records, not a native DRC verdict."""
    from .stage3_escape import Copper, Index

    cells, other, track, via, width, gap = _fields(config)
    limits = {"track": track["minValue"], "via_outer": via["viaOuterdiameterMin"],
              "via_drill": via["viaInnerdiameterMin"], "hole_hole": other["hole2Hole"],
              "pair_width": width["minValue"], "pair_gap": gap["minValue"]}
    limits.update({f"{a}/{b}": row[j] for (a, b), (row, j) in cells.items()})
    limits = {k: v*MIL for k, v in limits.items()}
    pairs = {net: name for name, pair in board.pairs.items() for net in pair.values()}
    items = pads + [Copper(*r) for r in board.geometry()]
    kinds = [2 if c.drill else int(c.role == "pad") for c in items]
    counts = Counter()
    worst = {}

    def check(key, value, *ids):
        if value < limits[key]-TOL:
            counts[key] += 1
            if key not in worst or value < worst[key]["actual_mm"]:
                worst[key] = dict(actual_mm=round(value, 7), objects=[
                    dict(net=items[i].net, layer=items[i].layer, xy_mm=items[i].points) for i in ids])

    for i, c in enumerate(items):
        if c.drill:
            check("via_outer", c.width, i)
            check("via_drill", c.drill, i)
        elif not kinds[i]:
            check("track", c.width, i)
            if c.net in pairs:
                check("pair_width", c.width, i)
    idx = Index(items)
    a, b = idx.tree.query(idx.shapes, predicate="dwithin", distance=2*idx.r.max()+max(limits.values()))
    mask = (a < b) & ((idx.layer[a] == idx.layer[b]) | (idx.h[a] > 0) | (idx.h[b] > 0))
    a, b = a[mask], b[mask]
    for i, j, dist in zip(a, b, sh.distance(idx.shapes[a], idx.shapes[b])):
        if kinds[i] < kinds[j]:
            i, j = j, i
        c, d = items[i], items[j]
        if c.drill and d.drill:
            check("hole_hole", dist-(c.drill+d.drill)/2, i, j)
        if c.net and c.net == d.net:
            continue
        sep = dist-(c.width+d.width)/2
        check(f"{TYPES[kinds[i]]}/{TYPES[kinds[j]]}", sep, i, j)
        if c.drill:
            check(f"Hole/{TYPES[kinds[j]]}", dist-(c.drill+d.width)/2, i, j)
        if d.drill:
            check("Hole/Via", dist-(d.drill+c.width)/2, j, i)
        if not kinds[i] and c.net in pairs and pairs[c.net] == pairs.get(d.net):
            check("pair_gap", sep, i, j)
    return dict(limits_mm=limits, below_minimum={k: counts[k] for k in limits}, worst=worst)


def export_rules(path, out, board, pads, process):
    raw = path.read_bytes()
    template = json.loads(raw)
    config = experimental_config(template, process)
    report = dict(template=path.name, sha256=hashlib.sha256(raw).hexdigest(),
                  scope="Default 1oz table applied to all routed layers. Counts per LINE, VIA, or primitive pair; "
                        "hole-to-copper is directional. No zones, masks, timing, impedance or native DRC.",
                  original=native_geometry_report(template, board, pads),
                  experimental=native_geometry_report(config, board, pads))
    if any(report["experimental"]["below_minimum"].values()):
        raise ValueError(f"Experimental spacing or size conflict: {report['experimental']['below_minimum']}")
    for name, data in ((NATIVE_NAME, config), ("process_rules.json", process), ("rule_review.json", report)):
        (out / name).write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    return report["original"]["below_minimum"]
