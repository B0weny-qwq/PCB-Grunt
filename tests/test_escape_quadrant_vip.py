from collections import Counter
import json
from pathlib import Path
import subprocess
import sys

import pytest

from pcb_grunt.adapters.jlc_escape import Bench, MIL
from pcb_grunt.stage3_escape import Copper


ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "work/rk3576/jlc_escape"
SEED = BASE / "ProPrj_RK3576_Via157_Review_2026-12-14.epro2"
REF = Path("D:/Hardware/ProPrj_RK3576_public_copy_2026-12-14.epro2")


def test_only_owned_hole_center_can_enter_a_pad(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from rk3576_quadrant_vip import MilIndex, conflicts, hole

    pad = Copper("GND", 1, ((0, 0),), 9.449, role="pad")
    center = hole("GND", (0, 0))
    assert not conflicts(MilIndex([pad, center]))
    assert not conflicts(MilIndex([hole("GND", (3.5, 0)), pad]))
    assert conflicts(MilIndex([pad, hole("GND", (5, 0))]))
    assert conflicts(MilIndex([pad, hole("VCC", (0, 0))]))
    assert conflicts(MilIndex([center, hole("GND", (23.8, 0))]))


@pytest.mark.skipif(not SEED.exists() or not REF.exists(), reason="Requires local U1 and PCB5")
def test_quadrant_vip_archive(tmp_path):
    path = tmp_path / "VIP.epro2"
    args = [sys.executable, "-B", "scripts/rk3576_quadrant_vip.py", str(path)]
    subprocess.run(args, cwd=ROOT, check=True)
    subprocess.run([*args, "--verify"], cwd=ROOT, check=True)
    before, board = [Bench(p, expected_pairs=29) for p in (SEED, path)]
    assert board.pads == before.pads and board.pairs == before.pairs
    assert [b for h, b in board.pcb if h["type"] == "RULE"] == [
        b for h, b in before.pcb if h["type"] == "RULE"]
    report = json.loads(path.with_suffix(".json").read_bytes())
    pads = {p.ball: p for p in board.pads}
    vias = report["vias"]
    assert Counter((v["net"], tuple(v["xy"])) for v in vias) == Counter(
        (n, tuple(round(u/MIL, 6) for u in pts[0])) for n, _, pts, _, d in board.geometry() if d)
    for v in vias:
        p = pads[v["ball"]]
        x, y = (t/MIL for t in p.xy)
        dx, dy = v["xy"][0]-x, v["xy"][1]-y
        assert p.net and p.net == v["net"]
        if v["via_in_pad"]:
            assert dx*dx+dy*dy <= (p.diameter/(2*MIL))**2
        else:
            assert dx*x > 0 and dy*(1 if y >= -0.01 else -1) > 0
            if v["kind"] == "power":
                assert abs(dx) == pytest.approx(abs(dy))
    assert {"A3", "B3", "B5", "1P2", "1J20", "1W20", "AH28", "L28"} <= {
        v["ball"] for v in vias if v["via_in_pad"]}
    assert report["geometry"]["fixed_centers_trial"]["vias_near_foreign_pad"] == 0
    assert report["geometry"]["min_hole_edge_gap"] >= 11.811
    assert report["power"]["connected"] == 89
    assert report["ground"]["connected"] == 265
    assert set(report["ground"]["held"]) == {"1T1", "1N23", "2E7"}
    assert report["signals"]["connected"] >= 148
    assert report["signals"]["inversions"] == []
    assert all(pair["skew"] <= 10 for pair in report["signals"]["pairs"].values())
