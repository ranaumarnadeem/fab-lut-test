#!/usr/bin/env python3
"""LUT4AB tile config words: switch-matrix selects and LUT bits -> config bits -> frame words.

config_word / frame_words: a tile's selects (sm_model.MUXES encoding) and LUT functions as
its config bits and its per-frame FrameData words. frame_order(c): all frames written,
rotated so that config c ends on LAST_FRAME[c] (distinct per config: a stuck-at-1
FrameStrobe fault then shows in some config). lut_deps / mux8_deps / deps: the tile's BEL
edges; cycles / break_loops: combinational loop check and repair of a set of selects.
INPUTS / OUTPUTS: the tile ports in a fixed order; PASS: the tile's pass-through wires.
"""
from __future__ import annotations

import math
import re

from fabtest.paths import REPO as ROOT  # noqa: E402
from fabtest.model import configs as cell  # noqa: E402
from fabtest.model import sm_model  # noqa: E402

TILE = sm_model.TILE
MUXES = sm_model.MUXES
N_FRAMES = 1 + max(f for f, _ in TILE.configmem.values())
LUTS = "ABCDEFGH"
LUT_LO = {x: TILE.bels[f"Inst_L{x}_LUT4c_frame_config_dffesr"][0] for x in LUTS}
CELL_BITS = cell.make_bits(cell.XOR_TT, ff=0, i0_from_ci=0, reset_value=0)

def _port_key(n: str) -> tuple[str, int]:
    """(port, bit index): a total order, independent of set iteration (hash seed)."""
    m = re.fullmatch(r"(\w+)\[(\d+)\]", n)
    return (m.group(1), int(m.group(2))) if m else (n, -1)


INPUTS = sorted(TILE.tile_inputs, key=_port_key)
OUTPUTS = sorted(TILE.tile_outputs, key=_port_key)
if len({_port_key(n) for n in INPUTS}) != len(INPUTS) or len({_port_key(n) for n in OUTPUTS}) != len(OUTPUTS):
    raise SystemExit("port order: two ports share a key")
W = math.ceil(math.log2(len(INPUTS) + 2))
F = max(m.fan_in for m in MUXES.values())
# Last frame written per config: distinct for all configs (0a rule) while
# there are at most N_FRAMES configs.
LAST_FRAME = {c: (N_FRAMES - 1 - c) % N_FRAMES for c in range(F)}


def _pass_through() -> dict[str, str]:
    """Tile output -> tile input for the wires that bypass the switch matrix.

    From `assign X_i[hi-s:0] = Y_i[hi:s];` in <Tile>.v (X_i / Y_i are the
    buffered port nets, my_buf only)."""
    tv = (ROOT / "rtl" / "LUT4AB.v").read_text()
    out = {}
    for x, hi, s, lo, y, hi2, s2 in re.findall(
            r"assign (\w+)_i\[(\d+)-(\d+):(\d+)\] = (\w+)_i\[(\d+):(\d+)\];", tv):
        hi, s, hi2, s2 = int(hi), int(s), int(hi2), int(s2)
        if int(lo) != 0 or hi != hi2 or s != s2:
            raise SystemExit(f"unexpected pass-through assign for {x}")
        for j in range(hi - s + 1):
            out[f"{x}[{j}]"] = f"{y}[{j + s}]"
    return out


PASS = _pass_through()
if set(PASS) | {MUXES[o].net for o in MUXES if MUXES[o].sink == "tile_output"} != set(OUTPUTS):
    raise SystemExit("tile outputs: pass-through + switch matrix do not cover every output")


# ---------------------------------------------------------------- model

def lut_deps(x: str) -> dict[str, list[str]]:
    return {f"L{x}_O": [f"L{x}_I{j}" for j in range(4)],
            f"L{x}_Co": [f"L{x}_Ci", f"L{x}_I1", f"L{x}_I2"]}


def mux8_deps(c0: int, c1: int) -> dict[str, list[str]]:
    """MUX8LUT as 2:1 muxes out -> [A0, A1, S] (out = S ? A1 : A0), MUX8LUT_frame_config_mux.v;
    internal nodes as pseudo-nets M8_*. c0 = c1 = 0 (every plain config): sCD = S1, sEF = S2,
    sEH = sGH = S3; M_AD = CD, M_AH = GH. Other modes ("__m8" = c0 + 2 c1, route --opt m8):
    sCD = c0 ? S0 : S1, sEF = c1 ? S0 : S2, sEH = c1 ? S1 : S3, sGH = c0 ? sEF : sEH;
    M_AD = c0 ? AD : CD, M_AH = c1 ? AH : (c0 ? EH : GH)."""
    if (c0, c1) == (0, 0):
        return {"M_AB": ["A", "B", "S0"], "M_AD": ["C", "D", "S1"],
                "M_AH": ["G", "H", "S3"], "M_EF": ["E", "F", "S2"]}
    s_cd, s_ef, s_eh = ("S0" if c0 else "S1"), ("S0" if c1 else "S2"), ("S1" if c1 else "S3")
    s_gh = s_ef if c0 else s_eh
    d = {"M_AB": ["A", "B", "S0"], "M_EF": ["E", "F", s_ef],
         "M8_AB": ["A", "B", "S0"], "M8_CD": ["C", "D", s_cd], "M8_EF": ["E", "F", s_ef],
         "M8_GH": ["G", "H", s_gh], "M8_EH": ["M8_EF", "M8_GH", s_eh]}
    d["M_AD"] = ["M8_AB", "M8_CD", "S1"] if c0 else ["C", "D", s_cd]
    if c1:
        d["M8_AD"] = ["M8_AB", "M8_CD", "S1"]
        d["M_AH"] = ["M8_AD", "M8_EH", "S3"]
    else:   # c0 = 1, c1 = 0: M_AH = EH_GH = EH
        d["M_AH"] = ["M8_EF", "M8_GH", s_eh]
    return d


M8_LO = TILE.bels["Inst_MUX8LUT_frame_config_mux"][0]   # c0, c1 config bits


def deps(sel: dict[str, int]) -> dict[str, list[str]]:
    """Net -> nets it depends on combinationally, for the given mux selects."""
    d: dict[str, list[str]] = {}
    for o, m in MUXES.items():
        k = sel.get(o, 0)
        src = m.inputs[k]
        d[m.net] = [] if src.kind == "const" else [src.net]
    for x in LUTS:
        d.update(lut_deps(x))
    d.update(mux8_deps(0, 0))
    for o, i in PASS.items():
        d[o] = [i]
    return d


def cycles(sel: dict[str, int]) -> list[set[str]]:
    """Strongly connected components with a cycle in the model graph."""
    from fabtest.sim.graph import tarjan
    d = deps(sel)
    nodes = sorted(d)
    comps = tarjan(nodes, lambda n: [p for p in d.get(n, ())])
    return [set(c) for c in comps if len(c) > 1 or c[0] in d.get(c[0], ())]


def break_loops(c: int, sel: dict[str, int]) -> list[tuple[str, int, int, list[str]]]:
    """Move one mux per loop to its next input until no loop is left.

    The mux moved is a switch-matrix mux whose output and selected input are
    both on the loop. Smallest fan-in first: a k:1 mux's code recurs in F/k
    configs, so moving it keeps the code selected elsewhere, while a 16:1
    code exists in one config only. Then muxes whose selected input is a BEL
    output (the loop closes through a BEL), then by name. A mux that has
    already tried every other input is not moved again. Returns the log."""
    log = []
    moves: dict[str, int] = {}
    for _ in range(10000):
        comps = cycles(sel)
        if not comps:
            return log
        comp = comps[0]
        cand = []
        for o, m in MUXES.items():
            if m.model == "direct" or m.net not in comp:
                continue
            s = m.inputs[sel[o]]
            if s.kind != "const" and s.net in comp and moves.get(o, 0) < m.fan_in - 1:
                cand.append((m.fan_in, s.kind != "bel_output", o))
        if not cand:
            raise SystemExit(f"config {c}: loop {sorted(comp)[:8]} has no movable switch-matrix mux")
        *_, o = min(cand)
        old = sel[o]
        sel[o] = (old + 1) % MUXES[o].fan_in
        moves[o] = moves.get(o, 0) + 1
        log.append((o, old, sel[o], sorted(comp)))
    raise SystemExit(f"config {c}: loop breaking did not converge")


def config_word(sel: dict[str, int], lut_bits: dict[str, int] | None = None) -> dict[int, int]:
    """All 616 tile config bits (LUT bits: CELL_BITS unless given per LUT)."""
    v = {b: 0 for b in TILE.configmem}
    for x in LUTS:
        bits = (lut_bits or {}).get(x, CELL_BITS)
        for k in range(cell.N_CONFIG_BITS):
            v[LUT_LO[x] + k] = (bits >> k) & 1
    for o, k in sel.items():
        if not o.startswith("__"):    # "__lut": constant LUTs (full-fabric RegFile configs)
            v.update(MUXES[o].code_for(k))
    m8 = sel.get("__m8", 0)   # MUX8LUT mode c0 + 2 c1 (route --opt m8)
    if m8:
        v[M8_LO], v[M8_LO + 1] = m8 & 1, (m8 >> 1) & 1
    return v


def frame_words(cfg: dict[int, int], configmem: dict | None = None) -> list[int]:
    """configmem: config bit -> (frame, FrameData bit) of the fabric's own LUT4AB (default: rtl/)."""
    configmem = configmem or TILE.configmem
    words = [0] * (1 + max(f for f, _ in configmem.values()))
    for b, val in cfg.items():
        f, d = configmem[b]
        if val:
            words[f] |= 1 << d
    return words


def frame_order(c: int) -> list[int]:
    return cell.rotated(list(range(N_FRAMES)), LAST_FRAME[c])


# ---------------------------------------------------------------- stimulus


# ---------------------------------------------------------------- configs
