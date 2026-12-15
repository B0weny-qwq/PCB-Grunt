"""Loopback-only GUI for process selection. No board paths or shell commands in the API."""

import csv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
from threading import Lock
import webbrowser

from pydantic import ValidationError

from .fab_profiles import PROFILE_DIR, Process, active_file, catalog, native_dimensions, read_profile, save_profile
from .ir import BgaBall
from .stage2_fab_bom import presets_root
from .stage3_bga_ddr import solve_bga_fanout_mvp

WEB = Path(__file__).with_name("fab_web")
ASSETS = {"index.html": "text/html", "app.css": "text/css", "app.js": "text/javascript", "icons.svg": "image/svg+xml"}
WRITE_LOCK = Lock()


def library(folder):
    saved = []
    problems = []
    for path in sorted(folder.glob("fab_*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True):
        try:
            saved.append({"id": path.stem, "process": read_profile(path).model_dump()})
        except (OSError, ValueError):
            problems.append(path.name)
    try:
        active = active_file(folder)
    except ValueError:
        problems.append("active.txt")
        active = None
    return dict(saved=saved, active=active.stem if active else None, problems=problems,
                workspace=folder.resolve().parent.parent.name, stacks=catalog())


def demo_spec():
    root = presets_root()
    pinout = json.loads((root / "chips/rk3576/pinout_v1.5.json").read_bytes())
    with (root.parent / "examples/rk3576-eth0.csv").open(encoding="utf-8-sig", newline="") as f:
        assigned = {a["ball"]: a for a in csv.DictReader(f)}
    balls = []
    for pin in pinout["pins"]:
        item = assigned.get(pin["ball"], {})
        balls.append(dict(pin, net=item.get("net", ""), tier=item.get("tier", "UNUSED")))
    return {"chip": pinout["chip"], "balls": balls}


def trial(spec, stack):
    if spec is None:
        spec = demo_spec()
    rows = spec["balls"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2000:
        raise ValueError("试算需要 1 至 2000 个球位")
    balls = [BgaBall.model_validate(row) for row in rows]
    if (len({(b.x_mm, b.y_mm) for b in balls}) != len(rows) or len({b.ball for b in balls}) != len(rows)
            or any(not all(math.isfinite(n) for n in (b.x_mm, b.y_mm, b.diameter_mm))
                   or b.diameter_mm <= 0 for b in balls)
            or not any(b.net and b.tier != "UNUSED" for b in balls)):
        raise ValueError("球位重复、尺寸异常或没有有效网络")
    result = solve_bga_fanout_mvp(spec.get("chip", "BGA"), balls, stack, time_limit_s=5)
    return result.metrics


class Handler(BaseHTTPRequestHandler):
    def respond(self, data, status=200, mime="application/json"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; object-src 'none'")
        self.end_headers()
        self.wfile.write(data)

    def local(self):
        host = f"127.0.0.1:{self.server.server_port}"
        return self.headers.get("Host") == host and self.headers.get("Origin", "http://" + host) == "http://" + host

    def do_GET(self):
        if not self.local():
            return self.respond({}, 403)
        name = self.path[1:] or "index.html"
        if name in ASSETS:
            return self.respond((WEB / name).read_bytes(), mime=ASSETS[name])
        if name == "api/library":
            with WRITE_LOCK:
                return self.respond(library(PROFILE_DIR))
        self.respond({}, 404)

    def do_POST(self):
        if not self.local() or self.headers.get_content_type() != "application/json":
            return self.respond({}, 403)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 3_000_000:
                return self.respond({"error": "文件为空或超过 3 MB"}, 413)
            data = json.loads(self.rfile.read(size))
            if self.path == "/api/native":
                return self.respond(native_dimensions(data["rules"], data["outer"]))
            process = Process.model_validate(data["process"])
            if self.path == "/api/trial":
                return self.respond(trial(data["spec"], process.stackup()))
            if self.path in ("/api/save", "/api/apply"):
                with WRITE_LOCK:
                    path = save_profile(PROFILE_DIR, process, self.path == "/api/apply")
                    return self.respond({"id": path.stem, **library(PROFILE_DIR)})
            self.respond({}, 404)
        except ValidationError as error:
            self.respond({"error": error.errors()[0]["msg"].removeprefix("Value error, ")}, 400)
        except (KeyError, IndexError, TypeError, AttributeError):
            self.respond({"error": "文件结构不匹配，请检查规则类型和铜厚档位"}, 400)
        except (OSError, ValueError) as error:
            self.respond({"error": str(error)}, 400)


def serve(port, browser):
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"PCB Grunt | {url} | {PROFILE_DIR.resolve()}", flush=True)
        if browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
