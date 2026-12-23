"""Configuration-logic test (fabtest P8): the fabric's config path through every port.

The fabric test configs exercise the fabric, not the logic that loads them: eFPGA_top's
eFPGA_Config (ConfigFSM, config_UART, bitbang), the frame data registers and the frame
selects. Here that logic is simulated on its own:

  <work>/cfgtest/
    cfg_top.v       eFPGA_top.v without the fabric and the macros, unchanged otherwise, and
                    cfg_mem in place of the fabric: one latch per config bit the fabric's
                    ConfigMem modules use (enable FrameStrobe[MaxFramesPerCol * X + frame],
                    data FrameData[FrameBitsPerRow * y + bit]), brought out as CM[]
    cfg_bits.json   (column X, frame, row y, frame-data bit) of every CM bit
    netlist.json    generic gates (fabtest synth's flow; async resets made synchronous: the
                    test holds resetn low over clock edges), faults.csv (cfg_mem left out)
  results/<fabric>/<run>/cfgtest/
    matrix.csv      every fault: status in LOAD (CM after every full load), PINS (the two
                    status pins at every clock of the port session), PORT (CM at its end);
                    - : not simulated, found before. powerup (D: detected for every power-up
                    value of the config bits the faulty loads never possibly write), any
                    (strict) and best (with powerup)
    report.txt      coverage per source module, the sequence and what the fault-free
                    netlist did with it
    inputs.json     what the run was made from (fabtest run skips an unchanged one)

The test, as the exported test program runs it:
  loads    test configs of the run and the final one, each loaded as the tester loads its
           .bin: reset, then the words of export.load_stream (the header, every column in the
           config's frame order, LOAD_IDLE clocks after a frame, desync) through
           SelfWriteData; each checked by its own fabric vectors on silicon (here: every CM
           bit after the load, which assumes every config bit is observed: an upper bound,
           REVIEW E2)
  ports    one session from a reset: the final config through SelfWriteData with the port
           frames inverted; inputs with one wrong bit, which every port must refuse (sync
           words, each with a frame of inverted data; bitbang control words; UART headers);
           the port frames with their true data through bitbang and the UART in binary, at
           the fastest and the slowest bit rate its receiver takes, while the ports of lower
           priority carry other data; the UART in hex, its letters in both cases and, between
           the bytes, characters it must ignore; then interrupted transfers: on each port a
           frame of other data, with a reset halfway, whose rest must be ignored (the reset
           of every register in the ports and ConfigFSM). Then the final config's fabric vectors
           (here: every CM bit at the end). The fabric pads are not driven in the session.
  led      (--led, off by default) a UART load in binary whose bytes add up to config_UART's
           TEST_FILE_CHECKSUM (ReceiveLED stays off), a second load without data (the LED
           follows the blink counter), then the wait until the counter's top bit turns, about
           4.2 million clocks: the checksum adder and the blink counter, seen only on ReceiveLED.
Only the config bits after a full load and at the end of the session are compared (a tester
sees the config only through the fabric test of a complete config), and the status pins. A
port the fault-free netlist does not deliver (FABulous's config_UART hex mode never completes
a byte: FPGA-Research/FABulous issue 1298) is reported; its frames are still sent, with data
other than the memory holds, and must not arrive (a fault that makes that port write is seen).

Untestable (--untestable, after a run): a SAT proof per missed fault on the whole netlist with
every flip-flop and latch output free and every next state observed (a full-scan view, as
fabtest untestable does per tile). UNSAT proves that no input sequence shows the fault;
results/<fabric>/<run>/cfgtest/untestable.csv, and the report adds the coverage of the faults
not proven untestable. Faults testable only in that view (state never reached from a reset)
stay counted as missed.

Power-up: a config bit the faulty run never possibly writes (its latch enable never 1 or X)
keeps its power-up value p; when the fault-free value of that bit is 0 after one load and 1
after another, the fault is seen for either p. The loads make most bits take both values (6
routed configs: 89% on the demo).
"""
from __future__ import annotations

import csv
import hashlib
import json
import random
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import numpy as np

from fabtest.util import atomic_open, atomic_write_json, atomic_write_text

HERE = Path(__file__).resolve()
SYNC, BB_ON, BB_OFF, UART_ID = 0xFAB0FAB1, 0xFAB1, 0xFAB0, (0x00, 0xAA, 0xFF)
# no hex digits, each one bit off the first or the last of 0-9, A-F or a-f
NOT_HEX = sorted({c ^ (1 << b) for c in b"09AFaf" for b in range(8)} - set(b"0123456789ABCDEFabcdef"))
ASYNC2SYNC = "async2sync t:$_DFF_* t:$_DFFE_* t:$_DFFSR_* t:$_DFFSRE_*"


# ------------------------------------------------------------------ the netlist

def used_bits(ff) -> list[tuple[int, int, int, int]]:
    """(column X, frame, row y, frame-data bit) of every ConfigMem bit of the fabric."""
    from fabtest.model import tile_model
    cm = {}
    for t in ff.tiles:
        typ = ff.types[t]
        if typ not in cm:
            cm[typ] = ff.gen[typ].configmem if typ in ff.gen else \
                tile_model.TileType(ff.spec.type_dir(typ), typ).configmem
    return sorted({(t[0] + 1, fr, t[1], fd) for t in ff.tiles for fr, fd in cm[ff.types[t]].values()})


def _blocks(text: str, module: str, inst: str) -> str:
    """text without the instance `module [#(...)] inst (...);`."""
    m = re.search(rf"\n[ \t]*{re.escape(module)}\b[^;]*?\b{re.escape(inst)}\s*\(", text, flags=re.S)
    if not m:
        raise SystemExit(f"fabtest cfgtest: eFPGA_top.v: instance {module} {inst} not found")
    end = text.index(");", m.end())
    return text[:m.start()] + "\n" + text[end + 2:]


def gen_top(spec, bits: list) -> str:
    """cfg_top.v: eFPGA_top without the fabric and the macros, with cfg_mem."""
    p = spec.params
    rows, cols = p["rows"], p["cols"]
    fbits, frames = p["frame_bits"], p["frames"]
    v = (spec.proj / "Fabric" / "eFPGA_top.v").read_text()
    m = re.search(r"\n[ \t]*eFPGA\b[^;]*?\b(\w+)\s*\(\s*\n?\s*\.", v, flags=re.S)
    if not m:
        raise SystemExit("fabtest cfgtest: eFPGA_top.v: no eFPGA instance")
    v = _blocks(v, "eFPGA", m.group(1))
    for mi in spec.d["top"]["macros"]:
        v = _blocks(v, mi["module"], mi["inst"])
    v = v.replace("module eFPGA_top", "module cfg_top", 1)
    hm = re.search(r"module cfg_top\s*(?:#\s*\((?:[^()]|\([^()]*\))*\)\s*)?\(", v, flags=re.S)
    head, rest = v[:hm.end()], v[hm.end():]
    ports, body = rest.split(");", 1)
    keep = []
    for ln in ports.split("\n"):
        name = re.search(r"(\w+)\s*,?\s*(?://.*)?$", ln.strip())
        if re.match(r"\s*(input|output)\b", ln) and name and not re.search(rf"\b{name.group(1)}\b", body):
            continue   # a pad port of the fabric: nothing drives or reads it any more
        keep.append(ln)
    ports = "\n".join(keep).rstrip().rstrip(",") + f",\n        output  [{len(bits) - 1}:0] CM"
    inst = "cfg_mem Inst_cfg_mem (.FrameData(FrameData), .FrameStrobe(FrameSelect), .CM(CM));"
    body = body.replace("endmodule", inst + "\nendmodule", 1)
    lines = [f"module cfg_mem (input wire [{fbits * rows - 1}:0] FrameData, "
             f"input wire [{frames * cols - 1}:0] FrameStrobe,",
             f"                output reg [{len(bits) - 1}:0] CM);"]
    by: dict = {}
    for k, (x, fr, y, fd) in enumerate(bits):
        by.setdefault(frames * x + fr, []).append((k, fbits * y + fd))
    for s_, lst in sorted(by.items()):   # one latch group per frame strobe
        lines.append(f"    always @(*) if (FrameStrobe[{s_}]) begin")
        lines += [f"        CM[{k}] = FrameData[{d}];" for k, d in lst]
        lines.append("    end")
    lines += ["endmodule", ""]
    return head + ports + "\n);" + body + "\n\n" + "\n".join(lines)


def sources(spec, top: Path) -> list[Path]:
    """cfg_top.v and the Fabric/ files of the modules it reaches."""
    defs = {}
    for f in sorted((spec.proj / "Fabric").glob("*.v")):
        for mod in re.findall(r"^\s*module\s+(\w+)", f.read_text(), flags=re.M):
            defs.setdefault(mod, f)
    out, todo, seen = [top], [top], {"cfg_top", "cfg_mem"}
    while todo:
        text = re.sub(r"//.*", "", todo.pop().read_text())
        for mod in sorted(defs):
            if mod not in seen and re.search(rf"^\s*{re.escape(mod)}\b\s*(#|\w)", text, flags=re.M):
                seen.add(mod)
                if defs[mod] not in out:
                    out.append(defs[mod])
                    todo.append(defs[mod])
    return out


def stamp_hash(work: Path) -> str:
    """What the config-logic netlist is built from: spec.json, the project's RTL (ConfigFSM,
    frame registers ...), this code, the synthesis template and techmaps, the yosys version."""
    from fabtest import project, synth
    h = hashlib.sha1((work / "spec.json").read_bytes())
    h.update(project.project_hash(work / "project").encode())
    h.update(synth.yosys_version().encode())
    for f in (HERE, synth.TEMPLATE, Path(synth.__file__), HERE.parents[1] / "patterns" / "faults" / "gen_faults.py",
              *sorted(synth.SYNTH.glob("*.v"))):
        h.update(f.read_bytes())
    return h.hexdigest()


def build(spec, work: Path, force: bool = False) -> Path:
    """<work>/cfgtest: cfg_top.v, cfg_bits.json, netlist.json, faults.csv."""
    from fabtest import project, synth
    from fabtest.model.generic import GenericFabric
    out = work / "cfgtest"
    h = stamp_hash(work)
    if not force and project.stamp_ok(work, "cfgtest", h) and (out / "faults.csv").exists():
        print(f"fabtest cfgtest: {out} is up to date")
        return out
    (work / "stamps" / "cfgtest.json").unlink(missing_ok=True)   # stopped halfway: not up to date
    out.mkdir(parents=True, exist_ok=True)
    ff = GenericFabric(spec)
    bits = used_bits(ff)
    top = out / "cfg_top.v"
    top.write_text(gen_top(spec, bits))
    (out / "cfg_bits.json").write_text(json.dumps(bits))
    srcs = sources(spec, top)
    print(f"fabtest cfgtest: {len(bits)} config bits; {', '.join(p.name for p in srcs)}", flush=True)
    s = synth.TEMPLATE.read_text().replace("@TOP@", "cfg_top").replace("@SOURCES@", " ".join(map(synth.q, srcs)))
    s = s.replace("@TAGS@", "").replace("@CHECK@", "").replace("@OUT@", str(out / "netlist"))
    s = "\n".join(ASYNC2SYNC + "\n" + synth.PATCH[1] if ln.startswith(synth.PATCH[0]) else ln
                  for ln in s.split("\n"))
    (out / "cfg_top.ys").write_text(s)
    r = subprocess.run([synth.yosys(), "-q", "-l", str(out / "cfg_top.log"), "-s", str(out / "cfg_top.ys")],
                       cwd=synth.ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"fabtest cfgtest: yosys failed:\n{(out / 'cfg_top.log').read_text()[-3000:]}")
    (out / "netlist.v").unlink(missing_ok=True)
    d = json.loads((out / "netlist.json").read_text())   # the same net names and bytes every run
    synth.rename_auto(d["modules"]["cfg_top"])
    synth.canonical(d["modules"]["cfg_top"], work)
    atomic_write_json(out / "netlist.json", d)
    del d
    allf = out / "faults_all.csv"
    r = subprocess.run([sys.executable, str(HERE.parents[1] / "patterns" / "faults" / "gen_faults.py"),
                        str(out / "netlist.json"), "--out", str(allf)], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"fabtest cfgtest: gen_faults failed:\n{r.stdout[-2000:]}{r.stderr[-2000:]}")
    rows = list(csv.DictReader(allf.open()))
    # the cfg_mem latches (the cells driving CM) are the model: their faults are left out;
    # by driver, not by name (FrameData and FrameSelect nets also carry cfg_mem port names)
    m = json.loads((out / "netlist.json").read_text())["modules"]["cfg_top"]
    cm = set(m["ports"]["CM"]["bits"])
    model = {n for n, c in m["cells"].items() for pin, sig in c["connections"].items()
             if c["port_directions"][pin] == "output" and cm & set(sig)}
    keep = [x for x in rows if x["driver"].rsplit(".", 1)[0] not in model and not x["driver"].startswith("port:CM")]
    for k, x in enumerate(keep):
        x["id"] = k
    with atomic_open(out / "faults.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(keep)
    allf.unlink()
    print(f"fabtest cfgtest: {len(m['cells']) - len(model)} cells and {len(model)} cfg_mem latches, "
          f"{len(keep)} faults (of {len(rows)}; cfg_mem left out)", flush=True)
    project.stamp(work, "cfgtest", h)
    return out


# ------------------------------------------------------------------ the stimulus

def uart_params(spec) -> tuple[int, int]:
    """config_UART's ComRate (clocks per bit) and RX_TIMEOUT_VALUE (defaults: FABulous's)."""
    f = spec.proj / "Fabric" / "config_UART.v"
    t = f.read_text() if f.exists() else ""
    rate = re.search(r"ComRate\s*=\s*(?:\d+'d)?(\d+)", t)
    tmo = re.search(r"RX_TIMEOUT_VALUE\s*=\s*(?:\d+'d)?(\d+)", t)
    return int(rate.group(1)) if rate else 217, int(tmo.group(1)) if tmo else 16665


def uart_checksum(spec) -> int | None:
    """config_UART's TEST_FILE_CHECKSUM (None: not found, no LED test)."""
    f = spec.proj / "Fabric" / "config_UART.v"
    m = re.search(r"TEST_FILE_CHECKSUM\s*=\s*\d*'h([0-9A-Fa-f_]+)", f.read_text()) if f.exists() else None
    return int(m.group(1).replace("_", ""), 16) if m else None


def led_stim(spec, ins: list[str]):
    """The LED session from a reset (see the module docstring); per clock ComActive and
    ReceiveLED against the fault-free netlist."""
    from fabtest.sim.fastsim import fastsim
    want = uart_checksum(spec)
    if want is None:
        raise SystemExit("fabtest cfgtest --led: no TEST_FILE_CHECKSUM in Fabric/config_UART.v")
    rate, timeout = uart_params(spec)
    data = [0xFF ^ (1 << k) for k in range(8)] * 2   # every byte bit 0 once, twice
    data = data if sum(data) <= want else []
    left = want - sum(data)
    data += [0xFF] * (left // 0xFF) + ([left % 0xFF] if left % 0xFF else [])
    random.Random(2).shuffle(data)
    st = Stim(ins)
    st.reset()   # the blink counter counts from here
    for b in (*UART_ID, 0x01, *data):
        st.byte(b, rate)
    st.clock(timeout + 400, Rx=1)
    for b in (*UART_ID, 0x01):   # a load without data: the checksum is 0, the LED blinks
        st.byte(b, rate)
    st.clock(timeout + 400, Rx=1)
    st.clock(max(1, 3 + 2 ** 22 + 2000 - st.clocks))
    rows, _ = st.arrays()
    every = np.zeros(len(rows), dtype=np.uint8)
    every[1::2] = 1
    return fastsim.Stim("LED", ins, rows, every, ["ComActive", "ReceiveLED"], None), len(data)


def config_frames(ff, data: dict, c: int) -> tuple[dict, list[int]]:
    """(column X, frame) -> {row y: word} of config c and its frame order: what the export
    writes into its .bin (export.frames_of, the fault-simulated frame order)."""
    from fabtest import export
    from fabtest.sim import stimuli as rf
    sels, order, luts = rf.config_setup(ff, data, c)
    return export.frames_of(ff, ff.frame_words(sels, rf.lut_bits(luts))), order


def frame_stream(frames: dict, rows: int) -> list:
    """Sync, per frame the address word and the rows (rows .. 1), None: idle after a frame.
    The port tests' short loads (bitbang, UART); the parallel loads are export.load_stream."""
    w = [SYNC]
    for (x, f), col in sorted(frames.items()):
        w.append((x << 27) | (1 << f))
        w += [col.get(y, 0) for y in range(rows, 0, -1)]
        w.append(None)
    return w + [1 << 20]


class Stim:
    """Input values per clock, held in runs; back: what other ports carry meanwhile."""
    def __init__(self, ins: list[str]):
        self.ins = ins
        self.hold, self.runs, self.marks, self.clocks = [], [], [], 0
        self.state = {n: 0 for n in ins}
        self.state["Rx"] = 1
        self.back: list = []   # [generator of (values, clocks), clocks left]

    def clock(self, n: int = 1, **kw):
        self.state.update(kw)
        while n:
            for b in self.back:
                if not b[1]:
                    values, b[1] = next(b[0])
                    self.state.update(values)
            k = min([n, *(b[1] for b in self.back)])
            for b in self.back:
                b[1] -= k
            self.hold.append([self.state[i] for i in self.ins])
            self.runs.append(k)
            self.clocks += k
            n -= k

    def reset(self):
        self.clock(3, resetn=0)
        self.clock(3, resetn=1)

    def mark(self):
        self.clock(4)
        self.marks.append(2 * self.clocks - 1)

    def arrays(self) -> tuple[np.ndarray, np.ndarray]:
        """Two steps per clock (CLK 0, 1) and the marked samples."""
        rows = np.repeat(np.array(self.hold, dtype=np.uint8), 2 * np.array(self.runs), axis=0)
        rows[0::2, 0], rows[1::2, 0] = 0, 1
        sample = np.zeros(len(rows), dtype=np.uint8)
        sample[self.marks] = 1
        return rows, sample

    def data(self, w: int) -> dict:
        return {f"SelfWriteData[{k}]": (w >> k) & 1 for k in range(32)}

    def parallel(self, words: list):
        from fabtest.export import LOAD_IDLE
        for w in words:
            if w is None:
                self.clock(LOAD_IDLE, SelfWriteStrobe=0)
            else:
                self.clock(1, SelfWriteStrobe=1, **self.data(w))
        self.clock(4, SelfWriteStrobe=0, **self.data(0))

    def bitbang_word(self, d: int, ctl: int):
        for values, n in bitbang_bits(d, ctl):
            self.clock(n, **values)

    def bitbang(self, words: list):
        self.bitbang_word(0, 0)
        for w in words:
            if w is not None:
                self.bitbang_word(w, BB_ON)
        self.bitbang_word(0, BB_OFF)
        self.clock(8, s_data=0)

    def byte(self, b: int, rate: int):
        for bit in [0] + [(b >> k) & 1 for k in range(8)] + [1]:
            self.clock(rate, Rx=bit)

    def uart(self, words: list, hexmode: bool, rate: int, timeout: int, checks: bool = False):
        """checks (hex mode): each letter in turn in upper and lower case, and after each byte
        one of NOT_HEX."""
        for b in (*UART_ID, 0x81 if hexmode else 0x01):
            self.byte(b, rate)
        seen, wrong = Counter(), list(NOT_HEX) if hexmode and checks else []
        for w in words:
            if w is None:
                continue
            for k in (3, 2, 1, 0):
                b = (w >> (8 * k)) & 0xFF
                for c in f"{b:02X}" if hexmode else (b,):
                    if hexmode:
                        seen[c] += 1
                        c = ord(c.lower() if checks and seen[c] % 2 == 0 else c)
                    self.byte(c, rate)
                if wrong:
                    self.byte(wrong.pop(0), rate)
        self.clock(timeout + 200, Rx=1)


def bitbang_bits(d: int, ctl: int, H: int = 4):
    """One bitbang word as (values, clocks): data at the rising, control at the falling s_clk."""
    for i in range(31, -1, -1):
        for clk, w in ((0, d), (1, d), (1, ctl), (0, ctl)):
            yield {"s_clk": clk, "s_data": (w >> i) & 1}, H


def uart_limits(rate: int) -> tuple[int, int]:
    """The fastest and the slowest bit (clocks) that config_UART receives without an error.
    It samples bit k about half + (k + 1) * (rate + 1) clocks after the start edge and waits
    for the next start bit after the 10th sample: ten bits may not be shorter than that, and
    the last data bit may not begin after its sample. One clock of margin each."""
    half, period = rate // 2, rate + 1
    fast, slow = (half + 9 * period + 4 + 9) // 10 + 1, (half + 8 * period) // 8 - 1
    return (fast, slow) if fast < rate < slow else (rate, rate)


PORTS = (("bitbang", 4), ("uart", 2), ("uarthex", 1))   # port, frames written through it
WRONG = 8   # frames that the wrong sync words try to write


def wrong_sync(st: Stim, frames: dict, rows: int) -> int:
    """Sync words with one wrong bit and the sync word without its strobe, each with a frame."""
    keys = sorted(frames)
    frame = lambda k: frame_stream({k: frames[k]}, rows)[1:-1]   # noqa: E731
    for b in range(32):
        st.parallel([SYNC ^ (1 << b)] + frame(keys[b % len(keys)]))
    st.clock(2, SelfWriteStrobe=0, **st.data(SYNC))
    st.parallel(frame(keys[0]))
    return 33


def wrong_bitbang(st: Stim, rnd: random.Random) -> int:
    """Control words one bit off the on word while the port is off, off the off word while on."""
    n = 0
    for right in (BB_ON, BB_OFF):
        if right == BB_OFF:
            st.bitbang_word(rnd.getrandbits(32), BB_ON)
        for w in (right ^ (1 << b) for b in range(16)):
            if w not in (BB_ON, BB_OFF):
                st.bitbang_word(rnd.getrandbits(32), w)
                n += 1
    st.bitbang_word(0, BB_OFF)
    st.clock(8, s_data=0)
    return n


def wrong_uart(st: Stim, rate: int) -> int:
    """UART headers with one wrong bit in the ID or the command (the right commands: 1, 2)."""
    heads = [(*(x ^ (1 << b) if i == j else x for j, x in enumerate(UART_ID)), 0x01) for i in range(3) for b in range(8)]
    heads += [(*UART_ID, c) for c in sorted({r ^ (1 << b) for r in (1, 2) for b in range(7)} - {1, 2})]
    for h in heads:
        for b in h:
            st.byte(b, rate)
        st.clock(300, Rx=1)
    return len(heads)


def interrupted(st: Stim, frames: dict, rows: int, names: list[str], rate: int, timeout: int) -> int:
    """On each port a frame of other data, with a reset halfway through it: what follows the
    reset must be ignored (it has no sync word), so a register the reset misses writes it."""
    ks = sorted(frames)
    fr = frame_stream({ks[0]: frames[ks[0]]}, rows)
    h = 2 + rows // 2   # sync, address and half the rows
    st.parallel(fr[:h])
    st.reset()
    st.parallel(fr[h:])
    n = 1
    if "bitbang" in names:
        bb = [x for x in frame_stream({ks[1]: frames[ks[1]]}, rows) if x is not None]
        st.bitbang_word(0, 0)
        for x in bb[:3]:
            st.bitbang_word(x, BB_ON)
        steps = list(bitbang_bits(bb[3], BB_ON))   # the fourth word: reset after half of it
        for values, k in steps[:len(steps) // 2]:
            st.clock(k, **values)
        st.reset()
        for values, k in steps[len(steps) // 2:]:
            st.clock(k, **values)
        for x in bb[4:]:
            st.bitbang_word(x, BB_ON)
        st.bitbang_word(0, BB_OFF)
        st.clock(8, s_data=0, s_clk=0)
        n += 1
    if "uart" in names:
        uw = [x for x in frame_stream({ks[2]: frames[ks[2]]}, rows) if x is not None]
        by = [(x >> s) & 0xFF for x in uw for s in (24, 16, 8, 0)]
        for b in (*UART_ID, 0x01, *by[:10]):
            st.byte(b, rate)
        for b in ([0] + [(by[10] >> k) & 1 for k in range(8)])[:5]:   # reset inside a byte
            st.clock(rate, Rx=b)
        st.reset()
        st.clock(rate * 5, Rx=1)
        for b in by[11:]:
            st.byte(b, rate)
        st.clock(timeout + 200, Rx=1)
        n += 1
    return n


def port_frames(bits: list, ports, frames: dict, digits=()) -> dict:
    """Port -> frames it writes: from different columns, each the frame that adds the most
    data bits with a value (0, 1) the port's frames had not yet, seen in a used config bit;
    then the one with the most used bits (a frame without any would show nothing).
    digits: ports that take the frame with the most hex digits first (letters count twice,
    for both cases), seen in used config bits or sent in the sync word."""
    n, values, nibbles = Counter(), {}, {}
    for x, f, y, d in bits:
        n[x, f] += 1
        values.setdefault((x, f), set()).add((d, frames[x, f].get(y, 0) >> d & 1))
        nibbles.setdefault((x, f), Counter())[y, d // 4] += 1

    def shown(k) -> int:
        c = Counter(f"{SYNC:08X}")
        c.update(f"{frames[k].get(y, 0) >> 4 * q & 15:X}" for (y, q), m in nibbles[k].items() if m == 4)
        return sum(min(m, 2 if q in "ABCDEF" else 1) for q, m in c.items())
    left = sorted(n, key=lambda k: (-n[k], k))
    out, cols = {}, set()
    for name, m in ports:
        out[name], got = [], set()
        for _ in range(min(m, len(left))):
            if all(k[0] in cols for k in left):
                cols = set()
            k = max(left, key=lambda k: (shown(k) if name in digits else 0, k[0] not in cols, len(values[k] - got)))
            left.remove(k)
            cols.add(k[0])
            got |= values[k]
            out[name].append(k)
        out[name].sort()
    return out


def plan(data: dict, kept: list[int], n_fill: int = 4) -> dict:
    """Fill configs and the final config: the first kept config is the final one (the port
    test runs its fabric vectors), the next n_fill fill."""
    if not kept:
        raise SystemExit("fabtest cfgtest: no config to load")
    return {"final": kept[0], "fill": kept[1:1 + n_fill]}


def stimuli(spec, ff, data: dict, pl: dict, bits: list, ports=PORTS, unused=(), checks: bool = True):
    """[LOAD, PORT, PINS] stimuli, the sequence (name, count) and the port frames. PORT and
    PINS are the same session: the config bits at its end, the status pins at every clock
    (as the exported vectors compare them).
    unused: ports the netlist does not deliver: their frames are still sent, with other
    data, and must not arrive (a fault that makes them write is seen). checks: with the wrong
    inputs and the busy ports (else the loads only: which ports are delivered)."""
    from fabtest import export
    from fabtest.sim.fastsim import fastsim
    ins = ["CLK", "resetn", "SelfWriteStrobe"] + [f"SelfWriteData[{k}]" for k in range(32)] + ["Rx", "s_clk", "s_data"]
    rows_n = spec.params["rows"] - 2
    rate, timeout = uart_params(spec)
    rnd = random.Random(1)
    pos = {b: k for k, b in enumerate(map(tuple, bits))}
    cm: dict = {}
    seq = []
    cm_outs = [f"CM[{k}]" for k in range(len(bits))]

    def written(frames):
        for (x, f), col in frames.items():
            for y, w in col.items():
                for d in range(32):
                    k = pos.get((x, f, y, d))
                    if k is not None:
                        cm[k] = (w >> d) & 1

    def snap() -> str:
        return "".join(str(cm[k]) if k in cm else "x" for k in range(len(bits)))

    st, expected = Stim(ins), []
    for c in (*pl["fill"], pl["final"]):   # as the tester loads a config: reset, the .bin words
        fr, order = config_frames(ff, data, c)
        st.reset()
        st.parallel(export.load_stream(ff, spec, fr, order))
        written(fr)
        st.mark()
        expected.append(snap())
        seq.append((f"load FF{c:02d}", f"{len(fr)} frames"))
    fin, fin_order = fr, order
    load = fastsim.Stim("LOAD", ins, *st.arrays(), cm_outs, expected)

    st = Stim(ins)
    allp = list(ports) + [p for p in PORTS if p[0] in unused]
    names = [p[0] for p in ports]
    pf = port_frames(bits, [*sorted(allp, key=lambda p: [q[0] for q in PORTS].index(p[0])), ("wrong", WRONG)], fin,
                     {"uarthex"} & set(names))
    inverted = lambda ks: {k: {y: ~w & 0xFFFFFFFF for y, w in fin[k].items()} for k in ks}   # noqa: E731
    pre = {**fin, **inverted(k for p, _ in ports for k in pf[p])}
    st.reset()
    st.parallel(export.load_stream(ff, spec, pre, fin_order))
    written(pre)
    seq.append((f"final FF{pl['final']:02d}, port frames inverted", f"{len(pre)} frames"))
    if checks:
        seq.append(("wrong sync words", f"{wrong_sync(st, inverted(pf['wrong']), rows_n)} words"))
        if "bitbang" in names:
            seq.append(("wrong bitbang control words", f"{wrong_bitbang(st, rnd)} words"))
        if "uart" in names:
            seq.append(("wrong UART headers", f"{wrong_uart(st, rate)} headers"))

    def parallel_busy(every: int):   # the port of the lowest priority: any data, any strobe
        while True:
            yield {**st.data(rnd.getrandbits(32)), "SelfWriteStrobe": rnd.getrandbits(1)}, every

    def bitbang_busy():   # words that would write, if the UART had not the priority
        while True:
            yield from bitbang_bits(rnd.getrandbits(32), rnd.getrandbits(16) << 16 | BB_ON)

    def send(name: str, fr: dict):
        if name == "bitbang":
            st.back = [[parallel_busy(16), 0]] if checks else []
            st.bitbang(frame_stream(fr, rows_n))
        elif name == "uarthex":
            st.uart(frame_stream(fr, rows_n), True, rate, timeout, checks and name in names)
        else:
            for k, r in zip(sorted(fr), uart_limits(rate) if checks else (rate, rate)):
                over = checks and "bitbang" in names and k == min(fr)
                if over:
                    st.bitbang_word(rnd.getrandbits(32), BB_ON)
                st.back = [[parallel_busy(256), 0]] * checks + [[bitbang_busy(), 0]] * over
                st.uart(frame_stream({k: fr[k]}, rows_n), False, r, timeout)
                st.back = []
                if over:
                    st.clock(8, s_clk=0, s_data=0)
                    st.bitbang_word(0, BB_OFF)
        st.back = []
        st.clock(4, SelfWriteStrobe=0, **st.data(0))

    for name in names:
        fr = {k: fin[k] for k in pf[name]}
        send(name, fr)
        written(fr)
        seq.append((name, f"{len(fr)} frames"))
    if checks:
        n = interrupted(st, inverted(pf["wrong"][:3]), rows_n, names, rate, timeout)
        seq.append(("interrupted transfers", f"{n} ports"))
    for name in unused:   # sent with inverted data; the memory keeps the final config
        fr = inverted(pf[name])
        send(name, fr)
        seq.append((f"{name} (not delivered: must not arrive)", f"{len(fr)} frames"))
    st.mark()
    rows, sample = st.arrays()
    port = fastsim.Stim("PORT", ins, rows, sample, cm_outs, [snap()])
    every = np.zeros(len(rows), dtype=np.uint8)
    every[1::2] = 1
    return [load, port, fastsim.Stim("PINS", ins, rows, every, ["ComActive", "ReceiveLED"], None)], seq, pf


def delivered(spec, ff, data: dict, pl: dict, bits: list, nl):
    """The stimuli with the ports the fault-free netlist delivers (one left out at a time,
    the last first); (stims, seq, port frames, ports, left out)."""
    from fabtest.sim.fastsim import fastsim
    good = lambda st: fastsim.fault_free(nl, [st], 1)[st.name] is None   # noqa: E731
    ports, left = list(PORTS), []
    ok = lambda p: good(stimuli(spec, ff, data, pl, bits, p, checks=False)[0][1])   # noqa: E731
    while not ok(ports):
        if not ports:
            raise SystemExit("fabtest cfgtest: the fault-free load differs from the intended config bits")
        drop = next((i for i in range(len(ports) - 1, -1, -1) if ok(ports[:i] + ports[i + 1:])), len(ports) - 1)
        left.append(ports[drop][0])
        ports = ports[:drop] + ports[drop + 1:]
    for unused in (left, []):   # without them: an unused port that writes after all
        stims, seq, pf = stimuli(spec, ff, data, pl, bits, ports, unused)
        if good(stims[1]):
            break
    else:
        raise SystemExit("fabtest cfgtest: a wrong input or a busy port changes the config of the fault-free netlist")
    if not good(stims[0]):
        raise SystemExit("fabtest cfgtest: the fault-free load differs from the intended config bits")
    return stims, seq, pf, ports, left


def powerup_detected(nl, netlist: Path, load, faults: list[dict], jobs: int = 4) -> set[str]:
    """Fault ids (of the X-only faults given) detected for every power-up value: some config
    bit the faulty run never possibly writes (its latch enable never 1 or X) has the
    fault-free value 0 at one CM sample and 1 at another. A latch whose enable was X may
    have been written: it does not count (REVIEW 1.3)."""
    from concurrent.futures import ThreadPoolExecutor
    from fabtest.sim.fastsim import powerup as pu_mod
    exp = load.expected
    ncm = len(exp[0])
    toggles = {k for k in range(ncm) if {e[k] for e in exp} >= {"0", "1"}}
    cm_net = {nl.port_bits[f"CM[{k}]"]: k for k in toggles}
    pu = pu_mod.PowerUp(nl, [load], netlist, limit_factor=200)
    store_cm = {s: cm_net[int(n)] for s, n in enumerate(nl.st_net) if int(n) in cm_net}
    idx = np.array(sorted(store_cm), dtype=np.int64)
    hit = set()

    def one(part):
        res, *_, pw = pu.run("LOAD", [(nl.net_bit[f["net"]], int(f["polarity"]), {}) for f in part])
        got = []
        for j, f in enumerate(part):
            lane = j + 1
            if res[lane] & 4:
                continue   # oscillates: no verdict
            p_ = pu.lane_bit(pw, lane)
            if len(idx) and (p_[idx] == 0).any():
                got.append(f["id"])
        return got
    parts = [faults[b:b + pu_mod.LANES] for b in range(0, len(faults), pu_mod.LANES)]
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        for g in ex.map(one, parts):
            hit.update(g)
    return hit


# ------------------------------------------------------------------ the run

def inputs_key(work: Path, run_dir: Path, configs, led: bool = False) -> str:
    """What a cfgtest run is made from: the netlist build, the run's configs, the choice, the
    code of the simulator, the stimuli and the frame order."""
    from fabtest import export
    from fabtest.sim import stimuli
    from fabtest.sim.fastsim import fastsim, powerup
    h = hashlib.sha1(stamp_hash(work).encode())
    h.update(f"{fastsim.kernel_key()}:{stimuli.code_key()}".encode())
    for m in (__file__, powerup.__file__, export.__file__):
        h.update(Path(m).read_bytes())
    for f in (run_dir / "configs.json", run_dir / "faultsim" / "configs.json"):
        h.update(f.read_bytes() if f.exists() else b"-")
    h.update(json.dumps(configs).encode())
    if led:
        h.update(b"led")
    return h.hexdigest()


def up_to_date(work: Path, run_dir: Path, configs=None, led: bool = False) -> bool:
    f = run_dir / "cfgtest" / "inputs.json"
    return f.exists() and (run_dir / "cfgtest" / "report.txt").exists() and \
        json.loads(f.read_text()).get("key") == inputs_key(work, run_dir, configs, led)

def _depths(srcs: list[Path]) -> dict:
    """Module file stem -> depth below cfg_top (instances found in the sources)."""
    mods = {}
    for f in srcs:
        for m in re.findall(r"^\s*module\s+(\w+)", f.read_text(), flags=re.M):
            mods[m] = f
    depth = {"cfg_top": 0}
    todo = ["cfg_top"]
    while todo:
        m = todo.pop(0)
        text = mods[m].read_text() if m in mods else ""
        body = text[text.find(f"module {m}"):]
        for c in mods:
            if c not in depth and re.search(rf"^\s*{re.escape(c)}\b\s*(#|\w)", body, flags=re.M):
                depth[c] = depth[m] + 1
                todo.append(c)
    return {mods[m].stem if m != "cfg_mem" else "cfg_mem": d for m, d in depth.items() if m in mods}


def part_map(netlist: Path, srcs: list[Path]) -> dict:
    """cell name -> RTL module it comes from: the deepest source module in its src
    attribute; cells only the techmaps name (decomposed muxes) take the module of the
    cells they connect to."""
    depth = _depths(srcs)
    m = json.loads(netlist.read_text())["modules"]["cfg_top"]
    part, drv, sinks = {}, {}, {}
    for name, c in m["cells"].items():
        files = {Path(re.sub(r":[\d.\-]+$", "", x)).stem for x in c.get("attributes", {}).get("src", "").split("|") if x}
        known = [f for f in files if f in depth]
        if known:
            part[name] = max(known, key=lambda f: depth[f])
        for pin, sig in c["connections"].items():
            for b in sig:
                if isinstance(b, int):
                    if c["port_directions"][pin] == "output":
                        drv[b] = name
                    else:
                        sinks.setdefault(b, []).append(name)
    nbr: dict = {}
    for b, d in drv.items():
        for s_ in sinks.get(b, ()):
            nbr.setdefault(d, []).append(s_)
            nbr.setdefault(s_, []).append(d)
    left = [n for n in m["cells"] if n not in part]
    while left:
        got = {n: next((part[x] for x in nbr.get(n, ()) if x in part), None) for n in left}
        got = {n: p for n, p in got.items() if p}
        if not got:
            break
        part.update(got)
        left = [n for n in left if n not in part]
    return part


def untestable(spec, work: Path, run_dir: Path) -> str:
    """SAT proof of the faults a run misses (see the module docstring); appends its lines to
    report.txt and returns them."""
    from fabtest.sim import untestable as ut
    from fabtest.sim.fastsim import fastsim
    out = run_dir / "cfgtest"
    if not (out / "matrix.csv").exists():
        raise SystemExit("fabtest cfgtest --untestable: no results (run fabtest cfgtest first)")
    d = work / "cfgtest"
    t0 = time.time()
    nl = fastsim.Netlist("cfgtest", d / "netlist.json")
    ck = ut.Checker(nl)
    ck.inst = np.zeros(len(nl.cell_names), dtype=np.int32)   # one window: the whole netlist
    ck.cells_of = [np.arange(len(nl.cell_names))]
    net = {r["id"]: r["net"] for r in csv.DictReader((d / "faults.csv").open())}
    rows = list(csv.DictReader((out / "matrix.csv").open()))
    res, n_det = [], 0
    for r in rows:
        if r["best"] == "D":
            n_det += 1
            continue
        res.append((r, ck.check(nl.net_bit[net[r["id"]]], int(r["polarity"])), ck.why))
    with atomic_open(out / "untestable.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "path", "polarity", "part", "sat", "why"])
        for r, s, why in res:
            w.writerow([r["id"], r["path"], r["polarity"], r["part"], s, why])
    c = Counter(s for _, s, _ in res)
    n = len(rows)
    L = [f"  untestable (SAT, every flip-flop free): {len(res)} missed faults: {c['U']} untestable, "
         f"{c['T']} testable in that view, {c['C']} not decided ({time.time() - t0:.0f} s)",
         f"  coverage of the faults not proven untestable: {100 * n_det / (n - c['U']):.1f}% "
         f"({n_det} of {n - c['U']})"]
    rep = (out / "report.txt").read_text().splitlines()
    rep = [x for x in rep if not x.startswith(("  untestable (SAT", "  coverage of the faults not proven"))]
    atomic_write_text(out / "report.txt", "\n".join(rep + L) + "\n")
    return "\n".join(L) + "\n"


def kept_configs(spec, work: Path, run_dir: Path) -> list[int]:
    from fabtest import pipeline
    data = json.loads((run_dir / "configs.json").read_text())
    f = run_dir / "faultsim" / "configs.json"
    why = pipeline.outdated(spec, work, run_dir, f.parent) if f.exists() else None
    if why:
        raise SystemExit(f"fabtest cfgtest: the run's fault simulation is of {why}: run fabtest sim again, or name the "
                         "configs (--only)")
    kept = json.loads(f.read_text())["kept"] if f.exists() else [f"FF{c:02d}" for c in range(len(data["configs"]))]
    return [int(n[2:]) for n in kept]


def setup(spec, work: Path, run_dir: Path, configs: list[int] | None = None):
    """Netlist, plan and the delivered stimuli of a run: (dir, bits, nl, plan, stims, seq,
    port frames, ports, left out). configs: final first, then the fill configs (default:
    the first five kept)."""
    from fabtest.model.generic import GenericFabric
    from fabtest.sim.fastsim import fastsim
    d = build(spec, work)
    bits = json.loads((d / "cfg_bits.json").read_text())
    data = json.loads((run_dir / "configs.json").read_text())
    pl = plan(data, configs if configs else kept_configs(spec, work, run_dir))
    ff = GenericFabric(spec)
    nl = fastsim.Netlist("cfgtest", d / "netlist.json")
    stims, seq, pf, ports, left = delivered(spec, ff, data, pl, bits, nl)
    return d, bits, nl, pl, stims, seq, pf, ports, left


def run(spec, work: Path, run_dir: Path, configs: list[int] | None = None, jobs: int = 4,
        led: bool = False) -> str:
    from fabtest.sim.fastsim import fastsim
    t0 = time.time()
    key = inputs_key(work, run_dir, configs, led)
    d, bits, nl, pl, stims, seq, pf, ports, left = setup(spec, work, run_dir, configs)
    if led:
        st, n = led_stim(spec, stims[0].in_names)
        pins = fastsim.outputs(nl, st)
        if not ({p[1] for p in pins} >= {"0", "1"}):
            raise SystemExit("fabtest cfgtest --led: ReceiveLED of the fault-free netlist does not turn on and off")
        stims.append(st)
        seq.append(("LED: checksum load, load without data, blink", f"{n} bytes, {len(st.rows) // 2} clocks"))
    steps = sum(st.rows.shape[0] for st in stims[:2])
    print(f"fabtest cfgtest: final FF{pl['final']:02d}, fill {', '.join(f'FF{c:02d}' for c in pl['fill'])}; "
          f"{steps} steps; fault-free load = the intended config bits"
          + (f" (left out, not delivered by the netlist: {', '.join(left)})" if left else ""), flush=True)
    fl = list(csv.DictReader((d / "faults.csv").open()))
    names, stat, todo = [st.name for st in stims], [{} for _ in fl], list(range(len(fl)))
    for st in (stims[0], stims[2], stims[1], *stims[3:]):   # a fault stops at its first detection
        # the step limit of the fault-free check and the power-up runs (REVIEW K9)
        _, got = fastsim.run_faults("cfgtest", [st], [fl[i] for i in todo], jobs, nl=nl, quiet=True, limit_factor=200)
        for i, g in zip(todo, got):
            stat[i].update(g)
        print(f"fabtest cfgtest: {st.name}: {sum(stat[i][st.name] == 'D' for i in todo)} of {len(todo)} faults "
              f"detected ({time.time() - t0:.0f} s)", flush=True)
        todo = [i for i in todo if stat[i][st.name] != "D"]

    def any_(s):
        v = set(s.values())
        return "D" if "D" in v else "P" if "P" in v else "T" if "T" in v else "U"
    xo = [f for f, s in zip(fl, stat) if any_(s) == "P" and s["LOAD"] == "P"]
    t1 = time.time()
    pu = powerup_detected(nl, d / "netlist.json", stims[0], xo, jobs) if xo else set()
    print(f"fabtest cfgtest: power-up check of {len(xo)} X-only faults: {len(pu)} detected for every "
          f"power-up value ({time.time() - t1:.0f} s)", flush=True)
    out = run_dir / "cfgtest"
    out.mkdir(parents=True, exist_ok=True)
    # inputs.json marks finished results (up_to_date): it goes first and is written last
    (out / "inputs.json").unlink(missing_ok=True)
    parts = part_map(d / "netlist.json", sources(spec, d / "cfg_top.v"))
    tot, det, best, pos = Counter(), Counter(), Counter(), Counter()
    with atomic_open(out / "matrix.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "path", "polarity", "part", *names, "powerup", "any", "best"])
        for f, s in zip(fl, stat):
            a = any_(s)
            b = "D" if a == "D" or f["id"] in pu else a
            cell = f["driver"].rsplit(".", 1)[0]
            p = "ports" if f["driver"].startswith("port:") else parts.get(cell, "?")
            w.writerow([f["id"], f["path"], f["polarity"], p, *[s.get(c, "-") for c in names],
                        "D" if f["id"] in pu else "-", a, b])
            for k in (p, "all"):
                tot[k] += 1
                det[k] += a == "D"
                best[k] += b == "D"
                pos[k] += b == "P"
    L = [f"fabtest cfgtest: all {len(fl)} faults of the configuration logic, {time.time() - t0:.0f} s",
         "  sequence: " + "; ".join(f"{n} ({k})" for n, k in seq)]
    if left:
        L.append(f"  left out, not delivered by the fault-free netlist: {', '.join(left)}")
    L.append(f"  {'part':20s} {'faults':>7s}  strict  +power-up  X only left")
    for k in sorted(tot, key=lambda k: (k != "all", -tot[k])):
        L.append(f"  {k:20s} {tot[k]:7d}  {100 * det[k] / tot[k]:5.1f}%  {100 * best[k] / tot[k]:6.1f}%  "
                 f"{100 * pos[k] / tot[k]:6.1f}%")
    text = "\n".join(L) + "\n"
    atomic_write_text(out / "report.txt", text)
    atomic_write_json(out / "inputs.json", {"key": key, "final": pl["final"], "fill": pl["fill"],
                                            "sequence": seq, "ports": [p for p, _ in ports],
                                            "not_delivered": left})
    return text
