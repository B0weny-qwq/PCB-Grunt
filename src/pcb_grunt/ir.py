"""EDA-agnostic Intermediate Representation (PCB-IR) models."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


# ---------- Stage 2: Stackup & Fab Rules ----------

class FabDesignRules(BaseModel):
    min_trace_width_mm: float
    min_trace_width_mil: float
    safe_trace_width_mm: float
    safe_trace_width_mil: float
    min_clearance_mm: float
    min_clearance_mil: float
    bga_neckdown_width_mm: float
    bga_neckdown_clearance_mm: float
    min_via_drill_mm: float
    recommended_via_drill_mm: float
    recommended_via_pad_mm: float
    pofv_via_drill_mm: float
    pofv_via_pad_mm: float
    via_z_delay_ps_per_mm: float = 6.8


class LayerSpec(BaseModel):
    name: str
    jlceda_layer: int
    role: Literal["SIGNAL", "GND", "POWER", "SIGNAL_POWER"]
    copper_oz: float
    thickness_mm: float
    dielectric_above_mm: float | None = None
    dielectric_above_er: float | None = None
    dielectric_type: str | None = None
    er_eff: float | None = None
    prop_delay_ps_per_mm: float | None = None


class ImpedanceProfile(BaseModel):
    target_ohm: float
    outer_width_mil: float
    outer_width_mm: float
    outer_gap_mil: float | None = None
    outer_gap_mm: float | None = None
    inner_width_mil: float
    inner_width_mm: float
    inner_gap_mil: float | None = None
    inner_gap_mm: float | None = None
    notes: str = ""


class StackupPreset(BaseModel):
    id: str
    vendor: str
    code: str
    board_thickness_mm: float
    copper_layers: int
    pofv_free: bool
    description: str = ""
    design_rules: FabDesignRules
    layers: list[LayerSpec]
    impedance_profiles: dict[str, ImpedanceProfile]

    def layer_delay_ps_per_mm(self, layer_name: str) -> float:
        for layer in self.layers:
            if layer.name == layer_name and layer.prop_delay_ps_per_mm is not None:
                return layer.prop_delay_ps_per_mm
        # Fallback to inner stripline delay if unknown internal layer
        return 6.85


# ---------- Stage 1: Pinmux ----------

class PinDefinition(BaseModel):
    ball: str
    pin_name: str
    power_domain: str = ""
    allowed_voltages: list[str] = Field(default_factory=list)
    iomux_functions: list[str] = Field(default_factory=list)
    default_role: str = ""
    die_delay_ps: float = 0.0
    die_length_mm: float = 0.0


class PinAssignment(BaseModel):
    ball: str
    net: str
    function: str
    tier: Literal["PDN", "DDR_CLONE", "HS_DIFF", "HS_SE", "LS", "UNUSED"] = "LS"
    voltage: str | None = None
    group: str = ""
    notes: str = ""


class PinmuxViolation(BaseModel):
    kind: Literal["BALL_CONFLICT", "UNKNOWN_BALL", "INVALID_IOMUX", "VCCIO_VOLTAGE_MISMATCH", "MUX_CONTROLLER_CONFLICT"]
    severity: Literal["ERROR", "WARNING"] = "ERROR"
    detail: str
    balls: list[str] = Field(default_factory=list)


class PinmuxLockReport(BaseModel):
    chip: str
    ok: bool
    total_balls: int
    assigned_count: int
    unused_count: int
    domain_voltages: dict[str, list[str]] = Field(default_factory=dict)
    violations: list[PinmuxViolation] = Field(default_factory=list)
    assignments: list[PinAssignment] = Field(default_factory=list)
    unused_balls: list[str] = Field(default_factory=list)


# ---------- Stage 3: BGA Fanout & Reference DDR ----------

class BgaBall(BaseModel):
    ball: str
    x_mm: float
    y_mm: float
    diameter_mm: float = 0.25
    net: str = ""
    tier: Literal["PDN_GND", "PDN_PWR", "DDR_CLONE", "HS_DIFF", "HS_SE", "LS", "UNUSED"] = "LS"


class TrackSegment(BaseModel):
    net: str
    layer: str
    x1_mm: float
    y1_mm: float
    x2_mm: float
    y2_mm: float
    width_mm: float


class ViaItem(BaseModel):
    net: str
    x_mm: float
    y_mm: float
    drill_mm: float
    pad_mm: float
    via_type: Literal["THROUGH", "POFV", "MICROVIA"] = "POFV"
    start_layer: str = "F.Cu"
    end_layer: str = "B.Cu"


class CanvasNote(BaseModel):
    text: str
    x_mm: float
    y_mm: float
    layer: str = "Cmts.User"
    font_size_mm: float = 1.0


class BgaFanoutResult(BaseModel):
    chip: str
    stackup_id: str
    balls: list[BgaBall]
    vias: list[ViaItem]
    segments: list[TrackSegment]
    metrics: dict[str, Any] = Field(default_factory=dict)


# ---------- Stage 4: Timing & Pin Delay ----------

class PinDelayEntry(BaseModel):
    refdes: str
    ball: str
    net: str
    delay_ps: float
    length_mm: float | None = None


class TimingGroupSpec(BaseModel):
    name: str
    kind: Literal["DIFF_PAIR", "BYTE_LANE", "BUS_TO_REF"]
    reference_net: str | None = None
    nets: list[str]
    max_skew_ps: float
    notes: str = ""


class NetTimingAudit(BaseModel):
    net: str
    soc_delay_ps: float
    ic_delay_ps: float
    pcb_length_mm: float
    pcb_delay_ps: float
    via_count: int
    via_delay_ps: float
    total_delay_ps: float
    delta_to_ref_ps: float
    suggested_adjust_mil: float
    passed: bool
    layer_lengths_mm: dict[str, float] = Field(default_factory=dict)


class GroupTimingAudit(BaseModel):
    group: str
    kind: str
    reference_net: str
    reference_delay_ps: float
    max_skew_ps: float
    worst_delta_ps: float
    passed: bool
    nets: list[NetTimingAudit]


class TimingAuditReport(BaseModel):
    pcb_file: str
    stackup_id: str
    passed: bool
    failed_groups: int
    groups: list[GroupTimingAudit]
