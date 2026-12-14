from pcb_grunt.escape_standard import MilIndex, scale, select, via
from pcb_grunt.stage3_escape import Choice, Copper
from pcb_grunt.adapters.jlc_escape import MIL


def test_clearances_mil():
    def hits(x, net):
        pad = Copper(net, 1, ((x,0),), 9.449, role="pad")
        return bool(MilIndex([via("GND", (0,0), "ground"), pad]).clashes())

    assert hits(17.7, "GND") and not hits(17.8, "GND")
    assert hits(18.5, "") and hits(18.5, "A") and not hits(18.6, "A")
    assert MilIndex([via("GND", (0,0), "ground"), via("GND", (23,0), "ground")]).clashes()
    assert not MilIndex([via("GND", (0,0), "ground"), via("GND", (24,0), "ground")]).clashes()
    scaled = scale(via("A", (0,0), "transition"), MIL)
    assert scaled.width == 18*MIL and scaled.drill == 12*MIL


def test_reference_order_across_layers():
    p, n = "LP4X_DQS0P_B", "LP4X_DQS0N_B"
    a = "LP4X_DQ0_B"
    ports = {k:"W" for k in (p,n,a)}
    targets = {k:dict(lane_mm=i, layer=2) for i,k in enumerate((p,n,a))}

    def line(net, layer, y):
        return Copper(net, layer, ((-320,y),(-370,y)),5,role="pair" if net!=a else "signal")

    pair = Choice((p,n),0,[line(p,2,0),line(n,2,12)])
    wrong = Choice(a,0,[line(a,1,6)])
    correct = Choice(a,5,[line(a,1,19)])
    assert select([pair,wrong,correct],ports,targets) == pair.copper+correct.copper
    assert select([pair,wrong],ports,targets) == pair.copper


def test_template_drill_to_smd_is_opt_in_and_pad_only():
    hole = via("GPU", (0, 0), "power")
    pad = Copper("GND", 1, ((12.795, 12.795),), 9.449, role="pad")
    trace = Copper("CSI", 1, ((18, 0), (25, 0)), 9.449)
    for a, b in ((hole, pad), (pad, hole)):
        index = MilIndex([a, b])
        assert index.clashes() and not index.clashes(hole_smd=6.9291)
        assert index.clashes()
    assert MilIndex([hole, trace]).clashes(hole_smd=6.9291)
    assert MilIndex([hole, via("GPU", (23, 0), "power")]).clashes(hole_smd=6.9291)
    assert MilIndex([hole, Copper("GPU", 1, ((17.7, 0),), 9.449, role="pad")]).clashes(hole_smd=6.9291)
