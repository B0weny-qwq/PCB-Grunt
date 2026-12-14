"""Offline reader / copy exporter for the RK3576 Stage 3 bench archive, not live projects."""

from __future__ import annotations

import hashlib
import json
import zipfile
from dataclasses import dataclass
from pathlib import Path

from ..ir import StackupPreset

MIL = 0.0254
COPPER = (1, 15, 16, 17, 18, 2)
# Only this disposable, single-component test PCB may have its routing replaced.
BASE_SHA256 = "275f3d31c8cc609422eb2461a6446f93d2dbd72ed68560f2d325dd405b2b617c"


@dataclass(frozen=True)
class Pad:
    ball: str
    net: str
    xy: tuple[float, float]
    diameter: float


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class Bench:
    """Local coordinates: mm, Y up, origin at the unrotated SoC."""

    def __init__(self, path: Path, *, expected_pairs: int = 26):
        self.path = path
        with zipfile.ZipFile(path) as z:
            self.member, = [name for name in z.namelist() if name.endswith(".epru")]
            self.rows = z.read(self.member).decode("utf-8").splitlines()
        records = [(json.loads(a), json.loads(b)) for a, b in
                   (s.removesuffix("|").split("||", 1) for s in self.rows)]
        headers = [i for i, (h, _) in enumerate(records) if h["type"] == "DOCHEAD"]
        (self.start, self.stop), = [
            (i, j) for i, j in zip(headers, headers[1:] + [len(records)])
            if records[i][1]["docType"] == "PCB" and
            any(h["type"] == "COMPONENT" for h, _ in records[i:j])
        ]
        self.pcb = records[self.start:self.stop]
        comp, = [b for h, b in self.pcb if h["type"] == "COMPONENT"]
        self.center = comp["x"], comp["y"]
        if comp["angle"] or comp["layerId"] != 1:
            raise ValueError("Expected unrotated U1 on top")
        footprint = {h["id"]: b for h, b in records[:self.start] if h["type"] == "PAD"}
        self.pads = []
        self.pairs = {}
        self.ports = {}
        for h, b in self.pcb:
            if h["type"] == "PAD_NET":
                _, _, number, pad_id = json.loads(h["id"])
                p = footprint[pad_id]
                xy = (p["centerX"] * MIL, p["centerY"] * MIL)
                self.pads.append(Pad(number, b["padNet"] or "", xy, p["defaultPad"]["width"] * MIL))
            if h["type"] == "NET" and b["differentialName"]:
                pair = self.pairs.setdefault(b["differentialName"], {})
                pair["p" if b["isPositiveNet"] else "n"] = json.loads(h["id"])[1]
            if h["type"] == "PAD":
                dx, dy = b["centerX"] - comp["x"], b["centerY"] - comp["y"]
                edge = ("W" if dx < 0 else "E") if abs(dx) > abs(dy) else ("S" if dy < 0 else "N")
                self.ports[b["netName"]] = edge
        if len(self.pads) != 698 or len(self.pairs) != expected_pairs:
            raise ValueError("Not the RK3576 698-ball bench")

    def check_inputs(self, locked: Path):
        if hashlib.sha256(self.path.read_bytes()).hexdigest() != BASE_SHA256:
            raise ValueError("Only the original rk3576_stage3_jlc.epro2 benchmark can be rerouted")
        lock = json.loads(locked.read_text(encoding="utf-8"))
        nets = {a["ball"]: ("GND" if a["group"] == "GND" else a["net"]) for a in lock["assignments"]}
        signals = {a["net"] for a in lock["assignments"] if a["group"] not in ("POWER", "GND")}
        if (not lock["ok"] or lock["chip"] != "RK3576" or signals != self.ports.keys()
                or len(signals) != 210 or nets != {p.ball: p.net for p in self.pads if p.net}
                or set(lock["unused_balls"]) != {p.ball for p in self.pads if not p.net}):
            raise ValueError("Pinmux lock and U1 net assignments differ")
        for name, pair in self.pairs.items():
            if set(pair) != {"p", "n"} or not set(pair.values()) <= signals:
                raise ValueError(f"Incomplete pair: {name}")

    def geometry(self):
        """Read back the actual line/via records, including the original board for comparison."""
        for h, b in self.pcb:
            if h["type"] not in ("LINE", "VIA"):
                continue
            def xy(prefix):
                return tuple((b[prefix + axis] - c) * MIL for axis, c in zip("XY", self.center))
            if h["type"] == "VIA":
                yield b["netName"], 0, (xy("center"),), b["viaDiameter"] * MIL, b["holeDiameter"] * MIL
            else:
                yield b["netName"], b["layerId"], (xy("start"), xy("end")), b["width"] * MIL, 0

    def copper_records(self, routes):
        def point(xy):
            return tuple(round(c + v / MIL, 6) for c, v in zip(self.center, xy))

        for item in routes:
            base = dict(partitionId="", groupId=0, netName=item.net, locked=False, zIndex=-1)
            width = round(item.width / MIL, 6)
            if item.drill:
                x, y = point(item.points[0])
                yield "VIA", dict(base, ruleName="", centerX=x, centerY=y, viaDiameter=width,
                       holeDiameter=round(item.drill / MIL, 6), viaType="NORMAL", topSolderExpansion=None,
                       bottomSolderExpansion=None, unusedInnerLayers=[], propagationDelay=0)
            else:
                for a, b in zip(item.points, item.points[1:]):
                    x, y = point(a)
                    end_x, end_y = point(b)
                    yield "LINE", dict(base, layerId=item.layer, startX=x, startY=y,
                           endX=end_x, endY=end_y, width=width)

    def export(self, out: Path, routes, stack: StackupPreset):
        if out.resolve() == self.path.resolve() or out.exists() and out.samefile(self.path):
            raise ValueError("Never overwrite the original archive")
        if hashlib.sha256(self.path.read_bytes()).hexdigest() != BASE_SHA256:
            raise ValueError("Unexpected source project")
        ticket = max(h["ticket"] for h, _ in self.pcb)
        rows = [s for s, (h, body) in zip(self.rows[self.start:self.stop], self.pcb)
                if h["type"] not in ("LINE", "VIA", "PAD")
                and not (h["type"] == "LAYER_PHYS" and 1000 <= body["zIndex"] <= 9000)]

        def append(kind, body, key=None):
            nonlocal ticket
            ticket += 1
            uid = key or hashlib.sha256(f"escape:{ticket}:{_json(body)}".encode()).hexdigest()[:16]
            rows.append(_json(dict(type=kind, ticket=ticket, id=uid)) + "||" + _json(body) + "|")

        def mil(mm):
            return round(mm / MIL, 6)

        # The source enabled inner signal layers but still described a two-layer physical stack.
        dielectric, = [b for h, b in self.pcb if h["type"] == "LAYER" and b["layerId"] == 361]
        for i, (lid, layer) in enumerate(zip(COPPER, stack.layers, strict=True)):
            z = 1000 + i * 2
            if i:
                sub = 360 + i
                if i > 1:
                    append("LAYER", dict(dielectric, layerId=sub, layerName=f"Dielectric{i}"),
                           _json(["LAYER", sub]))
                append("LAYER_PHYS", dict(material=layer.dielectric_type or "FR4",
                       thickness=mil(layer.dielectric_above_mm), permittivity=layer.dielectric_above_er,
                       lossTangent=None, isKeepIsland=False, zIndex=z - 1), _json(["LAYER_PHYS", sub]))
            append("LAYER_PHYS", dict(material=None, thickness=mil(layer.thickness_mm),
                   permittivity=None, lossTangent=None, isKeepIsland=False, zIndex=z if lid != 2 else 9000),
                   _json(["LAYER_PHYS", lid]))
        for kind, body in self.copper_records(routes):
            append(kind, body)
        # Only the outline is authored. The editor must refill and check the return planes.
        for lid in (15, 18):
            append("POUR", dict(partitionId="", groupId=0, netName="GND", layerId=lid, width=0.2,
                   name=f"GND_{lid}", order=0, path=[[2780, 2780, "L", 2780, 5220, 5220, 5220,
                   5220, 2780, 2780, 2780]], pourType=dict(pourType="SOLID", fineness=4),
                   keepIsland=False, locked=False, zIndex=-1))
        data = "\n".join(self.rows[:self.start] + rows + self.rows[self.stop:])
        with zipfile.ZipFile(self.path) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as dst:
            info = json.loads(src.read("project2.json"))
            info.update(title=out.stem, description="Local escape only. Refill GND and run DRC.")
            for name in src.namelist():
                if name == self.member:
                    dst.writestr(info["title"] + ".epru", data)
                elif name == "project2.json":
                    dst.writestr(name, json.dumps(info, ensure_ascii=False, indent=2))
                else:
                    dst.writestr(name, src.read(name))
