"""Local environment auto-detection for KiCad 10, JLCEDA Pro 4.1+, and @jlcpcb/cli."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any


KICAD_CANDIDATES = [
    r"C:\APP\Kicad\bin\kicad-cli.exe",
    r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
    r"C:\Program Files\KiCad\9.0\bin\kicad-cli.exe",
    r"C:\Program Files\KiCad\bin\kicad-cli.exe",
]

LCEDA_CANDIDATES = [
    r"C:\APP\JLC-EDA\lceda-pro\lceda-pro.exe",
    r"C:\Program Files\LCEDA-Pro\lceda-pro.exe",
    r"C:\Program Files\EasyEDA-Pro\easyeda-pro.exe",
]


def find_kicad_cli() -> Path | None:
    env_override = os.environ.get("KICAD_CLI_PATH")
    if env_override and Path(env_override).is_file():
        return Path(env_override)
    which = shutil.which("kicad-cli")
    if which:
        return Path(which)
    for cand in KICAD_CANDIDATES:
        p = Path(cand)
        if p.is_file():
            return p
    return None


def find_lceda_cli() -> Path | None:
    env_override = os.environ.get("LCEDA_CLI_PATH")
    if env_override and Path(env_override).is_file():
        return Path(env_override)
    for name in ("lceda-pro", "easyeda-pro"):
        which = shutil.which(name)
        if which:
            return Path(which)
    for cand in LCEDA_CANDIDATES:
        p = Path(cand)
        if p.is_file():
            return p
    return None


def find_jlc_cli() -> Path | None:
    env_override = os.environ.get("JLC_CLI_PATH")
    if env_override and Path(env_override).is_file():
        return Path(env_override)
    # Prefer .cmd over .ps1 on Windows so subprocess.run works without PowerShell shim
    for name in ("jlc.cmd", "jlc.exe", "jlc"):
        which = shutil.which(name)
        if which:
            return Path(which)
    return None


def run_capture(cmd: list[str], timeout: int = 30, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run a CLI command capturing UTF-8 stdout/stderr reliably on Windows."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=str(cwd) if cwd else None,
        check=False,
    )


def run_lceda_capture(exe: Path, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    """Run lceda-pro.exe via cmd /c with verbatim Windows quoting so Electron stays in 3ms CLI bridge mode."""
    if os.name == "nt":
        inner = subprocess.list2cmdline([str(exe), *args])
        # Pass a single string to CreateProcess so Python does not backslash-escape quotes for cmd /c
        raw_cmd = f'cmd /c "{inner} 2>&1"'
        return subprocess.run(
            raw_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    return run_capture([str(exe), *args], timeout=timeout)


def probe_environment() -> dict[str, Any]:
    kicad = find_kicad_cli()
    lceda = find_lceda_cli()
    jlc = find_jlc_cli()

    report: dict[str, Any] = {
        "kicad_cli": {"found": bool(kicad), "path": str(kicad) if kicad else None, "version": None},
        "lceda_pro": {"found": bool(lceda), "path": str(lceda) if lceda else None, "doctor": None},
        "jlc_cli": {"found": bool(jlc), "path": str(jlc) if jlc else None, "version": None},
    }

    if kicad:
        res = run_capture([str(kicad), "--version"], timeout=15)
        report["kicad_cli"]["version"] = res.stdout.strip() or res.stderr.strip()

    if lceda:
        res = run_lceda_capture(lceda, ["doctor"], timeout=15)
        raw = res.stdout.strip()
        try:
            import json
            report["lceda_pro"]["doctor"] = json.loads(raw) if raw else None
        except Exception:
            report["lceda_pro"]["doctor"] = {"ok": False, "error": raw or res.stderr.strip()}

    if jlc:
        res = run_capture([str(jlc), "--version"], timeout=15)
        report["jlc_cli"]["version"] = res.stdout.strip() or res.stderr.strip()

    return report
