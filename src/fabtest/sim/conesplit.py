"""Cones and groups for the power-up check (sim/fastsim/powerup.py, which decides).

For a fault, U = storage elements no config of the test possibly writes in
the faulty run (power-up value unknown, held for the whole test, the same in
every config) and some P config leaves unwritten. Instead of
enumerating 2^|U| assignments, U is split into groups whose forward cones
to the observed outputs share no cell; each group is enumerated on its own
with the rest of U at X.

Cones. In each config the netlist is evaluated in 3-valued logic with the
constants that hold after configuration: every written config latch (its
value from the faulty run's end-of-run state dump), tile inputs held at 0,
GND/VCC, and the fault's stuck net. Cells whose output stays non-constant
are live; the cone of element e in that config is the set of live cells on
a path from e to an observed output (forward from e, backward from the
outputs, through gates, latches and flops). The cone used is the union over
the configs of the set. Two elements whose cones share a cell go into the
same group (union-find). Disjoint cells imply disjoint observed outputs,
because an output port belongs to the cone of the cell driving it.

Pruning with end-of-run latch values is valid only after configuration.
It is used for a config only if no UserCLK edge happens before its last
frame strobe (nothing can store a U-dependent value while latches are
still X); otherwise no cell is treated as constant in that config (the
cell's A2, which clocks between its two writes).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from fabtest.patterns.faults import gen_faults  # noqa: E402

# cell type -> output pin, input pins (all other pins of known cells are inputs)
GATES = {"$_AND_": "Y", "$_OR_": "Y", "$_NOT_": "Y", "$_BUF_": "Y",
         "$_DLATCH_P_": "Q", "$_DFFE_PP_": "Q"}


@dataclass
class Graph:
    cells: dict[str, dict]                      # name -> {type, ins: [bit], out: bit}
    readers: dict[int, list[str]] = field(default_factory=dict)   # bit -> cells reading it
    driver: dict[int, str] = field(default_factory=dict)          # bit -> driving cell
    port_bits: dict[str, int] = field(default_factory=dict)       # port bit name -> bit
    net_bit: dict[str, int] = field(default_factory=dict)         # canonical net name -> bit


def load_graph(netlist_json: Path) -> Graph:
    _, mod = gen_faults.load_top(netlist_json, None)
    bits = gen_faults.analyse(mod)
    g = Graph(cells={})
    for name, cell in mod["cells"].items():
        t = cell["type"]
        if t in GATES:
            out_pin = GATES[t]
        else:
            # Library cell (sky130): pin directions from the JSON; its output is
            # never treated as constant, so cones are structural (larger, still exact).
            outs = [p for p, d in cell["port_directions"].items() if d == "output"]
            if len(outs) != 1:
                raise SystemExit(f"conesplit: {t} has outputs {outs}")
            out_pin = outs[0]
        ins = [b for p, sig in cell["connections"].items() if p != out_pin for b in sig]
        out = cell["connections"][out_pin][0]
        g.cells[name] = {"type": t, "ins": ins, "out": out, "conn": cell["connections"]}
        g.driver[out] = name
        for b in ins:
            if isinstance(b, int):
                g.readers.setdefault(b, []).append(name)
    for pname, port in mod["ports"].items():
        w = len(port["bits"])
        for k, b in enumerate(port["bits"]):
            g.port_bits[f"{pname}[{k}]"] = b
            if w == 1:
                g.port_bits[pname] = b
    for b, e in bits.items():
        g.net_bit[e["names"][0][0]] = b
        for a in e.get("aliases", []):
            g.net_bit.setdefault(a, b)
    return g


V = 2  # non-constant


def propagate(g: Graph, const: dict[int, int]) -> dict[int, int]:
    """3-valued fixpoint: bit -> 0 / 1 / V. `const` pins nets (fault, inputs, latches)."""
    val: dict[int, int] = {}

    def get(b) -> int:
        if isinstance(b, str):   # yosys JSON constant bit: "0", "1", "x", "z"
            return 0 if b == "0" else 1 if b == "1" else V
        return val.get(b, V)

    for b, v in const.items():
        val[b] = v
    order = list(g.cells)
    changed = True
    while changed:
        changed = False
        for name in order:
            c = g.cells[name]
            o = c["out"]
            if o in const:
                continue
            t = c["type"]
            if t not in GATES or t in ("$_DLATCH_P_", "$_DFFE_PP_"):
                nv = V   # state elements are pinned through `const` when known
            else:
                ins = [get(b) for b in c["ins"]]
                if t == "$_AND_":
                    nv = 0 if 0 in ins else 1 if all(x == 1 for x in ins) else V
                elif t == "$_OR_":
                    nv = 1 if 1 in ins else 0 if all(x == 0 for x in ins) else V
                elif t == "$_NOT_":
                    nv = V if ins[0] == V else 1 - ins[0]
                else:  # $_BUF_
                    nv = ins[0]
            if val.get(o, V) != nv:
                val[o] = nv
                changed = True
    return val


def cone(g: Graph, val: dict[int, int], start_bit, out_bits: set[int],
         back_live: set[str]) -> set[str]:
    """Live cells reachable from start_bit (one bit or a set of bits) that can
    reach an observed output."""
    seeds = set(start_bit) if isinstance(start_bit, (set, frozenset, list)) else {start_bit}
    seen: set[str] = set()
    q = deque(seeds)
    vis_bits = set(seeds)
    while q:
        b = q.popleft()
        for c in g.readers.get(b, ()):
            if c in seen or c not in back_live:
                continue
            seen.add(c)
            o = g.cells[c]["out"]
            if o not in vis_bits:
                vis_bits.add(o)
                q.append(o)
    return seen


def backward_live(g: Graph, val: dict[int, int], out_bits: set[int]) -> set[str]:
    """Live cells from which an observed output is reachable through live cells."""
    live = {n for n, c in g.cells.items() if val.get(c["out"], V) == V}
    res: set[str] = set()
    q = deque(b for b in out_bits)
    seen_bits = set(out_bits)
    while q:
        b = q.popleft()
        c = g.driver.get(b)
        if c is None or c not in live or c in res:
            continue
        res.add(c)
        for i in g.cells[c]["ins"]:
            if isinstance(i, int) and i not in seen_bits:
                seen_bits.add(i)
                q.append(i)
    return res


def groups_for(g: Graph, elem_cells: dict[int, str], U: list[int],
               consts_per_cfg: list[dict[int, int] | None], out_bits: set[int],
               carry: set[str] | None = None) -> tuple[list[list[int]], dict[int, set[str]]]:
    """Union-find groups of U by shared cone cells (union over configs).

    carry (sequence mode): the entries of consts_per_cfg are the consecutive
    segments of one run. A flop (cell in `carry`) reached by an element's cone
    in one segment can hold a value that depends on the element into the
    next segments, so its output also seeds the element's cone there.
    """
    cones: dict[int, set[str]] = {e: set() for e in U}
    seeds = {e: {g.cells[elem_cells[e]]["out"]} for e in U}
    for const in consts_per_cfg:
        val = propagate(g, const or {})
        back = backward_live(g, val, out_bits)
        for e in U:
            c = cone(g, val, seeds[e], out_bits, back)
            cell_e = elem_cells[e]
            if cell_e in back:
                c.add(cell_e)
            cones[e] |= c
            if carry:
                seeds[e] |= {g.cells[x]["out"] for x in c if x in carry}
    parent = {e: e for e in U}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owner: dict[str, int] = {}
    for e in U:
        for c in cones[e]:
            if c in owner:
                a, b = find(owner[c]), find(e)
                if a != b:
                    parent[a] = b
            else:
                owner[c] = e
    groups: dict[int, list[int]] = {}
    for e in U:
        groups.setdefault(find(e), []).append(e)
    return sorted(groups.values(), key=lambda x: (len(x), x)), cones


def group_outputs(g: Graph, cells: set[str], out_bits: set[int]) -> set[int]:
    return {g.cells[c]["out"] for c in cells if g.cells[c]["out"] in out_bits}
