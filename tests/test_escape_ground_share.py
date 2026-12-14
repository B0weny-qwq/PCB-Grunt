from collections import Counter
from itertools import combinations
import json
from math import dist
from pathlib import Path
import subprocess
import sys

import pytest

from pcb_grunt.adapters.env import find_kicad_cli
from pcb_grunt.adapters.jlc_escape import Bench, MIL
from pcb_grunt.escape_ground import components
from pcb_grunt.escape_render import artwork
from pcb_grunt.stage3_escape import Copper


ROOT = Path(__file__).resolve().parents[1]
FILES = ROOT / "work/rk3576/jlc_escape"
SEED = FILES / "ProPrj_RK3576_PowerOut_Review_2026-12-14.epro2"
SHARE = FILES / "ProPrj_RK3576_GroundShare_Review_2026-12-14.epro2"
MESH = FILES / "ProPrj_RK3576_GroundMesh_Review_2026-12-14.epro2"
RULES = FILES / "ProPrj_RK3576_NoGNDTracks_Review_2026-12-14.epro2"
pytestmark = pytest.mark.skipif(not (SEED.exists() and RULES.exists()), reason="Needs PowerOut and rule seed")


@pytest.fixture(scope="module")
def shared_board(tmp_path_factory):
    path = tmp_path_factory.mktemp("shared_ground") / "review.epro2"
    subprocess.run([sys.executable, "-B", "scripts/rk3576_ground_share.py", str(path)], cwd=ROOT, check=True)
    return path


@pytest.fixture(scope="module")
def mesh_board(tmp_path_factory):
    if not SHARE.exists():
        pytest.skip("Needs the packed GroundShare baseline")
    path = tmp_path_factory.mktemp("mesh_ground") / "mesh.epro2"
    subprocess.run([sys.executable, "-B", "scripts/rk3576_ground_mesh.py", str(path)], cwd=ROOT, check=True)
    return path


@pytest.fixture(scope="module")
def via_board(tmp_path_factory):
    if not MESH.exists():
        pytest.skip("Needs the packed GroundMesh baseline")
    path = tmp_path_factory.mktemp("via_profile") / "via157.epro2"
    cmd = [sys.executable, "-B", "scripts/rk3576_via_profile.py", str(path)]
    subprocess.run(cmd, cwd=ROOT, check=True)
    subprocess.run([*cmd, "--verify"], cwd=ROOT, check=True)
    return path


def test_via_profile_preserves_all_centers_and_non_via_rules(via_board):
    source, saved = (Bench(path, expected_pairs=29) for path in (MESH, via_board))
    assert source.pads == saved.pads and source.pairs == saved.pairs
    changed = Counter()
    for (h, old), (head, body) in zip(source.pcb, saved.pcb, strict=True):
        assert h == head
        if old == body:
            continue
        changed[h["type"]] += 1
        if h["type"] == "VIA":
            assert body == dict(old, viaDiameter=15.7) and body["holeDiameter"] == 12
        else:
            assert h["id"] == '["RULE","RADIUS","viaSize"]'
            assert body == dict(old, ruleContext=dict(old["ruleContext"], minRadius=7.85,
                                defRadius=7.85, minInner=6, defInner=6))
    assert changed == {"VIA": 190, "RULE": 1}
    config = json.loads(via_board.with_suffix(".rules.json").read_bytes())
    form = config["Physics"]["Via Size"]["viaSize"]["form"]
    for suffix in ("Min", "Default"):
        assert form["viaOuterdiameter"+suffix] == 15.7
        assert form["viaInnerdiameter"+suffix] == 12
    report = json.loads(via_board.with_suffix(".json").read_bytes())
    assert report["geometry"]["min_via_pad_gap"] == pytest.approx(5.165684)
    assert report["geometry"]["rings_overlapping_pads"] == 0
    assert report["via_counts"] == {"signal": 30, "ground": 80, "power": 80}
    assert {k: len(v) for k, v in report["ground_sites"].items()} == {
        "added": 17, "reused": 54, "no_top_lead": 9}


def test_mesh_reaches_outer_balls_without_changing_prior_copper(mesh_board):
    source, saved = (Bench(path, expected_pairs=29) for path in (SHARE, mesh_board))
    assert saved.rows[:source.stop] == source.rows[:source.stop]
    assert saved.rows[saved.stop:] == source.rows[source.stop:]
    assert saved.pads == source.pads and saved.pairs == source.pairs
    delta = Counter(saved.geometry()) - Counter(source.geometry())
    assert sum(count for (*_, drill), count in delta.items() if drill) == 17
    for net, layer, pts, width, drill in delta:
        assert net == "GND"
        if drill:
            assert layer == 0 and (width/MIL, drill/MIL) == pytest.approx((18, 12))
            assert min(dist(pts[0], p.xy)-(p.diameter+width)/2 for p in saved.pads) >= 4*MIL
        else:
            assert layer == 1 and round(width/MIL, 3) in (4.08, 5, 6, 8)
            dx, dy = (abs(x-y)/MIL for x, y in zip(*pts))
            assert min(dx, dy, abs(dx-dy)) <= .011

    balls = {p.xy: p.ball for p in saved.pads if p.net == "GND"}
    copper = [c for c in artwork(saved) if c.net == "GND" and c.layer in (0, 1)]
    lines = [c.shape for c in copper if len(c.points) > 1]
    assert not any(a.crosses(b) or a.overlaps(b) or a.equals(b) for a, b in combinations(lines, 2))
    attached = {}
    for index, ids in enumerate(components(copper)):
        group = [copper[i] for i in ids]
        if not any(len(c.points) > 1 for c in group):
            continue
        assert any(c.drill for c in group)
        attached.update({balls[c.points[0]]: index for c in group if c.role == "pad"})
    assert set(balls.values()) - attached.keys() == {"1T1", "1N23", "2E7", "1N2", "1R1", "1R2"}
    assert len(attached) == 262
    for a, b in (("2B5", "2B6"), ("2D3", "2E3"), ("2F4", "2G4"), ("2J5", "2K5"),
                 ("2D9", "2E9"), ("1P2", "1P4"), ("V28", "1P24")):
        assert attached[a] == attached[b]


def test_physical_ground_groups_and_copper_preservation(shared_board):
    source, saved = (Bench(path, expected_pairs=29) for path in (SEED, shared_board))
    assert saved.rows[:source.stop] == source.rows[:source.stop]
    assert saved.rows[saved.stop:] == source.rows[source.stop:]
    delta = Counter(saved.geometry()) - Counter(source.geometry())
    assert delta.total() == 114
    for net, layer, _, width, drill in delta:
        assert net == "GND"
        if drill:
            assert layer == 0 and (width/MIL, drill/MIL) == pytest.approx((18, 12))
        else:
            assert layer == 1 and width/MIL == pytest.approx(8)
    copper = [c for c in artwork(saved) if c.net == "GND" and c.layer in (0, 1)]
    balls = {p.xy: p.ball for p in saved.pads if p.net == "GND"}
    attached, counts = set(), Counter()
    for ids in components(copper):
        group = [copper[i] for i in ids]
        if not any(len(c.points) > 1 for c in group):
            continue
        pads = {balls[c.points[0]] for c in group if c.role == "pad"}
        counts[len(pads), sum(bool(c.drill) for c in group)] += 1
        attached.update(pads)
    assert counts == {(2, 1): 7, (3, 1): 2, (4, 2): 8, (5, 2): 4}
    assert len(attached) == 72 and "1N20" in attached
    assert attached.isdisjoint({"2E7", "1T1", "1N23"})


def test_smaller_ring_does_not_buy_another_escape(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import rk3576_ground_share as gnd
    board = Bench(SEED, expected_pairs=29)
    normal = gnd.solve(board, 6.9291)
    # Only change the new holes in memory; this diameter fails the project's via minimum.
    def small(net, xy, role):
        return Copper(net, 0, (xy,), 0.4/MIL, 0.3/MIL, role)
    monkeypatch.setattr(gnd, "via", small)
    trial = gnd.solve(board, 6.9291)
    assert Counter(c.points for c in normal) == Counter(c.points for c in trial)


@pytest.mark.skipif(not find_kicad_cli(), reason="KiCad CLI required for independent zone fill")
@pytest.mark.parametrize("plane", [15, 18])
@pytest.mark.parametrize("case", ["shared_board", "mesh_board", "via_board"])
def test_each_ground_plane_separately(request, case, tmp_path, monkeypatch, plane):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from rk3576_kicad_view import ORIGIN, kicad, write_board

    path = request.getfixturevalue(case)
    cases = [(SEED, 268, 33), (path, 196, 30)] if case == "shared_board" else [(path, 6, 9)]
    for path, expected, idle in cases:
        board = Bench(path, expected_pairs=29)
        board.pcb = [(h, b) for h, b in board.pcb if h["type"] != "POUR" or b["layerId"] == plane]
        dest = tmp_path / f"{path.stem}.kicad_pcb"
        report = dest.with_suffix(".json")
        write_board(board, dest, "#0B1720DA", False)
        kicad("drc", "--refill-zones", "--format", "json", "--units", "mils", "-o", report, dest)
        data = json.loads(report.read_bytes())
        # The visualization copy does not carry JLC spacing rules. Compare connectivity only.
        assert len(data["unconnected_items"]) == expected
        assert all("[GND]" in item["description"] for r in data["unconnected_items"] for item in r["items"])
        # With only one plane present, KiCad flags every retained via that has
        # no L1 lead. Check their locations, not just the number of warnings.
        def point(x, y):
            return round(x, 4), round(y, 4)
        vias, ends = set(), set()
        for net, _, pts, _, drill in board.geometry():
            if net == "GND":
                for x, y in pts:
                    (vias if drill else ends).add(point((ORIGIN+x)/MIL, (ORIGIN-y)/MIL))
        dangling = {point(**item["pos"]) for r in data["violations"] if r["type"].endswith("_dangling")
                    for item in r["items"] if "[GND]" in item["description"]}
        assert dangling == vias-ends and len(dangling) == idle
