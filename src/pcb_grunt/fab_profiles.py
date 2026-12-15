"""Process choices shared by the local GUI and the generic breakout CLI."""

from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .ir import StackupPreset


PROFILE_DIR = Path("output/fab-profiles")
MIL = 0.0254

# Symmetric JLCPCB table snapshots, https://jlcpcb.com/impedance (2026-12-15).
# Nominal thickness, outer-to-center dielectric tuples (material, mm, Dk).
STACKS = {
    "JLC06161H-3313A": (1.6, [("3313", .0994, 4.1), ("Core", .55, 4.6), ("2116", .1088, 4.16)]),
    "JLC06161H-3313": (1.6, [("3313", .0994, 4.1), ("Core", .55, 4.6), ("2116", .1088, 4.16)]),
    "JLC06161H-1080": (1.6, [("1080", .0764, 3.91), ("Core", .55, 4.6), ("7628", .2104, 4.4)]),
    "JLC06161H-7628": (1.6, [("7628", .2104, 4.4), ("Core", .4, 4.6), ("7628", .2028, 4.4)]),
    "JLC04161H-3313": (1.6, [("3313", .0994, 4.1), ("Core", 1.265, 4.6)]),
    "JLC04161H-7628": (1.6, [("7628", .2104, 4.4), ("Core", 1.065, 4.6)]),
    "JLC04161H-1080": (1.6, [("1080", .0764, 3.91), ("Core", 1.265, 4.6)]),
}


def catalog():
    return [{"code": code, "thickness": t, "count": len(half) * 2,
             "dielectrics": half + half[-2::-1]} for code, (t, half) in STACKS.items()]


class Process(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)

    name: str = Field(min_length=1, max_length=48)
    count: Literal[2, 4, 6, 8, 10, 12]
    thickness: float = Field(gt=0, le=6)
    outer: Literal[1, 2]
    inner: Literal[0.5, 1, 2]
    code: str
    vip: bool
    # Canonical units are mm, including fields displayed as mil in the UI.
    width: float
    gap: float
    normal: float
    drill: float
    pad: float
    holes: float
    copper: float
    vip_drill: float
    vip_pad: float

    def stackup(self) -> StackupPreset:
        if not self.name.strip():
            raise ValueError("请输入方案名")
        data = self.model_dump()
        if any(not .001 <= data[key] <= 10 for key in
               ("width", "gap", "normal", "drill", "pad", "holes", "copper", "vip_drill", "vip_pad")):
            raise ValueError("请检查工艺尺寸")
        lower = (.16 if self.count == 2 else .15) if self.outer == 2 else (.1 if self.count == 2 else .09)
        if min(self.width, self.gap) < lower or self.holes < .2:
            raise ValueError("请检查外层线宽、铜间距和孔边间距")
        if self.drill < .15 or (self.vip and not .15 <= self.vip_drill <= .55):
            raise ValueError("请检查机械孔径或盘中孔径")
        data["name"] = self.name.strip()
        if self.count == 2:
            data["inner"] = .5
        dielectric = []
        if self.code != "CUSTOM":
            stack = next((s for s in catalog() if s["code"] == self.code), None)
            if (not stack or self.count != stack["count"] or self.thickness != stack["thickness"]
                    or self.outer != 1 or self.inner != .5):
                raise ValueError("叠层编号与层数、板厚或铜厚不一致")
            dielectric = stack["dielectrics"]
        layers = []
        for i in range(self.count):
            outside = i in (0, self.count - 1)
            oz = self.outer if outside else self.inner
            layer = dict(name="F.Cu" if i == 0 else "B.Cu" if outside else f"In{i}.Cu",
                         jlceda_layer=(1 if i == 0 else 2) if outside else 14 + i,
                         role="SIGNAL" if outside else "GND" if i in (1, self.count - 2) else "SIGNAL_POWER",
                         copper_oz=oz, thickness_mm=.0152 if oz == .5 else .035 * oz)
            if dielectric and i:
                material, mm, dk = dielectric[i - 1]
                layer.update(dielectric_type=material, dielectric_above_mm=mm, dielectric_above_er=dk)
            layers.append(layer)
        if sum(layer["thickness_mm"] for layer in layers) >= self.thickness:
            raise ValueError("铜厚总和已达到板厚")
        dr = dict(min_clearance_mm=self.gap, min_trace_width_mm=self.width, safe_trace_width_mm=self.normal,
                  bga_neckdown_width_mm=self.width, bga_neckdown_clearance_mm=self.gap,
                  recommended_via_drill_mm=self.drill, recommended_via_pad_mm=self.pad,
                  min_via_drill_mm=min(self.drill, self.vip_drill) if self.vip else self.drill,
                  pofv_via_drill_mm=self.vip_drill, pofv_via_pad_mm=self.vip_pad,
                  min_hole_gap_mm=self.holes, min_hole_to_copper_mm=self.copper)
        for field in ("min_clearance", "min_trace_width", "safe_trace_width"):
            dr[field + "_mil"] = round(dr[field + "_mm"] / MIL, 8)
        digest = sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]
        return StackupPreset(id="fab_" + digest, description=self.name.strip(), vendor="JLCPCB",
                             code=self.code, copper_layers=self.count, board_thickness_mm=self.thickness,
                             layers=layers, allow_via_in_pad=self.vip, design_rules=dr, impedance_profiles={})

    @classmethod
    def from_stackup(cls, s: StackupPreset):
        dr = s.design_rules
        return cls(name=s.description, count=s.copper_layers, thickness=s.board_thickness_mm,
                   outer=int(s.layers[0].copper_oz), inner=s.layers[1].copper_oz if s.copper_layers > 2 else .5,
                   code=s.code, vip=s.allow_via_in_pad, width=dr.bga_neckdown_width_mm,
                   gap=dr.bga_neckdown_clearance_mm, normal=dr.safe_trace_width_mm,
                   drill=dr.recommended_via_drill_mm, pad=dr.recommended_via_pad_mm,
                   holes=dr.min_hole_gap_mm, copper=dr.min_hole_to_copper_mm,
                   vip_drill=dr.pofv_via_drill_mm, vip_pad=dr.pofv_via_pad_mm)


def read_profile(path: Path) -> Process:
    stack = StackupPreset.model_validate_json(path.read_bytes())
    process = Process.from_stackup(stack)
    if process.stackup() != stack or stack.id != path.stem:
        raise ValueError("工艺方案文件已改变，请重新应用方案")
    return process


def active_file(folder: Path = PROFILE_DIR) -> Path | None:
    pointer = folder / "active.txt"
    if not pointer.exists():
        return None
    key = pointer.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"fab_[0-9a-f]{16}", key):
        raise ValueError("工艺方案索引无效，请重新应用方案")
    path = folder / (key + ".json")
    if not path.is_file():
        raise ValueError("当前工艺方案缺失，请重新应用方案")
    read_profile(path)
    return path


def save_profile(folder: Path, process: Process, activate: bool) -> Path:
    stack = process.stackup()
    folder.mkdir(exist_ok=True, parents=True)
    dest = folder / (stack.id + ".json")
    # Profiles are immutable. Only the active pointer changes on Apply.
    try:
        with dest.open("x", encoding="utf-8") as stream:
            stream.write(stack.model_dump_json(indent=2))
    except FileExistsError:
        if StackupPreset.model_validate_json(dest.read_bytes()) != stack:
            raise ValueError("已保存的方案文件已被改动，请使用新的方案名")
    if activate:
        with NamedTemporaryFile(dir=folder, delete=False) as tmp:
            tmp.write(stack.id.encode("ascii"))
        Path(tmp.name).replace(folder / "active.txt")
    return dest


def native_dimensions(data: dict, oz: int) -> dict:
    """Project JLCEDA Pro outer-layer rules onto the solver's single L1 clearance."""
    key = f"copperThickness{oz}oz"
    spacing, physics = data["Spacing"], data["Physics"]
    safe = spacing["Safe Spacing"][key]
    line = physics["Track"][key]
    via = physics["Via Size"]["viaSize"]
    other = spacing["Other Spacing"]["otherClearance"]
    if any(r["unit"] != "mil" for r in (safe, line, via, other)):
        raise ValueError("仅支持以 mil 导出的嘉立创专业版规则")
    matrix = safe["tables"]["1"]["content"]
    track = line["form"]["data"]["1"]
    via = via["form"]
    objects = ("Track", "SMD Pad", "Via")

    def cell(row, col):
        return matrix[safe["row"].index(row)][safe["column"].index(col)]

    dims = dict(width=track["minValue"], normal=track["defaultValue"],
                gap=max(cell(a, b) for i, a in enumerate(objects) for b in objects[:i + 1]),
                copper=max(cell("Hole", b) for b in objects), holes=other["form"]["hole2Hole"],
                pad=via["viaOuterdiameterDefault"], drill=via["viaInnerdiameterDefault"])
    if not all(isinstance(v, (float, int)) and 0 < v < 400 for v in dims.values()):
        raise ValueError("规则尺寸无效")
    return {k: round(v * MIL, 10) for k, v in dims.items()}
