"""Faults of the memories left out of the test scope (fabtest.toml [report] exclude).

A name in exclude is a module:
  - a macro (spec top macros, e.g. BlockRAM_1KB): every fault on a path inside an instance
    of it (the part pipeline.report gives it);
  - a BEL module (e.g. RegFile_32x4): the faults whose driver cell lies inside a BEL of
    that module: every cell of the tile reached forward from the BEL's input nets,
    stopping at its output nets, or with the module's .v file in its src. The flat netlist
    keeps most RegFile nets anonymous, so the path alone cannot separate them.
Tile switch-matrix and pass-BEL faults of RAM_IO / RegFile tiles stay in. The same rules as
scripts/trackcmp.py ("fabric without memories").
"""
from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from pathlib import Path


def _bel_cells(spec, nl, modules: set) -> set:
    out: set = set()
    for ty, t in spec.d.get("types", {}).items():
        for bel in t.get("bels", []):
            if bel["module"] not in modules:
                continue
            pre, inst = bel.get("prefix", ""), f"Inst_{bel.get('prefix', '')}{bel['name']}"

            def names(ports):
                s = set()
                for p in ports:
                    s.add(pre + p)
                    m = re.match(r"(.*?)(\d+)$", p)
                    s.update({f"{inst}.{m.group(1)}[{m.group(2)}]", f"{inst}.{p}"} if m else {f"{inst}.{p}"})
                return s
            ins, outs = names(bel["inputs"]), names(bel["outputs"])
            rx = re.compile(rf"^(Tile_X\d+Y\d+_{re.escape(ty)})\.(.+)$")
            tiles: dict = defaultdict(lambda: (set(), set()))
            for n, b in nl.net_bit.items():
                m = rx.match(n)
                if m and m.group(2) in ins:
                    tiles[m.group(1)][0].add(int(b))
                elif m and m.group(2) in outs:
                    tiles[m.group(1)][1].add(int(b))
            for tn, (seed, stop) in tiles.items():
                seen, front = set(seed), list(seed)
                while front:
                    nxt = []
                    for b in front:
                        for c in nl.rd_idx[nl.rd_off[b]:nl.rd_off[b + 1]]:
                            name = nl.cell_names[int(c)]
                            if not name.startswith(tn + "."):
                                continue
                            out.add(name)
                            o = int(nl.out[int(c)])
                            if o not in stop and o not in seen:
                                seen.add(o)
                                nxt.append(o)
                    front = nxt
    return out


def excluded(spec, work: Path, exclude, ids=None) -> dict:
    """Fault id -> the excluded module it belongs to (only ids, when given)."""
    from fabtest import pipeline
    exclude = set(exclude)
    macros = {m["module"]: m["inst"] for m in spec.d["top"]["macros"] if m["module"] in exclude}
    bels = {b["module"] for t in spec.d.get("types", {}).values() for b in t.get("bels", [])} & exclude
    insts = tuple(i + "." for i in macros.values())
    cells, src = set(), {}
    if bels:
        from fabtest.sim.fastsim import fastsim
        d = json.loads((work / "synth" / "netlist.json").read_text())
        tops = [m for m in d["modules"].values() if "cells" in m and m.get("attributes", {}).get("top")]
        top = tops[0] if tops else next(iter(d["modules"].values()))
        src = {n: c.get("attributes", {}).get("src", "") for n, c in top["cells"].items()}
        del d, top
        nl = fastsim.Netlist("fabtest", work / "synth" / "netlist.json")
        cells = _bel_cells(spec, nl, bels)
        bel_of_cell = {}
        for ty, t in spec.d.get("types", {}).items():
            for b in t.get("bels", []):
                if b["module"] in bels:
                    bel_of_cell[ty] = b["module"]
    out = {}
    with (work / "synth" / "faults.csv").open() as fh:
        for f in csv.DictReader(fh):
            if ids is not None and f["id"] not in ids:
                continue
            path = f["path"]
            part = pipeline.part_of(spec, path)
            if (insts and path.startswith(insts)) or part in macros:
                out[f["id"]] = part if part in macros else next(m for m, i in macros.items() if path.startswith(i + "."))
                continue
            if not bels:
                continue
            dr = f.get("driver") or ""
            if not dr or dr.startswith("port:"):
                continue
            cell = dr.rsplit(".", 1)[0]
            hit = next((m for m in bels if f"{m}.v" in src.get(cell, "")), None)
            if cell in cells:
                hit = hit or bel_of_cell.get(part) or next(iter(bels))
            if hit:
                out[f["id"]] = hit
    return out
