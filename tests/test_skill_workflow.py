"""Exercise the same script and working-directory boundaries as the installed skill."""

import csv
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "scripts/pcb_workflow.py"
PACKAGE = ROOT / "scripts/package_skill.py"
STUDY = ROOT / "work/rk3576/jlc_escape"
BOARD = STUDY / "ProPrj_RK3576_CleanBGA_2026-12-14.epro2"


def invoke(cwd, *argv, script=RUN, code=0):
    proc = subprocess.run([sys.executable, "-B", script, *argv], cwd=cwd,
                          env={**os.environ, "PYTHONUTF8": "1", "CODEX_HOME": str(cwd)},
                          capture_output=True, encoding="utf-8", timeout=60)
    assert proc.returncode == code, (proc.stdout, proc.stderr)
    return proc


def test_pin_csv_round_trip_and_no_overwrite(tmp_path):
    draft = tmp_path / "draft.csv"
    draft.write_text("ball,net,function,tier,group,notes\na9,ETH0_MDIO,ETH0_MDIO_M0,HS_SE,ETH0,\"A,B\"\n",
                     encoding="utf-8-sig")
    args = ("pins", "--assignment", draft, "--out", "new pins")
    result = json.loads(invoke(tmp_path, *args).stdout)
    dest = tmp_path / "new pins"
    assert result["assigned_count"] == 1 and result["unused_count"] == 697
    assert result["missing_power_domain"] == ["A9"] and not result["unspecified_voltage"]
    assert json.loads((dest / "pinmux.json").read_bytes())["missing_power_domain"] == ["A9"]
    with (dest / "pinmap.csv").open(encoding="utf-8-sig", newline="") as stream:
        row, = csv.DictReader(stream)
    assert row["ball"] == "A9" and row["edge"] == "NORTH" and row["notes"] == "A,B"
    balls = json.loads((dest / "balls.json").read_bytes())["balls"]
    assert len(balls) == 698
    assert [b["net"] for b in balls if b["tier"] != "UNUSED"] == ["ETH0_MDIO"]
    invoke(tmp_path, *args, code=2)
    invoke(tmp_path, "pins", "--assignment", result["pinmap"], "--out", "second")
    assert (dest / "pinmux.json").read_bytes() == (tmp_path / "second/pinmux.json").read_bytes()


def test_voltage_conflict_stops_at_report(tmp_path):
    (tmp_path / "pinout.csv").write_text(
        "ball,pin_name,power_domain,voltage\nA1,TX,VCCIO,1.8V/3.3V\nA2,RX,VCCIO,1.8V/3.3V\n")
    (tmp_path / "draft.csv").write_text(
        "ball,net,function,voltage\nA1,TX,TX,3.3V\nA2,RX,RX,1.8V\n")
    result = invoke(tmp_path, "pins", "--chip", "example", "--pinout", "pinout.csv",
                    "--assignment", "draft.csv", "--out", "rejected", code=1)
    report = json.loads(result.stdout)
    assert not report["ok"]
    assert report["violations"][0]["kind"] == "VCCIO_VOLTAGE_MISMATCH"
    assert [p.name for p in (tmp_path / "rejected").iterdir()] == ["pinmux.json"]


def test_voltage_coverage_distinguishes_missing_domain_from_missing_request(tmp_path):
    (tmp_path / "pinout.csv").write_text("ball,pin_name,power_domain\nA1,TX,VCCIO\nA2,RX,\nA3,GND,\n")
    (tmp_path / "draft.csv").write_text(
        "ball,net,function,tier,voltage,group\nA1,TX,TX,LS,,\nA2,RX,RX,LS,1.8V,\nA3,GND,GND,PDN,,GND\n")
    proc = invoke(tmp_path, "pins", "--chip", "example", "--pinout", "pinout.csv",
                  "--assignment", "draft.csv", "--out", "pins")
    result = json.loads(proc.stdout)
    assert result["unspecified_voltage"] == ["A1"]
    assert result["missing_power_domain"] == ["A2"]


def test_local_binding_and_portable_package(tmp_path):
    invoke(tmp_path, "--install", script=PACKAGE)
    entry = tmp_path / "skills/pcb-grunt/scripts/pcb_workflow.py"
    invoke(tmp_path, "--install", script=PACKAGE, code=2)
    query = ("cli", "pinmux", "query", "USB3_OTG1")
    local = json.loads(invoke(tmp_path, *query, script=entry).stdout)
    invoke(tmp_path, "--archive", "bundle.zip", script=PACKAGE)
    with zipfile.ZipFile(tmp_path / "bundle.zip") as bundle:
        assert not bundle.testzip()
        for file in ("index.html", "app.css", "app.js", "icons.svg", "LICENSE-lucide"):
            assert "pcb-grunt/src/pcb_grunt/fab_web/" + file in bundle.namelist()
        assert "pcb-grunt/examples/rk3576-eth0.csv" in bundle.namelist()
        assert "pcb-grunt/PCB-Grunt.cmd" in bundle.namelist()
        assert not any("local-project" in n or "/work/" in n or n.endswith((".epro2", ".mp4"))
                       for n in bundle.namelist())
        bundle.extractall(tmp_path)
    portable = tmp_path / "pcb-grunt/scripts/pcb_workflow.py"
    assert local["count"] > 0
    assert json.loads(invoke(tmp_path, *query, script=portable).stdout) == local
    if BOARD.is_file():
        review = json.loads(invoke(tmp_path, "review", "--workspace", ROOT, script=portable).stdout)
        assert review["vias"] == 195 and review["signals"]["connected"] == 148


@pytest.mark.skipif(not BOARD.is_file(), reason="Requires the local CleanBGA study")
def test_study_readback_and_stale_report(tmp_path):
    result = json.loads(invoke(tmp_path, "review").stdout)
    assert result["direct_top"] == 103 and result["exits_by_layer"] == {"1": 103, "2": 45}
    assert result["signals"]["connected"] == 148 and result["signals"]["total"] == 217
    assert result["inversions"] is None and len(result["projected_crossings"]) > 0
    assert result["rule_issues"]["pair_width"] == 27 and not result["fabrication_approved"]
    for suffix in (".epro2", ".rules.json"):
        shutil.copyfile(BOARD.with_suffix(suffix), tmp_path / ("copy" + suffix))
    report = json.loads(BOARD.with_suffix(".json").read_bytes())
    report["ground"]["connected"] += 1
    (tmp_path / "copy.json").write_text(json.dumps(report))
    invoke(tmp_path, "review", "--board", "copy.epro2", code=2)
