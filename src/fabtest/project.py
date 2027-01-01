"""fabtest work directory (fabtest P1).

build/fabtest/<project name>-<hash8>/ (or --work DIR):
  project/    copy of the FABulous project (FABulous's parser writes <bel>.json files there)
  spec.json   fabtest/spec.py
  stamps/     <step>.json: the input hash a step ran with; `fabtest run` skips a step whose
              stamp matches
  source.json the FABulous project the copy was made from
The project must already contain the generated RTL (Fabric/eFPGA.v, eFPGA_top.v,
Tile/<T>/<T>.v ...): fabtest does not run FABulous.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from fabtest.paths import REPO as ROOT  # noqa: E402
from fabtest.paths import ext_tool  # noqa: E402
from fabtest.util import atomic_write_json, atomic_write_text  # noqa: E402
# macro/: the hardened tiles and fabric (GDS, gate-level netlists), not read by fabtest
IGNORE = shutil.ignore_patterns(".git", "*.json", "__pycache__", "*.vcd", "*.fst", "macro")


def fabulous_python() -> str:
    """A Python that can import FABulous: $FABTEST_FABULOUS_PY, the FABulous venv
    ($FABLUT_VENV or ../ext/venv, scripts/env.sh), the repo's venv, or this one."""
    env = os.environ.get("FABTEST_FABULOUS_PY")
    if env:
        return env
    for cand in (ext_tool("python"), ROOT / "venv" / "bin" / "python"):
        if cand and Path(cand).exists():
            return str(cand)
    return sys.executable


def project_hash(proj: Path) -> str:
    """Hash of the files fabtest reads: fabric.csv, Tile/ and Fabric/ sources, and the BEL sources the tiles
    name elsewhere in the project (a tile library's primitives/)."""
    h = hashlib.sha1()
    bels = {Path(os.path.normpath(c.parent / m)) for c in (proj / "Tile").rglob("*.csv")
            for m in re.findall(r"^BEL,\s*([^,\s]+)", c.read_text(errors="replace"), re.M)}
    files = [proj / "fabric.csv"] + sorted(p for p in bels if p.is_file() and p.is_relative_to(proj)
                                           and p.relative_to(proj).parts[0] not in ("Tile", "Fabric")) + sorted(p for d in ("Tile", "Fabric") for p in (proj / d).rglob("*")
                                           if p.is_file() and p.suffix in (".csv", ".v", ".list", ".sv")
                                           and "macro" not in p.relative_to(proj).parts)
    for f in files:
        if f.exists():
            h.update(str(f.relative_to(proj)).encode())
            h.update(f.read_bytes())
    return h.hexdigest()


def work_dir(proj: Path, work: Path | None) -> Path:
    if work is not None:
        return work
    from fabtest import paths
    return paths.WORK / f"{proj.name}-{project_hash(proj)[:8]}"


def init(proj: Path, work: Path | None = None, force: bool = False, quiet: bool = False) -> Path:
    from fabtest import spec as specmod
    proj = proj.resolve()
    if not (proj / "fabric.csv").exists():
        raise SystemExit(f"fabtest: {proj} is not a FABulous project (no fabric.csv)")
    if not (proj / "Fabric" / "eFPGA.v").exists():
        raise SystemExit(f"fabtest: {proj}/Fabric/eFPGA.v missing: generate the fabric first "
                         f"(FABulous -p {proj} run \"load_fabric; run_fab\")")
    from fabtest import config
    h = project_hash(proj) + config.file_hash(proj)   # fabtest.toml: not in the work dir name
    w = work_dir(proj, work)
    if stamp_ok(w, "init", h) and not force:
        if not (w / "source.json").exists():   # work dirs of an older fabtest
            atomic_write_json(w / "source.json", {"project": str(proj)})
        if not quiet:
            print(f"fabtest init: {w} is up to date")
        return w
    (w / "stamps" / "init.json").unlink(missing_ok=True)   # an init that stops halfway is not up to date
    copy = w / "project"
    if copy.exists():
        shutil.rmtree(copy)
    w.mkdir(parents=True, exist_ok=True)
    shutil.copytree(proj, copy, ignore=IGNORE)
    raw = w / "spec_fabulous.json"
    r = subprocess.run([fabulous_python(), str(Path(__file__).resolve().parent / "fabulous_loader.py"), str(copy), str(raw)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.stderr.write(r.stdout[-2000:] + r.stderr[-4000:])
        hint = " (no FABulous in this Python? . scripts/env.sh, or set $FABTEST_FABULOUS_PY)" \
            if "No module named" in r.stderr else ""
        raise SystemExit(f"fabtest: FABulous could not parse the project (see above){hint}")
    spec = specmod.build(json.loads(raw.read_text()), copy)
    atomic_write_text(w / "spec.json", json.dumps(spec, indent=1))
    atomic_write_json(w / "source.json", {"project": str(proj)})
    stamp(w, "init", h)
    print(f"fabtest init: {proj.name} -> {w}")
    print("  " + specmod.Spec(spec, w).summary())
    return w


def stamp(w: Path, step: str, h: str) -> None:
    atomic_write_json(w / "stamps" / f"{step}.json", {"hash": h})


def stamp_ok(w: Path, step: str, h: str) -> bool:
    try:
        return json.loads((w / "stamps" / f"{step}.json").read_text()).get("hash") == h
    except (OSError, ValueError):
        return False
