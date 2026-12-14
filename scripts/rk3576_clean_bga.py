"""Rebuild RK3576 BGA power & GND fanout: 45-deg dogbone first, strict cross-return, minimal last-resort VIP."""

import argparse
from collections import Counter, defaultdict
from dataclasses import replace
from hashlib import sha256
import heapq
from itertools import combinations
import json
import math
from math import dist
from pathlib import Path
import zipfile

import numpy as np
from ortools.sat.python import cp_model
import shapely as sh

from pcb_grunt.adapters.jlc_escape import Bench, MIL, _json
from pcb_grunt.escape_audit import audit_archive, contacts, physical_exits, reachable
from pcb_grunt.escape_ground import components, direction as dir8
from pcb_grunt.escape_order import inversions, projected_crossings
from pcb_grunt.escape_render import artwork
from pcb_grunt.escape_standard import GAP, HOLE_CU, HOLE_GAP, MilIndex, REVIEW, links, scale
from pcb_grunt.stage3_escape import Copper, frame
from rk3576_ground_mesh import distances
from rk3576_ground_share import bank, holes, mil
from rk3576_jlc_rules import review
from rk3576_otg1 import write_archive
from rk3576_power_quadrants import ROOT, direction, supplies
from rk3576_quadrant_vip import hole, local, owner, point
from rk3576_via_profile import OUTER


SOURCE = ROOT / "ProPrj_RK3576_Direct_R3_2026-12-14.epro2"
HOLE_SMD = 6.9291
PLANE_GAP = 10.0


def is_core_2x(ball):
    return ball.startswith("2") and len(ball) >= 3 and ball[1] in "ABCDEFGHJKLMNP"


def is_south_2x(ball):
    return ball.startswith("2") and not is_core_2x(ball)


def in_cross_channel(xy):
    """Preserve central + cross corridor: vertical |x|<20, horizontal y in (-30, 5)."""
    x, y = xy
    return abs(x) < 20.0 or (-30.0 < y < 5.0)


def strict_conflicts(idx, fixed=None, *, allow_vip=False, hole_gap=HOLE_GAP):
    other = fixed if fixed is not None else idx
    bad = idx.clashes(fixed, hole_smd=HOLE_SMD, hole_gap=hole_gap)
    if not allow_vip:
        return bad
    return [(i, j) for i, j in bad if not owner(idx.items[i], other.items[j])]


def main_ground_plane(non_gnd_vias, plane_gap=PLANE_GAP):
    """Compute the main connected L2/L5 GND copper polygon outside non-GND via antipads."""
    bga_box = sh.box(-420, -420, 420, 420)
    antipads = sh.unary_union([
        sh.Point(c.points[0]).buffer(c.width / 2 + plane_gap)
        for c in non_gnd_vias if c.drill
    ])
    plane = bga_box.difference(antipads)
    parts = list(plane.geoms) if plane.geom_type == "MultiPolygon" else [plane]
    main = max(parts, key=lambda g: g.area)
    return main, antipads, len(parts)


def astar_nonvip_via(pad, fixed_idx, *, width=6.0, radius=82, main_plane=None, forbid_cross=False):
    """Find shortest legal L1 path from pad to a non-VIP 15.7/12 mil via."""
    a = x, y = mil(pad.xy)
    size = radius * 2 + 1
    gx, gy = np.ogrid[-radius:radius + 1, -radius:radius + 1]
    open_ = (gx * gx + gy * gy) < (radius - 1) ** 2
    drill = open_.copy()
    if forbid_cross:
        drill &= (np.abs(x + gx) >= 20.0) & ~(((y + gy) > -30.0) & ((y + gy) < 5.0))
    near = fixed_idx.tree.query(sh.Point(a), predicate="dwithin", distance=radius + 26)
    for i in near:
        c = fixed_idx.items[i]
        same = (c.net == pad.net)
        if same and c.role == "pad":
            # Never allow via ring within 4 mil of even same-net pad (0 VIP)
            dx = x + gx - c.points[0][0]
            dy = y + gy - c.points[0][1]
            drill &= (dx * dx + dy * dy) >= (OUTER / 2 + c.width / 2 + 4.0 + 0.05) ** 2
            continue
        if same and not c.drill:
            continue
        copper = 4.0 if c.drill or c.role == "pad" else GAP
        r = max(c.width / 2 + copper, c.drill / 2 + HOLE_CU if c.drill else 0)
        via_limit = max(OUTER / 2 + r, 6.0 + c.width / 2 + (HOLE_SMD if c.role == "pad" else HOLE_CU))
        if c.drill:
            via_limit = max(via_limit, 12.0 + HOLE_GAP)
        if same and c.drill:
            via_limit = 12.0 + HOLE_GAP
        x0, y0, x1, y1 = c.shape.bounds
        ii = slice(max(0, int(x0 - x + radius) - 26), min(size, int(x1 - x + radius) + 27))
        jj = slice(max(0, int(y0 - y + radius) - 26), min(size, int(y1 - y + radius) + 27))
        dx = x + gx[ii] - c.points[0][0]
        dy = y + gy[:, jj] - c.points[0][1]
        if len(c.points) == 2:
            u, v = (e - s for s, e in zip(*c.points))
            k = np.clip((u * dx + v * dy) / (u * u + v * v), 0, 1)
            dx, dy = dx - u * k, dy - v * k
        d2 = dx * dx + dy * dy
        drill[ii, jj] &= d2 >= (via_limit + 0.05) ** 2
        if not same and c.layer in (0, 1):
            open_[ii, jj] &= d2 >= (r + width / 2 + 0.05) ** 2
    open_[radius, radius] = True
    if not drill.any():
        return None
    open_f, drill_f = open_.ravel(), drill.ravel()
    steps = [size, size + 1, 1, 1 - size, -size, -1 - size, -1, size - 1]
    start = radius * (size + 1)
    heap = [(0, start, -1)]
    seen = {start: (0, None, -1)}
    while heap:
        cost, pos, turn = heapq.heappop(heap)
        if cost != seen[pos][0]:
            continue
        if cost > 1350:
            break
        if drill_f[pos]:
            node = pos
            path = []
            last = None
            while node != start:
                _, prev, d = seen[node]
                if node == pos or d != last:
                    path.append(point((x + node // size - radius, y + node % size - radius)))
                last = d
                node = prev
            path = tuple([a, *reversed(path)])
            if main_plane is not None and not main_plane.contains(sh.Point(path[-1])):
                continue
            its = [hole(pad.net, path[-1]), Copper(pad.net, 1, path, width, role="lead")]
            if not strict_conflicts(MilIndex(its), fixed_idx, allow_vip=False):
                return path, its
            continue
        for d in (range(8) if turn == -1 else (turn, (turn - 1) % 8, (turn + 1) % 8)):
            nxt = pos + steps[d]
            if not open_f[nxt]:
                continue
            new = cost + (14 if d % 2 else 10) + (45 if turn >= 0 and d != turn else 0)
            if nxt not in seen or new < seen[nxt][0]:
                seen[nxt] = (new, pos, d)
                heapq.heappush(heap, (new, nxt, d))
    return None


def solve_power(board, pads_items, sig_items, power):
    """Stage 1: 100% 0-VIP 45-deg dogbone power fanout with strict cross-return channel."""
    fixed_sig = MilIndex(pads_items + sig_items)
    core_pads = [p for p in board.pads if p.net in power and is_core_2x(p.ball) and p.ball not in REVIEW]

    opts = []
    for p in core_pads:
        a = x, y = mil(p.xy)
        sx, sy = direction(x, y)
        col = int(p.ball[2:])
        # Strict cross-return: sy NEVER flips! Col 6 NEVER flips right, Col 7 NEVER flips left!
        # In the NW upper quadrant (rows 2A..2G, cols 1..5 except 2G5 next to 2G6 and 2C3 which
        # opens a 15.5 mil north L2/L5 ground bridge into the 2D3/2E3 pocket), fan uniformly NE!
        nw_ne = (p.ball[1] in "ABCDEFG" and col <= 5 and p.ball not in ("2G5", "2C3"))
        if nw_ne:
            dxs = [1, -1]
        elif col in (1, 2, 3, 10, 11, 12):
            dxs = [sx, -sx]
        else:
            dxs = [sx]
        for dx in dxs:
            b = point((x + dx * 12.795, y + sy * 12.795))
            if in_cross_channel(b):
                continue
            its = [hole(p.net, b), Copper(p.net, 1, (a, b), 8, role="power_lead")]
            if not strict_conflicts(MilIndex(its), fixed_sig, allow_vip=False):
                prefer = 1 if nw_ne else sx
                cost = 0 if dx == prefer else 10
                opts.append((p.ball, its, cost))

    model = cp_model.CpModel()
    vs = [model.new_bool_var(f"p{i}") for i in range(len(opts))]
    by_ball = defaultdict(list)
    for i, (ball, _, _) in enumerate(opts):
        by_ball[ball].append(vs[i])
    idx = MilIndex([c for _, its, _ in opts for c in its])
    ids = [i for i, (_, its, _) in enumerate(opts) for _ in its]
    for i, j in sorted({(ids[i], ids[j]) for i, j in strict_conflicts(idx, allow_vip=False)}):
        if i != j and opts[i][0] != opts[j][0]:
            model.add_at_most_one(vs[i], vs[j])
    for p in core_pads:
        model.add_exactly_one(by_ball[p.ball])
    model.minimize(sum(cost * v for (_, _, cost), v in zip(opts, vs)))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_deterministic_time = 5
    if solver.solve(model) not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise ValueError("No 0-VIP core power assignment")
    power_sites = {
        ball: its for (ball, its, _), v in zip(opts, vs) if solver.value(v)
    }

    # Outer power balls: 1U20, 1W20 (short 8-mil non-VIP dogbones into open 1V20 row)
    pads_by_ball = {p.ball: p for p in board.pads}
    core_copper = [c for its in power_sites.values() for c in its]
    fixed_cp = MilIndex(pads_items + sig_items + core_copper)
    uw_opts = defaultdict(list)
    for bname in ("1U20", "1W20"):
        p = pads_by_ball[bname]
        a = x, y = mil(p.xy)
        sx, sy = direction(x, y)
        for u in range(-22, 24, 1):
            for v in range(-26, 26, 1):
                r = math.hypot(u, v)
                if r < 16.6 or r > 28:
                    continue
                b = point((x + u, y + v))
                for path in links(a, b):
                    its = [hole(p.net, b), Copper(p.net, 1, path, 8, role="power_lead")]
                    if not strict_conflicts(MilIndex(its), fixed_cp, allow_vip=False):
                        is45 = (len(path) == 2 and abs(u) == abs(v))
                        out = (u * sx >= 0 and v * sy >= 0)
                        cost = round(r * 2) + (0 if is45 else 15) + (0 if out else 20) + (len(path) - 2) * 12
                        uw_opts[bname].append((cost, its))
        uw_opts[bname].sort(key=lambda t: t[0])

    best_uw = None
    for cu, iu in uw_opts["1U20"][:60]:
        idx_u = MilIndex(iu)
        for cw, iw in uw_opts["1W20"][:60]:
            if not strict_conflicts(idx_u, MilIndex(iw), allow_vip=False):
                if best_uw is None or cu + cw < best_uw[0]:
                    best_uw = (cu + cw, iu, iw)
    if not best_uw:
        raise ValueError("No non-VIP pair for 1U20/1W20")
    power_sites["1U20"] = best_uw[1]
    power_sites["1W20"] = best_uw[2]

    # 1J20 (VCCIO0_VCC1V8): non-VIP 6-mil north corridor escape (0 power VIP across entire BGA!)
    fixed_no_j20 = MilIndex(pads_items + sig_items + [c for its in power_sites.values() for c in its])
    j20_pad = pads_by_ball["1J20"]
    j20_res = None
    for w in (8.0, 6.0, 5.0):
        j20_res = astar_nonvip_via(j20_pad, fixed_no_j20, width=w, radius=85, forbid_cross=True)
        if j20_res:
            break
    if not j20_res:
        raise ValueError("1J20 non-VIP escape failed")
    power_sites["1J20"] = [j20_res[1][0], replace(j20_res[1][1], role="power_lead")]
    return power_sites


def build_gnd_links(balls, pads_by_ball, fixed_idx, *, max_dist=46.0, allow_jog=True):
    """Build legal L1 GND pad-to-pad link candidates avoiding fixed copper."""
    xy = {k: mil(pads_by_ball[k].xy) for k in balls}
    adj = defaultdict(list)
    for ak, bk in combinations(sorted(balls), 2):
        a, b = xy[ak], xy[bk]
        d = dist(a, b)
        if d > max_dist:
            continue
        dx, dy = b[0] - a[0], b[1] - a[1]
        cand_paths = list(links(a, b))
        delta = abs(dx) - abs(dy)
        if 0.02 <= abs(delta) < 4.0 and min(abs(dx), abs(dy)) >= 18.0:
            ux = delta * (1 if dx > 0 else -1) if delta > 0 else 0
            uy = -delta * (1 if dy > 0 else -1) if delta < 0 else 0
            cand_paths.append((a, point((a[0] + ux, a[1] + uy)), b))
            cand_paths.append((a, point((b[0] - ux, b[1] - uy)), b))
        if allow_jog and (abs(dx) < 0.05 or abs(dy) < 0.05) and 21.0 < d < 26.5:
            for side in (-6, 6):
                u, v = (6, side) if abs(dx) > abs(dy) else (side, 6)
                s, t = (-6, side) if abs(dx) > abs(dy) else (side, -6)
                cand_paths.append((a, point((a[0] + u, a[1] + v)), point((b[0] + s, b[1] + t)), b))
        best = None
        for w in (8.0, 6.0, 5.0, 4.08):
            valid = []
            for path in cand_paths:
                ln = Copper("GND", 1, path, w, role="bridge")
                if not strict_conflicts(MilIndex([ln]), fixed_idx, allow_vip=False):
                    cost = ln.shape.length + 12 * (len(path) - 2) + 8 * (8.0 - w)
                    valid.append((cost, ln))
            if valid:
                valid.sort(key=lambda t: (t[0], t[1].points))
                best = valid[0][1]
                break
        if best is not None:
            adj[ak].append((bk, best))
            adj[bk].append((ak, best))
    return adj


def solve_gnd_stage(balls, pads_by_ball, fixed_items, main_plane, *, stage_name,
                    prefer_core_cross=False, allow_last_resort_vip=False,
                    extra_anchored_balls=None, via_cost=85, dist_tiers=((26.5, 18), (44.0, 90), (68.0, 350), (140.0, 1500), (1000.0, 20000))):
    """Select clean non-VIP 45-deg GND vias via CP-SAT, then wire clean minimal L1 bars."""
    fixed_idx = MilIndex(fixed_items)
    ball_set = set(balls)
    xy = {k: mil(pads_by_ball[k].xy) for k in balls}
    extra_anchored_balls = set(extra_anchored_balls or ())

    # 1. Generate clean NON-VIP via candidates for every ball in this stage
    via_opts = []  # (ball, [via, lead?], cost, is_vip)
    for k in sorted(balls):
        p = pads_by_ball[k]
        a = x, y = xy[k]
        sx, sy = direction(x, y)
        core_like = is_core_2x(k) or is_south_2x(k)
        if core_like:
            steps = (12.795,)
            col = int(k[2:])
            dirs = [(sx, sy)]
            if col not in (6, 7):
                dirs.append((-sx, sy))
        else:
            steps = (12.795, 11.811, 10.825, 13.5, 15.0, 17.0, 18.0)
            dirs = [(sx, sy), (-sx, sy), (sx, -sy), (-sx, -sy)]

        ball_cands = []
        for dx, dy in dirs:
            for st in steps:
                b = point((x + dx * st, y + dy * st))
                if prefer_core_cross and in_cross_channel(b):
                    continue
                if main_plane is not None and not main_plane.contains(sh.Point(b)):
                    continue
                for w in (8.0, 6.0, 5.0):
                    its = [hole("GND", b), Copper("GND", 1, (a, b), w, role="lead")]
                    if not strict_conflicts(MilIndex(its), fixed_idx, allow_vip=False):
                        outward = (dx == sx and dy == sy)
                        c_dir = 0 if outward else (12 if dy == sy else 22)
                        c_step = round(abs(st - (12.795 if core_like else 11.811)) * 2)
                        cost = c_dir + c_step + round((8.0 - w) * 6)
                        ball_cands.append((cost, its))
                        break
        # Deduplicate close sites per ball, keep best 6
        ball_cands.sort(key=lambda t: (t[0], t[1][0].points[0]))
        picked = []
        for cost, its in ball_cands:
            pt = its[0].points[0]
            if all(dist(pt, q[1][0].points[0]) >= 3.0 for q in picked):
                picked.append((cost, its))
            if len(picked) >= 6:
                break
        for cost, its in picked:
            via_opts.append((k, its, cost, False))

        # Special known clean non-VIP dogbone for C1 (fractional offset clearing DQ8_B/DQ15_B)
        if k == "C1":
            path = (a, (-322.746, 281.496), (-327.996, 286.746))
            its = [hole("GND", path[-1]), Copper("GND", 1, path, 8.0, role="lead")]
            if not strict_conflicts(MilIndex(its), fixed_idx, allow_vip=False):
                via_opts.append((k, its, 15, False))

        # Special non-VIP shared bridge for 2U5 -> 2R5's SW dogbone site (-51.181, -217.519)
        if k == "2U5":
            site = (-51.181, -217.519)
            path = (a, (-38.386, -247.114), (-51.181, -234.319), site)
            its = [hole("GND", site), Copper("GND", 1, path, 6.0, role="lead")]
            if not strict_conflicts(MilIndex(its), fixed_idx, allow_vip=False):
                via_opts.append((k, its, 35, False))

    # 2. Build L1 pad-to-pad link graph (straight/45-deg strongly preferred; gentle 45-deg bypass only when blocked)
    graph_balls = sorted(ball_set | extra_anchored_balls)
    adj = build_gnd_links(graph_balls, pads_by_ball, fixed_idx, max_dist=46.0, allow_jog=True)

    # Check which components of `balls` lack both a non-VIP via candidate AND a path to extra_anchored_balls
    has_via = {k for k, _, _, _ in via_opts}
    # Compute shortest L1 distances among graph_balls
    def l1_dists(sources):
        dmap = {s: 0.0 for s in sources}
        pq = [(0.0, s) for s in sources]
        heapq.heapify(pq)
        while pq:
            d, u = heapq.heappop(pq)
            if d > dmap[u]:
                continue
            for v, ln in adj[u]:
                nd = d + ln.shape.length
                if nd < dmap.get(v, float("inf")):
                    dmap[v] = nd
                    heapq.heappush(pq, (nd, v))
        return dmap

    reach_now = l1_dists(has_via | extra_anchored_balls)
    missing = sorted(k for k in balls if k not in reach_now)
    # For any ball/component without direct 45-deg non-VIP via, run A* non-VIP search!
    if missing:
        seen_m = set()
        for k in missing:
            if k in seen_m:
                continue
            # Find connected component of missing balls
            comp = []
            q = [k]
            seen_m.add(k)
            while q:
                u = q.pop()
                comp.append(u)
                for v, _ in adj[u]:
                    if v in ball_set and v not in seen_m and v not in reach_now:
                        seen_m.add(v)
                        q.append(v)
            found_nonvip = False
            for ck in sorted(comp):
                for w in (8.0, 6.0, 5.0, 4.08):
                    res = astar_nonvip_via(pads_by_ball[ck], fixed_idx, width=w, radius=68,
                                           main_plane=main_plane, forbid_cross=prefer_core_cross)
                    if res:
                        path, its = res
                        cost = 25 + round(its[1].shape.length) + round((8.0 - w) * 8)
                        via_opts.append((ck, its, cost, False))
                        found_nonvip = True
                        break
                if found_nonvip:
                    break
            if not found_nonvip and allow_last_resort_vip:
                # LAST RESORT ONLY: perimeter ball completely boxed in on all sides!
                for ck in sorted(comp):
                    p = pads_by_ball[ck]
                    a = mil(p.xy)
                    for dx, dy in ((0, 0), (-2, -1), (2, 1), (-1, 0), (1, 0), (0, 1), (0, -1)):
                        b = point((a[0] + dx, a[1] + dy))
                        if dist(a, b) > p.diameter / (2 * MIL) - 0.1:
                            continue
                        if main_plane is not None and not main_plane.contains(sh.Point(b)):
                            continue
                        its = [hole("GND", b)]
                        if not strict_conflicts(MilIndex(its), fixed_idx, allow_vip=True):
                            via_opts.append((ck, its, 30000 + round(dist(a, b) * 10), True))
                            break

    # 3. Precompute distances from each candidate via option to every ball in `balls`
    # Include both the owner ball `ok` AND any adjacent GND ball with a legal straight stub to `via_pt`
    # (e.g. 2D3 sharing 2E3's NE via at (-76.771, 63.981)).
    owner_balls = sorted({k for k, _, _, _ in via_opts})
    reach_from = {k: l1_dists([k]) for k in owner_balls}
    reach_anchored = l1_dists(extra_anchored_balls) if extra_anchored_balls else {}
    opt_direct = []  # per via_opt index: dict of {ball: stub_len}
    for ok, its, _, is_vip in via_opts:
        vp = its[0].points[0]
        lead_len = its[1].shape.length if len(its) > 1 else dist(xy[ok], vp)
        dmap = {ok: lead_len}
        if not is_vip:
            for bk in balls:
                if bk == ok:
                    continue
                d_bv = dist(xy[bk], vp)
                if d_bv <= 20.0:
                    ln = Copper("GND", 1, (xy[bk], vp), 8.0, role="lead")
                    if not strict_conflicts(MilIndex([ln]), fixed_idx, allow_vip=False):
                        dmap[bk] = ln.shape.length
        opt_direct.append(dmap)
    # Precompute reach_from for any directly-stubbed balls too
    for dmap in opt_direct:
        for bk in dmap:
            if bk not in reach_from:
                reach_from[bk] = l1_dists([bk])

    # 4. CP-SAT selection of vias
    model = cp_model.CpModel()
    vs = [model.new_bool_var(f"g{i}") for i in range(len(via_opts))]
    by_ball = defaultdict(list)
    for i, (k, _, _, _) in enumerate(via_opts):
        by_ball[k].append(vs[i])
    for group in by_ball.values():
        model.add_at_most_one(group)

    # Mutual via conflicts (note: two balls can share an identical site only by selecting one of them)
    idx = MilIndex([c for _, its, _, _ in via_opts for c in its])
    ids = [i for i, (_, its, _, _) in enumerate(via_opts) for _ in its]
    for i, j in sorted({(ids[i], ids[j]) for i, j in strict_conflicts(idx, allow_vip=True)}):
        if i != j and via_opts[i][0] != via_opts[j][0]:
            model.add_at_most_one(vs[i], vs[j])
    # Also prevent duplicate identical via centers across options
    by_center = defaultdict(list)
    for i, (_, its, _, _) in enumerate(via_opts):
        by_center[its[0].points[0]].append(i)
    for group in by_center.values():
        if len(group) > 1:
            model.add_at_most_one(vs[i] for i in group)

    costs = [(via_cost + cost) * v for (_, _, cost, _), v in zip(via_opts, vs)]
    for k in sorted(balls):
        anc_d = reach_anchored.get(k, 1e9)
        opt_dists = []
        for i, dmap in enumerate(opt_direct):
            best_d = min((slen + reach_from[bk].get(k, 1e9) for bk, slen in dmap.items()), default=1e9)
            if best_d < 1e8:
                opt_dists.append((i, best_d))
        if anc_d >= 1e8 and opt_dists:
            model.add_bool_or([vs[i] for i, _ in opt_dists])
        for limit, penalty in dist_tiers:
            if anc_d <= limit:
                continue
            near_vars = [vs[i] for i, d in opt_dists if d <= limit]
            miss = model.new_bool_var(f"{k}_{limit}")
            model.add_bool_or([*near_vars, miss])
            costs.append(penalty * miss)

    model.minimize(sum(costs))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_deterministic_time = 8
    status = solver.solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise ValueError(f"No GND via assignment in stage {stage_name}")

    chosen_vias = {}  # ball -> items
    vip_used = []
    for (k, its, _, is_vip), v in zip(via_opts, vs):
        if solver.value(v):
            chosen_vias[k] = its
            if is_vip:
                vip_used.append(k)

    # 5. Wire clean L1 GND bars!
    # Rebuild pad-to-pad links now checking that bars don't clash with foreign copper
    # (same-net GND vias are legal to connect to, we just avoid cutting across non-endpoint vias cleanly)
    via_copper = [c for its in chosen_vias.values() for c in its]
    # Also allow direct clean 45-deg / straight link from a GND pad directly to a nearby chosen GND via!
    # First: connect via shortest-path forest over `adj` (filtering out bars that visually cross a via stub badly)
    chosen_via_pts = [its[0].points[0] for its in chosen_vias.values()]
    chosen_lead_shapes = [its[1].shape for its in chosen_vias.values() if len(its) > 1]

    # Build clean bar graph: prefer straight 8-mil bars, avoid crossing other GND lead lines
    # Also check direct pad -> chosen_via_center links (for e.g. 2D3/2E3 sharing (-76.771, 63.981)!)
    direct_to_via = defaultdict(list)
    for k in sorted(balls):
        if k in chosen_vias:
            continue
        a = xy[k]
        for ok, its in chosen_vias.items():
            vp = its[0].points[0]
            if dist(a, vp) <= 27.0:
                for path in links(a, vp):
                    if len(path) == 2:
                        ln = Copper("GND", 1, path, 8.0, role="lead")
                        if not strict_conflicts(MilIndex([ln]), fixed_idx, allow_vip=False):
                            direct_to_via[k].append((ok, ln))

    # Dijkstra from all anchored nodes (chosen_vias owners + extra_anchored_balls)
    anchors = set(chosen_vias.keys()) | extra_anchored_balls
    dist_map = {a: 0.0 for a in anchors}
    parent_edge = {}  # ball -> (prev_node, Copper)
    pq = [(0.0, a) for a in anchors]
    heapq.heapify(pq)
    # Seed direct_to_via edges (0-hop straight 45-deg stub to a shared GND via!)
    for k, opts_v in direct_to_via.items():
        for ok, ln in opts_v:
            if ln.shape.length < dist_map.get(k, float("inf")):
                dist_map[k] = ln.shape.length
                parent_edge[k] = (ok, ln)
                heapq.heappush(pq, (ln.shape.length, k))

    while pq:
        d, u = heapq.heappop(pq)
        if d > dist_map[u]:
            continue
        for v, ln in adj[u]:
            if v not in ball_set and v not in extra_anchored_balls:
                continue
            nd = d + ln.shape.length + 5.0 * (len(ln.points) - 2) + 4.0 * (8.0 - ln.width)
            if nd < dist_map.get(v, float("inf")):
                dist_map[v] = nd
                parent_edge[v] = (u, ln)
                heapq.heappush(pq, (nd, v))

    unreached = sorted(k for k in balls if k not in dist_map)
    if unreached:
        raise ValueError(f"Unreached GND balls in {stage_name}: {unreached}")

    # Collect spanning-forest bars
    bars = []
    used_edges = set()
    for k in sorted(balls):
        if k in parent_edge:
            u, ln = parent_edge[k]
            edge_key = tuple(sorted((k, u)))
            if edge_key not in used_edges:
                used_edges.add(edge_key)
                bars.append(ln)

    # Add clean 8-mil straight orthogonal closures ONLY between adjacent pads that are NOT
    # already connected within 2 hops (prevents ugly closed triangles around shared vias!).
    bar_adj = defaultdict(set)
    for k, (u, _) in parent_edge.items():
        bar_adj[k].add(u)
        bar_adj[u].add(k)
    existing_shapes = [ln.shape for ln in bars] + chosen_lead_shapes
    for ak in sorted(balls):
        for bk, ln in adj[ak]:
            if ak >= bk or bk not in ball_set:
                continue
            if (ak, bk) in used_edges or bk in bar_adj[ak]:
                continue
            # Skip if ak and bk share a common direct neighbor (would form a closed triangle!)
            if bar_adj[ak] & bar_adj[bk]:
                continue
            if ln.width < 8.0 or len(ln.points) != 2 or ln.shape.length > 26.0:
                continue
            # Strictly orthogonal (horizontal or vertical) clean trunk closures only
            (x1, y1), (x2, y2) = ln.points
            if min(abs(x2 - x1), abs(y2 - y1)) > 0.1:
                continue
            if any(ln.shape.crosses(s) or ln.shape.overlaps(s) for s in existing_shapes):
                continue
            if any(ln.shape.distance(sh.Point(vp)) < 12.0 and dist(xy[ak], vp) > 1.0 and dist(xy[bk], vp) > 1.0
                   for vp in chosen_via_pts):
                continue
            used_edges.add((ak, bk))
            bar_adj[ak].add(bk)
            bar_adj[bk].add(ak)
            bars.append(ln)
            existing_shapes.append(ln.shape)

    # Split multi-segment bars into individual 2-point LINE Copper objects
    seg_bars = []
    for ln in bars:
        for p1, p2 in zip(ln.points, ln.points[1:]):
            seg_bars.append(Copper("GND", 1, (point(p1), point(p2)), ln.width, role=ln.role))

    # Also split multi-segment via leads into 2-point LINE Copper objects
    split_vias = {}
    for k, its in chosen_vias.items():
        out_its = [its[0]]
        for c in its[1:]:
            for p1, p2 in zip(c.points, c.points[1:]):
                out_its.append(Copper("GND", 1, (point(p1), point(p2)), c.width, role=c.role))
        split_vias[k] = out_its

    worst = sorted(((dist_map[k], k) for k in balls), reverse=True)[:5]
    print(f"[{stage_name}] balls={len(balls)}, vias={len(split_vias)}, VIP={vip_used}, bars={len(seg_bars)}, worst5={[(k, round(d,1)) for d,k in worst]}")
    return split_vias, seg_bars, vip_used


def solve(board):
    power = supplies(board)
    items_all = local(board)
    pads_items = [c for c in items_all if c.role == "pad"]
    sig_items = [c for c in items_all if c.role != "pad" and c.net != "GND" and c.net not in power]
    pads_by_ball = {p.ball: p for p in board.pads}

    # Stage 1: Core & outer power (0 VIP, strict cross-return!)
    power_sites = solve_power(board, pads_items, sig_items, power)
    pwr_copper = []
    for k, its in power_sites.items():
        pwr_copper.append(its[0])
        for c in its[1:]:
            for p1, p2 in zip(c.points, c.points[1:]):
                pwr_copper.append(Copper(c.net, 1, (point(p1), point(p2)), c.width, role=c.role))

    # Compute L2/L5 main GND plane (using all signal + power vias)
    main_plane, antipads, plane_parts = main_ground_plane(sig_items + pwr_copper, PLANE_GAP)
    v_line = sh.LineString([(0, -170), (0, 170)])
    h_line = sh.LineString([(-160, -12.79), (160, -12.79)])
    print(f"[Plane Check @ {PLANE_GAP} mil] parts={plane_parts} | V-cross cut={v_line.intersection(antipads).length:.1f}, bridge={2*v_line.distance(antipads):.2f} mil | H-cross cut={h_line.intersection(antipads).length:.1f}, bridge={2*h_line.distance(antipads):.2f} mil")

    # Stage 2: Inner BGA core GND (2A..2P, 78 balls) + south 2R..2V (35 balls) — 0 VIP, strict cross-return!
    core_gnd = sorted(p.ball for p in board.pads if p.net == "GND" and (is_core_2x(p.ball) or is_south_2x(p.ball)) and p.ball not in REVIEW)
    outer_gnd = sorted(p.ball for p in board.pads if p.net == "GND" and not p.ball.startswith("2") and p.ball not in REVIEW)

    core_vias, core_bars, core_vip = solve_gnd_stage(
        core_gnd, pads_by_ball, pads_items + sig_items + pwr_copper, main_plane,
        stage_name="Stage2_Core2x_GND", prefer_core_cross=True, allow_last_resort_vip=False,
        via_cost=75, dist_tiers=((26.5, 22), (44.0, 110), (68.0, 450), (1000.0, 20000)),
    )
    if core_vip:
        raise ValueError(f"Unexpected core GND VIP: {core_vip}")

    core_gnd_copper = [c for its in core_vias.values() for c in its] + core_bars

    # Stage 3: Outer / perimeter GND (1x + A..AL, 152 balls) — off-pad 45-deg first, VIP strictly last resort!
    outer_vias, outer_bars, outer_vip = solve_gnd_stage(
        outer_gnd, pads_by_ball, pads_items + sig_items + pwr_copper + core_gnd_copper, main_plane,
        stage_name="Stage3_Perimeter_GND", prefer_core_cross=False, allow_last_resort_vip=True,
        extra_anchored_balls=core_gnd,
        via_cost=90, dist_tiers=((36.0, 20), (54.0, 110), (85.0, 450), (1000.0, 20000)),
    )

    earth = {**core_vias, **outer_vias}
    all_gnd_copper = core_gnd_copper + [c for its in outer_vias.values() for c in its] + outer_bars
    changes = pwr_copper + all_gnd_copper

    # Final conflict verification (same-net VIP allowed ONLY for outer_vip!)
    full_items = pads_items + sig_items + changes
    idx = MilIndex(full_items)
    bad = strict_conflicts(idx, allow_vip=True)
    if bad:
        for i, j in bad[:20]:
            a, b = full_items[i], full_items[j]
            print("CONFLICT:", a.net, a.role, a.points, b.net, b.role, b.points, round(a.shape.distance(b.shape), 4))
        raise ValueError(f"{len(bad)} geometry conflicts")

    # Emit EPRU rows: remove old GND and POWER LINE/VIA records, keep all signals intact, append new power+GND!
    remove_nets = {"GND", *power.keys()}
    rows = []
    for i, (h, b) in enumerate(board.pcb, board.start):
        if h["type"] in ("LINE", "VIA") and b.get("netName") in remove_nets:
            continue
        rows.append(board.rows[i])
    ticket = max(h["ticket"] for h, _ in board.pcb)
    for kind, body in board.copper_records([scale(c, MIL) for c in changes]):
        ticket += 1
        uid = sha256(f"clean_bga:{ticket}:{_json(body)}".encode()).hexdigest()[:16]
        rows.append(_json(dict(type=kind, ticket=ticket, id=uid)) + "||" + _json(body) + "|")
    return board.rows[:board.start] + rows + board.rows[board.stop:], power_sites, earth


def build_report(board, saved, power_sites, earth, config):
    items = local(saved)
    power = supplies(saved)
    pads = {p.ball: p for p in saved.pads}
    by_net = {p.net: p.ball for p in saved.pads if p.net and p.net != "GND"}
    ground_owners = {its[0].points[0]: ball for ball, its in earth.items()}

    vias = []
    for h in (c for c in items if c.drill):
        if abs(h.width - OUTER) + abs(h.drill - 12) > 1e-5:
            raise ValueError(f"Via profile mismatch: {h}")
        xy = h.points[0]
        kind = "ground" if h.net == "GND" else ("power" if h.net in power else "signal")
        ball = ground_owners[xy] if kind == "ground" else by_net[h.net]
        p = pads[ball]
        a = mil(p.xy)
        dx, dy = point((xy[0] - a[0], xy[1] - a[1]))
        sx, sy = direction(*a)
        vip = dist(a, xy) <= p.diameter / (2 * MIL)
        vias.append(dict(
            ball=ball, net=h.net, kind=kind, xy=xy, offset=(dx, dy), via_in_pad=vip,
            quadrant=("N" if sy > 0 else "S") + ("E" if sx > 0 else "W"),
            in_core=is_core_2x(ball),
        ))

    # Ground connectivity audit
    names = {mil(p.xy): p.ball for p in saved.pads if p.net == "GND"}
    copper_gnd = [c for c in items if c.net == "GND" and c.layer in (0, 1)]
    groups, attached, used = [], set(), set()
    for ids in components(copper_gnd):
        group = [copper_gnd[i] for i in sorted(ids)]
        gpads = [c for c in group if c.role == "pad"]
        pins = {c.points[0]: names[c.points[0]] for c in gpads}
        gvias = [c for c in group if c.drill]
        sites_ = {c.points[0] for c in gvias}
        if len(group) == 1 and gpads and set(pins.values()) <= REVIEW:
            continue
        lines_ = [c for c in group if len(c.points) > 1]
        lines_.extend(
            Copper("GND", 1, (p.points[0], h.points[0]), p.width)
            for p in gpads for h in gvias if owner(h, p) and h.points != p.points
        )
        reach = distances(lines_, sites_)
        if not pins or not sites_ or not pins.keys() <= reach.keys():
            raise ValueError(f"Unanchored ground component: {pins}, {sites_}")
        used.update(sites_)
        attached.update(pins.values())
        groups.append(dict(
            balls=sorted(pins.values()),
            sites=sorted(sites_),
            distance={k: round(reach[a], 4) for a, k in pins.items()},
        ))

    # Plane & cross-return audit
    non_gnd_vias = [c for c in items if c.drill and c.net != "GND"]
    cross_metrics = {}
    for pg in (10.0, 6.0):
        mp, ap, nparts = main_ground_plane(non_gnd_vias, pg)
        vl = sh.LineString([(0, -170), (0, 170)])
        hl = sh.LineString([(-160, -12.79), (160, -12.79)])
        gnd_in_main = sum(1 for v in vias if v["kind"] == "ground" and mp.contains(sh.Point(v["xy"])))
        gnd_total = sum(1 for v in vias if v["kind"] == "ground")
        cross_metrics[f"gap_{int(pg)}mil"] = dict(
            plane_parts=nparts,
            vertical_cut_mil=round(vl.intersection(ap).length, 4),
            vertical_bridge_mil=round(2 * vl.distance(ap), 4),
            horizontal_cut_mil=round(hl.intersection(ap).length, 4),
            horizontal_bridge_mil=round(2 * hl.distance(ap), 4),
            gnd_vias_in_main_plane=gnd_in_main,
            gnd_vias_total=gnd_total,
        )

    # Check signal identity preserved exactly vs SOURCE
    before_sig = Counter(c for c in board.geometry() if c[0] != "GND" and c[0] not in power)
    after_sig = Counter(c for c in saved.geometry() if c[0] != "GND" and c[0] not in power)
    if before_sig != after_sig:
        raise ValueError("Signal copper changed unexpectedly!")

    geometry = review(saved, config)
    geometry["min_hole_edge_gap"] = round(min(
        dist(v["xy"], w["xy"]) - 12.0 for i, v in enumerate(vias) for w in vias[:i]
    ), 5)

    vip_counts = Counter(v["kind"] for v in vias if v["via_in_pad"])
    core_vip_counts = Counter(v["kind"] for v in vias if v["via_in_pad"] and v["in_core"])
    vip_balls = {k: sorted(v["ball"] for v in vias if v["via_in_pad"] and v["kind"] == k)
                 for k in ("power", "ground", "signal")}

    # Signal summary (compatible with rk3576_vip_view.py)
    # Direct R3 already contains the OTG1 nets. No PCB5 reference is needed
    # to count these nets; reference ordering is a separate, optional audit.
    ports = {p.net for p in saved.pads if p.net and p.net != "GND" and p.net not in power}
    used_sigs = {n for n, *_ in saved.geometry() if n in ports}
    sig_groups = defaultdict(list)
    for c in items:
        sig_groups[c.net].append(c)
    skew_over_10 = {}
    for name, pair in saved.pairs.items():
        a, b = pair["p"], pair["n"]
        if {a, b} <= used_sigs:
            la = sum(c.shape.length for c in sig_groups[a])
            lb = sum(c.shape.length for c in sig_groups[b])
            sk = round(abs(la - lb), 4)
            if sk > 10:
                skew_over_10[name] = sk

    return dict(
        unit="mil",
        status="Clean 45-deg BGA power & GND fanout (0 core VIP, unbroken cross-return)",
        source=SOURCE.name,
        geometry=geometry,
        cross_return=cross_metrics,
        vias=vias,
        via_in_pad=dict(vip_counts),
        core_via_in_pad=dict(core_vip_counts),
        vip_balls=vip_balls,
        outward=dict(Counter(v["quadrant"] for v in vias if not v["via_in_pad"])),
        power=dict(connected=len(power_sites), total=len(power),
                   held=sorted(set(power.values()) & REVIEW)),
        ground=dict(
            connected=len(attached), total=len(names),
            core=len(attached & bank(saved).keys()),
            outer=len(attached - bank(saved).keys()),
            held=sorted(set(names.values()) - attached),
            vias=len(used),
            max_distance_mil=round(max(d for g in groups for d in g["distance"].values()), 4),
            groups=groups,
        ),
        signals=dict(connected=len(used_sigs), total=len(ports), skew_over_10=skew_over_10),
    )


def verified_report(path, board, rows, power_sites, earth):
    with zipfile.ZipFile(path) as z:
        if z.testzip():
            raise ValueError("Archive CRC failure")
    saved = Bench(path, expected_pairs=29)
    if saved.rows != rows or saved.pads != board.pads or saved.pairs != board.pairs:
        raise ValueError("Archive readback mismatch")
    for field in ("id", "ticket"):
        if len({h.get(field) for h, _ in saved.pcb}) != len(saved.pcb):
            raise ValueError(f"Duplicate {field}")
    config = json.loads(SOURCE.with_suffix(".rules.json").read_bytes())
    return build_report(board, saved, power_sites, earth, config), config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()

    board = Bench(SOURCE, expected_pairs=29)
    rows, power_sites, earth = solve(board)
    if not args.verify:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        write_archive(board, rows, args.output)
    report, config = verified_report(args.output, board, rows, power_sites, earth)
    if args.verify:
        for suffix, data in ((".json", report), (".rules.json", config)):
            args.output.with_suffix(suffix).write_text(
                json.dumps(data, indent=2, allow_nan=False, ensure_ascii=False), encoding="utf-8"
            )
    print("\n=== SUMMARY ===")
    print("Records:", len(rows), "| Total vias:", len(report["vias"]), "| Min hole-hole:", report["geometry"]["min_hole_edge_gap"], "mil")
    print("Power:", report["power"]["connected"], "/", report["power"]["total"], "| Power VIPs:", report["vip_balls"]["power"])
    print("GND:", report["ground"]["connected"], "/", report["ground"]["total"],
          "| GND vias:", report["ground"]["vias"], "| Max GND dist:", report["ground"]["max_distance_mil"], "mil",
          "| GND VIPs:", report["vip_balls"]["ground"])
    print("Core VIPs:", report["core_via_in_pad"])
    print("Cross return:", json.dumps(report["cross_return"], indent=2))
    print("Geometry below_minimum:", report["geometry"]["below_minimum"])


if __name__ == "__main__":
    main()
