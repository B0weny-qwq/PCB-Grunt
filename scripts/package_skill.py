"""Install a local checkout binding or package the redistributable skill sources."""

import argparse
import os
from pathlib import Path
import shutil
import tomllib
import zipfile


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ("SKILL.md", "agents/openai.yaml", "scripts/pcb_workflow.py")


def install(home):
    target = home / "skills/pcb-grunt"
    target.mkdir(parents=True, exist_ok=False)
    for rel in ENTRY:
        (target / rel).parent.mkdir(exist_ok=True)
        shutil.copyfile(ROOT / rel, target / rel)
    (target / "local-project.txt").write_text(str(ROOT), encoding="utf-8")
    return target


def package(path):
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    files = {ROOT / rel for rel in ENTRY}
    for pattern in ("src/pcb_grunt/**/*.py", "src/pcb_grunt/fab_web/*", "scripts/rk3576_*.py", "scripts/rk3576_*layers.html",
                    "PCB-Grunt.cmd", "examples/rk3576-eth0.csv", "presets/stackups/*.json", "presets/rules/rk3576_escape.json",
                    "presets/chips/rk3576/pinout_v1.5.json"):
        files.update(ROOT.glob(pattern))
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "x", zipfile.ZIP_DEFLATED) as archive:
        for source in sorted(files):
            if source.resolve() != source:
                raise ValueError(f"Refusing a linked input: {source}")
            archive.write(source, "pcb-grunt/" + source.relative_to(ROOT).as_posix())
        archive.writestr("pcb-grunt/requirements.txt", "\n".join(deps) + "\n")
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--install", action="store_true", help="Bind the current checkout under CODEX_HOME")
    mode.add_argument("--archive", type=Path, help="Write a new ZIP without workspaces or local bindings")
    args = parser.parse_args()
    try:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        print(install(home) if args.install else package(args.archive))
    except FileExistsError as exc:
        parser.error(f"Won't overwrite: {exc.filename}")
