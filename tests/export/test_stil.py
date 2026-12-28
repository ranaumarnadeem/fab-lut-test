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
    load = {"header_words": 1, "words_per_frame": 2, "idle_clocks_after_frame": 1, "clocks_after_load": 4}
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


def bursts() -> list[str]:
    """A burst program, with one column per chip pad and with inputs and outputs apart: the pulses of the
    file read back are T apart, the counts those of the .vec, and a wrong file is seen."""
    from fabtest.export import export_dir, per_burst, stil, write_pad_vectors, write_vectors
    from fabtest.sim.stimuli import Program
    fails = []
    load = {"header_words": 1, "words_per_frame": 2, "idle_clocks_after_frame": 1, "clocks_after_load": 4}
    if [export_dir(Path("r"), p).name for p in (None, Program(), Program("transition", "burst", (2, 3)))] != \
            ["export", "export", "export-burst-2-3"]:
        fails.append("bursts: export directory")
    clocks = [2, 3, 1, 4]
    want = ["01Z", "0ZH", "1LZ", "ZHL"]
    if per_burst(["01Z", "01Z", "0ZZ", "0ZZ", "0ZH", "1LZ", "ZZZ", "ZZZ", "ZZZ", "ZHL"], clocks) != want:
        fails.append("bursts: per_burst")
    for rows, n in ((["01Z", "00Z"], [2]), (["0ZH", "0ZH"], [2]), (["01Z"] * 3, [2]), (["01Z"], [2])):
        try:   # an input that changes, a compare inside the burst, rows left over, rows missing
            per_burst(rows, n)
            fails.append(f"bursts: {rows} {n} accepted")
        except RuntimeError:
            pass
    for shared in (True, False):
        with tempfile.TemporaryDirectory() as d:
            e = Path(d)
            (e / "bitstreams").mkdir()
            (e / "vectors").mkdir()
            (e / "bitstreams" / "C0.bin").write_bytes(bytes(16))
            pads, outs = ["PAD[0]", "PAD[1]", "PAD[2]"], ["y[0]", "y[1]"]
            table = want if shared else [("010", "xx"), ("000", "x1"), ("100", "0x"), ("111", "10")]
            if shared:
                write_pad_vectors(e / "vectors" / "C0", "C0", pads, table, load, clocks)
            else:
                write_vectors(e / "vectors" / "C0", "C0", pads, outs, table, load, clocks)
            lines = [ln for ln in (e / "vectors" / "C0.vec").read_text().splitlines() if ln[:2] in ("V ", "B ")]
            if lines != [("" if n > 1 else "V ") + (f"B {n} " if n > 1 else "") + (r if shared else " ".join(r))
                         for r, n in zip(table, clocks)]:
                fails.append(f"bursts: .vec {lines}")
            mem = (e / "vectors" / "C0.mem").read_text().split()
            if [int(m[:8], 2) for m in mem] != clocks or {len(m) for m in mem} != {8 + (12 if shared else 7)}:
                fails.append(f"bursts: .mem {mem}")
            (e / "manifest.json").write_text(json.dumps({
                "pins": {"pads": pads} if shared else {"inputs": pads, "outputs": outs}, "load": load,
                "configs": {"C0": {"bin": "bitstreams/C0.bin", "vec": "vectors/C0.vec"}}}))
            p = stil.build(e)
            f = e / "t.stil"
            for t_ns in (20, 12.5):
                stil.write(p, f, "test", t_ns)
                back, ck = stil.read(f), stil.clock(f)
                if stil.expand(back["C0"]) != stil.expand(p.patterns[0][1]):
                    fails.append("bursts: read back differs")
                bad, counts = stil.burst_check(back["C0"], ck)
                if bad or counts[-4:] != clocks or set(counts[:-4]) != {1} or ck["fast"][0] != t_ns:
                    fails.append(f"bursts: {bad} {counts[-4:]} {ck}")
            text = f.read_text()
            # an edge moved, a strobe or another input before the last pulse
            for o, n in (("'1000ns-T/2' U", "'500ns' U"), ("'T/2' U; }", "'0ns' U; }")):
                f.write_text(text.replace(o, n, 1))
                if text.count(o) != 1 or not stil.burst_check(stil.read(f)["C0"], stil.clock(f))[0]:
                    fails.append(f"bursts: {n} in the file is not seen")
            for st in ({"pad": "0LH"}, {"pad": "11Z"}) if shared else ({"pout": "XH"}, {"pin": "110"}):
                k = next(k for k, (s, _) in enumerate(back["C0"]) if s["w"] == "launch")
                wrong = [*back["C0"][:k], ({**back["C0"][k][0], **st}, 1), *back["C0"][k + 1:]]
                if not stil.burst_check(wrong, ck)[0]:
                    fails.append(f"bursts: {st} inside a burst is not seen")
    man = {"configs": {"C0": {"T_min_ns": 19.5}, "C1": {"T_min_ns": 31.0}, "C2": {}}}   # fabtest timing
    if stil.too_short(man, 31.0) or "for 1 of 3 configs" not in "".join(stil.too_short(man, 20)) or "C1 needs 31 ns" not in stil.too_short(man, 20)[0]:
        fails.append(f"bursts: T shorter than a good chip passes: {stil.too_short(man, 20)}")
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
            "load": {"header_words": 2, "words_per_frame": 3, "idle_clocks_after_frame": 2, "clocks_after_load": 4},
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
    if '"launch"' in text or "Spec" in text:
        fails.append("timing tables of bursts in a program without bursts")
    fails += shared_pads() + bursts()
    for x in fails:
        print("  " + x)
    print(f"test_stil: {'pass' if not fails else 'FAIL'} ({len(fails)} failures)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
