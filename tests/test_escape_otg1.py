from pathlib import Path
import math

import pytest

from pcb_grunt.adapters.jlc_escape import Bench, MIL
from pcb_grunt.adapters.rk3576_reference import pdn_artwork
from pcb_grunt.escape_otg1 import USB, USB_PAIRS, reference_sites, reroute, superspeed, variant
from pcb_grunt.escape_standard import MilIndex, scale


ROOT = Path(__file__).resolve().parents[1] / "work/rk3576"
SEED = ROOT / "jlc_escape/ProPrj_RK3576_12x18_DDR_Partial_2026-12-14.epro2"
REFERENCE = Path("D:/Hardware/ProPrj_RK3576_public_copy_2026-12-14.epro2")


def test_ss_polarity_clearance_and_common_section():
    pads = {"M28": (281.504,86.606), "M29": (303.154,86.606),
            "N28": (281.504,64.956), "N29": (303.154,64.956)}
    items = superspeed(pads)
    assert not MilIndex(items).clashes()
    assert len(items) == 4
    assert all(c.net.startswith("USB3_OTG1_SS") and not c.drill for c in items)
    legacy = superspeed(pads, legacy_guard=True)
    assert [c for c in legacy if c.net != "GND"] == items
    assert [c.drill for c in legacy if c.net == "GND"] == [12,0,12]
    for row, bus in (("M","SSRX"), ("N","SSTX")):
        pair = USB_PAIRS["USB3_OTG1_"+bus]
        p, n = [next(c for c in items if c.net==pair[leg]) for leg in ("p","n")]
        assert p.points[0] == pads[row+"28"] and n.points[0] == pads[row+"29"]
        assert p.layer == n.layer == 1 and p.width == n.width == 4.08
        assert p.points[-1][1] == n.points[-1][1]
        assert abs(p.shape.length-n.shape.length) == pytest.approx(8.1984, abs=1e-4)
        assert p.shape.distance(n.shape)-p.width == pytest.approx(6.745)
    with pytest.raises(ValueError):
        superspeed(dict(pads, M29=(300,86.606)))


@pytest.mark.skipif(not SEED.exists() or not REFERENCE.exists(), reason="Requires local reference and trial seed")
def test_transfer_and_pinmux_guards():
    board = Bench(SEED)
    example, names = pdn_artwork(REFERENCE)
    locked = ROOT / "rk3576_pinmux_locked.json"
    original = locked.read_bytes()
    trial = variant(board, locked, names)
    assert trial.ok and trial.assigned_count == 575 and trial.unused_count == 123
    assert set(trial.unused_balls) >= {"2T9","2T10"}
    assert all(not p.net for p in board.pads if p.ball in USB)
    with pytest.raises(ValueError):
        variant(board, locked, dict(names, M28=names["M29"]))
    with pytest.raises(ValueError):
        reference_sites(board, example, dict(names, B2=names["A2"]))
    sites = reference_sites(board, example, names)
    _, new = reroute(board, sites)
    vias = [scale(c,1/MIL) for c in new if c.drill]
    assert len(sites) == 4
    for net, pt in sites.items():
        assert any(c.net == net and math.dist(pt,c.points[0]) < 1e-5 for c in vias)
    for c in vias:
        assert c.drill == pytest.approx(12) and c.width == pytest.approx(18)
        assert not c.net.startswith("USB")
    assert original == locked.read_bytes()
