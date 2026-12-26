#!/usr/bin/env python3
"""Fabric-model guards on small inputs (REVIEW M2, M4, M5, M7, M10): each finding was a silent
wrong model; now the right value or a clear stop. No demo needed, under a second.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import common  # noqa: E402,F401  (src on sys.path)


def stops(f) -> bool:
    try:
        f()
    except (SystemExit, ValueError):
        return True
    return False


def main() -> None:
    from fabtest import pipeline, spec
    from fabtest.bels import base
    from fabtest.model import fabric, fullfabric, tile_parse
    bad = []
    # M2: a prefixed BEL's 1-bit pin (tile_model names it W_en0) is W_en, not W_en0
    gt = SimpleNamespace(bel_in={"RF_W_en": "Inst_RF_RegFile_32x4.W_en0", "RF_D0": "Inst_RF_RegFile_32x4.D0"},
                         bel_out={"RF_AD0": "Inst_RF_RegFile_32x4.AD0"})
    st = {"bels": [{"prefix": "RF_", "name": "RegFile_32x4", "module": "RegFile_32x4",
                    "inputs": ["RF_W_en", "RF_D0"], "outputs": ["RF_AD0"], "features": []}]}
    b = base.bels_of(gt, st)[0]
    if sorted(b.pins_in) != ["D0", "W_en"]:
        bad.append(f"M2: pins {sorted(b.pins_in)}, want D0, W_en")
    # M4: an unknown op stops the model; a mux ("s") still works
    arr = SimpleNamespace(invec={"a": 1, "b": 0, "s": 1}, FULL=1, NS=1)
    if fabric.Array.run(arr, [("y", "s", ["a", "b", "s"])])["y"] != 0:
        bad.append("M4: the mux op gives the wrong value")
    if not stops(lambda: fabric.Array.run(arr, [("y", "zz", ["a", "b", "s"])])):
        bad.append("M4: an unknown op is evaluated")
    # M5: a supertile with an instance other than tiles is seen
    text = ("module DSP (input a, output b);\nDSP_top Tile_X0Y0_DSP_top (.x(a));\n"
            "glue_logic Inst_glue (.i(a), .o(b));\nendmodule\n")
    if fullfabric._other_instances(text) != [("glue_logic", "Inst_glue")]:
        bad.append(f"M5: other instances {fullfabric._other_instances(text)}")
    # M7: a BEL without ConfigBits gets none, the next BEL its own range
    tv = ("IO_pass Inst_A_IO (\n .I(a),\n .O(b)\n);\n"
          "Config_access Inst_A_config (\n .C(c),\n .ConfigBits(ConfigBits[4-1:0])\n);\n")
    got = tile_parse.bel_config_bits(tv)
    if got != {"Inst_A_config": (0, 3)}:
        bad.append(f"M7: {got}")
    # M10: descending slices and constants as before; ascending slices and concatenations stop
    if spec._bits("bus[3:0]", {}) != ["bus[0]", "bus[1]", "bus[2]", "bus[3]"] or spec._bits("1'b0", {}) != []:
        bad.append("M10: a descending slice or a constant changed")
    for e in ("bus[0:3]", "{a, b}"):
        if not stops(lambda e=e: spec._bits(e, {})):
            bad.append(f"M10: {e} is dropped without a word")
    # report rows: logic of a supertile outside its parts is the supertile's, not top-level wiring
    sp = SimpleNamespace(types={"LUT4AB": {}, "DSP_top": {}, "DSP_bot": {}}, supertiles={"DSP": {}},
                         d={"top": {"macros": [{"inst": "Inst_BlockRAM_0", "module": "BlockRAM_1KB"}]}})
    for path, want in (("Tile_X2Y2_LUT4AB.Inst_LA_LUT4c.I0", "LUT4AB"),
                       ("Tile_X6Y1_DSP.Tile_X0Y1_DSP_bot.Inst_DSP_bot_switch_matrix.WW4BEG2", "DSP_bot"),
                       ("Tile_X6Y11_DSP.n10067_Y", "DSP"), ("Tile_X6Y1_DSP.Tile_X0Y0_S1BEG[0]", "DSP"),
                       ("Tile_X0Y7_B_O_top", "top-level wiring"), ("Tile_X6Y1_DSP_N1BEG[0]", "top-level wiring"),
                       ("Inst_BlockRAM_0.mem_dout[15]", "BlockRAM_1KB"), ("Tile_X6Y1_DSP.UserCLK", "clock network")):
        if pipeline.part_of(sp, path) != want:
            bad.append(f"part_of({path}): {pipeline.part_of(sp, path)}, want {want}")
    for x in bad:
        print("  " + x)
    print(f"test_model_guards: {'pass' if not bad else 'FAIL'} (M2, M4, M5, M7, M10, report rows)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
