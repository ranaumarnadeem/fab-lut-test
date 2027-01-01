#!/usr/bin/env python3
"""Model of the full FABulous demo fabric from its generated eFPGA.v.

rtl/fabric/eFPGA.v (copied from ext/demo/Fabric) instantiates 196 tiles; the DSP
supertile (rtl/fabric/DSP/DSP.v) holds DSP_top and DSP_bot. Every tile input
bit is resolved through the instance connections (both hierarchy levels) to
the tile output bit that drives it, a top-level input port (border) or
nothing (tied 0). Tile models: LUT4AB (model/sm_configs.py), the I/O tiles
(model/wio_model.py), every other type model/tile_model.TileType (BEL
outputs never selected: RegFile, DSP MULADD, RAM_IO pass BELs are not modelled).

Coordinates: model (x, y) = eFPGA (X - 1, Y), so the W_IO column is x = -1 as
in model/fabric.Array (fabric mode) and the router / stimulus code applies
unchanged. Border: the pads of the I/O tiles in; their pad outputs and Config_access
bits out (the RAM2FAB / FAB2RAM ports face the BRAMs).

Interface: model/fabric.Array (ops, grade, cycles, stim, seq_expected).
"""
from __future__ import annotations

import math
import random
import re
from pathlib import Path

import numpy as np

from fabtest.paths import DEMO, REPO as ROOT  # noqa: E402
from fabtest.model import fabric  # noqa: E402
from fabtest.model import sm_configs as sc  # noqa: E402
from fabtest.model import tile_model, tile_parse  # noqa: E402

FAB = ROOT / "rtl" / "fabric"
TYPE_DIR = {"RegFile": FAB / "RegFile", "RAM_IO": FAB / "RAM_IO", "DSP_top": FAB / "DSP", "DSP_bot": FAB / "DSP",
            "N_term_single": ROOT / "rtl" / "term", "S_term_single": ROOT / "rtl" / "term",
            "N_term_DSP": FAB / "N_term_DSP", "S_term_DSP": FAB / "S_term_DSP",
            "N_term_RAM_IO": FAB / "N_term_RAM_IO", "S_term_RAM_IO": FAB / "S_term_RAM_IO",
            "N_term_single2": FAB / "N_term_single2", "S_term_single2": FAB / "S_term_single2"}
CFG_PORTS = {"FrameData", "FrameStrobe", "FrameData_O", "FrameStrobe_O", "UserCLK", "UserCLKo"}


def _strip(text: str) -> str:
    return re.sub(r"/\*.*?\*/", "", re.sub(r"//[^\n]*", "", text), flags=re.S)


def _ports(text: str, mod: str, params: dict | None = None) -> dict[str, tuple[str, int]]:
    """port -> (direction, width) of module `mod` (FABulous generated headers); parameter
    names in ranges from `params` (default the demo's 32 / 20)."""
    params = params or {"FrameBitsPerRow": 32, "MaxFramesPerCol": 20}
    text = _strip(text)
    m = re.search(rf"module\s+{mod}\b.*?\((.*?)\);", text, re.S)
    hdr = m.group(1)
    out = {}
    for d, hi, lo, n in re.findall(r"(input|output)\s+(?:wire\s+)?(?:\[\s*([^:\]]+):\s*(\d+)\s*\]\s*)?(\w+)", hdr):
        if hi:
            for k, v in params.items():
                hi = hi.replace(k, str(v))
            w = eval(hi, {"__builtins__": {}}, {}) - int(lo) + 1   # integer arithmetic only (REVIEW M10)
        else:
            w = 1
        out[n] = (d, w)
    return out


_KEYWORDS = {"module", "input", "output", "inout", "wire", "reg", "assign", "always", "initial", "if", "else",
             "case", "function", "task", "localparam", "parameter", "genvar", "generate", "begin", "end",
             "for", "integer", "endmodule"}


def _other_instances(text: str) -> list[tuple[str, str]]:
    """(module type, instance) of the instances that are not tiles (Tile_*): the model
    leaves them out, so a supertile with any is refused (REVIEW M5)."""
    text = re.sub(r"`ifdef EMULATION.*?`endif", "", _strip(text), flags=re.S)
    return [(t, i) for t, i in re.findall(r"(?:^|;|\))\s*(\w+)\s+(?:#\s*\(.*?\)\s*)?(\w+)\s*\(", text, re.S)
            if t not in _KEYWORDS and i not in _KEYWORDS and not i.startswith("Tile_")]


def _instances(text: str) -> list[tuple[str, str, dict[str, str]]]:
    """(module type, instance, {port: expression}) of a FABulous-generated top."""
    text = _strip(text)
    text = re.sub(r"`ifdef EMULATION.*?`endif", "", text, flags=re.S)
    out = []
    for typ, inst, body in re.findall(r"(?:\(\* keep \*\)\s*)?(\w+)\s+(Tile_\w+)\s*\((.*?)\);", text, re.S):
        conns = dict(re.findall(r"\.(\w+)\(\s*([^()]*?)\s*\)", body))
        out.append((typ, inst, conns))
    return out


class FullFabric(fabric.Array):
    def __init__(self, n_rand: int = 54, bram: bool = False, spec=None):
        """bram: the fabric with its BlockRAMs (synth/build_fabbram.sh, netlist fullbram):
        the RAM_IO data paths become BRAM reads and writes (bel_ops op Q).
        spec: a fabtest FabricSpec (fabtest/spec.py): paths, geometry and frame parameters
        from the FABulous project copy; without it the demo copy under rtl/."""
        self.fabric = True
        self.n_rand = n_rand
        self._cmemo, self._static, self._mop = {}, {}, {}
        self.name = "fullbram" if bram else "fullfabric"
        self.bram = bram
        if spec is not None:
            self.type_dir = {t: Path(v["dir"]) for t, v in spec.types.items()}
            self.efpga_v = spec.proj / "Fabric" / "eFPGA.v"
            self.top_v = spec.proj / "Fabric" / "eFPGA_top.v"
            super_v = {n: Path(v["dir"]) / f"{n}.v" for n, v in spec.supertiles.items()}
            self.R, self.C = spec.rows, spec.cols
            self.frame_bits, self.frames = spec.params["frame_bits"], spec.params["frames"]
        else:
            self.type_dir = dict(TYPE_DIR, LUT4AB=ROOT / "rtl", W_IO=ROOT / "rtl" / "W_IO")
            self.efpga_v = FAB / "eFPGA.v"
            self.top_v = DEMO / "Fabric" / "eFPGA_top.v"
            super_v = {"DSP": FAB / "DSP" / "DSP.v"}
            self.R, self.C = 16, 10
            self.frame_bits, self.frames = 32, 20
        self.params = {"FrameBitsPerRow": self.frame_bits, "MaxFramesPerCol": self.frames}
        top = self.efpga_v.read_text()
        self.super_text = {n: p.read_text() for n, p in super_v.items()}
        self.top_ports = _ports(top, "eFPGA", self.params)
        self.types: dict = {}        # tile -> type name
        self.gen: dict = {}          # type -> TileType (generic types)
        self.io = self._io_types()   # I/O tile type -> wio_model.IoTile
        conns: list = []             # (tile, port, expression in the eFPGA scope)
        for typ, inst, cn in _instances(top):
            X, Y = map(int, re.match(r"Tile_X(\d+)Y(\d+)_", inst).groups())
            if typ in self.super_text:
                # supertile: its port <p> is the eFPGA expression; inside, sub-tiles connect
                # to the supertile's ports or internal wires (e.g. top2bot) by name
                inner = _instances(self.super_text[typ])
                extra = _other_instances(self.super_text[typ])
                if extra:
                    raise SystemExit(f"fabtest: supertile {typ}: instances other than tiles are not "
                                     f"modelled: {extra[:4]}")
                for styp, sinst, scn in inner:
                    dx, dy = map(int, re.match(r"Tile_X(\d+)Y(\d+)_", sinst).groups())
                    t = (X + dx - 1, Y + dy)
                    self.types[t] = styp
                    for p, e in scn.items():
                        if p in CFG_PORTS:
                            continue
                        e2 = cn.get(e, f"{inst}/{e}")     # a DSP port -> its eFPGA wire, else internal
                        conns.append((t, p, e2))
                continue
            t = (X - 1, Y)
            self.types[t] = typ
            for p, e in cn.items():
                if p not in CFG_PORTS:
                    conns.append((t, p, e))
        for typ in set(self.types.values()):
            if typ != "LUT4AB" and typ not in self.io:
                self.gen[typ] = tile_model.TileType(self.type_dir[typ], typ, spec.bel_sources(typ) if spec else ())
        # the place of LUT4AB's config bits in the frames: the fabric's own
        self.lut_cfgmem = tile_parse.parse_configmem(self.type_dir["LUT4AB"] / "LUT4AB_ConfigMem.v") \
            if "LUT4AB" in self.types.values() else None
        # port widths and directions per type
        self.tports = {}
        for typ in set(self.types.values()):
            txt, mod = (self.type_dir[typ] / f"{typ}.v").read_text(), typ
            self.tports[typ] = _ports(txt, mod, self.params)
        # wire bit -> driver: (tile, output port bit) or ("PAD", top input port)
        drv, readers = {}, []
        for t, p, e in conns:
            d, w = self.tports[self.types[t]].get(p, (None, 0))
            if d is None:
                continue
            for k in range(w):
                bitname = f"{p}[{k}]" if self._is_bus(t, p) else p
                wb = (e, k)
                if d == "output":
                    drv[wb] = (t, bitname)
                else:
                    readers.append((t, bitname, wb))
        for n, (d, w) in self.top_ports.items():
            if d == "input":
                for k in range(w):
                    drv[(n, k)] = ("PAD", n if w == 1 else f"{n}[{k}]")
        self.in_drv = {}
        for t, bitname, wb in readers:
            self.in_drv[(t, bitname)] = drv.get(wb)
        # tile inputs eFPGA.v leaves unconnected (e.g. Ci of a LUT4AB under a RegFile,
        # which has no Co): undriven, as an open wire at the fabric edge
        for t, typ in self.types.items():
            for p, (d, w) in self.tports[typ].items():
                if d == "input" and p not in CFG_PORTS:
                    for k in range(w):
                        self.in_drv.setdefault((t, f"{p}[{k}]" if self._is_bus(t, p) else p), None)
        self.out_port = {}           # (tile, output port bit) -> top output port
        for t, p, e in conns:
            d, w = self.tports[self.types[t]].get(p, (None, 0))
            if d == "output" and e in self.top_ports and self.top_ports[e][0] == "output":
                for k in range(w):
                    self.out_port[(t, f"{p}[{k}]" if self._is_bus(t, p) else p)] = e if w == 1 else f"{e}[{k}]"
        self.lut_tiles = sorted((t for t, ty in self.types.items() if ty == "LUT4AB"), key=lambda t: (t[1], t[0]))
        self.io_tiles = sorted((t for t, ty in self.types.items() if ty in self.io), key=lambda t: (t[1], t[0]))
        if any(t[0] != -1 for t in self.io_tiles):   # the router looks for pads west of each row
            raise SystemExit("fabtest: I/O tiles outside the first column are not supported yet")
        self.other_tiles = sorted((t for t, ty in self.types.items() if ty != "LUT4AB" and ty not in self.io),
                                  key=lambda t: (t[1], t[0]))
        self.tiles = self.lut_tiles + self.io_tiles + self.other_tiles
        # pad_at[j]: (I/O tile, port <p>_O_top) of border input j
        self.pad_at = [(t, p) for t in self.io_tiles for p in self.io_tile(t).PADS_IN]
        self.border_in = [f"PAD/{self.out_or_pad(t, p)}" for t, p in self.pad_at]
        if not self.border_in:
            raise SystemExit("fabtest: the fabric has no I/O tile (pads with a Config_access each): nothing to test it through")
        if self.C > 32:
            raise SystemExit(f"fabtest: {self.C} columns: a frame address holds 32 (5 bits)")
        self.border_out = [self.net(t, o) for t in self.io_tiles for o in self.io_tile(t).PADS_OUT + self.io_tile(t).CBITS]
        nb = len(self.border_in)
        self.W = math.ceil(math.log2(nb + 2))
        codes = {n: j + 1 for j, n in enumerate(self.border_in)}
        self.vecs = [sum(((codes[n] >> b) & 1) << j for j, n in enumerate(self.border_in)) for b in range(self.W)]
        self.vecs += [v ^ ((1 << nb) - 1) for v in self.vecs]
        rnd = random.Random(9100)
        self.vecs += [rnd.getrandbits(nb) for _ in range(n_rand)]
        self.NS = len(self.vecs)
        self.FULL = (1 << self.NS) - 1
        self.invec = {n: sum(((self.vecs[s] >> j) & 1) << s for s in range(self.NS))
                      for j, n in enumerate(self.border_in)}
        self.invec["GND"] = 0
        self.invec["XU"] = 0   # undriven inputs (tainted: never selected, never observed)
        self.rf_pins = self._rf_pins()
        self.bram_pins = self._bram_pins() if bram else {}
        # route --opt wioreg (Array.wq): the W_IO A_Q / B_Q known (op r), the rest as tainted;
        # x_seeds, rings and x_muxes stay those of the default (the second call)
        self.tainted_wq = self._taint(wq=True)
        self.tainted = self._taint()
        self.route_max_pop = 3000   # fab_router: cap the Dijkstra exploration per route
        self.route_max_reach = 10000  # and the incremental loop check (exact check per config)
        self.loop_max_moves = 20000

    def _io_types(self) -> dict:
        from fabtest.model import wio_model as wm
        return {"W_IO": wm.W_IO}

    def io_tile(self, t):
        return self.io.get(self.types.get(t))

    def pads(self, t) -> list[str]:
        """The pad letters of I/O tile t."""
        return self.io_tile(t).pads

    def configmem(self, typ: str) -> dict:
        """config bit -> (frame, FrameData bit) of a tile type."""
        return self.lut_cfgmem if typ == "LUT4AB" else self.io[typ].TILE.configmem if typ in self.io \
            else self.gen[typ].configmem

    def _rf_pins(self) -> dict:
        """RegFile tile -> {"D", "W", "A", "B": nets of the BEL pins, "en"}."""
        return {t: {"D": [self.canon(t, f"D{k}") for k in range(4)],
                    "W": [self.canon(t, f"W_ADR{k}") for k in range(5)],
                    "A": [self.canon(t, f"A_ADR{k}") for k in range(5)],
                    "B": [self.canon(t, f"B_ADR{k}") for k in range(5)],
                    "en": self.canon(t, "W_en")} for t in self.tiles if self.types[t] == "RegFile"}

    def _bram_pins(self) -> dict:
        """BRAM k -> {"rd_data": [32 model nets: the RAM_IO InPass outputs], "rd_addr", "wr_addr",
        "wr_data", "C": [the RAM_IO OutPass inputs, C0..C5], "tiles"} (eFPGA_top.v wiring)."""
        top = self.top_v.read_text()
        inst = re.search(r"\neFPGA eFPGA_inst \((.*?)\n\);", top, re.S).group(1)
        wire = {}   # (bus, index) -> (tile, BEL pin net)
        for p, bus, i in re.findall(r"\.(Tile_X\d+Y\d+_(?:RAM2FAB|FAB2RAM)\w+)\((\w+)\[(\d+)\]\)", inst):
            X, Y, loc = re.match(r"Tile_X(\d+)Y(\d+)_(\w+)", p).groups()
            t = (int(X) - 1, int(Y))
            # RAM2FAB_Dj_Ik: InPass input -> its output Ok (the fabric side); FAB2RAM_xx_Ok:
            # OutPass output -> its input Ik (the fabric side)
            loc = re.sub(r"_I(\d)$", r"_O\1", loc) if loc.startswith("RAM2FAB") else re.sub(r"_O(\d)$", r"_I\1", loc)
            wire[(bus, int(i))] = (t, self.canon(t, loc))
        out = {}
        for k, body in re.findall(r"BlockRAM_1KB Inst_BlockRAM_(\d+) \((.*?)\n\);", top, re.S):
            pins = {}
            for pin, bus, hi, lo in re.findall(r"\.(\w+)\((\w+)\[(\d+)(?::(\d+))?\]\)", body):
                lo = int(lo) if lo else int(hi)
                pins[pin] = [wire[(bus, j)][1] for j in range(lo, int(hi) + 1)]
            pins["C"] = [pins.pop(f"C{j}")[0] for j in range(6)]
            pins["tiles"] = sorted({wire[(bus, int(j))][0] for bus, j in
                                    re.findall(r"\((\w+)\[(\d+)", body) if (bus, int(j)) in wire})
            out[int(k)] = pins
        return out

    def bel_ops(self, t) -> dict:
        """DSP_bot: MULADD at config 0 (Q = A * B + C, combinational). RegFile: op F, read
        port data (fabric.seq_expected: 32 x 4 memory, X until written; two-valued model:
        D); defined once the test config pins W_en and the addresses (fab_router.backbone,
        constant LUTs). RAM_IO (BRAM data) stays opaque."""
        typ = self.types.get(t)
        if typ not in ("DSP_bot", "RegFile") and not (typ == "RAM_IO" and self.bram):
            return {}
        c = self.__dict__.setdefault("_belops", {})
        if t in c:
            return c[t]
        if typ == "RAM_IO":   # BRAM read data (op Q: state; two-valued model: the write data)
            c[t] = {}
            for k, p in self.bram_pins.items():
                for i, n in enumerate(p["rd_data"]):
                    tile, loc = n.split("/", 1)
                    if tile == self.tn(t):
                        c[t][loc] = ("Q", ([p["wr_data"][i]], (k, i)))
            return c[t]
        if typ == "RegFile":
            p = self.rf_pins[t]
            c[t] = {f"{port}D{k}": ("F", ([p["D"][k]] + p[port], (t, port, k))) for port in "AB" for k in range(4)}
            return c[t]
        gt = self.gen["DSP_bot"]
        pin = {p.split(".", 1)[1]: n for n, p in {**gt.bel_in, **gt.bel_out}.items() if "MULADD" in p}
        ins = [self.canon(t, pin[f"{x}{i}"]) for x, w in (("A", 8), ("B", 8), ("C", 20)) for i in range(w)]
        c[t] = {pin[f"Q{k}"]: ("M", (ins, k)) for k in range(20)}
        return c[t]

    def _taint(self, wq: bool = False) -> set:
        """Nets that carry an unknown value whatever the selects: the BEL outputs of the
        unmodelled tile types (registers X at power-up) and the W_IO registered pad
        inputs, and every net they reach through fixed wiring (direct wires,
        pass-throughs, tile borders). Never selected (fab_router.Graph.forbidden)."""
        succ: dict = {}

        def edge(a, b):
            succ.setdefault(a, []).append(b)
        for t in self.tiles:
            typ = self.types[t]
            mt = self.MT(t)
            for m in mt.values():
                if m.model == "direct" and m.inputs[0].kind != "const":
                    edge(self.canon(t, m.inputs[0].net), self.canon(t, m.net))
            passes = sc.PASS if typ == "LUT4AB" else {} if typ in self.io else self.gen[typ].passes
            for o, i in passes.items():
                edge(self.canon(t, i), self.canon(t, o))
        seeds = [self.canon(t, n) for t in self.other_tiles for n in self.gen[self.types[t]].bel_out
                 if n not in self.bel_ops(t)]
        if not wq:
            seeds += [self.canon(t, q) for t in self.io_tiles for q in self.io_tile(t).Q_SOURCES]
        # the seeds ops() models as ("c", 0): X in the three-valued model (seq_expected), never a 0
        self.x_seeds = set(seeds)
        if any(v is None for v in self.in_drv.values()):
            seeds.append("XU")
        # rings of fixed wires (no mux, no BEL: e.g. the 4-wires of a fabric only two rows
        # high, bounced between its N and S term tiles): undriven in the RTL, X
        from fabtest.sim.graph import tarjan
        nodes = sorted(set(succ) | {m for v in succ.values() for m in v})
        self.rings = {n for c in tarjan(nodes, lambda n: succ.get(n, ()))
                      if len(c) > 1 or c[0] in succ.get(c[0], ()) for n in c}
        seeds += sorted(self.rings)
        # a mux whose every input is unknown is unknown whatever its code (a fabric narrower
        # than the 6-wires: the W_IO 4-wire muxes EE4BEG2 / EE4BEG12 read only undriven
        # W6END and A_Q); a constant input is a known value
        muxes = [(self.canon(t, m.net), [self.canon(t, s.net) for s in m.inputs])
                 for t in self.tiles for m in self.MT(t).values()
                 if m.model != "direct" and m.inputs and all(s.kind != "const" for s in m.inputs)]
        out, stack = set(seeds), list(seeds)
        self.x_muxes = set()   # mux outputs unknown whatever the code (every input unknown)
        while stack:
            while stack:
                n = stack.pop()
                for m in succ.get(n, ()):
                    if m not in out:
                        out.add(m)
                        stack.append(m)
            stack = [n for n, ins in muxes if n not in out and all(s in out for s in ins)]
            out.update(stack)
            self.x_muxes.update(stack)
        return out

    def _is_bus(self, t, p) -> bool:
        typ = self.types[t]
        hdr = self.tports[typ].get(p)
        if hdr is None:
            return False
        if typ == "LUT4AB" or typ in self.io:
            return hdr[1] > 1 or p in ("Ci", "Co")
        return f"{p}[0]" in (self.gen[typ].tile_inputs | self.gen[typ].tile_outputs)

    def out_or_pad(self, t, p) -> str:
        d = self.in_drv.get((t, p))
        return d[1] if d and d[0] == "PAD" else p

    # ------------------------------------------------------------ tile types

    def ttype(self, t) -> str:
        return self.types[t]

    def generic(self, t):
        return self.gen.get(self.types.get(t))

    def MT(self, t) -> dict:
        typ = self.types[t]
        if typ in self.io:
            return self.io[typ].MUXES
        if typ == "LUT4AB":
            return fabric.M
        return self.gen[typ].muxes

    @staticmethod
    def tn(t) -> str:
        return f"IOY{t[1]}" if t[0] < 0 else f"X{t[0]}Y{t[1]}"

    def _canon(self, t, n: str) -> str:
        if (t, n) in self.in_drv:
            d = self.in_drv[(t, n)]
            if d is None:
                return "XU"      # undriven input (left open at the fabric edge): unknown
            if d[0] == "PAD":
                return f"PAD/{d[1]}"
            return self.canon(d[0], d[1])
        return self.net(t, n)


    def port(self, n: str) -> str:
        if n.startswith("PAD/"):
            return n[4:]
        tname, local = n.split("/", 1)
        t = next(tt for tt in self.tiles if self.tn(tt) == tname)
        return self.out_port[(t, local)]

    # ------------------------------------------------------------ stimulus

    def frame_words(self, sels: dict, lut_bits: dict | None = None) -> dict:
        """tile -> config word per frame (bit k = FrameData row bit k) of the tiles with
        config bits. lut_bits: tile -> LUT -> configs.make_bits value."""
        words = {}
        for t in self.tiles:
            typ = self.types[t]
            if typ == "LUT4AB":
                words[t] = sc.frame_words(sc.config_word(sels[t], (lut_bits or {}).get(t)), self.lut_cfgmem)
            elif typ in self.io:
                io = self.io[typ]
                words[t] = io.frame_words(io.config_word(sels[t], sels[t].get("__cbits", 0)))
            elif self.gen[typ].configmem:
                words[t] = self.gen[typ].frame_words(self.gen[typ].config_word(sels[t]))
        return words

    def stim(self, name: str, sels: dict, order: list[int], lut_bits: dict | None = None):
        """Config write through FrameData[rows x 32] (row y: bits 32 y ..) and
        FrameStrobe[cols x 20] (column X: bits 20 X ..), column by column, then the
        vectors (eFPGA.v)."""
        from fabtest.sim.fastsim import fastsim
        fdw, fsw = self.R * self.frame_bits, self.C * self.frames
        in_names = [f"FrameData[{k}]" for k in range(fdw)] + [f"FrameStrobe[{k}]" for k in range(fsw)] + \
                   [self.port(n) for n in self.border_in] + ["UserCLK"]
        nb = len(self.border_in)
        words = self.frame_words(sels, lut_bits)
        rows, sample = [], []

        def row(fd, strobe, inp):
            r = np.zeros(len(in_names), dtype=np.uint8)
            for y, w in fd.items():
                for k in range(self.frame_bits):
                    r[self.frame_bits * y + k] = (w >> k) & 1
            if strobe is not None:
                r[fdw + self.frames * strobe[0] + strobe[1]] = 1
            for j in range(nb):
                r[fdw + fsw + j] = (inp >> j) & 1
            return r
        fd = {}
        for X in range(self.C):
            col = [t for t in words if t[0] + 1 == X]
            if not col:
                continue
            for f in order:
                fd = {t[1]: (words[t][f] if f < len(words[t]) else 0) for t in col}
                rows += [row(fd, None, 0), row(fd, (X, f), 0), row(fd, None, 0)]
                sample += [0, 0, 0]
        rows.append(row(fd, None, 0))
        sample.append(0)
        for v in self.vecs:
            rows.append(row(fd, None, v))
            sample.append(1)
        vals = self.run(self.ops(sels))
        expected = ["".join(str((vals[n] >> s) & 1) for n in self.border_out) for s in range(self.NS)]
        return fastsim.Stim(name, in_names, np.array(rows), np.array(sample, dtype=np.uint8),
                            [self.port(n) for n in self.border_out], expected)
