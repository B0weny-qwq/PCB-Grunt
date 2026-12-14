"""Measure routed VIA diameters by PCB and under 698-ball parts, never by rule defaults."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
import zipfile

import numpy as np

from pcb_grunt.adapters.jlc_escape import MIL


def sizes(vias):
    count = Counter((round(v["holeDiameter"], 4), round(v["viaDiameter"], 4),
                     v.get("viaType")) for v in vias)
    return [dict(drill=d, outer=o, type=t, count=n) for (d, o, t), n in count.most_common()]


def measure(component, pads, holes):
    angle = math.radians(component["angle"])
    c, s = math.cos(angle), math.sin(angle)
    xy = np.array([(v["centerX"]-component["x"], v["centerY"]-component["y"])
                   for v in holes]).reshape(-1, 2) @ np.array([[c, -s], [s, c]])
    ix = np.flatnonzero((np.abs(xy) <= np.array([8.05, 8.6])/MIL).all(axis=1))
    local = [holes[i] for i in ix]
    result = dict(window=[round(x/MIL, 3) for x in (16.1, 17.2)], count=len(local),
                  vias=sizes(local), gnd=sizes(v for v in local if v["netName"] == "GND"),
                  lp4x=sizes(v for v in local if (v["netName"] or "").startswith("LP4X_")))
    if len(pads) == 698 and local and component["layerId"] == 1:
        centers = np.array([(p["centerX"], p["centerY"]) for p in pads])
        diam = np.array([p["defaultPad"]["width"] for p in pads])
        if all(p["defaultPad"]["width"] == p["defaultPad"]["height"] and
               p["defaultPad"]["padType"] == "ELLIPSE" for p in pads):
            edge = np.linalg.norm(xy[ix, None]-centers, axis=2) - diam/2
            gap = edge.min(axis=1)
            result.update(pad_diameters=sorted(set(diam.round(4).tolist())),
                          via_center_in_pad=int((gap < 0).sum()),
                          centered=[dict(ball=pads[int(edge[i].argmin())]["num"], net=local[i]["netName"],
                                         offset=round(float(gap[i]+diam[edge[i].argmin()]/2), 4))
                                    for i in np.flatnonzero(gap < 0)],
                          drill_overlaps_pad=int((gap < np.array([v["holeDiameter"]/2 for v in local])).sum()),
                          ring_overlaps_pad=int((gap < np.array([v["viaDiameter"]/2 for v in local])).sum()))
    return result


def scan(path):
    boards, footprints = {}, defaultdict(list)
    with zipfile.ZipFile(path) as z:
        member, = [n for n in z.namelist() if n.endswith(".epru")]
        with z.open(member) as rows:
            doc = None
            for line in rows:
                h, _, b = line.partition(b"||")
                if b'"DOCHEAD"' in h:
                    doc = json.loads(b.rstrip(b"|\r\n"))
                    uid = doc["uuid"]
                    if doc["docType"] == "PCB":
                        board = boards[uid] = dict(title="", layers={}, vias=[], chips={}, balls=Counter())
                    continue
                if not doc or not b.startswith(b"{"):
                    continue
                if doc["docType"] == "FOOTPRINT" and b'"PAD"' in h:
                    footprints[uid].append(json.loads(b.rstrip(b"|\r\n")))
                if doc["docType"] != "PCB":
                    continue
                head = json.loads(h)
                kind, key = head["type"], head["id"]
                if kind == "PAD_NET":
                    board["balls"][json.loads(key)[1]] += 1
                elif kind in ("VIA", "LAYER", "COMPONENT", "META"):
                    d = json.loads(b.rstrip(b"|\r\n"))
                    if kind == "VIA":
                        board["vias"].append(d)
                    elif kind == "LAYER" and d["use"]:
                        lid = json.loads(key)[1]
                        if d["layerType"] in ("TOP", "BOTTOM", "PLANE", "SIGNAL"):
                            board["layers"][lid] = d["layerName"]
                    elif kind == "COMPONENT":
                        board["chips"][key] = d
                    elif kind == "META":
                        board["title"] = d.get("title")
    for uid, board in boards.items():
        vias = board["vias"]
        components, balls = board.pop("chips"), board.pop("balls")
        board.update(count=len(vias), vias=sizes(vias), copper_layers=len(board["layers"]),
                     max_pads=max(balls.values(), default=0), bga={})
        for key, count in balls.items():
            if count == 698:
                board["bga"][key] = measure(components[key], footprints[uid+"_"+key], vias)
    with path.open("rb") as f:
        return dict(file=path.name, sha256=hashlib.file_digest(f, "sha256").hexdigest(), pcb=boards)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="+")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    data = dict(unit="mil", projects=[scan(path) for path in args.files])
    if args.out:
        with args.out.open("x", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    for project in data["projects"]:
        print(project["file"])
        for pcb in project["pcb"].values():
            print(pcb["title"], pcb["copper_layers"], pcb["count"], pcb["max_pads"],
                  pcb["vias"][:5], pcb["bga"])
