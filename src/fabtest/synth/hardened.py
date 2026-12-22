"""The hardened tiles as the netlist fabtest grades (fabtest synth --netlist DIR --cells LIB).

FABulous's flow leaves each hardened tile as a netlist of the PDK's standard cells
(Tile/<T>/macro/final_views/nl/<T>.nl.v). store() copies those netlists and the PDK's liberty
file, turned into the gates the fast kernel knows, to <work>/hardened/; synth.build then takes
each tile from there instead of from its RTL, and joins the tiles as always.

Fault sites are the nets of the hardened netlist: cell outputs and tile ports, with the buffers
and the clock tree. Nets inside a standard cell are named `cellint__<k>` and stay out of the
fault list, as a net that no wire on the chip corresponds to.

A cell's logic is written as the OR of all its prime implicants (exact()). The three-valued
simulation of that form is exact: the output is X only if the unknown inputs can change it.
With the liberty file's own expression a mux whose data inputs are equal gives X on an
unknown select, and whole configs lose the outputs the chip defines.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from fabtest.util import atomic_write_json

CELLINT = re.compile(r"(^|\.)cellint__\d+$")
LOGIC = {"$_AND_", "$_OR_", "$_NOT_", "$_XOR_"}   # the gates yosys makes of a liberty function
NOPINS = re.compile(r"^\s*\\?[\w$]+\s+(?:\\\S+ |[\w$]+)\s*\(\s*\);\n", re.M)   # fill, decap and tap cells: no logic
GATES = {"$_AND_", "$_OR_", "$_NOT_", "$_BUF_", "$_DLATCH_P_", "$_DFFE_PP_"}


def folder(work: Path) -> Path:
    return Path(work) / "hardened"


def active(work: Path) -> bool:
    return (folder(work) / "cells.json").exists()


def files(work: Path) -> list[Path]:
    return sorted(p for p in folder(work).glob("*") if p.suffix in (".v", ".json"))


def find(src: Path, mod: str) -> Path | None:
    """The hardened netlist of a tile: DIR/<T>.nl.v, or in the project layout (the last run)."""
    for p in (src / f"{mod}.nl.v", src / "Tile" / mod / "macro" / "final_views" / "nl" / f"{mod}.nl.v"):
        if p.exists():
            return p
    return None


def _table(m: dict, ins: list[int], out: int) -> int | None:
    """Truth table of net out over the nets ins (bit i: the value for input pattern i), or None
    if it does not depend on them alone (a storage cell, a tristate)."""
    n = 1 << len(ins)
    val = {b: sum(1 << i for i in range(n) if i >> k & 1) for k, b in enumerate(ins)}
    val |= {"0": 0, "1": (1 << n) - 1}
    drv = {c["connections"]["Y"][0]: c for c in m["cells"].values() if c["type"] in LOGIC}

    def ev(b):
        if b not in val:
            c = drv.get(b)
            x = [None if c is None else ev(c["connections"][p][0]) for p in ("A", "B") if c is None or p in c["connections"]]
            if None in x:
                return None
            val[b] = ((1 << n) - 1) ^ x[0] if c["type"] == "$_NOT_" else \
                x[0] & x[1] if c["type"] == "$_AND_" else x[0] ^ x[1] if c["type"] == "$_XOR_" else x[0] | x[1]
        return val[b]
    return ev(out)


def primes(table: int, k: int) -> list[tuple[int, int]]:
    """All prime implicants of a k-input truth table, as (mask of the inputs used, values)."""
    cur = {((1 << k) - 1, i) for i in range(1 << k) if table >> i & 1}
    out = []
    while cur:
        nxt, used = set(), set()
        for mask, v in cur:
            for j in range(k):
                if mask >> j & 1 and (mask, v ^ 1 << j) in cur:
                    nxt.add((mask & ~(1 << j), v & ~(1 << j)))
                    used.add((mask, v))
        out += sorted(cur - used)
        cur = nxt
    return out


def exact(m: dict) -> None:
    """Replace the logic of a combinational cell (up to 8 inputs) by the OR of its primes."""
    ports = m["ports"]
    if any(c["type"] not in LOGIC for c in m["cells"].values()) or not m["cells"]:
        return
    ins = [p["bits"][0] for p in ports.values() if p["direction"] == "input"]
    outs = {n: p["bits"][0] for n, p in ports.items() if p["direction"] == "output"}
    tabs = {n: _table(m, ins, b) for n, b in outs.items()}
    if len(ins) > 8 or None in tabs.values():
        return
    cells: dict[str, dict] = {}
    nxt = max(b for b in [*ins, *outs.values()] if isinstance(b, int)) + 1

    def gate(typ: str, a, b=None, y=None):
        nonlocal nxt
        if y is None:
            y, nxt = nxt, nxt + 1
        con = {"A": [a], "Y": [y]} if b is None else {"A": [a], "B": [b], "Y": [y]}
        cells[f"p{len(cells)}"] = {"hide_name": 0, "type": typ, "parameters": {}, "attributes": {}, "connections": con,
                                   "port_directions": {q: "output" if q == "Y" else "input" for q in con}}
        return y

    def tree(typ: str, xs: list):
        r = xs[0]
        for x in xs[1:]:
            r = gate(typ, r, x)
        return r
    inv: dict = {}
    for n, tab in tabs.items():
        # the fewer primes of the function and its complement: an inverting cell ends in a NOT
        full = (1 << (1 << len(ins))) - 1
        ps, neg = min((primes(tab, len(ins)), False), (primes(full ^ tab, len(ins)), True), key=lambda x: len(x[0]))
        if not ps or ps[0][0] == 0:
            raise SystemExit(f"fabtest synth: a cell output {n} is constant")
        terms = []
        for mask, v in ps:
            lits = [ins[j] if v >> j & 1 else inv.get(ins[j]) or inv.setdefault(ins[j], gate("$_NOT_", ins[j]))
                    for j in range(len(ins)) if mask >> j & 1]
            terms.append(tree("$_AND_", lits))
        x = tree("$_OR_", terms)
        gate("$_NOT_" if neg else "$_BUF_", x, y=outs[n])
    m["cells"] = cells
    m["netnames"] = {n: {"hide_name": 0, "bits": p["bits"], "attributes": {}} for n, p in ports.items()}


def cell_gates(d: dict) -> dict:
    """The liberty cells as read by yosys, with a kept buffer wherever an output is only a wire
    from an input (a buffer or delay cell): both of its nets stay fault sites."""
    for m in d["modules"].values():
        m["attributes"] = {k: v for k, v in m.get("attributes", {}).items() if k not in ("blackbox", "whitebox")}
        exact(m)
        used = {b for c in m["cells"].values() for s in c["connections"].values() for b in s if isinstance(b, int)}
        top = max([b for p in m["ports"].values() for b in p["bits"] if isinstance(b, int)] + [1, *used]) + 1
        ins = {b for p in m["ports"].values() if p["direction"] == "input" for b in p["bits"]}
        for name, p in m["ports"].items():
            if p["direction"] != "output" or len(p["bits"]) != 1 or p["bits"][0] not in ins:
                continue
            a, p["bits"] = p["bits"], [top]
            m["netnames"][name]["bits"] = [top]
            m["cells"][f"buf_{name}"] = {"hide_name": 0, "type": "$_BUF_", "parameters": {}, "attributes": {"keep": "1"},
                                         "port_directions": {"A": "input", "Y": "output"},
                                         "connections": {"A": a, "Y": [top]}}
            top += 1
    return d


def store(work: Path, src: Path, lib: Path, mods: list[str], yosys: str) -> None:
    """Fill <work>/hardened/ from the hardened project (or a folder of <T>.nl.v files)."""
    got = {m: find(src, m) for m in mods}
    missing = [m for m, p in got.items() if p is None]
    if missing:
        raise SystemExit(f"fabtest synth: no hardened netlist (<tile>.nl.v) in {src} for: {', '.join(missing)}")
    if not lib.is_file():
        raise SystemExit(f"fabtest synth: --cells {lib}: give the PDK's liberty file (.lib)")
    out = folder(work)
    tmp = out.with_name("hardened.tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    used: set[str] = set()
    for m, p in got.items():
        text = NOPINS.sub("", p.read_text())
        (tmp / f"{m}.v").write_text(text)
        used |= set(re.findall(r"^\s*(\\?[\w$]+)\s+(?:\\\S+ |[\w$]+)\s*\(", text, re.M)) - {"module"}
    r = subprocess.run([yosys, "-q", "-p", f'read_liberty -ignore_miss_func "{lib.resolve()}"; write_json "{(tmp / "lib.json").resolve()}"'],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"fabtest synth: yosys could not read {lib}:\n{(r.stdout + r.stderr)[-2000:]}")
    d = json.loads((tmp / "lib.json").read_text())
    (tmp / "lib.json").unlink()
    unknown = sorted(used - set(d["modules"]))
    if unknown:
        raise SystemExit(f"fabtest synth: cells not in {lib.name}: {', '.join(unknown[:10])}")
    d["modules"] = {k: v for k, v in sorted(d["modules"].items()) if k in used}
    atomic_write_json(tmp / "cells.json", cell_gates(d))
    shutil.rmtree(out, ignore_errors=True)
    tmp.rename(out)


def script(mod: str, work: Path, xor_map: Path, out: Path) -> str:
    h = folder(work).resolve()
    return "\n".join([f'read_json "{h / "cells.json"}"', f'read_verilog "{h / (mod + ".v")}"',
                      f"hierarchy -check -top {mod}", "splitnets", f'write_json "{out}.nets.json"',
                      # kept: opt_clean may otherwise take a cell pin's name for the net
                      f"setattr -set keep 1 {mod}/w:*", "flatten -noscopeinfo", "dfflegalize -cell $_DFFE_PP_ 01 -cell $_DLATCH_P_ x",
                      f'techmap -map "{xor_map}" t:$_XOR_ t:$_XNOR_', "simplemap", "opt_clean",
                      f'write_json "{out}.json"', ""])


def tidy(path: Path, mod: str, bits: int | None = None) -> None:
    """The tile's JSON after script(): one name per net bit, a port's before the hardened
    netlist's own, and cellint__<k> on the nets inside a cell; the gates numbered. bits: the
    configuration bits the tile must hold, one latch each."""
    d = json.loads(path.read_text())
    m = d["modules"][mod]
    pre = path.with_name(f"{mod}.nets.json")
    hard = json.loads(pre.read_text())["modules"][mod]
    real = set(hard["netnames"])
    lost = sorted(real - set(m["netnames"]))
    if lost:
        raise SystemExit(f"fabtest synth: {mod}: {len(lost)} hardened nets lost in flattening, e.g. {', '.join(lost[:5])}")
    pre.unlink()
    types = [c["type"] for c in m["cells"].values()]
    bad = sorted(set(types) - GATES)
    if bad:
        raise SystemExit(f"fabtest synth: {mod}: gates the kernel does not know: {', '.join(bad)}")
    if bits is not None and types.count("$_DLATCH_P_") < bits:
        raise SystemExit(f"fabtest synth: the hardened {mod} has {types.count('$_DLATCH_P_')} latches, "
                         f"fewer than its {bits} configuration bits")
    names, named = {}, set()
    for port in (True, False):
        got = set()
        for n, v in m["netnames"].items():
            b = {x for x in v["bits"] if isinstance(x, int)}
            if (n in m["ports"]) == port and n in real and (port or not b & (named | got)):
                names[n] = v
                got |= b
        named |= got
    k = 0
    for c in m["cells"].values():
        for p, dr in c["port_directions"].items():
            for b in c["connections"][p] if dr == "output" else ():
                if isinstance(b, int) and b not in named:
                    names[f"cellint__{k}"] = {"hide_name": 0, "bits": [b], "attributes": {}}
                    named.add(b)
                    k += 1
    m["netnames"] = names
    m["cells"] = {f"g{i}": c for i, c in enumerate(m["cells"].values())}
    d["modules"] = {mod: m}
    atomic_write_json(path, d)
