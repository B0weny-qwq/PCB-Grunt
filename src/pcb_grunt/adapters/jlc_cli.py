"""Wrapper for @jlcpcb/cli (`jlc`) component sourcing, stock, pricing, and Basic/Extended checks."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any

from .env import find_jlc_cli


class JlcCliError(RuntimeError):
    pass


def _jlc_exe() -> str:
    exe = find_jlc_cli()
    if not exe:
        raise JlcCliError("`jlc` (@jlcpcb/cli) not found. Install via `npm i -g @jlcpcb/cli`.")
    return str(exe)


def _run_jlc(cmd: list[str], timeout: int = 45) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    # Node 24 native fetch requires NODE_USE_ENV_PROXY=1 to honor HTTP_PROXY/HTTPS_PROXY
    if any(env.get(k) for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")):
        env.setdefault("NODE_USE_ENV_PROXY", "1")
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        check=False,
    )


def _parse_json_stdout(stdout: str, stderr: str) -> Any:
    text = stdout.strip()
    if not text:
        raise JlcCliError(f"Empty JSON output from jlc CLI. stderr={stderr.strip()}")
    # Some Node CLIs emit leading warnings before JSON array/object
    start_obj = text.find("{")
    start_arr = text.find("[")
    starts = [i for i in (start_obj, start_arr) if i != -1]
    if not starts:
        raise JlcCliError(f"Non-JSON output from jlc CLI: {text[:300]}")
    return json.loads(text[min(starts) :])


def search_parts(
    query: str,
    *,
    limit: int = 10,
    in_stock: bool = True,
    basic_only: bool = False,
    economic_only: bool = False,
) -> Any:
    cmd = [_jlc_exe(), "search", query, "--limit", str(limit), "--json"]
    if in_stock:
        cmd.append("--in-stock")
    if basic_only:
        cmd.append("--basic-only")
    if economic_only:
        cmd.append("--economic-only")

    res = _run_jlc(cmd, timeout=45)
    if res.returncode != 0:
        raise JlcCliError(f"jlc search failed (rc={res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
    return _parse_json_stdout(res.stdout, res.stderr)


def get_part_info(lcsc_id: str) -> Any:
    cmd = [_jlc_exe(), "info", lcsc_id, "--json"]
    res = _run_jlc(cmd, timeout=45)
    if res.returncode != 0:
        raise JlcCliError(f"jlc info {lcsc_id} failed (rc={res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
    return _parse_json_stdout(res.stdout, res.stderr)
