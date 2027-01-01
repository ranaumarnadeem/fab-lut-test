#!/usr/bin/env python3
"""A FABulous project, as fabtest reads it, from a fabric whose tiles are in a tile library.

  . scripts/env.sh
  python3 scripts/tile_library.py FABRIC.csv OUT [--demo $FABTEST_DEMO]

Such a fabric (e.g. the FABulous chips built with LibreLane) is one fabric.csv that names the tiles of a
folder next to it, <library>/tiles/<T>/<T>.csv, with the BEL sources in <library>/primitives/, and comes
without an eFPGA_top.v. OUT gets:
  fabric.csv       with the tile paths inside the project
  Tile/, ...       copies of the library's folders, without the hardened macros (macro/)
  Fabric/          the configuration logic and cells of the demo project, with the library's own cells its
                   BELs use; eFPGA.v, eFPGA_top.v from FABulous
and FABulous (run_fab) writes the RTL of every tile again, in the form fabtest reads. The place of each
config bit comes from the library's <T>_ConfigMem.csv, so a bitstream is good for the original fabric.

FABulous's eFPGA_top loads the rows between the first and the last. When a tile of those two has config
bits (e.g. a warm-boot tile), all_rows() gives it a frame register for them too; a frame of the bitstream
then holds every row, as FABulous's bit_gen writes it for such a fabric.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from fabtest.paths import DEMO, ext_tool  # noqa: E402

TILE_RE = re.compile(r"^((?:Tile|Supertile),\s*)([^,\s]+)", re.M)


def library(csv: Path) -> tuple[Path, str]:
    """(library folder, name of its folder with the tiles) from the tile paths of fabric.csv."""
    paths = [Path(os.path.normpath(csv.parent / p)) for _, p in TILE_RE.findall(csv.read_text())]
    lost = [str(p) for p in paths if not p.is_file()]
    if not paths or lost:
        raise SystemExit(f"tile_library.py: {csv}: " + (f"tile files not found: {', '.join(lost[:4])}" if lost else "no tiles"))
    tiles = Path(os.path.commonpath([p.parent.parent for p in paths]))
    while not any(d.is_dir() and d != tiles and "tile" not in d.name.lower() for d in tiles.parent.iterdir()) \
            and tiles.parent != csv.parent and tiles.parent.name:   # up to the folder next to primitives/
        tiles = tiles.parent
    return tiles.parent, tiles.name


def add_cells(pack: Path, lib: Path, readers: list[Path]) -> list[str]:
    """Append to models_pack.v the cells that the readers (the BEL sources) use, that it does not have and
    that a .v file in the library folder defines; returns their names."""
    def modules(text: str) -> dict:
        return {m[1]: m[0] for m in reversed(list(re.finditer(r"^[ \t]*module\s+(\w+)\b.*?\bendmodule\b[^\n]*", text, re.S | re.M)))}
    have = modules(pack.read_text())
    theirs = {k: v for f in sorted(lib.glob("*.v")) for k, v in modules(f.read_text()).items()}
    todo, new = [f.read_text() for f in readers], {}
    while todo:
        words = set(re.findall(r"\w+", re.sub(r"//[^\n]*", "", todo.pop())))
        for n in sorted(words & set(theirs) - set(have) - set(new)):
            new[n] = theirs[n]
            todo.append(theirs[n])
    if new:
        pack.write_text(pack.read_text().rstrip() + "\n\n// from the tile library\n" + "\n\n".join(new.values()) + "\n")
    return sorted(new)


def all_rows(top: str) -> str:
    """eFPGA_top.v with a frame register for the first and the last row as well."""
    def sub(pat: str, new, n: int = 1) -> None:
        nonlocal top
        top, k = re.subn(pat, new, top, flags=re.S)
        if k != n:
            raise SystemExit(f"tile_library.py: eFPGA_top.v is not in the form FABulous writes ({pat!r}: {k} times)")
    inner = int(re.search(r"parameter\s+NumberOfRows\s*=\s*(\d+)", top).group(1))
    regs = re.findall(r"Frame_Data_Reg\s*#\(.*?\n\);\n", top, re.S)
    if len(regs) != inner:
        raise SystemExit(f"tile_library.py: eFPGA_top.v: {len(regs)} frame registers for {inner} rows")
    new = [regs[-1].replace(f".Row({inner})", f".Row({k + 1})").replace(f"inst_Frame_Data_Reg_{inner - 1}", f"inst_Frame_Data_Reg_{k}")
           .replace(f"{inner - 1}*FrameBitsPerRow", f"{k}*FrameBitsPerRow") for k in (inner, inner + 1)]
    top = top.replace(regs[-1], "\n".join([regs[-1], *new]))
    sub(r"(parameter\s+NumberOfRows\s*=\s*)\d+", rf"\g<1>{inner + 2}")
    sub(r"\(FrameBitsPerRow\*\(NumberOfRows\+2\)\)", "(FrameBitsPerRow*NumberOfRows)")
    sub(r"assign\s+FrameData\s*=\s*\{32'h12345678,\s*FrameRegister,\s*32'h12345678\};", "assign FrameData = FrameRegister;")
    return top


def make(csv: Path, out: Path, demo: Path) -> Path:
    if out.exists():
        raise SystemExit(f"tile_library.py: {out} exists")
    lib, tiles = library(csv)
    skip = shutil.ignore_patterns(".git", "macro", "__pycache__", "*.json", "docs")
    for d in sorted(p for p in lib.iterdir() if p.is_dir() and not p.name.startswith(".")):
        shutil.copytree(d, out / ("Tile" if d.name == tiles else d.name), ignore=skip)
    (out / "fabric.csv").write_text(TILE_RE.sub(
        lambda m: m[1] + "./Tile/" + Path(os.path.normpath(csv.parent / m[2])).relative_to(lib / tiles).as_posix(), csv.read_text()))
    (out / "Fabric").mkdir(exist_ok=True)
    for f in sorted((demo / "Fabric").glob("*.v")):
        if f.name not in ("eFPGA.v", "eFPGA_top.v", "BlockRAM_1KB.v"):
            shutil.copy(f, out / "Fabric")
    cells = add_cells(out / "Fabric" / "models_pack.v", lib,
                      [f for d in sorted(out.iterdir()) if d.is_dir() and d.name not in ("Tile", "Fabric") for f in sorted(d.rglob("*.v"))])
    (out / ".FABulous").mkdir(exist_ok=True)
    shutil.copy(demo / ".FABulous" / ".env", out / ".FABulous")
    (out / "user_design").mkdir(exist_ok=True)
    exe = next((c for c in (os.environ.get("FABULOUS"), ext_tool("FABulous"), shutil.which("FABulous")) if c and Path(c).exists()), None)
    if exe is None:
        raise SystemExit("tile_library.py: FABulous not found (set FABULOUS=...)")
    r = subprocess.run([exe, "-p", str(out), "run", "load_fabric; run_fab"], capture_output=True, text=True)
    (out / "run_fab.log").write_text(r.stdout + r.stderr)
    top = out / "Fabric" / "eFPGA_top.v"
    spec = out / ".FABulous" / "bitStreamSpec.bin"
    if r.returncode != 0 or not top.exists() or not spec.exists():
        sys.stderr.write((r.stdout + r.stderr)[-3000:])
        raise SystemExit(f"tile_library.py: FABulous failed (see {out / 'run_fab.log'})")
    import pickle
    border = bool(pickle.loads(spec.read_bytes())["ArchSpecs"].get("IncludeBorderRows"))
    if border:
        top.write_text(all_rows(top.read_text()))
    print(f"tile_library.py: {csv} -> {out}" + (", every row loaded (config bits in a border row)" if border else "")
          + (f", cells of the library: {', '.join(cells)}" if cells else ""))
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("csv", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--demo", type=Path, default=Path(DEMO), help="a FABulous project to take the configuration logic from")
    a = ap.parse_args()
    make(a.csv.resolve(), a.out.resolve(), a.demo.resolve())


if __name__ == "__main__":
    main()
