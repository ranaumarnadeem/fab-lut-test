"""Test program export (fabtest P6).

results/<fabric>/<run>/export/
  bitstreams/<cfg>.bin   FABulous bitstream (bit_gen layout): sync header, per column and
                         frame the address word (X << 27) | (1 << f) and the rows R-2 .. 1
                         (big-endian, bit k = FrameData bit k), desync. Frames in the
                         fault-simulated order (sm_configs.frame_order), or 0 .. F-1 with
                         --canonical (byte-equal to bit_gen)
  bitstreams/<cfg>.hex   Test/makehex.py format (one byte per line, padded to 16384;
                         a longer bitstream is not padded, see manifest hex_note)
  vectors/<cfg>.vec      per vector the chip inputs and the expected chip outputs (0 / 1 / x:
                         not checked), after the load; one UserCLK (= CLK) cycle per vector
                         Configs of route --opt pindir=1: one column per chip pad (pad_table)
  vectors/<cfg>.mem      the same for the testbench ($readmemb: inputs, expected, mask)
  tb/fabtest_tb.v        Icarus testbench: load through SelfWriteData, apply, compare
  tb/run_icarus.sh       compile once, run every exported config
  ports/ports.vec        --port-test: the configuration-port test (fabtest cfgtest) per clock,
                         then the final config's vectors; tb/fabtest_ports_tb.v replays it.
                         "R n": the line above holds for n more clocks
  ports/led.vec          --port-test --led: the checksum and status LED session (cfgtest --led),
                         from a reset, about 4.2 million clocks
  plan.csv               configs in set-cover order with cumulative coverage and load time
  manifest.json          pins, files, word counts, load times, configs left out

results/<fabric>/<run>/export-burst-2-3/   (--model transition)
  the same with the burst program: a line "B n .." of a .vec is one vector with n CLK pulses at speed
  (per_burst); "V .." has one, as above. The time T between the pulses has no value here

The tester sequence per config: reset (resetn low), the .bin words on SelfWriteData, one
per CLK cycle with SelfWriteStrobe high (ConfigFSM ignores words until the sync word), and
LOAD_IDLE cycles without a strobe after every frame (load_protocol; also in manifest.json
and the .vec header), at least fabric.SETTLE clocks with the inputs low, then per vector: inputs at the falling CLK edge, one rising edge,
compare at the next falling edge. A burst: CLK stops low, the inputs are set and settle, n pulses T
apart, CLK stops low again, compare once the outputs have settled.
"""
from __future__ import annotations

import csv
import json
import os
import pickle
import re
import shutil
import subprocess
from pathlib import Path

from fabtest.model.fabric import SETTLE  # noqa: E402
from fabtest.paths import TB, ext_tool  # noqa: E402
from fabtest.util import atomic_write_text, pm95  # noqa: E402

HEADER = "00AAFF01000000010000000000000000FAB0FAB1"
HEX_BYTES = 16384
CLK_HZ = 50e6        # parallel port: one word per clock, plus the pauses of load_protocol
LOAD_IDLE = 3        # clocks without a strobe after each frame, as cfgtest's parallel load
BURST_T_NS = 100     # the replays' time between the pulses of a burst (a tester's is the user's to set)
COUNT_BITS = 8       # a vector's pulse count in the .mem of a burst program


def export_dir(run: Path, prog=None) -> Path:
    """Where the export of a vector program (stimuli.Program) is; None: one clock per vector."""
    if prog is None or prog.clocking == "step":
        return run / "export"
    return run / "-".join(["export", prog.clocking, *map(str, prog.burst)])


def uart_baud(spec) -> int:
    """config_UART's baud rate at CLK_HZ: one bit per ComRate clocks (cfgtest.uart_params;
    FABulous's 217 gives 230,415 baud at 50 MHz). REVIEW E7."""
    from fabtest import cfgtest
    return int(round(CLK_HZ / cfgtest.uart_params(spec)[0]))


# ------------------------------------------------------------ bitstream

def arch(spec) -> dict:
    """ArchSpecs of the project's bitStreamSpec.bin (FABulous gen_bitstream_spec), else defaults."""
    p = spec.proj / ".FABulous" / "bitStreamSpec.bin"
    a = {}
    if p.exists():
        a = pickle.loads(p.read_bytes()).get("ArchSpecs", {})
    if p.exists() and bool(a.get("IncludeBorderRows")) != bool(spec.params.get("all_rows")):   # REVIEW M6
        raise SystemExit("fabtest export: bitStreamSpec.bin and eFPGA_top.v disagree on the border rows: a frame has "
                         f"{len(spec.load_rows())} rows in eFPGA_top.v, IncludeBorderRows is "
                         f"{bool(a.get('IncludeBorderRows'))}")
    return {"header": a.get("SyncHeaderHex", HEADER), "desync": a.get("DesyncBit", 20)}


def frames_of(ff, words: dict) -> dict:
    """(column X, frame f) -> {row y: word} of a config's frame words (FullFabric.frame_words,
    per tile). Model tile (x, y) is column x + 1 (W_IO at x = -1)."""
    fr: dict = {}
    for t, w in words.items():
        for f in range(ff.frames):
            fr.setdefault((t[0] + 1, f), {})[t[1]] = w[f] if f < len(w) else 0
    return fr


def frame_list(ff, frames: dict, order: list[int] | None) -> list[list[int]]:
    """Per column X < C and frame f in `order`: the address word and the rows of spec.load_rows, R-2 .. 1
    with FABulous's own top (ConfigFSM counts the row down), 0 where no tile has bits."""
    out = []
    for X in range(ff.C):
        for f in (order if order is not None else range(ff.frames)):
            col = frames.get((X, f), {})
            out.append([(X << 27) | (1 << f)] + [col.get(y, 0) for y in ff.spec.load_rows()])
    return out


def bitstream(ff, spec, words: dict, order: list[int] | None) -> bytes:
    a = arch(spec)
    body = [w for fr in frame_list(ff, frames_of(ff, words), order) for w in fr] + [1 << a["desync"]]
    return bytes.fromhex(a["header"]) + b"".join(w.to_bytes(4, "big") for w in body)


def load_stream(ff, spec, frames: dict, order: list[int] | None) -> list:
    """The words a tester writes to load one config (the .bin of bitstream()): the header,
    the frames, the desync word, with None where load_protocol pauses (LOAD_IDLE clocks
    without a strobe after each frame). fabtest cfgtest simulates exactly this load."""
    a = arch(spec)
    h = bytes.fromhex(a["header"])
    out: list = [int.from_bytes(h[i:i + 4], "big") for i in range(0, len(h), 4)]
    for fr in frame_list(ff, frames, order):
        out += fr + [None]
    return out + [1 << a["desync"]]


def load_protocol(ff, spec) -> dict:
    """How a tester loads a .bin through SelfWriteData. After a frame's last row word
    ConfigFSM raises its frame strobe for two clocks. The next address word changes the
    frame address, so it has to wait until the strobe is over; with no pause the frame
    goes to the next frame's address."""
    return {"header_words": len(bytes.fromhex(arch(spec)["header"])) // 4,
            "words_per_frame": 1 + len(spec.load_rows()),   # the address word and the rows
            "idle_clocks_after_frame": LOAD_IDLE,
            "clocks_after_load": SETTLE}      # at least; the testbench and the STIL file give 10


def load_clocks(words: int, p: dict) -> int:
    """CLK cycles to load a bitstream of `words` words (header, frames, desync)."""
    frames = (words - p["header_words"] - 1) // p["words_per_frame"]
    return words + p["idle_clocks_after_frame"] * frames


def parse_bitstream(ff, data: bytes, header_len: int = 20) -> dict:
    """bitstream() back to {(X, f): {row y: word}} (round-trip check)."""
    w = [int.from_bytes(data[i:i + 4], "big") for i in range(header_len, len(data), 4)]
    out, i, rows = {}, 0, ff.spec.load_rows()
    while i < len(w) and not (w[i] >> 20) & 1:
        X, f = w[i] >> 27, (w[i] & ((1 << 20) - 1)).bit_length() - 1
        out[(X, f)] = {y: w[i + 1 + k] for k, y in enumerate(rows)}
        i += 1 + len(rows)
    return out


def hexfile(data: bytes, nbytes: int = HEX_BYTES) -> str:
    """Test/makehex.py: one byte per line (two hex digits), padded with "0" lines to nbytes
    (FABulous's MAX_BITBYTES), or not padded when the bitstream is longer (a large fabric:
    MAX_BITBYTES of FABulous's testbench must then be raised too; export says so)."""
    return "".join(f"{b:02x}\n" for b in data) + "0\n" * max(0, nbytes - len(data))


# ------------------------------------------------------------ FASM (bit_gen cross-check)

def fasm(ff, spec, words: dict) -> tuple[str, list[str]]:
    """FASM whose bit_gen bitstream sets exactly the bits of `words`: per tile every feature
    of the spec (TileSpecs) with at least one 1 whose positions all match the tile's bits
    (a pip with an all-zero code needs no line). Returns (text, problems): set bits no
    feature explains (the model and FABulous disagree on a config bit)."""
    ts = pickle.loads((spec.proj / ".FABulous" / "bitStreamSpec.bin").read_bytes())["TileSpecs"]
    fb = ff.frame_bits
    lines, problems = [], []
    for t, w in sorted(words.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        name = f"X{t[0] + 1}Y{t[1]}"
        bits = {f * fb + k for f, x in enumerate(w) for k in range(fb) if (x >> k) & 1}
        covered = set()
        for feat, enc in ts.get(name, {}).items():
            ones = {p for p, v in enc.items() if int(v)}
            if ones and all((int(v) == 1) == (p in bits) for p, v in enc.items()):
                lines.append(f"{name}.{feat}")
                covered |= ones
        for p in sorted(bits - covered):
            problems.append(f"{name}: bit {p} (frame {p // fb}, bit {p % fb}) set by no FASM feature")
    return "\n".join(lines) + "\n", problems


# ------------------------------------------------------------ vectors

def pins(spec) -> dict:
    """eFPGA port bit -> chip pin (eFPGA_top.v), from the spec's port map."""
    return {p: m["pin"] for p, m in spec.d["top"]["port_map"].items() if "pin" in m}


def _pin_key(p: str):
    m = re.fullmatch(r"(\w+)\[(\d+)\]", p)
    return (m.group(1), int(m.group(2))) if m else (p, 0)


def vector_table(st, spec) -> tuple[list, list, list]:
    """(chip input pins, chip output pins, [(input bits, expected string)] per vector). A
    stimulus port without a chip pin (other than the config frame inputs, which the load
    drives) stops the export: the fault simulation applied or observed what a tester
    cannot (REVIEW E4)."""
    pm = pins(spec)
    lost = [n for n in st.in_names if n not in pm and n != "UserCLK" and not n.startswith(("FrameData", "FrameStrobe"))]
    lost += [n for n in st.out_names if n not in pm]
    if lost:
        raise SystemExit(f"fabtest export: {st.name}: {len(lost)} ports without a chip pin in eFPGA_top: "
                         f"{', '.join(lost[:8])}")
    pad_cols = [(j, pm[n]) for j, n in enumerate(st.in_names) if n in pm and n != "UserCLK"]   # UserCLK = CLK
    if "UserCLK" not in st.in_names:
        raise SystemExit("fabtest export: the fabric has no UserCLK input (DisableUserCLK): not supported")
    ins = sorted({p for _, p in pad_cols}, key=_pin_key)
    outs_idx = [(k, pm[n]) for k, n in enumerate(st.out_names) if n in pm]
    outs = sorted({p for _, p in outs_idx}, key=_pin_key)
    rows = st.rows
    exp = iter(st.expected)
    table = []
    for r in range(st.n_load, len(rows), 3):
        iv = {p: int(rows[r][j]) for j, p in pad_cols}
        if st.sample[r + 2]:
            e = next(exp)
            ov = {p: e[k] for k, p in outs_idx}
        else:
            ov = {}
        table.append(("".join(str(iv[p]) for p in ins), "".join(ov.get(p, "x") for p in outs)))
    return ins, outs, table


def chip_pads(spec) -> list[tuple[str, str]]:
    """[(fabric pad, chip pad)] for configs that test through shared pins: PAD[k] is the one wire of the
    three eFPGA_top ports O_top[k] (into the fabric), I_top[k] and T_top[k] (1: the pad drives). The I/O
    cells around eFPGA_top belong to the chip; the testbench has a model of them."""
    pm, out = pins(spec), []
    for p in pm:
        if p.endswith("_O_top"):
            q = p.removesuffix("_O_top")
            got = [_pin_key(pm.get(f"{q}_{x}_top", "-")) for x in "OIT"]
            if [n for n, _ in got] != ["O_top", "I_top", "T_top"] or len({k for _, k in got}) != 1:
                raise SystemExit(f"fabtest export: {q} is on {got} of eFPGA_top, not on O_top, I_top and T_top "
                                 "with one index: its chip pad is unknown")
            out.append((q, f"PAD[{got[0][1]}]"))
    return sorted(out, key=lambda x: _pin_key(x[1]))


def pad_table(st, spec) -> tuple[list, list]:
    """(chip pads, [a string with one character per pad] per vector) of a config that tests through
    shared pins:

      0 1  the tester drives the pad
      L H  the tester has let go of the pad, the chip drives it: compare
      Z    the tester has let go of the pad, nothing to compare

    The first line is one clock before the config's vectors, with the reset pad high and nothing else
    driven: it turns every pad into an input before the tester drives them."""
    pads, rst = chip_pads(spec), st.pads["reset"]
    if st.pads["clash"]:
        raise SystemExit(f"fabtest export: {st.name}: a pad may drive against the tester in vectors {st.pads['clash'][:8]}")
    col = {q: st.in_names.index(f"{q}_EXT") for q, _ in pads}
    out = {n.removesuffix("_PIN"): k for k, n in enumerate(st.out_names)}
    exp, table, gone = iter(st.expected), ["".join("1" if q == rst else "Z" for q, _ in pads)], False
    for r in range(st.n_load, len(st.rows), 3):
        v = {q: str(int(st.rows[r][c])) for q, c in col.items()}
        e = next(exp) if st.sample[r + 2] else "x" * len(out)
        gone |= v[rst] == "0"
        if gone:   # the driving pads: the tester lets go for good, a 0 is what its pull-down gives
            assert all(v[q] == "0" for q in out), st.name
            v.update({q: {"0": "L", "1": "H", "x": "Z"}[e[k]] for q, k in out.items()})
        table.append("".join(v[q] for q, _ in pads))
    return [p for _, p in pads], table


LET_GO = str.maketrans("LH", "ZZ")


def per_burst(rows: list, clocks: list[int]) -> list:
    """The vectors of a burst program from rows, one per clock (vector_table: (inputs, expected); pad_table:
    a string): vector k is clocks[k] of them, with the inputs held and only the last one compared."""
    out, i = [], 0
    for n in clocks:
        g = rows[i:i + n]
        i += n
        held = g[-1].translate(LET_GO) if isinstance(g[-1], str) else (g[-1][0], "x" * len(g[-1][1]))
        if len(g) != n or any(r != held for r in g[:-1]):
            raise RuntimeError(f"fabtest export: vector {len(out)}: inputs change or outputs are compared inside a burst")
        out.append(g[-1])
    if i != len(rows):
        raise RuntimeError(f"fabtest export: {len(rows)} clocks, {i} in the bursts")
    return out


def pad_bits(row: str) -> str:
    """A row of pad_table for the testbenches: per pad the driven value, then per pad whether the
    tester drives, the expected value, whether to compare."""
    return "".join("1" if c in s else "0" for s in ("1", "01", "H", "LH") for c in row)


def load_note(name: str, load: dict) -> list[str]:
    return [f"# load: {name}.bin on SelfWriteData, one word per CLK cycle with SelfWriteStrobe high; after the",
            f"# {load['header_words']} header words, {load['idle_clocks_after_frame']} cycles with SelfWriteStrobe "
            f"low after every {load['words_per_frame']} words (one frame)",
            f"# after the load: at least {load['clocks_after_load']} slow CLK cycles with every pad low (LUT flops "
            "that hold a constant)"]


BURST_NOTE = ["# B n ..: a burst. CLK stopped low, set the pads or inputs, let them settle, n CLK pulses T apart, CLK",
              "# stopped low, compare once the outputs have settled. V ..: the same with one pulse.",
              "# T is the clock period the test is for: whoever makes the pulses sets it"]


def _lines(rows: list[str], pulses: list[int] | None) -> list[str]:
    return [f"V {r}" if n == 1 else f"B {n} {r}" for r, n in zip(rows, pulses or [1] * len(rows), strict=True)]


def _mem(rows: list[str], pulses: list[int] | None) -> str:
    """rows for $readmemb (the first pin last), with the pulse counts of a burst program in front."""
    count = [format(n, f"0{COUNT_BITS}b") for n in pulses] if pulses else [""] * len(rows)
    return "\n".join(c + r[::-1] for c, r in zip(count, rows, strict=True)) + "\n"


def write_pad_vectors(path: Path, name: str, pads, table, load: dict, pulses: list[int] | None = None) -> None:
    """pulses: per vector its CLK pulses (a burst program); None: one each."""
    L = [f"# fabtest test vectors through the chip's pads, config {name}: after the bitstream load, per vector",
         "# V <one character per pad>", *load_note(name, load),
         "# 0 1: the tester drives the pad, through a resistor (a faulty pad may drive against it);",
         "# L H: the tester lets go of the pad and compares; Z: it lets go. A pad nobody drives must be",
         "# pulled low. During the load the tester drives no pad.",
         *(BURST_NOTE if pulses else
           ["# Pads set or let go at the falling CLK edge, one rising edge, compared at the next falling edge"]),
         "PADS " + " ".join(pads)]
    path.with_suffix(".vec").write_text("\n".join(L + _lines(table, pulses)) + "\n")
    path.with_suffix(".mem").write_text(_mem([pad_bits(r) for r in table], pulses))


def write_vectors(path: Path, name: str, ins, outs, table, load: dict, pulses: list[int] | None = None) -> None:
    L = [f"# fabtest test vectors, config {name}: after the bitstream load, per vector V <inputs> <expected>",
         *load_note(name, load),
         *([*BURST_NOTE, "# x = not compared"] if pulses else
           ["# inputs applied at the falling CLK edge, one rising edge, outputs compared at the next falling",
            "# edge; x = not compared"]),
         "INPUTS " + " ".join(ins), "OUTPUTS " + " ".join(outs)]
    L += _lines([f"{i} {o}" for i, o in table], pulses)
    path.with_suffix(".vec").write_text("\n".join(L) + "\n")
    # testbench memory: {inputs, expected, mask}, MSB first = the last pin
    m = []
    for i, o in table:
        e = "".join("1" if c == "1" else "0" for c in o)
        k = "".join("0" if c == "x" else "1" for c in o)
        m.append(i + e + k)
    path.with_suffix(".mem").write_text(_mem(m, pulses))


# ------------------------------------------------------------ testbench

PADS_TB = """// the chip's pads: one wire each for O_top, I_top and T_top (1: the pad drives). The tester drives
// through a resistor (pull strength: a pad that drives wins); a pad nobody drives is pulled low
wire [@N@:0] PAD;
reg [@N@:0] pad_v = 0, pad_drive = 0;
genvar g;
generate for (g = 0; g <= @N@; g = g + 1) begin : io
    assign (strong1, strong0) PAD[g] = T_top[g] ? I_top[g] : 1'bz;
    assign (pull1, pull0) PAD[g] = pad_drive[g] ? pad_v[g] : 1'bz;
    assign (weak1, weak0) PAD[g] = 1'b0;
    assign O_top[g] = PAD[g];
end endgenerate
// the good chip never drives a pad that the tester drives
always @(posedge CLK) if ((pad_drive & T_top) !== 0) begin
    $display("FAIL the chip and the tester drive a pad at %0t ps: T_top %b tester %b", $time, T_top, pad_drive);
    $fatal(1, "fabtest_tb: pads");
end"""


def testbench(spec, ins, outs, template: str = "fabtest_tb.v.in", extra: dict | None = None) -> str:
    """The testbench for vectors with inputs `ins` and outputs `outs` of eFPGA_top; outs None: `ins` are
    the chip's pads (pad_table)."""
    top = spec.d["top"]["ports"]
    shared, pads = outs is None, ins
    if shared:
        k = [_pin_key(p)[1] for p in pads]
        ins, outs = [f"pad_v[{i}]" for i in k] + [f"pad_drive[{i}]" for i in k], pads
    roles_in = {"CLK", "resetn", "SelfWriteStrobe", "SelfWriteData", "Rx", "s_clk", "s_data"}
    ni, no = len(ins), len(outs)
    decl, conn = [], []
    for n, (d, w) in top.items():
        rng = f"[{w - 1}:0] " if w > 1 else ""
        if d == "input" and not (shared and n == "O_top"):
            init = {"Rx": " = 1'b1", "resetn": " = 1'b1"}.get(n, " = 0")
            decl.append(f"reg {rng}{n}{init};")
        else:
            decl.append(f"wire {rng}{n};")
        conn.append(f"    .{n}({n})")
    if shared:
        decl.append(PADS_TB.replace("@N@", str(top["O_top"][1] - 1)))
    bad_in = [p for p in ins if _pin_key(p)[0] in roles_in]
    assert not bad_in, bad_in
    drive = "\n".join(f"            {p} = v[{k}];" for k, p in enumerate(ins))
    obs = "{" + ", ".join(outs[::-1]) + "}"
    t = (TB / template).read_text()
    for k, v in {"@NI@": str(ni), "@NO@": str(no), "@DECL@": "\n".join(decl), "@CONN@": ",\n".join(conn),
                 "@HEX_LAST@": str(HEX_BYTES - 1), "@HEX_BYTES@": str(HEX_BYTES), "@NV_MAX@": "4096", "@OBS@": obs,
                 "@NB@": "0", "@DRIVE@": drive, **(extra or {})}.items():
        t = t.replace(k, v)
    return t


MODEL_MODULES = {"sram_1rw1r_32_256_8_sky130"}   # empty black boxes in the RTL: tb/sram_sim.v models them
BLACKBOX = re.compile(r"\(\*\s*blackbox\s*\*\)\s*module\s+(\w+)\b.*?endmodule", re.S)


def rtl_files(spec, tb: Path) -> list[str]:
    """Fabric RTL for Icarus: Tile/**/*.v, the BEL sources elsewhere in the project and Fabric/*.v, one
    file per name (the demo's
    Makefile copies them into one directory), copied into tb/rtl/ so the export holds what
    it replays and can be moved (REVIEW E7); a file holding an empty black box of a modelled
    macro without it. Returns the paths relative to tb/."""
    seen = {}
    for d in ("Tile", "Fabric"):
        for f in sorted((spec.proj / d).rglob("*.v")):
            if "macro" not in f.relative_to(spec.proj).parts and not f.name.endswith((".nl.v", ".pnl.v")):
                seen.setdefault(f.name, f)   # (not the hardened netlists)
    for typ in getattr(spec, "types", ()):
        for f in spec.bel_sources(typ):
            seen.setdefault(f.name, f)
    (tb / "rtl").mkdir(parents=True, exist_ok=True)
    out = []
    for name, f in sorted(seen.items()):
        text = f.read_text()
        stripped = BLACKBOX.sub(lambda m: "" if m.group(1) in MODEL_MODULES else m.group(0), text)
        (tb / "rtl" / name).write_text(stripped)
        out.append(f"rtl/{name}")
    return out


def run_script(spec, configs: list[tuple[str, int, int]], ports: tuple | None = None,
               limit: int = 3600, led: tuple | None = None, burst: bool = False) -> str:
    t = f' +t_ps="${{FABTEST_T_PS:-{BURST_T_NS * 1000}}}"' if burst else ""   # between the pulses of a burst
    runs = "\n".join(f'run {n} fabtest_tb.vvp +hex=../bitstreams/{n}.hex +vec=../vectors/{n}.mem '
                     f'+nbytes={nb} +nv={nv}{t}' for n, nb, nv in configs)
    if ports:   # the port test: its own testbench, then the final config's vectors
        runs += ("\niverilog -g2012 -s fabtest_ports_tb -o fabtest_ports_tb.vvp -c files.f sram_sim.v "
                 "fabtest_ports_tb.v || { echo 'fabtest replay: iverilog failed (port test)'; exit 2; }"
                 f"\nLIMIT=${{FABTEST_TB_TIMEOUT:-{max(limit, ports[1] // 50)}}}"   # the demo: 135 clocks per second
                 f"\nrun 'ports + {ports[0]}' fabtest_ports_tb.vvp +ports=../ports/ports.mem +np={ports[3]} "
                 f"+clocks={ports[1]} +vec=../vectors/{ports[0]}.mem +nv={ports[2]}")
    if ports and led:   # the LED session: the same testbench, no fabric vectors
        runs += (f"\nLIMIT=${{FABTEST_TB_TIMEOUT:-{max(limit, led[0] // 50)}}}"
                 f"\nrun led fabtest_ports_tb.vvp +ports=../ports/led.mem +np={led[1]} +clocks={led[0]} "
                 f"+vec=../vectors/{ports[0]}.mem +nv=0")
    return f"""#!/bin/bash
# generated by fabtest/export.py: Icarus replay of the exported test configs on eFPGA_top
# (files.f: the fabric RTL, each after timescale.v; sram_sim.v: the BlockRAM SRAM model).
# Every run is checked (a failing one does not stop the others); exit status 0 only when all
# pass. FABTEST_TB_TIMEOUT: wall-clock seconds per run (a zero-delay loop never ends).
cd "$(dirname "$0")"
LIMIT=${{FABTEST_TB_TIMEOUT:-{limit}}}
iverilog -g2012 -s fabtest_tb -o fabtest_tb.vvp -c files.f sram_sim.v fabtest_tb.v \\
    || {{ echo "fabtest replay: iverilog failed"; exit 2; }}
n=0
npass=0
run() {{
    local name=$1
    shift
    n=$((n + 1))
    out=$(timeout "$LIMIT" vvp -n "$@" 2>&1)
    rc=$?
    st=$(echo "$out" | grep -E '^(PASS|FAIL)' | head -1)
    if [ $rc -eq 124 ]; then st="FAIL wall-clock timeout ($LIMIT s)"; fi
    if [ -z "$st" ]; then st="FAIL no result (vvp exit status $rc)"; fi
    echo "$name: $st"
    echo "$out" | grep -E 'MISMATCH' | head -3
    case "$st" in PASS*) [ $rc -eq 0 ] && npass=$((npass + 1)) ;; esac
}}
{runs}
echo "fabtest replay: $npass of $n pass"
[ $npass -eq $n ]
"""


def write_testbench(spec, tb: Path, ins, outs, load: dict, runs: list[tuple[str, int, int]],
                    ports: tuple | None = None, limit: int = 3600, led: tuple | None = None,
                    burst: bool = False) -> None:
    """tb/: the testbench, the fabric RTL and SRAM model it needs and run_icarus.sh for `runs`
    (config, bitstream bytes, vectors), each stopped after `limit` seconds. burst: the .mem files hold
    pulse counts."""
    nb_max = max([HEX_BYTES] + [nb for _, nb, _ in runs])   # the bitstream array (REVIEW E3)
    (tb / "fabtest_tb.v").write_text(testbench(spec, ins, outs, extra={
        "@HDR@": str(load["header_words"]), "@FRAME@": str(load["words_per_frame"]),
        "@IDLE@": str(load["idle_clocks_after_frame"]), "@HEX_LAST@": str(nb_max - 1),
        "@NB@": str(COUNT_BITS if burst else 0),
        "@NV_MAX@": str(max([4096] + [nv for _, _, nv in runs]))}))
    shutil.copy(TB / "sram_sim.v", tb / "sram_sim.v")
    # timescale.v before every file: FABulous RTL has no `timescale (and BEL files end
    # with `resetall); the switch-matrix delays of MultiplexerStyle generic
    # (#GenerateDelayInSwitchMatrix) would be in Icarus' 1 s default
    (tb / "timescale.v").write_text("`timescale 1ps/1ps\n")
    (tb / "files.f").write_text("".join(f"timescale.v\n{f}\n" for f in rtl_files(spec, tb)))
    sh = tb / "run_icarus.sh"
    sh.write_text(run_script(spec, runs, ports, limit, led, burst))
    sh.chmod(0o755)


# ------------------------------------------------------------ plan (set cover)

def cover_plan(run: Path, load_s: dict, fdir: Path | None = None) -> list[dict]:
    """Greedy set cover over the fault simulation chunks (fdir, default the run's faultsim): per step
    the config detecting the most not yet detected sampled faults, over the configs of load_s (those
    exported)."""
    fdir = fdir or run / "faultsim"
    rows = [r for p in sorted(fdir.glob("chunk_*.csv")) for r in csv.DictReader(p.open())]
    if not rows:
        return []
    cfgs = [c for c in rows[0] if c in load_s]
    if not cfgs:
        return []
    det = {c: {i for i, r in enumerate(rows) if r[c] == "D"} for c in cfgs}
    n = len(rows)
    done, out, t = set(), [], 0.0
    left = list(cfgs)
    while left:
        c = max(left, key=lambda c: (len(det[c] - done), -cfgs.index(c)))
        new = det[c] - done
        if not new and out:
            break
        done |= new
        left.remove(c)
        t += load_s.get(c, 0.0)
        p = len(done) / n
        out.append({"config": c, "new": len(new), "coverage": round(100 * p, 3),
                    "pm95": round(100 * pm95(len(done), n), 3), "load_s": round(t, 6)})
    final = out[-1]["coverage"]
    for mark in (95, 99):
        for r in out:
            if r["coverage"] >= final * mark / 100:
                r.setdefault("marks", []).append(f"{mark}% of final")
                break
    return out


# ------------------------------------------------------------ driver

def inputs_key(run: Path, only, canonical: bool, ports: bool = False, work: Path | None = None,
               led: bool = False, prog=None) -> str:
    """What an export is made from: the configs, the fault simulation of its vector program (its
    chunks: the plan), the work dir's spec, bitStreamSpec.bin and RTL (the .bin header, files.f),
    this code and the testbench templates, the options."""
    import hashlib
    from fabtest import project
    h = hashlib.sha1((run / "configs.json").read_bytes())
    fdir = run / (prog.dir if prog else "faultsim")
    for f in ("sample.json", "configs.json"):
        p = fdir / f
        h.update(p.read_bytes() if p.exists() else b"-")
    for p in sorted(fdir.glob("chunk_*.csv")):
        h.update(p.name.encode())
        h.update(p.read_bytes())
    if work is not None:
        h.update((Path(work) / "spec.json").read_bytes())
        bss = Path(work) / "project" / ".FABulous" / "bitStreamSpec.bin"
        h.update(bss.read_bytes() if bss.exists() else b"-")
        h.update(project.project_hash(Path(work) / "project").encode())
    for f in sorted([Path(__file__).resolve(), *TB.glob("*")]):
        if f.is_file():
            h.update(f.read_bytes())
    h.update(json.dumps([only, canonical] + ([True] if ports else []) + (["led"] if led else [])
                        + ([prog.meta()] if prog and prog.meta() else [])).encode())
    return h.hexdigest()


def up_to_date(run: Path, only=None, canonical: bool = False, ports: bool = False, work: Path | None = None,
               led: bool = False) -> bool:
    m = run / "export" / "manifest.json"
    return m.exists() and json.loads(m.read_text()).get("inputs") == inputs_key(run, only, canonical, ports, work, led)


def export(spec, work: Path, run: Path, only: list[int] | None = None, canonical: bool = False,
           ports: bool = False, led: bool = False, prog=None) -> Path:
    """prog: the vector program (stimuli.Program; None: one clock per vector), in its own directory."""
    from fabtest.sim.fastsim import fastsim
    from fabtest.sim import stimuli as rf
    from fabtest.model.generic import GenericFabric
    from fabtest import pipeline, timing
    prog = prog or rf.STEP
    burst, out, fdir = prog.clocking == "burst", export_dir(run, prog), run / prog.dir
    if prog.clocking == "free":
        raise SystemExit("fabtest export: --clocking free needs every pad at the speed of the clock: only burst is exported")
    if burst and max(prog.burst) >= 1 << COUNT_BITS:
        raise SystemExit(f"fabtest export: --burst: at most {(1 << COUNT_BITS) - 1} clocks")
    if burst and (ports or led):
        raise SystemExit("fabtest export: the port test goes with the export without bursts (fabtest export --port-test)")
    cfg_path = run / "configs.json"
    data = json.loads(cfg_path.read_text())
    n_cfg = len(data["configs"])
    if only is not None and not all(0 <= c < n_cfg for c in only):   # before anything is removed
        raise SystemExit(f"fabtest export: --only {','.join(map(str, only))}: the run has configs 0 to {n_cfg - 1}")
    from fabtest.sim import pins as shared
    by_pad = shared.used_by(data)   # route --opt pindir=1: one column per chip pad
    if by_pad:
        chip_pads(spec)             # stops here when the pads are unknown, before anything is removed
    # manifest.json marks a finished export (fabtest run trusts it): it goes first and is
    # written last, so an interrupted export is never taken as up to date
    (out / "manifest.json").unlink(missing_ok=True)
    (out / "plan.csv").unlink(missing_ok=True)
    if (out / "stil").exists():   # of the export before this one
        shutil.rmtree(out / "stil")
    for d in ("bitstreams", "vectors", "tb", "ports"):
        if only is None and (out / d).exists():   # a full export: nothing left of an older one
            shutil.rmtree(out / d)
        if d != "ports":
            (out / d).mkdir(parents=True, exist_ok=True)
    ff = GenericFabric(spec)
    idx = only if only is not None else list(range(n_cfg))
    fsj = fdir / "configs.json"
    why = pipeline.outdated(spec, work, run, fsj.parent) if fsj.exists() else None
    if why:
        print(f"  the run's fault simulation is of {why}: configs checked again, no plan.csv (run fabtest sim)", flush=True)
    kept = set(json.loads(fsj.read_text())["kept"]) if fsj.exists() and not why and only is None else None
    manifest = {"spec": str(work / "spec.json"), "fabulous_version": spec.d.get("fabulous_version"),
                "config_set": str(cfg_path), "frame_order": "canonical" if canonical else "fault-simulated",
                "inputs": inputs_key(run, only, canonical, ports, work, led, prog), "configs": {}, "left_out": []}
    if burst:
        manifest["program"] = {
            "clocking": "burst", "burst": list(prog.burst), "T_ns": None,
            "T": "time between the CLK pulses of a burst, the clock period the test is for: set by whoever makes "
                 "the clock (tester, board, PLL with a clock switch)",
            "slow": "the load, the inputs, one-pulse vectors and the outputs, which are read after a burst"}
        limits = timing.load(work, run)   # fabtest timing
    runs = []
    ins = outs = None
    load = manifest["load"] = load_protocol(ff, spec)
    baud = manifest["uart_baud"] = uart_baud(spec)
    stims = {c: rf.build_stim(ff, data, c, prog) for c in idx}
    if kept is None:   # no fault simulation of these configs: check them here
        nl = fastsim.Netlist("fabtest", shared.netlist(work, data))
        res = fastsim.fault_free(nl, list(stims.values()))
        kept = {n for n, err in res.items() if err is None}
        for n, err in res.items():
            if err is not None:
                print(f"  {n} left out: {err}", flush=True)
        del nl
    for c in idx:
        name = f"FF{c:02d}"
        sels, order, luts = rf.config_setup(ff, data, c)
        st = stims[c]
        ok = name in kept
        if not ok:
            manifest["left_out"].append(name)
            continue
        words = ff.frame_words(sels, rf.lut_bits(luts))
        bs = bitstream(ff, spec, words, None if canonical else order)
        (out / "bitstreams" / f"{name}.bin").write_bytes(bs)
        (out / "bitstreams" / f"{name}.hex").write_text(hexfile(bs))
        if len(bs) > HEX_BYTES and not manifest.get("hex_note"):
            manifest["hex_note"] = (f"bitstreams of {len(bs)} bytes > {HEX_BYTES}: the .hex files are not padded; "
                                    "raise MAX_BITBYTES in FABulous's Test/makehex.py and testbench to load them there")
            print(f"  note: {manifest['hex_note']}", flush=True)
        pulses = None
        if burst:
            pulses = prog.clocks(len(rf.config_vectors(ff, data, c, sels)))
        if by_pad:
            (ins, table), outs = pad_table(st, spec), None
            if burst:   # the first line, only the reset pad, is one slow clock
                table, pulses = table[:1] + per_burst(table[1:], pulses), [1] + pulses
            write_pad_vectors(out / "vectors" / name, name, ins, table, load, pulses)
            checked = sum(r.count("L") + r.count("H") for r in table)
        else:
            ins, outs, table = vector_table(st, spec)
            if burst:
                table = per_burst(table, pulses)
            write_vectors(out / "vectors" / name, name, ins, outs, table, load, pulses)
            checked = sum(o.count("0") + o.count("1") for _, o in table)
        nw = len(bs) // 4
        clocks = load_clocks(nw, load)
        manifest["configs"][name] = {
            "bin": f"bitstreams/{name}.bin", "hex": f"bitstreams/{name}.hex", "vec": f"vectors/{name}.vec",
            "bytes": len(bs), "words": nw, "load_clocks": clocks, "vectors": len(table),
            "checked_outputs": checked,
            "load_s": {"parallel_50MHz": clocks / CLK_HZ, f"uart_{baud}": len(bs) * 10 / baud},
            "vectors_s_50MHz": len(table) / CLK_HZ}
        if burst:   # (vectors_s: at one slow clock per vector, the pulses inside it)
            manifest["configs"][name]["pulses"] = sum(pulses)
            if limits and name in limits["T_ns"]:
                manifest["configs"][name]["T_min_ns"] = limits["T_ns"][name]
        runs.append((name, len(bs), len(table)))
        print(f"  {name}: {len(bs)} bytes, {len(table)} vectors", flush=True)
    pt = lt = None
    if led and not ports:
        raise SystemExit("fabtest export: --led needs --port-test")
    if ports and ins is not None:
        manifest["port_test"] = port_test(spec, work, run, out, led)
        fin = manifest["port_test"]["final_config"]
        if fin not in manifest["configs"]:
            raise SystemExit(f"fabtest export: port test final config {fin} not exported")
        pt = (fin, manifest["port_test"]["cycles"], manifest["configs"][fin]["vectors"],
              manifest["port_test"]["lines"])
        if led:
            lt = (manifest["port_test"]["led"]["cycles"], manifest["port_test"]["led"]["lines"])
        (out / "tb" / "fabtest_ports_tb.v").write_text(
            testbench(spec, ins, outs, "fabtest_ports_tb.v.in", {
                "@NP_MAX@": str(max(pt[3], lt[1] if lt else 0)), "@NV_MAX@": str(max(4096, pt[2]))}))
        print(f"  port test: {pt[1]} cycles ({pt[3]} lines), then the vectors of {fin}"
              + (f"; LED session: {lt[0]} cycles ({lt[1]} lines)" if lt else ""), flush=True)
    if ins is not None:
        manifest["pins"] = {"inputs": ins, "outputs": outs} if not by_pad else {
            "pads": ins, "codes": "0 1: the tester drives; L H: it lets go and compares; Z: it lets go",
            "tester": "drives through a resistor; pulls a pad nobody drives low; drives no pad during a load"}
        write_testbench(spec, out / "tb", ins, outs, load, runs, pt, led=lt, burst=burst)
    # plan.csv comes from the fault simulation, which loads in the fault-simulated frame order:
    # with --canonical the .bin files load another way (REVIEW E1)
    # a drop-mode column holds first detections only: no plan for a part of the configs
    part = only is not None and pipeline.is_drop(fdir)
    plan = None if canonical or why or part else cover_plan(run, {n: v["load_s"]["parallel_50MHz"] + v["vectors_s_50MHz"]
                                                   for n, v in manifest["configs"].items()}, fdir)
    if canonical:
        manifest["plan_note"] = "no plan.csv: its coverage is for the fault-simulated frame order"
    elif why:
        manifest["plan_note"] = f"no plan.csv: the fault simulation is of {why}"
    elif part:
        manifest["plan_note"] = "no plan.csv: some configs only, and the fault simulation is in drop mode"
    if plan:
        with (out / "plan.csv").open("w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["step", "config", "new_detected", "coverage_pct", "pm95_pct", "cum_time_s", "marks"])
            for k, r in enumerate(plan):
                w.writerow([k + 1, r["config"], r["new"], r["coverage"], r["pm95"], r["load_s"],
                            " ".join(r.get("marks", []))])
    if burst and limits:
        manifest["program"]["T_min_ns"] = max([v.get("T_min_ns", 0) for v in manifest["configs"].values()], default=None)
        manifest["program"]["T_min"] = (f"per config, with {limits['margin_pct']:g}% margin: a good chip passes from here on (fabtest "
                                        f"timing, corners {', '.join(c['name'] for c in limits['corners'])}; pulses T / 2 long)")
    atomic_write_text(out / "manifest.json", json.dumps(manifest, indent=1))
    print(f"fabtest export: {len(manifest['configs'])} configs ({len(manifest['left_out'])} left out) -> {out}")
    return out


PORT_INS = ["resetn", "SelfWriteStrobe"] + [f"SelfWriteData[{k}]" for k in range(32)] + ["Rx", "s_clk", "s_data"]
PORT_OUTS = ["ComActive", "ReceiveLED"]


def write_port_vectors(path: Path, head: list[str], st, gold: list[str]) -> tuple[int, int]:
    """<path>.vec and <path>.mem of a port session: per clock the PORT_INS and the expected
    PORT_OUTS (x: not compared); a clock like the one before is counted, not repeated ("R n" in
    the .vec, a count in the .mem). Returns (clocks, lines)."""
    col = {n: j for j, n in enumerate(st.in_names)}
    rows = st.rows
    assert len(rows) % 2 == 0 and len(gold) == len(rows) // 2
    idx = [col[n] for n in PORT_INS]
    ins = rows[0::2][:, idx]
    lines, mem, last, n = [], [], None, 0

    def flush():
        if last is None:
            return
        i, o = last
        lines.append(f"V {i} {o}")
        if n > 1:
            lines.append(f"R {n - 1}")
        e = "".join("1" if ch == "1" else "0" for ch in o)
        k = "".join("0" if ch == "x" else "1" for ch in o)
        mem.append(format(n, "032b") + (i + e + k)[::-1])
    for c in range(len(gold)):
        cur = ("".join(map(str, ins[c].tolist())), gold[c])
        if cur == last:
            n += 1
            continue
        flush()
        last, n = cur, 1
    flush()
    path.with_suffix(".vec").write_text("\n".join(head + lines) + "\n")
    path.with_suffix(".mem").write_text("\n".join(mem) + "\n")
    return len(gold), len(mem)


def port_test(spec, work: Path, run: Path, out: Path, led: bool = False) -> dict:
    """export/ports/: the configuration-port test of fabtest cfgtest as tester vectors.
    ports.vec: per clock the config inputs and the expected ComActive / ReceiveLED (the
    fault-free netlist; x: not compared), from a reset over the final config's load with
    the port frames inverted and the wrong inputs to the end of the UART; then the final
    config's fabric vectors
    (vectors/<final>.vec) run without another load. Returns the manifest entry."""
    from fabtest import cfgtest
    from fabtest.sim.fastsim import fastsim
    d, bits, nl, pl, stims, seq, pf, ports, left = cfgtest.setup(spec, work, run, None)
    st = stims[2]
    gold = fastsim.outputs(nl, st)
    seq = seq[len(pl["fill"]) + 1:]   # the session: without the plain loads
    pd = out / "ports"
    pd.mkdir(parents=True, exist_ok=True)
    head = [f"# fabtest port test: config ports per clock, then the fabric vectors of FF{pl['final']:02d}",
            "# (vectors/FF%02d.vec) without another load. Inputs applied at the falling CLK edge, one" % pl["final"],
            "# rising edge, outputs compared at the next falling edge; x = not compared. The fabric pads",
            "# are not driven during the port test.",
            "# sequence: " + "; ".join(f"{n} ({k})" for n, k in seq),
            "# R n: the line above holds for n more clocks",
            "INPUTS " + " ".join(PORT_INS), "OUTPUTS " + " ".join(PORT_OUTS)]
    nw, nl_ = write_port_vectors(pd / "ports", head, st, gold)
    entry_led = None
    if led:
        ls, nbytes = cfgtest.led_stim(spec, st.in_names)
        lgold = fastsim.outputs(nl, ls)
        lhead = ["# fabtest LED test (cfgtest --led): from a reset, a UART load in binary whose "
                 f"{nbytes} bytes add up to",
                 "# TEST_FILE_CHECKSUM (ReceiveLED stays off), a load without data (the LED blinks), then the",
                 "# wait until the blink counter's top bit turns. Inputs at the falling CLK edge, outputs",
                 "# compared at the next falling edge; x = not compared. R n: the line above holds for n more clocks.",
                 "INPUTS " + " ".join(PORT_INS), "OUTPUTS " + " ".join(PORT_OUTS)]
        lc, ll = write_port_vectors(pd / "led", lhead, ls, lgold)
        entry_led = {"vec": "ports/led.vec", "cycles": lc, "lines": ll, "time_s_50MHz": lc / CLK_HZ,
                     "note": "from a reset; checks the UART checksum and the status LED only"}
    return {"final_config": f"FF{pl['final']:02d}", "vec": "ports/ports.vec", "cycles": nw, "lines": nl_,
            **({"led": entry_led} if entry_led else {}),
            "sequence": seq, "port_frames": {p: [list(k) for k in v] for p, v in pf.items()},
            "fill_configs": [f"FF{c:02d}" for c in pl["fill"]], "not_delivered": left,
            "time_s_50MHz": nw / CLK_HZ,
            "note": "the fill configs are loaded (and tested) before the port test; fabric pads not driven"}


def bitgen_check(spec, work: Path, cfg_path: Path, only: list[int]) -> bool:
    """Canonical .bin = FABulous bit_gen of our FASM, byte for byte."""
    from fabtest.sim import stimuli as rf
    from fabtest.model.generic import GenericFabric
    out = work / "bitgen_check"
    out.mkdir(parents=True, exist_ok=True)
    data = json.loads(Path(cfg_path).read_text())
    ff = GenericFabric(spec)
    tool = os.environ.get("FABTEST_BIT_GEN") or shutil.which("bit_gen") or ext_tool("bit_gen")
    if not tool:
        raise SystemExit("fabtest bitgen-check: no bit_gen found (FABulous's venv: . scripts/env.sh, "
                         "or set $FABTEST_BIT_GEN)")
    ok = True
    for c in only:
        name = f"FF{c:02d}"
        sels, _, luts = rf.config_setup(ff, data, c)
        words = ff.frame_words(sels, rf.lut_bits(luts))
        ours = bitstream(ff, spec, words, None)
        (out / f"{name}.ours.bin").write_bytes(ours)
        text, problems = fasm(ff, spec, words)
        (out / f"{name}.fasm").write_text(text)
        r = subprocess.run([tool, "genBitstream", str(out / f"{name}.fasm"),
                            str(spec.proj / ".FABulous" / "bitStreamSpec.bin"), str(out / f"{name}.bin")],
                           capture_output=True, text=True)
        if r.returncode != 0:
            print(f"  {name}: bit_gen failed: {(r.stdout + r.stderr)[-800:]}")
            ok = False
            continue
        theirs = (out / f"{name}.bin").read_bytes()
        same = theirs == ours
        nd = sum(a != b for a, b in zip(theirs, ours)) + abs(len(theirs) - len(ours))
        print(f"  {name}: {'byte-equal' if same else f'{nd} bytes differ'} ({len(ours)} bytes), "
              f"{len(text.splitlines())} FASM features, {len(problems)} problems", flush=True)
        for p in problems[:8]:
            print("    " + p)
        ok &= same and not problems
    return ok
