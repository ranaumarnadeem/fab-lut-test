"""Plugins for the standard FABulous BELs (fabtest P3).

lut4c, mux8lut, io_pad, config_access: modelled by the lut / io tile kinds (configs/
sm_model.py, model/wio_model.py); listed here so they are matched and labelled.
pass4: RAM_IO In/OutPass4 (outputs X unless a macro drives them, e.g. BlockRAM_1KB);
combinational, or registered per bit by a "__bel" marker (reg_pins, route --opt passreg).
muladd: DSP_bot MULADD at config 0 (op M: Q = A * B + C, 8 x 8 + 20 bits); other modes
(registers, accumulator, sign extension) by a "__bel" marker (mode_pins, route --opt dspmode).
regfile32x4: RegFile_32x4 read ports (op F; fabric.seq_expected keeps the memory).
blockram_1kb (macro): BlockRAM_1KB of eFPGA_top.v, read data on the RAM_IO InPass
outputs (op Q; fabric.seq_expected keeps the memory).
"""
from __future__ import annotations

import re

from fabtest.bels.base import Bel, MacroPlugin, Plugin


class Lut4c(Plugin):
    name, modules, role, group = "lut4c", r"LUT4c_frame_config(_dffesr)?", "chain", "LUT"


class Mux8lut(Plugin):
    name, modules, role, group = "mux8lut", r"MUX8LUT_frame_config(_mux)?", "comb", "LUT"


class IoPad(Plugin):
    name, modules, role, group = "io_pad", r"IO_1_bidirectional_frame_config_pass", "pad", "IO"


class ConfigAccess(Plugin):
    name, modules, role, group = "config_access", r"Config_access", "cbit", "IO"


class Pass4(Plugin):
    name, modules, role, group = "pass4", r"(In|Out)Pass4_frame_config(_mux)?", "pass", "RAM_IO"

    def fabric_side(self, bel: dict, ext: str) -> str:
        """The pin on the fabric side of external pin ext: InPass ext input k -> output k,
        OutPass ext output k -> input k."""
        if ext in bel["ext_in"]:
            return bel["outputs"][bel["ext_in"].index(ext)]
        return bel["inputs"][bel["ext_out"].index(ext)]

    def reg_pins(self, bel: dict) -> tuple[str, list[str]]:
        """Config bit k of the BEL (feature Ik_reg; 1: O[k] = a UserCLK flop of I[k], X at
        power-up, else O[k] = I[k]): ("in", InPass outputs) or ("out", OutPass inputs), the
        fabric-side pin of each bit in bit order (fabric.seq_expected, "__bel" marker)."""
        if bel["ext_in"]:
            return "in", list(bel["outputs"])
        return "out", list(bel["inputs"])


class Opaque(Plugin):
    pass


def _bus(pins: dict, p: str) -> list[str]:
    """Nets of pins p0, p1, ... in index order (until the first gap)."""
    out = []
    while f"{p}{len(out)}" in pins:
        out.append(pins[f"{p}{len(out)}"])
    return out


class Muladd(Plugin):
    name, modules, role, group = "muladd", r"MULADD", "comb", "DSP"
    WIDTHS = {"A": 8, "B": 8, "C": 20, "Q": 20}   # fabric._muladd

    def feasible(self, bel: Bel) -> bool:
        return all(len(_bus(bel.pins_in if p != "Q" else bel.pins_out, p)) == w for p, w in self.WIDTHS.items())

    def ops(self, fab, t, bel: Bel) -> dict:
        if not self.feasible(bel):
            return {}
        ins = [fab.canon(t, n) for p in "ABC" for n in _bus(bel.pins_in, p)]
        return {n: ("M", (ins, k)) for k, n in enumerate(_bus(bel.pins_out, "Q"))}

    def mode_pins(self, fab, t, bel: Bel) -> dict | None:
        """Fabric nets of A, B, C (lists, as ops) and clr, for the modes of a "__bel" marker
        (ConfigBits 0..2 operand registers, 3 ACC, 4 signExtension, 5 ACCout; fabric.seq_expected)."""
        if not self.feasible(bel) or "clr" not in bel.pins_in:
            return None
        out = {p: [fab.canon(t, n) for n in _bus(bel.pins_in, p)] for p in "ABC"}
        out["clr"] = fab.canon(t, bel.pins_in["clr"])
        return out

    @staticmethod
    def sign_mode(src: str) -> str | None:
        """What signExtension does, from the BEL's source: "signed" (A and B are signed numbers),
        "high" (older FABulous: the product of unsigned A and B with its bit 15 repeated), None:
        neither, so the mode is not used."""
        t = re.sub(r"\s+", "", re.sub(r"//[^\n]*|/\*.*?\*/", "", src, flags=re.S))
        if re.search(r"ConfigBits\[4\]\?\{OPA\[7\],OPA\}", t) and re.search(r"ConfigBits\[4\]\?\{OPB\[7\],OPB\}", t):
            return "signed"
        return "high" if "ConfigBits[4]?{" + "product[15]," * 4 + "product}:{4'b0000,product}" in t else None


class Regfile32x4(Plugin):
    name, modules, role, group = "regfile32x4", r"RegFile_32x4", "stateful", "RegFile"

    def pins(self, fab, t, bel: Bel):
        pi = bel.pins_in
        need = [f"D{k}" for k in range(4)] + [f"{p}_ADR{k}" for p in "WAB" for k in range(5)] + ["W_en"]
        if any(n not in pi for n in need) or any(f"{p}D{k}" not in bel.pins_out for p in "AB" for k in range(4)):
            return None
        return {"D": [fab.canon(t, pi[f"D{k}"]) for k in range(4)],
                "W": [fab.canon(t, pi[f"W_ADR{k}"]) for k in range(5)],
                "A": [fab.canon(t, pi[f"A_ADR{k}"]) for k in range(5)],
                "B": [fab.canon(t, pi[f"B_ADR{k}"]) for k in range(5)],
                "en": fab.canon(t, pi["W_en"])}

    def ops(self, fab, t, bel: Bel) -> dict:
        p = self.pins(fab, t, bel)
        if p is None:
            return {}
        return {bel.pins_out[f"{port}D{k}"]: ("F", ([p["D"][k]] + p[port], (t, port, k)))
                for port in "AB" for k in range(4)}


class BlockRam1kb(MacroPlugin):
    name, modules = "blockram_1kb", r"BlockRAM_1KB"
    PINS = {"rd_data": 32, "rd_addr": 8, "wr_addr": 8, "wr_data": 32}

    def bind(self, fab, macro: dict):
        """Pins as fabric nets: the RAM_IO InPass outputs (read data, fabric side) and the
        OutPass inputs (addresses, write data, C0..C5). None when a pin does not reach a
        RAM_IO pass BEL (the macro then stays an X source)."""
        pins = macro["pins"]
        if any(len(pins.get(p, [])) != w for p, w in self.PINS.items()) or any(f"C{j}" not in pins for j in range(6)):
            return None
        out = {}
        try:
            for p in self.PINS:
                out[p] = [fab.macro_net(w, p == "rd_data") for w in pins[p]]
            out["C"] = [fab.macro_net(pins[f"C{j}"][0], False) for j in range(6)]
        except KeyError:
            return None
        out["tiles"] = sorted({fab.tile_of(n) for p in out for n in out[p]})
        # what-if only (T4 bypass arm, a change outside the fabric): a wrapper whose RTL carries
        # the "fabtest-bypass" marker reads the last write data instead of the SRAM
        from pathlib import Path
        rtl = Path(getattr(fab.spec, "work", "")) / "project" / "Fabric" / f"{macro['module']}.v"
        if getattr(fab.spec, "work", None) is not None and rtl.is_file() and "fabtest-bypass" in rtl.read_text(errors="ignore"):
            out["bypass"] = 1
        return out

    def ops(self, fab, t, data) -> dict:
        k, p = data
        out = {}
        tn = fab.tn(t)
        for i, n in enumerate(p["rd_data"]):
            tile, loc = n.split("/", 1)
            if tile == tn:
                out[loc] = ("Q", ([p["wr_data"][i]], (k, i)))
        return out


PLUGINS = [Lut4c(), Mux8lut(), IoPad(), ConfigAccess(), Pass4(), Muladd(), Regfile32x4()]
MACROS = [BlockRam1kb()]
OPAQUE = Opaque()


def macro_for(module: str):
    return next((m for m in MACROS if re.fullmatch(m.modules, module)), None)
