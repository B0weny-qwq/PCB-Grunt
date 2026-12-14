from collections import Counter
import json
from pathlib import Path
import subprocess
import sys

import pytest

from pcb_grunt.adapters.jlc_escape import Bench, MIL


ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "work/rk3576/jlc_escape"
PREVIOUS = BASE / "ProPrj_RK3576_PowerNear_Review_2026-12-14.epro2"
LOCK = BASE / "otg1_no_gnd_tracks/pinmux_otg1_trial.json"
SEED = BASE / "ProPrj_RK3576_NoGNDTracks_Review_2026-12-14.epro2"


@pytest.mark.skipif(not all(p.exists() for p in (PREVIOUS, LOCK, SEED)), reason="Requires RK3576 trial files")
@pytest.mark.parametrize("edge", [False, True])
def test_power_directions_and_fixed_copper(tmp_path, edge):
    output = tmp_path / "trial.epro2"
    args = [sys.executable, "-B", "scripts/rk3576_power_quadrants.py", str(output)]
    if edge:
        args.append("--allow-edge")
    subprocess.run(args, cwd=ROOT, check=True)
    before = Bench(PREVIOUS, expected_pairs=29)
    after = Bench(output, expected_pairs=29)
    power = {a["net"]: a["ball"] for a in json.loads(LOCK.read_bytes())["assignments"] if a["group"] == "POWER"}
    regular = {n for n, k in power.items() if k.startswith("2") and k != "2E6"}
    assert before.pads == after.pads and before.pairs == after.pairs
    assert [d for h, d in before.pcb if h["type"] == "RULE"] == [d for h, d in after.pcb if h["type"] == "RULE"]
    assert (Counter(g for g in before.geometry() if g[0] not in regular)
            == Counter(g for g in after.geometry() if g[0] not in regular))
    directions = Counter()
    leads, holes = {}, {}
    for net, layer, points, width, drill in after.geometry():
        if net not in regular:
            continue
        if drill:
            assert net not in holes and (drill/MIL, width/MIL) == pytest.approx((12, 18))
            holes[net] = points[0]
            continue
        assert net not in leads and layer == 1 and width/MIL == pytest.approx(8)
        (x, y), (u, v) = points
        assert (abs(u-x)/MIL, abs(v-y)/MIL) == pytest.approx((12.795, 12.795))
        assert (u-x)*x > 0 or (v-y)*y > 0
        if not edge:
            assert (u-x)*x > 0 and (v-y)*y > 0
        directions[u > x, v > y] += 1
        leads[net] = (u, v)
    assert leads == holes and len(holes) == (86 if edge else 78)
    assert {"UFS_AVDD1V8", "PLL_DVDD0V75"} <= leads.keys()
    if not edge:
        assert directions == {(False, True): 18, (True, True): 18, (False, False): 21, (True, False): 21}
