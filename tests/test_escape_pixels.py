"""A round-ended copper stroke must not grow a bead at a JLC line junction."""

import math

import numpy as np
import pytest

from pcb_grunt.escape_render import plot
from pcb_grunt.stage3_escape import Copper


def test_net_colors_on_pads_are_opt_in():
    items = [Copper("UFS", 1, ((0, 0),), 0.24, role="pad"),
             Copper("UFS", 1, ((0, 0), (0.45, 0)), 0.09)]
    for mode, pad in [(False, (250, 48, 42)), (True, (255, 85, 173))]:
        img = plot(items, 1, (-0.5, -0.5, 0.5, 0.5), width=200, labels=False,
                   colors={"UFS": "#ff55ad"}, color_pads=mode)
        assert img.getpixel((100, 100)) == pad
        assert img.getpixel((160, 100)) == (255, 85, 173)


def corner_error(direction, turn, width):
    # Place the joint off the pixel grid as in the real mm-to-PNG transform.
    origin = np.array([0.0035, -0.0021])
    angles = np.array([direction + 4, direction + turn]) * math.pi / 4
    rays = np.column_stack([np.cos(angles), np.sin(angles)])
    a, b = map(tuple, origin + rays * 0.55)
    lines = [Copper("DQ", 1, (a, tuple(origin)), width), Copper("DQ", 1, (tuple(origin), b), width)]
    img = plot(lines, 1, (-0.8, -0.8, 0.8, 0.8), width=160, labels=False)

    # The red channel measures pixel coverage on the green PCB. Along the edge,
    # compare half-covered pixels against the exact distance to the two rays.
    coverage = np.array(img, dtype=float)[60:100, 60:100, 0] / 250
    y, x = np.mgrid[60:100, 60:100] + 0.5
    delta = np.stack([x-80, 80-y], axis=-1) - origin*100
    along = np.maximum(0, (delta @ rays.T).max(axis=-1))
    offset = np.sqrt(np.maximum(0, np.sum(delta**2, axis=-1) - along**2)) - width*50
    return max(offset[coverage >= 0.5].max(), -offset[coverage < 0.5].min())


@pytest.mark.parametrize("width", [0.09, 0.1041, 0.1143, 0.127, 0.1377])
def test_round_corners_have_no_excess_copper_pixels(width):
    errors = [corner_error(d, t, width) for d in range(8) for t in (-1, 1)]
    assert max(errors) < 0.2


def test_real_width_changes_survive_stroke_joining():
    lines = [
        Copper("PMIC_INT", 2, ((-0.6, 0), (0, 0)), 0.09),
        Copper("PMIC_INT", 2, ((0, 0), (0.6, 0)), 0.1377),
    ]
    img = plot(lines, 2, (-0.8, -0.4, 0.8, 0.4), width=320, labels=False)
    blue = np.asarray(img, dtype=float)[:, [100, 220], 2]
    widths = ((blue - 65) / (255 - 65)).sum(axis=0)
    assert widths == pytest.approx([0.09 * 200, 0.1377 * 200], abs=0.2)
