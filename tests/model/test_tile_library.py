#!/usr/bin/env python3
"""Fabrics whose tiles come from a tile library: another I/O tile, another place of the config bits, config
bits in a border row, BEL sources outside Tile/, a supertile hardened as one tile, an older MULADD
(no FABulous needed)."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
import tile_library as tl  # noqa: E402
from fabtest import export, project, spec  # noqa: E402
from fabtest.bels import std  # noqa: E402
from fabtest.model import fabric, sm_configs as sc, wio_model as wm  # noqa: E402
from fabtest.patterns.faults import gen_faults  # noqa: E402


def io_tile(d: Path, name: str, pads: str) -> None:
    """An I/O tile as FABulous writes it: per pad I from a 4:1 and T from a 2:1 mux, O to an output."""
    n = len(pads)
    nb = 4 * n + 3 * n
    lat = [f"config_latch Inst_{b} (.D(FrameData[{31 - b % 32}]), .E(FrameStrobe[{b // 32}]), .Q(ConfigBits[{b}]), .QN(ConfigBits_N[{b}]));"
           for b in range(nb)]
    (d / f"{name}_ConfigMem.v").write_text(f"parameter NoConfigBits={nb}\n`ifdef EMULATION\n`else\n" + "\n".join(lat) + "\n`endif\n")
    sm = [f"module {name}_switch_matrix #(parameter NoConfigBits={3 * n}) ("] + \
         [f"input W1END{k}," for k in range(4)] + [f"input {p}_O, input {p}_Q, output {p}_I, output {p}_T, output E1BEG{k},"
                                                  for k, p in enumerate(pads)] + [");"]
    b, parts = 0, []
    for k, p in enumerate(pads):
        parts.append(f"//switch matrix multiplexer {p}_I MUX-4\nassign {p}_I_input = {{W1END3,W1END2,W1END1,W1END0}};\n"
                     f"cus_mux41 inst_{p}_I (.S0(ConfigBits[{b}+0]), .S1(ConfigBits[{b}+1]), .X({p}_I));\n")
        parts.append(f"//switch matrix multiplexer {p}_T MUX-2\nassign {p}_T_input = {{VCC0,W1END{k}}};\n"
                     f"cus_mux21 inst_{p}_T (.S(ConfigBits[{b + 2}+0]), .X({p}_T));\n")
        parts.append(f"//switch matrix multiplexer E1BEG{k} MUX-1\nassign E1BEG{k} = {p}_O;\n")
        b += 3
    (d / f"{name}_switch_matrix.v").write_text("\n".join(sm) + "\n" + "\n ".join(["", *parts]))
    conns = [f".W1END{k}(W1END[{k}])" for k in range(4)] + [f".E1BEG{k}(E1BEG[{k}])" for k in range(n)] + \
            [f".{p}_{x}({p}_{x})" for p in pads for x in "OQIT"]
    tv = f"module {name} (input [3:0] W1END, output [{n - 1}:0] E1BEG, " + \
         ", ".join(f"input {p}_O_top, output {p}_I_top, output {p}_T_top" for p in pads) + ");\n"
    for k, p in enumerate(pads):
        tv += f"IO_1_bidirectional_frame_config_pass Inst_{p}_IO_1_bidirectional_frame_config_pass (.I({p}_I), .UserCLK(UserCLK));\n"
        tv += f"Config_access Inst_{p}_config_Config_access (.ConfigBits(ConfigBits[{4 * k + 4}-1:{4 * k}]));\n"
    tv += f"{name}_switch_matrix Inst_{name}_switch_matrix ({', '.join(conns)}, .ConfigBits(ConfigBits[{nb}-1:{4 * n}]));\nendmodule\n"
    (d / f"{name}.v").write_text(tv)


def check_io(d: Path) -> None:
    io_tile(d, "IO3", "ABC")
    io = wm.IoTile(d, "IO3")
    assert io.pads == ["A", "B", "C"] and io.PADS_IN == ["A_O_top", "B_O_top", "C_O_top"], io.pads
    assert len(io.PADS_OUT) == 6 and len(io.CBITS) == 12 and io.cbit_at == list(range(12))
    assert io.MUXES["C_I"].bel == "C.I" and io.MUXES["C_I"].fan_in == 4 and "C_Q" in io.Q_SOURCES
    w = io.config_word({"C_I": 2, "A_T": 1}, 0b1000_0000_0001)
    assert sorted(b for b, v in w.items() if v) == [0, 11, 14, 12 + 6 + 1], w
    assert io.frame_words(w) == [sum(1 << (31 - b) for b in (0, 11, 14, 19))]
    # an 8-bit pattern for two pads goes on over the others; two pads: the pattern itself
    assert io.cbits(0x35) == 0x535 and wm.W_IO.cbits(0x35) == 0x35
    assert wm.W_IO.pads == ["A", "B"]


def check_frames() -> None:
    """LUT4AB's config bits at other places of the frames."""
    own = sc.TILE.configmem
    other = {b: (19 - f, 31 - d) for b, (f, d) in own.items()}
    cfg = {b: int(b % 3 == 0) for b in own}
    got = sc.frame_words(cfg, other)
    assert {(f, d) for f, w in enumerate(got) for d in range(32) if (w >> d) & 1} == {other[b] for b in own if cfg[b]}
    assert sc.frame_words(cfg) == sc.frame_words(cfg, own)


TOP = """module eFPGA_top #(
        parameter NumberOfRows=2,
        parameter FrameBitsPerRow=32) (input CLK);
wire[(NumberOfRows*FrameBitsPerRow)-1:0] FrameRegister;
wire[(FrameBitsPerRow*(NumberOfRows+2))-1:0] FrameData;
""" + "".join(f"""
Frame_Data_Reg
    #(
    .Row({k + 1})
    )
    inst_Frame_Data_Reg_{k}
    (
    .FrameData_O(FrameRegister[{k}*FrameBitsPerRow+FrameBitsPerRow-1:{k}*FrameBitsPerRow]),
    .CLK(CLK)
);
""" for k in range(2)) + """
eFPGA eFPGA_inst (
    .P(P),
    .FrameData(FrameData)
);
assign FrameData = {32'h12345678,FrameRegister,32'h12345678};
endmodule
"""


def check_rows(d: Path) -> None:
    top = tl.all_rows(TOP)
    assert "NumberOfRows=4" in top and "assign FrameData = FrameRegister;" in top and "+2" not in top, top
    assert [top.count(f".Row({k})") for k in range(1, 6)] == [1, 1, 1, 1, 0]
    assert [top.count(f"FrameRegister[{k}*FrameBitsPerRow+FrameBitsPerRow-1:{k}*FrameBitsPerRow]") for k in range(5)] == [1, 1, 1, 1, 0]
    (d / "Fabric").mkdir()
    (d / "Fabric" / "eFPGA.v").write_text("module eFPGA (input P, input [127:0] FrameData);\nendmodule\n")
    raw = {"params": {"rows": 4, "cols": 3, "frame_bits": 32, "frames": 20}, "border_config": ["S_X"], "project": str(d),
           "grid": [], "types": {}, "supertiles": {}}
    (d / "Fabric" / "eFPGA_top.v").write_text(TOP)
    try:
        spec.build(raw, d)
        raise AssertionError("config bits in a border row that eFPGA_top does not load: not refused")
    except SystemExit as e:
        assert "S_X" in str(e) and "rows 1 to 2" in str(e), e
    inner = spec.Spec(spec.build({k: v for k, v in raw.items() if k != "border_config"}, d), d)
    (d / "Fabric" / "eFPGA_top.v").write_text(top)
    full = spec.Spec(spec.build(raw, d), d)
    assert inner.load_rows() == [2, 1] and full.load_rows() == [3, 2, 1, 0]
    words = {(X, f): {y: 1000 * X + 10 * f + y + 1 for y in range(4)} for X in range(3) for f in range(20)}
    for s in (inner, full):
        ff = NS(C=3, R=4, frames=20, spec=s)
        data = bytes(20) + b"".join(w.to_bytes(4, "big") for fr in export.frame_list(ff, words, None) for w in fr) + (1 << 20).to_bytes(4, "big")
        assert export.parse_bitstream(ff, data) == {k: {y: v[y] for y in s.load_rows()} for k, v in words.items()}
        assert export.load_protocol(ff, NS(load_rows=s.load_rows, proj=d, params=s.params))["words_per_frame"] == 1 + len(s.load_rows())


def check_project(d: Path) -> None:
    """The library's folders, its cells and the project hash."""
    lib = d / "lib"
    for f, t in {"tiles/T/T.csv": "TILE,T\nBEL,../../primitives/M/M.v,A_\n", "tiles/include/Base.csv": "x\n",
                 "primitives/M/M.v": "module M; big u (); // other\nendmodule\n",
                 "cells.v": "module big; small u ();\nendmodule\nmodule small;\nendmodule\nmodule other;\nendmodule\nmodule have; endmodule\n"}.items():
        (lib / f).parent.mkdir(parents=True, exist_ok=True)
        (lib / f).write_text(t)
    csv = d / "fab" / "fabric.csv"
    csv.parent.mkdir()
    csv.write_text("FabricBegin\nT\nFabricEnd\nTile,../lib/tiles/T/T.csv\n")
    assert tl.library(csv) == (lib, "tiles"), tl.library(csv)
    pack = d / "models_pack.v"
    pack.write_text("module have; endmodule\n")
    assert tl.add_cells(pack, lib, [lib / "primitives/M/M.v"]) == ["big", "small"]
    assert pack.read_text().count("module ") == 3 and tl.add_cells(pack, lib, [lib / "primitives/M/M.v"]) == []
    p = d / "proj"
    for f, t in {"fabric.csv": "x\n", "Tile/T/T.csv": "BEL,../../primitives/M/M.v,A_\n", "primitives/M/M.v": "a\n", "primitives/N.v": "a\n"}.items():
        (p / f).parent.mkdir(parents=True, exist_ok=True)
        (p / f).write_text(t)
    h = project.project_hash(p)
    (p / "primitives/N.v").write_text("b\n")
    assert project.project_hash(p) == h   # no tile names it
    (p / "primitives/M/M.v").write_text("b\n")
    assert project.project_hash(p) != h
    s = NS(types={"T": {"dir": str(p / "Tile/T"), "bels": [{"src": str(p / "primitives/M/M.v")}, {"src": str(p / "Tile/T/K.v")}]}})
    s.bels, s.type_dir = (lambda n: s.types[n]["bels"]), (lambda n: Path(s.types[n]["dir"]))
    assert spec.Spec.bel_sources(s, "T") == [p / "primitives/M/M.v"]


def check_names() -> None:
    """A supertile hardened as one tile drives its frame wires itself: the fault is on its output."""
    def net(b):
        return {"hide_name": 0, "bits": [b], "attributes": {}}
    drv, rd, wire = "Tile_X6Y1_DSP.Tile_X0Y0_FrameStrobe_O", "Tile_X6Y0_N_term_DSP.FrameStrobe", "Tile_X6Y1_FrameStrobe_O"
    for port in ("FrameStrobe_O", "FrameData_O", "UserCLKo", "Co"):
        names = [n.replace("FrameStrobe_O", port) for n in (rd, drv, wire)]
        mod = {"ports": {}, "netnames": {n: net(5) for n in names},
               "cells": {"g": {"type": "$_BUF_", "port_directions": {"A": "input", "Y": "output"}, "connections": {"A": [4], "Y": [5]}}}}
        e = gen_faults.analyse(mod)[5]
        assert [n for n, _ in e["names"]] == [names[1]] and sorted(e["aliases"]) == sorted([names[0], names[2]]), (port, e)


def check_sign() -> None:
    """The two signExtension modes of FABulous's MULADD, told apart by its source, and the model of both."""
    high = """assign product = OPA * OPB; // unsigned
        assign product_extended = ConfigBits[4] ? {product[15],product[15],product[15],product[15],product} : {4'b0000,product};"""
    signed = "assign X = ConfigBits[4] ? {OPA[7], OPA} : {1'b0, OPA};\nassign Y = ConfigBits[4] ? {OPB[7], OPB} : {1'b0, OPB};"
    assert [std.Muladd.sign_mode(x) for x in (high, signed, "assign Q = A * B + C;")] == ["high", "signed", None]
    nets = {"A": [f"a{k}" for k in range(8)], "B": [f"b{k}" for k in range(8)], "C": ["GND"] * 20, "clr": "GND"}
    key = tuple(nets["A"] + nets["B"] + nets["C"])
    pads = nets["A"] + nets["B"]
    ops = [(f"q{k}", "M", (key, k)) for k in range(20)]
    for sign in ("signed", "high"):
        arr = NS(lut_tiles=[], io_tiles=[], border_in=pads, border_out=[f"q{k}" for k in range(20)], canon=lambda t, n: n,
                 ops=lambda sels, luts=None: list(ops), dsp_modes=lambda sels, sign=sign: {key: (16, {**nets, "sign": sign})})
        for a, b in ((200, 3), (255, 255), (100, 100), (255, 200), (127, 129)):
            _f, exp = fabric.seq_expected(arr, {}, None, [a | b << 8], {}, partial=True)
            m = (a - (a >> 7 << 8)) * (b - (b >> 7 << 8)) if sign == "signed" else a * b - ((a * b >> 15 & 1) << 16)
            assert int(exp[0][::-1], 2) == m & 0xFFFFF, (sign, a, b, exp, m)


if __name__ == "__main__":
    for f in (check_io, check_rows, check_project):
        with tempfile.TemporaryDirectory() as td:
            f(Path(td))
    check_frames()
    check_names()
    check_sign()
    print("test_tile_library: pass")
