#!/usr/bin/env python3
"""fabtest stil on a small made-up export (no fabric needed): the STIL file reads back equal,
cycle by cycle, to what the export's testbenches apply; repeat lines become Loops.

  python3 tests/export/test_stil.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT  # noqa: E402,F401


def shared_pads() -> list[str]:
    """The same for one column per chip pad (configs of route --opt pindir=1)."""
    from fabtest.export import PORT_INS, PORT_OUTS, pad_bits, stil, write_pad_vectors
    fails = []
    load = {"header_words": 1, "words_per_frame": 2, "idle_clocks_after_frame": 1}
    with tempfile.TemporaryDirectory() as d:
        e = Path(d)
        for sub in ("bitstreams", "vectors", "ports"):
            (e / sub).mkdir()
        (e / "bitstreams" / "C0.bin").write_bytes(bytes(16))
        table = ["ZZ1", "011", "L10", "H00", "Z00"]
        write_pad_vectors(e / "vectors" / "C0", "C0", ["PAD[0]", "PAD[1]", "PAD[2]"], table, load)
        (e / "ports" / "ports.vec").write_text("INPUTS " + " ".join(PORT_INS) + "\nOUTPUTS " + " ".join(PORT_OUTS)
                                               + "\nV " + "0" * 37 + " 0x\n")
        (e / "manifest.json").write_text(json.dumps({
            "pins": {"pads": ["PAD[0]", "PAD[1]", "PAD[2]"]}, "load": load,
            "configs": {"C0": {"bin": "bitstreams/C0.bin", "vec": "vectors/C0.vec"}},
            "port_test": {"final_config": "C0", "vec": "ports/ports.vec"}}))
        p = stil.build(e)
        f = e / "t.stil"
        stil.write(p, f, "test")
        back = stil.read(f)
        for n, c in p.patterns:
            if stil.expand(back[n]) != stil.expand(c):
                fails.append(f"pads, {n}: read back differs")
            pads = [dict(st)["pad"] for st in stil.expand(c)]
            if pads[-5:] != table or set(pads[:-5]) != {"ZZZ"}:   # no pad driven in the load or the port session
                fails.append(f"pads, {n}: {pads[-6:]}")
        text = f.read_text()
        if '"PAD[0]" InOut { Termination TerminateLow; }' not in text or "01Z" not in text or '"pin"' in text:
            fails.append("pads: signals or waveforms")
        mem = (e / "vectors" / "C0.mem").read_text().split()
        # per pad: value, driven, expected, compared (first pad last)
        if mem[2][::-1] != pad_bits("L10") or pad_bits("L10") != "010" + "011" + "000" + "100":
            fails.append(f"pads: .mem {mem[2]}")
    return fails


def main() -> None:
    from fabtest.export import PORT_INS, PORT_OUTS, stil
    fails = []
    with tempfile.TemporaryDirectory() as d:
        e = Path(d)
        for sub in ("bitstreams", "vectors", "ports"):
            (e / sub).mkdir()
        # header 2 words, frames of 3 words, 2 idle clocks after a frame
        words = [0xFAB0FAB1, 0x00000000, 0x08000001, 0x1, 0x2, 0x08000002, 0x3, 0x4, 0x00100000]
        (e / "bitstreams" / "C0.bin").write_bytes(b"".join(w.to_bytes(4, "big") for w in words))
        (e / "vectors" / "C0.vec").write_text("INPUTS a b\nOUTPUTS y\nV 01 1\nV 11 x\nR 3\n")
        (e / "ports" / "ports.vec").write_text("INPUTS " + " ".join(PORT_INS) + "\nOUTPUTS " + " ".join(PORT_OUTS)
                                               + "\nV " + "0" * 37 + " 0x\nR 4\nV 1" + "0" * 36 + " 01\n")
        (e / "manifest.json").write_text(json.dumps({
            "pins": {"inputs": ["a", "b"], "outputs": ["y"]},
            "load": {"header_words": 2, "words_per_frame": 3, "idle_clocks_after_frame": 2},
            "configs": {"C0": {"bin": "bitstreams/C0.bin", "vec": "vectors/C0.vec"}},
            "port_test": {"final_config": "C0", "vec": "ports/ports.vec"}}))
        p = stil.build(e)
        f = e / "t.stil"
        stil.write(p, f, "test")
        back = stil.read(f)
        names = [n for n, _ in p.patterns]
        if names != ["C0", "ports"]:
            fails.append(f"patterns {names}")
        for n, c in p.patterns:
            if stil.expand(back[n]) != stil.expand(c):
                fails.append(f"{n}: read back differs")
        c0 = stil.expand(p.patterns[0][1])
        # reset 10 + 20, 9 words, 2 frames x 2 idle, 10 after the load, then 1 + 4 vectors
        if len(c0) != 10 + 20 + 9 + 4 + 10 + 5:
            fails.append(f"C0: {len(c0)} cycles")
        st = dict(c0[30])
        if st["cfg"][1] != "1" or st["cfg"][2:34] != "".join(str((words[0] >> k) & 1) for k in range(32)):
            fails.append("C0: first load word")
        if dict(c0[-1])["pout"] != "X" or dict(c0[-5])["pout"] != "H":
            fails.append("C0: vector outputs")
        text = f.read_text()
        if "Loop 4 {" not in text or "Loop 10 {" not in text:
            fails.append("repeat lines are not Loops")
        ports = stil.expand(p.patterns[1][1])
        if len(ports) != 5 + 1 + 10 + 5:
            fails.append(f"ports: {len(ports)} cycles")
    fails += shared_pads()
    for x in fails:
        print("  " + x)
    print(f"test_stil: {'pass' if not fails else 'FAIL'} ({len(fails)} failures)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
