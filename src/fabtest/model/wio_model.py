#!/usr/bin/env python3
"""Switch-matrix and BEL model of an I/O tile: W_IO (two pads), or any tile whose BELs are
pads with one Config_access each (e.g. W_IO4, pads A to D).

IoTile reads the FABulous-generated files of the tile, parsed by model/tile_parse.py, in the
form of model/sm_model.py (SMMux, Source, SelBit), so the array model and router treat its
muxes like LUT4AB muxes. W_IO: the demo's tile, from rtl/W_IO (copied from ext/demo/Tile/W_IO).

VERIFY (rtl/W_IO): W_IO.v instances Inst_A/B_IO_1_bidirectional_frame_config_pass
(.I(A_I) .T(A_T) .O(A_O) .Q(A_Q) .I_top .T_top .O_top) and
Inst_A/B_config_Config_access (.C_bit({..C_bit3..0}) .ConfigBits(ConfigBits[3:0] /
[7:4])); IO_1_bidirectional_frame_config_pass.v: O = O_top, Q <= O_top on posedge
UserCLK, I_top = I, T_top = ~T; Config_access.v: C_bit = ConfigBits. The switch
matrix holds ConfigBits[113:8] (sm_base 8), frames 0..3.

BEL ops (tile-local nets): A_O <- A_O_top, A_I_top <- A_I, A_T_top <- NOT A_T,
A_config_C_bit<k> <- config bit k (B: bit 4 + k). A_Q / B_Q (registered pad
inputs, X until clocked) are never selected (Q_SOURCES), except with route
--opt wioreg, where the model has them as the pad of the edge before (op r).
"""
from __future__ import annotations

import re

from fabtest.paths import REPO as ROOT  # noqa: E402
from fabtest.model import sm_model  # noqa: E402
from fabtest.model import tile_parse  # noqa: E402

PAD_RE = re.compile(r"\bInst_(\w+?)_IO_1_bidirectional_frame_config_pass\b")


class IoTile:
    """pads: the letters of the pads ("A", "B", ..), one Config_access BEL <p>_config each.
    PADS_IN, PADS_OUT: its ports towards the chip; CBITS: the Config_access outputs in pad order."""

    def __init__(self, tile_dir, name: str):
        self.name = name
        self.TILE = tile_parse.parse_tile(tile_dir, name)
        self.pads = list(dict.fromkeys(PAD_RE.findall((tile_dir / f"{name}.v").read_text())))
        self.BEL_OUT = {f"{p}_{x}" for p in self.pads for x in "OQ"}
        self.BEL_IN = {f"{p}_{x}" for p in self.pads for x in "IT"}
        self.Q_SOURCES = {f"{p}_Q" for p in self.pads}
        self.PADS_IN = [f"{p}_O_top" for p in self.pads]
        self.PADS_OUT = [f"{p}_{x}_top" for p in self.pads for x in "IT"]
        self.CBITS = [f"{p}_config_C_bit{k}" for p in self.pads for k in range(4)]
        self.cbit_at = []   # tile config bit of each
        for p in self.pads:
            lo, hi = self.TILE.bels.get(f"Inst_{p}_config_Config_access", (0, -1))
            if hi - lo + 1 != 4:
                raise SystemExit(f"{name}: pad {p} has no Config_access BEL with 4 bits")
            self.cbit_at += range(lo, hi + 1)
        self.MUXES = self._build()
        self.N_FRAMES = 1 + max(f for f, _ in self.TILE.configmem.values())

    def _build(self) -> dict[str, sm_model.SMMux]:
        out, tile = {}, self.TILE
        for name, m in tile.muxes.items():
            net = tile.port_net[name]
            if net in tile.tile_outputs:
                sink, bel = "tile_output", ""
            elif net in self.BEL_IN:
                sink, bel = "bel_input", ".".join(net.rsplit("_", 1))
            else:
                raise SystemExit(f"{self.name} {name} ({net}): unknown sink")
            srcs = []
            for p in m.inputs:
                if re.fullmatch(r"(GND|VCC)\d*", p):
                    srcs.append(sm_model.Source(p, p, "const"))
                    continue
                n = tile.port_net[p]
                kind = "bel_output" if n in self.BEL_OUT else "tile_input" if n in tile.tile_inputs else None
                if kind is None:
                    raise SystemExit(f"{self.name} {name} input {p} ({n}): unknown source")
                srcs.append(sm_model.Source(p, n, kind, n if kind == "bel_output" else ""))
            pins = ["S"] if m.kind == "cus_mux21" else [f"S{i}" for i in range(len(m.sel))]
            sel = []
            for pin, b in zip(pins, m.sel):
                tb = tile.sm_base + b
                fr, fd = tile.configmem[tb]
                sel.append(sm_model.SelBit(pin, b, tb, fr, fd))
            model = "direct" if m.kind == "direct" else m.kind
            if model != "direct" and len(srcs) != 1 << len(sel):
                raise SystemExit(f"{self.name} {name}: fan-in {len(srcs)} with {len(sel)} select bits")
            out[name] = sm_model.SMMux(name, net, sink, bel, model, srcs, sel, [s.port for s in srcs])
        used = sorted(s.local for mm in out.values() for s in mm.sel)
        if used != list(range(len(used))) or tile.sm_base + len(used) != len(tile.configmem):
            raise SystemExit(f"{self.name} select bits: not the contiguous switch-matrix bits")
        return out

    def cbits(self, pattern: int) -> int:
        """The Config_access bits of every pad from an 8-bit pattern for two pads."""
        n = len(self.CBITS)
        return sum(pattern << k for k in range(0, n, 8)) & ((1 << n) - 1)

    def config_word(self, sel: dict[str, int], cbits: int) -> dict[int, int]:
        """All config bits of the tile: mux selects, Config_access bits = cbits."""
        v = {b: 0 for b in self.TILE.configmem}
        for k, b in enumerate(self.cbit_at):
            v[b] = (cbits >> k) & 1
        for o, k in sel.items():
            if o in self.MUXES and self.MUXES[o].model != "direct":
                v.update(self.MUXES[o].code_for(k))
        return v

    def frame_words(self, cfg: dict[int, int]) -> list[int]:
        words = [0] * self.N_FRAMES
        for b, val in cfg.items():
            f, d = self.TILE.configmem[b]
            if val:
                words[f] |= 1 << d
        return words


W_IO = IoTile(ROOT / "rtl" / "W_IO", "W_IO")
PADS_IN = W_IO.PADS_IN
