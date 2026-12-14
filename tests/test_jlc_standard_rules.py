import json
from pathlib import Path
import subprocess
import sys

import pytest

from pcb_grunt.adapters.jlc_escape import Bench
from pcb_grunt.escape_rules import TEMPLATE, jlc_bga_rules


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "work/rk3576/jlc_escape/ProPrj_RK3576_PDN_MAC_2026-12-14.epro2"
pytestmark = pytest.mark.skipif(not SOURCE.exists() or not TEMPLATE.exists(),
                                reason="Requires the local MAC board and mil template")


def test_standard_mil_profile():
    raw = TEMPLATE.read_bytes()
    original = json.loads(raw)
    board = Bench(SOURCE)
    config, rules = jlc_bga_rules(board, original)
    assert original == json.loads(raw)
    assert config["Physics"]["Differential Pair"] == original["Physics"]["Differential Pair"]
    assert config["Expansion"] == original["Expansion"] and config["Plane"] == original["Plane"]
    assert config["Physics"]["Track"]["copperThickness2oz"] == original["Physics"]["Track"]["copperThickness2oz"]
    via = config["Physics"]["Via Size"]["viaSize"]["form"]
    radius = rules["RADIUS", "viaSize"]["ruleContext"]
    assert 2 * radius["minInner"] == via["viaInnerdiameterMin"] == 11.811
    assert 2 * radius["minRadius"] == via["viaOuterdiameterMin"] == 17.7165
    assert 2 * radius["defInner"] == via["viaInnerdiameterDefault"] == 12.0078
    assert 2 * radius["defRadius"] == via["viaOuterdiameterDefault"] == 24.0158
    assert rules["OTHER", "otherClearance"]["ruleContext"]["holeClearance"] == 11.811
    for h, d in board.pcb:
        if h["type"] != "RULE" or "unit" not in d["ruleContext"]:
            continue
        key = tuple(json.loads(h["id"])[1:])
        ctx = rules[key]["ruleContext"]
        assert ctx["unit"] == "mil"
        if key[0] == "DIFFER_ENTAIL":
            assert ctx == dict(d["ruleContext"], unit="mil", toleranceUnit="mil")
        if key[1] == "copperThickness2oz":
            assert ctx == dict(d["ruleContext"], unit="mil")
    for profile, minimum in [("1oz", 4.0157), ("0.5oz", 4)]:
        track = "copperThickness" + profile
        safe = track if profile == "1oz" else "copperThicknessInner0.5oz"
        assert rules["TRACK", track]["ruleContext"]["track"]["content"][0]["stroMin"] == minimum
        assert config["Physics"]["Track"][track]["form"]["data"]["1"]["minValue"] == minimum
        table = rules["SAFE", safe]["ruleContext"]["safeSpacing"][0]["content"]
        assert table[0][0] == minimum
        assert table[-1][0] == table[-1][1] == table[-1][5] == 7.874
        assert table[-1][7] == 10
        assert table[5][0] == (4 if profile == "1oz" else 5.9843)
    assert board.pcb == Bench(SOURCE).pcb


def test_mil_copy_leaves_copper_unchanged(tmp_path):
    dest = tmp_path / "standard" / "standard.epro2"
    args = [sys.executable, "-B", str(ROOT / "scripts/rk3576_jlc_rules.py"), str(SOURCE), str(dest)]
    subprocess.run(args, check=True)
    subprocess.run([*args, "--check-only"], check=True)
    a, b = Bench(SOURCE), Bench(dest)
    changed = [old for old, new in zip(a.rows, b.rows, strict=True) if old != new]
    assert len(changed) == 17
    assert all(json.loads(row.split("||", 1)[0])["type"] == "RULE" for row in changed)
    assert list(a.geometry()) == list(b.geometry())
    assert a.pairs == b.pairs and a.pads == b.pads
    audit = json.loads((dest.parent / "review_mil.json").read_bytes())
    assert audit["unit"] == "mil" and not audit["fabrication_approved"]
    assert audit["rings_overlapping_pads"] == 0
    assert audit["thin_rings"] == audit["below_minimum"]["via_drill"] == audit["vias"] == 462
    assert audit["fixed_centers_trial"]["vias_near_foreign_pad"] > 0
    assert subprocess.run(args).returncode != 0
