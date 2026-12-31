"""The shortest time between the clock pulses of a burst that a good chip passes, per config
(fabtest timing): OpenSTA on the hardened tiles (fabtest synth --netlist) with their wire delays.

For every config the configuration latches are constants (set_case_analysis), so only the routes and
LUTs the config uses are timed. The output of a LUT that the config makes a constant is one too when it
comes from the LUT's flop. Straight from the gates it is not: they glitch when the LUT's inputs change,
the pulses run on, and through a loop they can keep each other going. Two times come out:
  rise   from a rising clock edge to the next one: the slowest path between two flops, with the clock
         tree of the tiles (setup time and clock skew included)
  fall   from a falling edge to the next rising one: an SRAM macro may put its read data out at the
         falling edge
The pulses of the export are T / 2 long, so T = max(rise, 2 * fall). Inputs are held during a burst
and outputs are read after it: neither limits T.

Combinational loops: a config leaves none in its logic, but OpenSTA 3 cuts every loop of the netlist, also
where a constant blocks it, and the paths through the cut are lost. So every config gets a netlist of its own,
whose gates have no timing arc from an input that cannot change their output (Tile.unused); their pins, and so
the load of every wire, stay. What remains are long wires that run back into themselves at the fabric's edge,
closed rings of buffers that nothing drives. Any other loop stops the config (rings()).

The macros (BlockRAM) have no layout and no clock tree here, the tiles have theirs. Data between them is
safe only while the macros' clock comes some time after UserCLK: the hold slacks of both directions give
that window, and the macros are timed with their clock in the middle of it (MACRO_CLK, a port of its own).

Shared pins (route --opt pindir=1): what a driving pad puts on its pin comes back into the fabric at once,
its data and its direction (a pin nobody drives is pulled low). A gate of the library stands for the pad
(PAD) for the pads that a config drives. The others have the tester's value, held but unknown: as a constant
0 it would hide paths. The delay of a real pad cell is not in it.

Not covered: wires between the tiles and to the macros (tiles that abut have none) and on-chip
variation: --margin is for those.

results/<fabric>/<run>/timing/timing.json, report.txt; after an error also the script and log of the failed run
"""
from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fabtest.util import atomic_write_json, atomic_write_text

MACRO_CLK = "fabtest_macro_clk"
PAD = "module fabtest_pad(input I, input T, input DRIVES, input EXT, output O); assign O = DRIVES ? I & T : EXT; endmodule\n"
PERIOD = 2000.0     # ns: above any path, and small enough for OpenSTA's single precision; the times come from the slack
MARGIN = 10.0       # percent


def sta() -> str:
    p = os.environ.get("FABTEST_STA") or shutil.which("sta")
    if not p:
        raise SystemExit("fabtest timing: no OpenSTA (sta) on the PATH; FABTEST_STA=PATH names it")
    return p


def version(exe: str) -> str:
    r = subprocess.run([exe, "-version"], capture_output=True, text=True)
    return next(iter((r.stdout + r.stderr).split()), "?")


def corner(text: str) -> dict:
    """NAME=RC:CELLS.lib[,MACRO.lib...]: RC is the wire corner, a folder of final_views/spef (min, nom, max)."""
    m = re.fullmatch(r"(\w+)=(\w+):(.+)", text)
    if not m:
        raise SystemExit(f"fabtest timing: --corner {text}: NAME=RC:CELLS.lib[,MACRO.lib...]")
    libs = [Path(p).expanduser() for p in m[3].split(",")]
    for p in libs:
        if not p.is_file():
            raise SystemExit(f"fabtest timing: --corner {m[1]}: no file {p}")
    return {"name": m[1], "rc": m[2], "libs": [str(p.resolve()) for p in libs]}


def spef(layout: Path, tile: str, rc: str) -> Path:
    for p in (layout / f"{tile}.{rc}.spef", layout / "Tile" / tile / "macro" / "final_views" / "spef" / rc / f"{tile}.{rc}.spef"):
        if p.exists():
            return p
    raise SystemExit(f"fabtest timing: no wire delays of {tile} in {layout} (Tile/{tile}/macro/final_views/spef/{rc}/{tile}.{rc}.spef)")


# ------------------------------------------------------------------ the netlist

def _yosys(script: str, what: str) -> None:
    from fabtest.synth import yosys
    r = subprocess.run([yosys(), "-q", "-p", script], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"fabtest timing: yosys failed on {what}:\n{(r.stdout + r.stderr)[-2000:]}")


def _through(m: dict) -> tuple[str, str] | None:
    """(input, output) of a cell that only passes its input on, else None."""
    pi = [n for n, p in m["ports"].items() if p["direction"] == "input"]
    po = [n for n, p in m["ports"].items() if p["direction"] == "output"]
    cells = list(m["cells"].values())
    if len(pi) != 1 or len(po) != 1 or any(c["type"] not in ("$_BUF_", "$_NOT_") for c in cells):
        return None
    drv = {c["connections"]["Y"][0]: c for c in cells}
    b, inv = m["ports"][po[0]]["bits"][0], 0
    while b in drv:
        inv ^= drv[b]["type"] == "$_NOT_"
        b = drv[b]["connections"]["A"][0]
    return (pi[0], po[0]) if b == m["ports"][pi[0]]["bits"][0] and not inv else None


def _latch(m: dict) -> tuple[str, str, str] | None:
    """(data, enable, output) pins of a latch cell of the library, else None."""
    ls = [c for c in m["cells"].values() if c["type"] == "$_DLATCH_P_"]   # yosys: one more for an inverted output
    pin = {p["bits"][0]: n for n, p in m["ports"].items()}
    drv = {c["connections"]["Y"][0]: c["connections"]["A"][0] for c in m["cells"].values() if c["type"] == "$_BUF_"}
    out = {a: y for y, a in drv.items()}

    def end(b, step):
        while b not in pin and b in step:
            b = step[b]
        return pin.get(b)
    got = {(end(c["connections"]["D"][0], drv), end(c["connections"]["E"][0], drv), end(c["connections"]["Q"][0], out)) for c in ls}
    got = {r for r in got if None not in r}
    return got.pop() if len(got) == 1 else None


OPS = {"$_AND_": lambda c: c["A"] & c["B"], "$_OR_": lambda c: c["A"] | c["B"], "$_XOR_": lambda c: c["A"] ^ c["B"],
       "$_NOT_": lambda c: ~c["A"], "$_BUF_": lambda c: c["A"]}


def _gate(m: dict) -> tuple[list[str], dict[str, int]] | None:
    """(inputs, {output: its truth table, bit r for the input values r}) of a gate of the library, else None."""
    ins = [n for n, p in m["ports"].items() if p["direction"] == "input"]
    full = (1 << (1 << len(ins))) - 1
    val = {"0": 0, "1": full}
    for k, n in enumerate(ins):
        val[m["ports"][n]["bits"][0]] = sum(1 << r for r in range(1 << len(ins)) if r >> k & 1)
    todo = list(m["cells"].values())
    while todo:
        ready = [c for c in todo if c["type"] in OPS and all(b[0] in val for q, b in c["connections"].items() if q != "Y")]
        if not ready:
            return None
        for c in ready:
            val[c["connections"]["Y"][0]] = OPS[c["type"]]({q: val[b[0]] for q, b in c["connections"].items() if q != "Y"}) & full
        todo = [c for c in todo if c not in ready]
    return ins, {n: val[p["bits"][0]] for n, p in m["ports"].items() if p["direction"] == "output"}


@functools.lru_cache(None)
def _left(table: int, n: int, known: tuple[tuple[int, int], ...]) -> tuple[int | None, frozenset[int]]:
    """(the constant output or None, the inputs that no longer change it) of a gate with n inputs, some of them known."""
    rows = sum(1 << r for r in range(1 << n) if all(r >> k & 1 == v for k, v in known))
    on = table & rows
    if on in (0, rows):
        return int(on != 0), frozenset(range(n))
    fixed = dict(known)
    high = [sum(1 << r for r in range(1 << n) if r >> k & 1) for k in range(n)]
    return None, frozenset(k for k in range(n) if k in fixed or (on & high[k]) >> (1 << k) == on & ~high[k])


class Tile:
    """A hardened tile: its latches by frame and bit, its buffers, its gates, and the pins that drive its nets."""
    def __init__(self, name: str, d: dict, bits: int):
        m, lib = d["modules"][name], d["modules"]
        bufs = {t: _through(c) for t, c in lib.items() if t != name}
        lats = {t: _latch(c) for t, c in lib.items() if t != name}
        self.name, self.bufs = name, {i for i, c in m["cells"].items() if bufs.get(c["type"])}
        drv: dict = {}
        self.pin: dict = {}   # net bit -> instance/pin that drives it
        for i, c in m["cells"].items():
            for p, bs in c["connections"].items():
                if bs and lib[c["type"]]["ports"].get(p, {}).get("direction") == "output":
                    self.pin[bs[0]] = f"{i}/{p}"
            if bufs.get(c["type"]):
                a, y = (c["connections"].get(p) for p in bufs[c["type"]])
                if a and y:      # (a spare buffer has no net at its output)
                    drv[y[0]] = a[0]
        port = {b: (n, k) for n, p in m["ports"].items() for k, b in enumerate(p["bits"]) if isinstance(b, int)
                if p["direction"] == "input"}
        def src(b):
            while b in drv:
                b = drv[b]
            return port.get(b, (None, 0))
        self.latches: list[tuple[str, int, int]] = []   # (pin, frame, bit)
        for i, c in m["cells"].items():
            if lats.get(c["type"]):
                dp, ep, qp = lats[c["type"]]
                (dn, bit), (en, frame) = src(c["connections"][dp][0]), src(c["connections"][ep][0])
                if dn == "FrameData" and en == "FrameStrobe":
                    self.latches.append((f"{i}/{qp}", frame, bit))
        got = {(f, b) for _, f, b in self.latches}
        if len(got) != len(self.latches) or len(got) < bits:
            raise SystemExit(f"fabtest timing: {name}: {len(self.latches)} latches found on FrameData / FrameStrobe, "
                             f"{len(got)} different bits, for {bits} configuration bits")
        self.nets = {n: v["bits"] for n, v in m["netnames"].items()}
        self.lib = {t: g for t, c in lib.items() if t != name and (g := _gate(c))}
        self.gates = {i: (c["type"], {p: b[0] for p, b in c["connections"].items() if b})
                      for i, c in m["cells"].items() if c["type"] in self.lib}
        self.readers: dict = {}   # net bit -> the gates it goes to
        for i, (t, con) in self.gates.items():
            for p in self.lib[t][0]:
                self.readers.setdefault(con.get(p), []).append(i)
        self.net = {p: b for b, p in self.pin.items()}

    def unused(self, ones: set[str], held: dict[str, int]) -> dict[str, frozenset[tuple[str, str]]]:
        """gate -> the ways through it, (output, input), that no change takes in a config: ones, the latch
        pins that hold a 1; held, the output pins that the config makes a constant."""
        val = {"0": 0, "1": 1, **{self.net[p]: int(p in ones) for p, _, _ in self.latches if p in self.net},
               **{self.net[p]: v for p, v in held.items()}}
        gone: dict = {}
        todo = list(self.gates)
        while todo:
            i = todo.pop()
            t, con = self.gates[i]
            ins, outs = self.lib[t]
            known = tuple((k, val[con[p]]) for k, p in enumerate(ins) if con.get(p) in val)
            g = set()
            for o, table in outs.items():
                const, dead = (0, range(len(ins))) if f"{i}/{o}" in held else _left(table, len(ins), known)
                g |= {(o, ins[k]) for k in dead}
                if const is not None and o in con and con[o] not in val:
                    val[con[o]] = const
                    todo += self.readers.get(con[o], [])
            if g:
                gone[i] = frozenset(g)
        return gone

    def verilog(self, src: str, name: str, types: dict[str, str]) -> str:
        """The tile's netlist src as module `name`, with other cells (types) for some of its gates."""
        def cell(m):
            i = m[4].strip().lstrip("\\")
            return f"{m[1]}{types[i]}{m[3]}{m[4]}{m[5]}" if i in types else m[0]
        src = re.sub(rf"^(\s*module\s+){re.escape(self.name)}\b", rf"\g<1>{name}", src, count=1, flags=re.M)
        return re.sub(r"^(\s*)(\w+)(\s+)(\\\S+\s|\w+)(\s*\()", cell, src, flags=re.M)

    def driver(self, net: str) -> str | None:
        return self.pin.get(self.nets[net][0]) if net in self.nets else None


def tiles(spec, work: Path, out: Path) -> dict[str, Tile]:
    from fabtest.synth import _top_modules, hardened
    h, r = hardened.folder(work).resolve(), {}
    def one(t):
        p = out / f"{t}.json"
        _yosys(f'read_json "{h / "cells.json"}"; read_verilog "{h / (t + ".v")}"; hierarchy -check -top {t}; write_json "{p}"', t)
        d = json.loads(p.read_text())
        p.unlink()
        return Tile(t, d, (spec.types.get(t) or {}).get("config_bits") or 0)
    mods = _top_modules(spec)
    if spec.supertiles:
        raise SystemExit("fabtest timing: fabrics with supertiles (DSP) are not supported yet")
    with ThreadPoolExecutor(4) as ex:
        for t, x in zip(mods, ex.map(one, mods)):
            r[t] = x
    return r


def design(spec, work: Path, out: Path, cells: str, shared: bool = False) -> dict:
    """The structural Verilog of everything but the tiles: <out>/top.v and <out>/macros.v (the BlockRAM's
    logic in the cells of the library; its SRAM stays a box, timed by --corner's macro libraries)."""
    from fabtest.synth import MODELS, _top_modules, hardened
    h = hardened.folder(work).resolve()
    wrap = work / "synth" / "fabtest_top.v"
    top = "fabtest_top" if wrap.exists() else "eFPGA"
    src = {m["module"]: spec.proj / "Fabric" / f"{m['module']}.v" for m in spec.d["top"]["macros"]}
    src = {k: p for k, p in src.items() if p.exists()} if wrap.exists() else {}
    boxes = {n: p for n, p in MODELS.items() if any(n in q.read_text() for q in src.values())}
    box = "; ".join(f'read_verilog -lib "{p}"' for p in boxes.values())
    text = []
    for m, p in src.items():
        q = out / f"{m}.map.v"
        _yosys("; ".join(x for x in (box, f'read_verilog "{p}"', f"synth -flatten -top {m}", f'dfflibmap -liberty "{cells}"',
                                     f'abc -liberty "{cells}"', "opt_clean -purge", f'write_verilog -noattr -noexpr "{q}"') if x), m)
        text.append(q.read_text())
        q.unlink()
    (out / "macros.v").write_text("\n".join(text))
    lib = "; ".join([f'read_verilog -lib "{h / (t + ".v")}"' for t in _top_modules(spec)] + [f'read_verilog -lib "{p}"' for p in src.values()])
    _yosys(f'{lib}; read_verilog "{spec.proj / "Fabric" / "eFPGA.v"}"' + (f' "{wrap}"' if wrap.exists() else "")
           + f'; hierarchy -check -top {top}; proc; opt_clean; write_verilog -noattr -noexpr "{out / "top.v"}"', "the top level")
    top_v, n = (out / "top.v").read_text(), 0
    for m in src:   # the macros' clock pins on a clock of their own
        for b in re.findall(rf"^  {m} \\?\S+ \(\n.*?^  \);", top_v, re.M | re.S):
            n += b.count("(UserCLK)")
            top_v = top_v.replace(b, b.replace("(UserCLK)", f"({MACRO_CLK})"))
    if src and not n:
        raise SystemExit(f"fabtest timing: no clock pin of {', '.join(src)} on UserCLK in {out / 'top.v'}")
    if n:
        i = top_v.index(f"module {top}(")
        head, body = top_v[:i], top_v[i:].replace(f"module {top}(", f"module {top}({MACRO_CLK}, ", 1)
        body, k = re.subn(r"^  input UserCLK;$", f"  input UserCLK;\n  input {MACRO_CLK};", body, count=1, flags=re.M)
        if not k:
            raise SystemExit(f"fabtest timing: no port UserCLK in {top} ({out / 'top.v'})")
        (out / "top.v").write_text(head + body)
    pads: list[str] = []
    if shared:   # <pad>_O_top of the fabric from the pin
        (out / "pad.v").write_text(PAD)
        q = out / "pad.map.v"
        _yosys(f'read_verilog "{out / "pad.v"}"; synth -flatten -top fabtest_pad; abc -liberty "{cells}"; opt_clean -purge; '
               f'write_verilog -noattr -noexpr "{q}"', "the pad")
        with (out / "macros.v").open("a") as fh:
            fh.write("\n" + q.read_text())
        q.unlink()
        (out / "pad.v").unlink()
        text = (out / "top.v").read_text()
        i = text.index(f"module {top}(")
        head, body = text[:i], text[i:]
        pads = sorted(set(re.findall(r"\((\w+)_O_top\)", body)))
        for n in pads:
            body = body.replace(f"({n}_O_top)", f"({n}_PIN)")
        j = body.rindex("endmodule")
        body = body[:j] + "".join(f"  wire {n}_PIN;\n  fabtest_pad {n}_PAD (.I({n}_I_top), .T({n}_T_top), .DRIVES({n}_DRIVES), .EXT({n}_EXT), .O({n}_PIN));\n"
                                  for n in pads) + body[j:]
        body = body.replace(f"module {top}(", f"module {top}(" + "".join(f"{n}_DRIVES, {n}_EXT, " for n in pads), 1)
        body = body.replace("  input UserCLK;\n", "  input UserCLK;\n" + "".join(f"  input {n}_DRIVES;\n  input {n}_EXT;\n" for n in pads), 1)
        (out / "top.v").write_text(head + body)
        if not pads:
            raise SystemExit(f"fabtest timing: no pad inputs (<pad>_O_top) in {out / 'top.v'}")
    return {"pads": pads, "top": top, "at": "eFPGA_inst/" if top == "fabtest_top" else "", "boxes": sorted(boxes), "macros": sorted(src)}


# ------------------------------------------------------------------ the configs

def instance(spec, t, at: str) -> tuple[str, str]:
    """(instance path, tile type) of model tile t = (x, y)."""
    x, y = t[0] + 1, t[1]
    typ = spec.grid[y][x]
    return f"{at}Tile_X{x}Y{y}_{typ}", typ


def constants(ff, spec, data: dict, c: int, tl: dict, at: str) -> tuple[list[str], dict]:
    """(the latch pins that hold a 1, {0 / 1: output pins of the LUTs whose flop config c makes a constant})."""
    from fabtest.cfgtest import config_frames
    from fabtest.sim import stimuli
    fr, _ = config_frames(ff, data, c)
    ones = [f"{i}/{pin}" for i, t, x, y in _instances(spec, at) if t in tl
            for pin, f, b in tl[t].latches if fr.get((x, f), {}).get(y, 0) >> b & 1]
    want = sum(bin(w).count("1") for col in fr.values() for w in col.values())
    if want != len(ones):
        raise SystemExit(f"fabtest timing: FF{c:02d}: {want} ones in the bitstream, {len(ones)} in the latches of the hardened tiles")
    _, _, luts = stimuli.config_setup(ff, data, c)
    const: dict = {0: [], 1: []}
    for t in ff.lut_tiles:
        i, typ = instance(spec, t, at)
        for x, (tt, _i0, reg, rv) in luts[t].items():
            if reg and tt in (0, 0xFFFF) and rv == tt & 1:
                pin = tl[typ].driver(x)
                if pin is None:
                    raise SystemExit(f"fabtest timing: {typ}: no net {x} (the LUT's output) in the hardened netlist")
                const[tt & 1].append(f"{i}/{pin}")
    return ones, const


def driven(spec, ff, data: dict, c: int) -> list[str]:
    """The pads that config c drives (its "__pin" markers), by their name in the top level."""
    cfg = data["configs"][c]
    return [f"Tile_X{t[0] + 1}Y{t[1]}_{p}" for t in ff.io_tiles for k, p in enumerate("AB")
            if (cfg.get(ff.tn(t), {}).get("__pin") or "ii")[k] == "o"]


def _instances(spec, at: str) -> list[tuple[str, str, int, int]]:
    return [(f"{at}Tile_X{x}Y{y}_{t}", t, x, y) for y, row in enumerate(spec.grid) for x, t in enumerate(row) if t]


def _group(text: str, i: int) -> int:
    """The end of the Liberty group whose { is the first one from i on."""
    depth = 0
    for m in re.finditer(r"[{}]", text[i:]):
        depth += 1 if m[0] == "{" else -1
        if not depth:
            return i + m.end()
    raise SystemExit("fabtest timing: a Liberty group without an end")


class Library:
    """The cells of --corner's libraries, to write some of them again with fewer timing arcs."""
    def __init__(self, paths: list[str]):
        self.text = [Path(p).read_text() for p in paths]
        self.at = {m[1]: (k, m.end(), m.start()) for k, x in reversed(list(enumerate(self.text)))
                   for m in re.finditer(r'^\s*cell\s*\(\s*"?(\w+)"?\s*\)', x, re.M)}

    @functools.lru_cache(None)   # noqa: B019  (one object per corner of a command)
    def arcs(self, cell: str) -> tuple[int, str, list[tuple[str, tuple, int, int]]]:
        """(its library, its text, its timing groups: (output, inputs, start, end))."""
        if cell not in self.at:
            raise SystemExit(f"fabtest timing: no cell {cell} in the libraries of --corner")
        k, i, first = self.at[cell]
        c, r = self.text[k][i:_group(self.text[k], first)], []
        for q in re.finditer(r'\bpin\s*\(\s*"?(\w+)"?\s*\)', c):
            for a in re.finditer(r"\btiming\s*\(\s*\)", c[q.end():_group(c, q.start())]):
                a0 = q.end() + a.start()
                a1 = _group(c, a0)
                rel = re.search(r'related_pin\s*:\s*"([^"]*)"', c[a0:a1])
                r.append((q[1], tuple(rel[1].split()) if rel else (), a0, a1))
        return k, c, r

    def without(self, cells: dict[tuple[str, frozenset], str]) -> str:
        """A library with the cells {(cell, its (output, input) ways to leave out): new name}."""
        out: dict = {}
        for (t, gone), name in cells.items():
            k, c, arcs = self.arcs(t)
            for o, rel, a0, a1 in reversed(arcs):
                if rel and all((o, x) in gone for x in rel):
                    c = c[:a0] + c[a1:]
            out.setdefault(k, []).append(f"  cell ({name}){c}\n")
        text = []
        for k, cs in out.items():
            head = self.text[k][:min(i for n, _, i in self.at.values() if n == k)]
            text.append(re.sub(r'(library\s*\(\s*"?[^")\s]+)', r"\g<1>_less", head, count=1) + "\n" + "".join(cs) + "}\n")
        return "\n".join(text)


def netlist(spec, work: Path, out: Path, dsg: dict, tl: dict, cfg: tuple) -> tuple[str, dict]:
    """(the Verilog of cfg = (name, ones, constant LUTs, pads driven): every tile with its own cells, and the
    top level that uses them, {(cell, ways left out): new cell})."""
    from fabtest.synth import hardened
    name, ones, const, pads = cfg
    h = hardened.folder(work).resolve()
    top, text, cells = (out / "top.v").read_text(), [], {}
    on = set(ones)
    held = {p: v for v, ps in const.items() for p in ps}
    for i, t, _, _ in _instances(spec, dsg["at"]):
        own = lambda ps: (p[len(i) + 1:] for p in ps if p.startswith(f"{i}/"))   # noqa: E731
        gone = tl[t].unused(set(own(on)), {p: held[f"{i}/{p}"] for p in own(held)})
        types = {g: cells.setdefault((tl[t].gates[g][0], w), f"{tl[t].gates[g][0]}__less{len(cells)}") for g, w in gone.items()}
        short = i.rsplit("/", 1)[-1]
        text.append(tl[t].verilog((h / f"{t}.v").read_text(), f"{name}_{short}", types))
        top, n = re.subn(rf"^(\s*){re.escape(t)}(\s+{re.escape(short)}\s*\()", rf"\g<1>{name}_{short}\g<2>", top, flags=re.M)
        if n != 1:
            raise SystemExit(f"fabtest timing: {n} instances {short} of {t} in {out / 'top.v'}")
    for n in dsg.get("pads", ()):
        if n not in pads:   # what the fabric gives a pad that does not drive goes nowhere
            top = top.replace(f".I({n}_I_top), .T({n}_T_top)", ".I(1'b0), .T(1'b0)")
    return "\n".join([*text, top]), cells


def _open(spec, out: Path, cn: dict, layout: Path, dsg: dict, res: Path, sources: list[Path], libs: list[Path] = ()) -> list[str]:
    """The start of an OpenSTA script: libraries, netlist, wire delays, clocks."""
    L = [f'read_liberty "{p}"' for p in (*cn["libs"], *(p for p in libs if p.stat().st_size))] + \
        [f'read_verilog "{p}"' for p in sources if p.stat().st_size] + \
        [f"link_design {dsg['top']}"] + [f'read_spef -path {i} "{spef(layout, t, cn["rc"])}"' for i, t, _, _ in _instances(spec, dsg["at"])]
    L += [f"create_clock -name clk -period {PERIOD:g} [get_ports UserCLK]"]
    if dsg.get("macros"):
        L += [f"create_clock -name mclk -period {PERIOD:g} [get_ports {MACRO_CLK}]"]
    return L + ["set_propagated_clock [all_clocks]", f'set o [open "{res}" w]']


def window(spec, work: Path, out: Path, cn: dict, layout: Path, dsg: dict, tl: dict, res: Path) -> str:
    """The OpenSTA script for the window of the macros' clock: the hold slack from the macros to the tiles
    and back, over all routes that a config can choose."""
    from fabtest.synth import hardened
    h = hardened.folder(work).resolve()
    return "\n".join(_open(spec, out, cn, layout, dsg, res, [*(h / f"{t}.v" for t in tl), out / "macros.v", out / "top.v"]) + [
        "proc late {a b} { set pe [lindex [find_timing_paths -path_delay min -from [get_clocks $a] -to [get_clocks $b] "
        "-group_path_count 1] 0]; if {$pe == \"\"} { error \"no data path from clock $a to clock $b\" }; return [get_property $pe slack] }",
        'puts $o [format "%.4f %.4f" [expr {max(0, -[late mclk clk])}] [late clk mclk]]', "close $o", "exit"]) + "\n"


def script(spec, out: Path, cn: dict, layout: Path, dsg: dict, tl: dict, cfg: tuple, net: Path, lib: Path, res: Path,
           mid: float = 0.0) -> str:
    """The OpenSTA script of one corner for cfg = (name, ones, constant LUTs, pads driven), whose netlist is net with the
    cells of lib. mid: how much later than UserCLK the macros' clock comes."""
    f, ones, const, pads = cfg
    every = " ".join(f"{i}/{pin}" for i, t, _, _ in _instances(spec, dsg["at"]) for pin, _, _ in tl[t].latches)
    L = _open(spec, out, cn, layout, dsg, res, [out / "macros.v", net], [lib])
    if dsg.get("macros"):
        L += [f"set_clock_latency -source {mid:.4f} [get_clocks mclk]"]
    L += ["proc name {pe w} { return [get_property [get_property $pe $w] full_name] }",
          # sep: the time between the two clock edges, less the slack (setup); for hold the slack itself
          # one path per path group comes back, and every clock is a group: the one with the least slack
          "proc one {f k opts sep} { global o; set pe \"\"; foreach x [eval find_timing_paths $opts -group_path_count 1] {",
          '  if {$pe == "" || [get_property $x slack] < [get_property $pe slack]} { set pe $x } }',
          '  if {$pe == ""} { puts $o "$f $k none" } else { puts $o "$f $k [format %.4f [expr {$k == "hold" ? [get_property $pe slack] : $sep - [get_property $pe slack]}]] '
          '[name $pe startpoint] [name $pe endpoint]" } }',
          "proc put {v l} { if {[llength $l]} { set_case_analysis $v [get_pins $l] } }",
          f"put 0 {{{every}}}"]
    L += [f"set_case_analysis {int(n in pads)} [get_ports {n}_DRIVES]" for n in dsg.get("pads", ())]
    L += [f"put 1 {{{' '.join(ones)}}}", f"put 0 {{{' '.join(const[0])}}}", f"put 1 {{{' '.join(const[1])}}}",
          f"one {f} rise {{-path_delay max -rise_from [all_clocks]}} {PERIOD:g}",
          f"one {f} fall {{-path_delay max -fall_from [all_clocks]}} {PERIOD / 2:g}",
          f"one {f} hold {{-path_delay min}} 0",
          f'puts "LOOPS {f}"; check_setup -loops -verbose; puts "END {f}"', "close $o", "exit"]
    return "\n".join(L) + "\n"


def loops(log: str) -> dict[str, list[list[str]]]:
    """config -> the loops OpenSTA reports, each the pins it goes through."""
    r = {}
    for f, body in re.findall(r"^LOOPS (\w+)\n(.*?)^END \1$", log, re.M | re.S):
        ls: list = [[]]
        for ln in body.splitlines():
            w = ln.strip()
            if re.fullmatch(r"-+", w):
                ls.append([])
            elif re.fullmatch(r"\S+/\S+", w):
                ls[-1].append(w)
        n = re.search(r"There (?:is|are) (\d+) combinational loop", body)
        ls = [x for x in ls if x]
        if (int(n[1]) if n else 0) != len(ls):
            raise SystemExit(f"fabtest timing: {f}: OpenSTA reports {n[1] if n else 0} loops and lists {len(ls)}")
        r[f] = ls
    return r


def rings(ls: list[list[str]], buffers: set[str]) -> list[str]:
    """The first pins of the loops that are more than a closed ring of buffers (a buffer has one input:
    a ring of them has no way in, so no path is lost where it is cut)."""
    return [x[0] for x in ls if not {p.rsplit("/", 1)[0] for p in x} <= buffers]


# ------------------------------------------------------------------ fabtest timing

def inputs_key(work: Path, run: Path) -> dict:
    from fabtest.synth import netlist_key
    from fabtest.util import sha1_file
    return {"configs": sha1_file(run / "configs.json"), "netlist": netlist_key(work)}


def load(work: Path, run: Path) -> dict | None:
    """The run's timing.json, or None when there is none for these configs and this netlist."""
    p = run / "timing" / "timing.json"
    if not p.exists():
        return None
    d = json.loads(p.read_text())
    return d if d["inputs"] == inputs_key(work, run) else None


def period(r: dict) -> float:
    """T for pulses T / 2 long."""
    return max(r["rise"], 2 * r["fall"])


def timing(spec, work: Path, run: Path, corners: list[dict], layout: Path, only: list[int] | None = None,
           jobs: int = 2, margin: float = MARGIN) -> str:
    from fabtest import pipeline
    from fabtest.sim import pins as shared
    from fabtest.synth import hardened
    if not hardened.active(work):
        raise SystemExit("fabtest timing: the netlist is not of hardened tiles (fabtest synth --netlist DIR --cells LIB)")
    if len({c["name"] for c in corners}) != len(corners):
        raise SystemExit("fabtest timing: two corners with one name")
    exe = sta()
    data = json.loads((run / "configs.json").read_text())
    idx = only if only is not None else list(range(len(data["configs"])))
    if not idx or not all(0 <= c < len(data["configs"]) for c in idx):
        raise SystemExit(f"fabtest timing: the run has configs 0 to {len(data['configs']) - 1}")
    out = (run / "timing").resolve()
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    ff = pipeline.model(spec)
    tl = tiles(spec, work, out)
    dsg = design(spec, work, out, corners[0]["libs"][0], shared.used_by(data))
    for c in corners:
        have = set().union(*(_cells(Path(p)) for p in c["libs"]))
        miss = [b for b in dsg["boxes"] if b not in have]
        if miss:
            raise SystemExit(f"fabtest timing: --corner {c['name']}: no library with the macro {', '.join(miss)}")
    cfgs = [(f"FF{c:02d}", *constants(ff, spec, data, c, tl, dsg["at"]), driven(spec, ff, data, c)) for c in idx]
    print(f"fabtest timing: {len(cfgs)} configs, corners {', '.join(c['name'] for c in corners)}", flush=True)
    libs = {c["name"]: Library(c["libs"]) for c in corners}

    def run_sta(base: Path, text: str, c: dict) -> tuple[list[list[str]], str]:
        """(the rows of the result file, the log) of an OpenSTA script."""
        tcl, res = base.with_suffix(".tcl"), base.with_suffix(".res")
        tcl.write_text(text)
        r = subprocess.run([exe, "-no_splash", "-exit", str(tcl)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        rows = [ln.split() for ln in res.read_text().splitlines()] if res.exists() else []
        err = re.search(r"^Error.*", r.stdout, re.M)
        if r.returncode or err or not rows:
            base.with_suffix(".log").write_text(r.stdout)
            raise SystemExit(f"fabtest timing: OpenSTA failed at corner {c['name']}: {err[0] if err else r.stdout[-500:]}")
        tcl.unlink()
        res.unlink()
        return rows, r.stdout

    def clock(c):
        if not dsg["macros"]:
            return None
        base = out / f"{c['name']}-window"
        (lo, hi), = run_sta(base, window(spec, work, out, c, layout, dsg, tl, base.with_suffix(".res")), c)[0]
        lo, hi = float(lo), float(hi)
        if lo >= hi:
            raise SystemExit(f"fabtest timing: corner {c['name']}: no clock for the macros keeps the data between them and the tiles "
                             f"(at least {lo:.2f} ns after UserCLK one way, at most {hi:.2f} ns the other)")
        return [lo, hi, round((lo + hi) / 2, 4)]

    def one(cfg):
        """config -> [(corner, rows, loops)]"""
        net, r = out / f"{cfg[0]}.v", []
        text, cells = netlist(spec, work, out, dsg, tl, cfg)
        net.write_text(text)
        for c in corners:
            base = out / f"{c['name']}-{cfg[0]}"
            lib = base.with_suffix(".lib")
            lib.write_text(libs[c["name"]].without(cells))
            rows, log = run_sta(base, script(spec, out, c, layout, dsg, tl, cfg, net, lib, base.with_suffix(".res"),
                                             (window_ns[c["name"]] or [0, 0, 0])[2]), c)
            if len(rows) != 3:
                raise SystemExit(f"fabtest timing: OpenSTA gave {len(rows)} of 3 times for {cfg[0]} at corner {c['name']}")
            r.append((c["name"], rows, loops(log)))
            lib.unlink()
        net.unlink()
        return r
    with ThreadPoolExecutor(max(1, jobs)) as ex:
        window_ns = dict(zip((c["name"] for c in corners), ex.map(clock, corners)))
        done = [x for r in ex.map(one, cfgs) for x in r]
    bufs = {f"{i}/{b}" for i, t, _, _ in _instances(spec, dsg["at"]) for b in tl[t].bufs}
    res: dict = {f: {} for f, *_ in cfgs}
    nring = 0
    for c, rows, lp in done:
        for f, k, v, *ends in rows:
            r = res[f].setdefault(c, {})
            r[k] = 0.0 if v == "none" and k != "hold" else None if v == "none" else float(v)
            if ends:
                r[f"{k}_path"] = ends
        for f, ls in lp.items():
            bad = rings(ls, bufs)
            if bad:
                raise SystemExit(f"fabtest timing: {f}: {len(bad)} combinational loops through logic (at {', '.join(bad[:3])}): a "
                                 "glitch can go round in them, so the config may never settle, whatever T is")
            nring = max(nring, len(ls))
    for r in res.values():
        for x in r.values():
            x["T"] = round(period(x), 3)
            if x["T"] > PERIOD / 2:
                raise SystemExit(f"fabtest timing: a path of {x['T']:g} ns: more than half the clock period it is timed with")
    d = {"inputs": inputs_key(work, run), "corners": corners, "layout": str(layout), "margin_pct": margin, "rings": nring,
         "macro_clock_ns": {c: w for c, w in window_ns.items() if w}, "opensta": version(exe),
         "pulse": "T / 2", "configs": res,
         "T_ns": {f: round(max(x["T"] for x in r.values()) * (1 + margin / 100), 2) for f, r in res.items()}}
    text = report(d, spec.d.get("name", work.name))
    atomic_write_text(out / "report.txt", text)
    atomic_write_json(out / "timing.json", d, indent=1)
    return text


def _cells(p: Path) -> set[str]:
    return set(re.findall(r'^\s*cell\s*\(\s*"?(\w+)', p.read_text(), re.M))


def report(d: dict, name: str) -> str:
    cs = [c["name"] for c in d["corners"]]
    L = [f"fabtest timing: {name}, {len(d['configs'])} configs: the shortest time T between the pulses of a burst (ns)", "",
         f"  {'corner':<10s}{'median':>9s}{'slowest':>9s}   config"]
    for c in cs:
        v = sorted((r[c]["T"], f) for f, r in d["configs"].items())
        L.append(f"  {c:<10s}{v[len(v) // 2][0]:9.1f}{v[-1][0]:9.1f}   {v[-1][1]}")
    mem = [f for f, r in d["configs"].items() if any(2 * x["fall"] > x["rise"] for x in r.values())]
    L += ["", "  The pulses are T / 2 long." + (f" In {len(mem)} configs data that leaves an SRAM at the falling edge sets T: shorter"
                                                 if mem else ""),
          *(["  pulses leave it more time and allow a shorter T (rise and fall in timing.json)."] if mem else [])]
    if d.get("macro_clock_ns"):
        L += ["", "  The clock of the macros has to come after UserCLK (ns), or data between them and the tiles is lost at any T:",
              *(f"    {c:<8s}{lo:6.2f} to {hi:.2f}, timed with {mid:.2f}" for c, (lo, hi, mid) in d["macro_clock_ns"].items())]
    neg = sorted({(c, f) for f, r in d["configs"].items() for c in cs if (r[c]["hold"] or 0) < 0})
    if neg:
        c, f = min(neg, key=lambda x: d["configs"][x[1]][x[0]]["hold"])
        r = d["configs"][f][c]
        L += ["", f"  Hold: data arrives {-r['hold']:.2f} ns too early ({c}, {f}: {' to '.join(r['hold_path'])}), whatever T is.",
              ]
    L += ["", f"  config   T with {d['margin_pct']:g}% margin   " + "".join(f"{c:>9s}" for c in cs)]
    L += [f"  {f:<9s}{d['T_ns'][f]:18.1f}   " + "".join(f"{r[c]['T']:9.1f}" for c in cs) for f, r in d["configs"].items()]
    return "\n".join(L) + "\n"
