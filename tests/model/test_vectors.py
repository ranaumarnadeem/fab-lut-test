#!/usr/bin/env python3
"""Per-config vectors (stimuli.base_vectors, the "__vec" marker) and the
FABTEST_VECTORS_RANDOM override (config.load), constant LUTs (config_setup), on a stand-in fabric: no local data needed."""
from __future__ import annotations

import os
import random
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from fabtest import config  # noqa: E402
from fabtest.sim import stimuli  # noqa: E402


def fake(nb: int = 4, n_rand: int = 54):
    w = 3
    rnd = random.Random(9100)
    vecs = list(range(2 * w)) + [rnd.getrandbits(nb) for _ in range(n_rand)]
    return SimpleNamespace(io_tiles=[("io", 0), ("io", 1)], border_in=[f"p{j}" for j in range(nb)],
                           W=w, vecs=vecs, NS=len(vecs))


def constants() -> None:
    """config_setup: a constant LUT puts out its flop, always enabled, with the constant as table and as
    reset value (also next to LUTs with a reset pulse); a "__lut" table stays combinational."""
    ff = SimpleNamespace(tiles=["l", "io"], lut_tiles=["l"], tn=str)
    cfg = {"l": {"__lut": {"A": 1, "B": 0, "C": {"tt": 0x1234}}, "__srp": 1, "LA_EN": 3, "LD_EN": 2}}
    for c in (0, 1):
        sels, _, luts = stimuli.config_setup(ff, {"configs": [cfg, cfg]}, c)
        got = luts["l"]
        assert got["A"] == (0xFFFF, 0, 1, 1) and got["B"] == (0, 0, 1, 0), got
        assert got["C"] == (0x1234, 0, 0, 0) and got["D"][2:] == (1, (c + 3) % 2), got
        assert [sels["l"].get(f"L{x}_EN") for x in "ABCD"] == [0, 0, None, 2], sels
    assert cfg["l"]["LA_EN"] == 3 and "LB_EN" not in cfg["l"]   # the config set itself is unchanged


def toggle() -> None:
    """--opt brtog: a "__lut" table with "ff" is a flop reset to 0, always enabled; "__rst_hold" keeps the
    reset pad 1 from the first vector to the pulse and changes no other pad."""
    ff = SimpleNamespace(tiles=["l"], lut_tiles=["l"], tn=str)
    cfg = {"l": {"__lut": {"A": {"tt": 0x5555, "ff": 1}}, "__srp": 1, "LA_EN": 3}}
    sels, _, luts = stimuli.config_setup(ff, {"configs": [cfg]}, 0)
    assert luts["l"]["A"] == (0x5555, 0, 1, 0) and sels["l"]["LA_EN"] == 0, (luts, sels)
    ff = fake()
    ff.border_in[0], ff.out_or_pad = "PAD/A_O_top", lambda t, p: p
    rst = {"__rst": "A_O_top", "__rst_at": 5}
    a = stimuli.config_vectors(ff, None, None, {("io", 0): rst})
    b = stimuli.config_vectors(ff, None, None, {("io", 0): {**rst, "__rst_hold": 1}})
    assert [v & 1 for v in a[:8]] == [0, 0, 0, 0, 0, 1, 0, 0] and not any(v & 1 for v in a[6:])
    assert [v & 1 for v in b[:8]] == [1, 1, 1, 1, 1, 1, 0, 0] and [v >> 1 for v in a] == [v >> 1 for v in b]


def main() -> int:
    ff = fake()
    constants()
    toggle()
    nc = 2 * ff.W
    assert stimuli.base_vectors(ff, {}) == ff.vecs
    assert stimuli.config_vectors(ff, None, None, {}) == ff.vecs
    assert stimuli.base_vectors(ff, {("io", 1): {"__vec": {"seed": 0}}}) == ff.vecs
    s3 = stimuli.base_vectors(ff, {("io", 0): {"__vec": {"seed": 3}}})
    assert len(s3) == ff.NS and s3[:nc] == ff.vecs[:nc] and s3[nc:] != ff.vecs[nc:]
    assert s3 == stimuli.base_vectors(ff, {("io", 0): {"__vec": {"seed": 3}}})
    fl = stimuli.base_vectors(ff, {("io", 0): {"__vec": {"tail": "flush"}}})
    assert fl[:-10] == ff.vecs[:-10] and fl[-10:] == [0, 15, 1, 2, 4, 8, 14, 13, 11, 7], fl[-10:]
    z = stimuli.base_vectors(ff, {("io", 0): {"__vec": {"tail": "zero", "len": 3}}})
    assert z[-3:] == [0, 0, 0] and z[:-3] == ff.vecs[:-3]
    try:
        stimuli.tail_vectors(4, "nope", 2)
        raise AssertionError("unknown tail accepted")
    except SystemExit:
        pass
    with tempfile.TemporaryDirectory() as td:
        old = os.environ.pop("FABTEST_VECTORS_RANDOM", None)
        try:
            assert config.load(Path(td))["vectors"]["random"] == 54
            os.environ["FABTEST_VECTORS_RANDOM"] = "118"
            assert config.load(Path(td))["vectors"]["random"] == 118
            os.environ["FABTEST_VECTORS_RANDOM"] = "x"
            try:
                config.load(Path(td))
                raise AssertionError("bad override accepted")
            except SystemExit:
                pass
        finally:
            os.environ.pop("FABTEST_VECTORS_RANDOM", None)
            if old is not None:
                os.environ["FABTEST_VECTORS_RANDOM"] = old
    print("test_vectors: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
