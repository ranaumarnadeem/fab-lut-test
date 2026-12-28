"""STIL (IEEE 1450) test program from an export (fabtest stil).

results/<fabric>/<run>/export/stil/
  fabtest.stil     every exported config as a pattern (reset, the bitstream load as vectors,
                   then its fabric vectors), then the port test and the LED session when the
                   export has them (export --port-test [--led]); the order of plan.csv
  check.txt        the round trip: fabtest.stil read back, cycle by cycle equal to the export
  tb/              with --replay: a testbench that applies the cycles of chosen patterns,
                   read back from fabtest.stil, to the fabric RTL; one simulation per pattern
                   (the export's testbenches also start each config from power-up: frames
                   written over a live config pass through combinational loops, which a
                   zero-delay simulation does not settle)

One tester cycle per CLK period: inputs change at the falling CLK edge (t = 0), CLK rises at
the half period, outputs are strobed before the next falling edge, as the export's
testbenches do. A repeated cycle is a Loop; a V lists only the signal groups that change
(STIL keeps the last value of the others). Configs that test through shared pins (route --opt
pindir=1) have one InOut signal per chip pad, with a pull-down: 0 1 drive, L H let go and compare,
Z let go.

Bursts (the export of --model transition) have timing tables of their own. T, the time between the pulses
of a burst, is a variable of the Spec block: the clock period the chip has to reach.
  launch    a slow cycle; the inputs change at its start, CLK rises T / 2 before its end
  fast      a cycle of T, CLK rises in the middle: the pulses between the first and the last
  capture   a slow cycle, CLK rises T / 2 after its start; the outputs are strobed near its end
Every pulse is T / 2 long, and check.txt says whether those of the file read back are T apart.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from fabtest.export import BURST_T_NS, LET_GO, PORT_INS, PORT_OUTS, export_dir
from fabtest.util import atomic_write_text

PERIOD_NS = 1000
TABLES = ("wft", "launch", "fast", "capture")   # wft: the slow cycle of everything but bursts
RESET_CLOCKS, AFTER_RESET, AFTER_LOAD = 10, 20, 10   # as fabtest_tb.v
CFG_IDLE = {"resetn": "1", "SelfWriteStrobe": "0", "Rx": "1", "s_clk": "0", "s_data": "0"}


def read_vec(path: Path):
    """INPUTS, OUTPUTS and [(inputs, outputs, clocks, pulses)] of a .vec (R n: n more clocks; B n: a burst
    of n pulses, else 1). With one column per chip pad (PADS): the pads, None, [(pads, "", ..)]."""
    ins, outs, rows = [], [], []
    for ln in path.read_text().splitlines():
        if ln.startswith("INPUTS "):
            ins = ln.split()[1:]
        elif ln.startswith("OUTPUTS "):
            outs = ln.split()[1:]
        elif ln.startswith("PADS "):
            ins, outs = ln.split()[1:], None
        elif ln.startswith("V "):
            _, i, *o = ln.split()
            rows.append([i, "".join(o), 1, 1])
        elif ln.startswith("B "):
            _, n, i, *o = ln.split()
            rows.append([i, "".join(o), 1, int(n)])
        elif ln.startswith("R "):
            rows[-1][2] += int(ln.split()[1])
    return ins, outs, rows


LHX_GO = str.maketrans("LHX", "ZZZ")   # the same input, whatever is compared


def lhx(o: str) -> str:
    return o.replace("0", "L").replace("1", "H").replace("x", "X")


class Program:
    """The cycles of a test program, grouped as STIL signal groups: cfg (the configuration
    port inputs), pin (the fabric pad inputs), pout (the fabric pad outputs), cout (ComActive,
    ReceiveLED); per pattern [(values per group, clocks)], with the cycle's timing table in "w". pad_outs
    None: pad_ins are the chip's pads, in one group (pad) in place of pin and pout."""
    def __init__(self, cfg_ins, pad_ins, pad_outs, cfg_outs):
        self.idle = {"pin": "0" * len(pad_ins), "pout": "X" * len(pad_outs)} if pad_outs is not None else \
            {"pad": "Z" * len(pad_ins)}
        self.groups = {"cfg": cfg_ins, **({"pin": pad_ins, "pout": pad_outs} if pad_outs is not None else
                                          {"pad": pad_ins}), "cout": cfg_outs}
        self.patterns: list[tuple[str, list]] = []
        self.state = {"w": "wft", "cfg": "".join(CFG_IDLE.get(n, "0") for n in cfg_ins), **self.idle,
                      "cout": "X" * len(cfg_outs)}

    def cfg(self, **kw) -> str:
        """The cfg group with the given pins changed (SelfWriteData=word sets all 32 bits)."""
        v = list(self.state["cfg"])
        names = self.groups["cfg"]
        for n, x in kw.items():
            if n == "SelfWriteData":
                for k in range(32):
                    v[names.index(f"SelfWriteData[{k}]")] = str((x >> k) & 1)
            else:
                v[names.index(n)] = str(x)
        return "".join(v)

    def add(self, cycles: list, n: int = 1, **groups):
        self.state = {**self.state, **groups}
        if n == 0:
            return   # only the state: the next cycle starts from it
        if cycles and cycles[-1][0] == self.state:
            cycles[-1][1] += n
        else:
            cycles.append([dict(self.state), n])

    def config(self, name: str, words: list[int], load: dict, vec: Path):
        c: list = []
        # every config from the testbench's start values: pads 0, config inputs idle (the
        # fault simulation's assumption: the pads do not matter during the load)
        self.state["cfg"] = "".join(CFG_IDLE.get(n, "0") for n in self.groups["cfg"])
        self.add(c, RESET_CLOCKS, cfg=self.cfg(resetn=0), cout="X" * len(self.groups["cout"]), **self.idle)
        self.add(c, AFTER_RESET, cfg=self.cfg(resetn=1))
        hdr, frame, idle = load["header_words"], load["words_per_frame"], load["idle_clocks_after_frame"]
        for w, x in enumerate(words):
            self.add(c, 1, cfg=self.cfg(SelfWriteData=x, SelfWriteStrobe=1))
            if w >= hdr and (w - hdr) % frame == frame - 1:
                self.add(c, idle, cfg=self.cfg(SelfWriteStrobe=0))
        self.add(c, AFTER_LOAD, cfg=self.cfg(SelfWriteStrobe=0))
        self.vectors(c, vec)
        self.patterns.append((name, c))

    def vectors(self, c: list, vec: Path):
        ins, outs, rows = read_vec(vec)
        if "pad" in self.groups:
            assert ins == self.groups["pad"] and outs is None, vec
            for i, _, n, pulses in rows:
                self.vector(c, n, pulses, {"pad": i}, {"pad": i.translate(LET_GO)})
            self.add(c, 0, **self.idle)
            return
        assert ins == self.groups["pin"] and outs == self.groups["pout"], vec
        for i, o, n, pulses in rows:
            self.vector(c, n, pulses, {"pin": i, "pout": lhx(o)}, {"pin": i, "pout": "X" * len(o)})
        self.add(c, 0, pout="X" * len(self.groups["pout"]))

    def vector(self, c: list, clocks: int, pulses: int, st: dict, held: dict):
        """One line of a .vec: st, or a burst: held (st with nothing compared) up to the last pulse."""
        if pulses == 1:
            self.add(c, clocks, **st)
            return
        self.add(c, 1, w="launch", **held)
        self.add(c, pulses - 2, w="fast")
        self.add(c, 1, w="capture", **st)
        self.add(c, 0, w="wft")

    def port_session(self, name: str, vec: Path, then: Path | None):
        ins, outs, rows = read_vec(vec)
        assert ins == self.groups["cfg"] and outs == self.groups["cout"], vec
        c: list = []
        if "pad" in self.groups:
            self.state.update(self.idle)   # the tester drives no pad during the session
        for i, o, n, _ in rows:
            self.add(c, n, cfg=i, cout=lhx(o))
        self.add(c, AFTER_LOAD, cfg=self.cfg(SelfWriteStrobe=0), cout="X" * len(self.groups["cout"]))
        if then is not None:   # the final config's fabric vectors, without another load
            self.vectors(c, then)
        self.patterns.append((name, c))


def build(export: Path) -> Program:
    m = json.loads((export / "manifest.json").read_text())
    pins = m["pins"]
    p = Program(PORT_INS, pins.get("pads") or pins["inputs"], None if "pads" in pins else pins["outputs"], PORT_OUTS)
    order = [r.split(",")[1] for r in (export / "plan.csv").read_text().splitlines()[1:]] \
        if (export / "plan.csv").exists() else []
    names = [n for n in order if n in m["configs"]] + sorted(n for n in m["configs"] if n not in order)
    for n in names:
        b = (export / m["configs"][n]["bin"]).read_bytes()
        p.config(n, [int.from_bytes(b[i:i + 4], "big") for i in range(0, len(b), 4)], m["load"],
                 export / m["configs"][n]["vec"])
    pt = m.get("port_test")
    if pt:
        p.port_session("ports", export / pt["vec"], export / m["configs"][pt["final_config"]]["vec"])
        if pt.get("led"):
            p.port_session("led", export / pt["led"]["vec"], None)
    return p


def q(n: str) -> str:
    return f'"{n}"'


def _table(p: Program, name: str, period: str, rise: str, fall: str, wave: dict) -> list[str]:
    return [f'    WaveformTable "{name}" {{', f"        Period '{period}';", "        Waveforms {",
            f"            \"CLK\" {{ P {{ '0ns' D; '{rise}' U;{fall} }} }}",
            *(f'            "{g}" {{ {wave[g]} }}' for g in p.groups), "        }", "    }"]


def write(p: Program, path: Path, title: str, t_ns: float = BURST_T_NS) -> None:
    """t_ns: the value of T, for a program with bursts."""
    L = ["STIL 1.0;", "", "Header {", f"    Title {q(title)};",
         '    Source "fabtest stil: from the export (bitstreams, vectors, ports)";', "}", "", "Signals {",
         '    "CLK" In;']
    kind = {"cfg": "In;", "pin": "In;", "pad": "InOut { Termination TerminateLow; }", "pout": "Out;", "cout": "Out;"}
    for g in p.groups:
        L += [f"    {q(n)} {kind[g]}" for n in p.groups[g]]
    L += ["}", "", "SignalGroups {"]
    for g in p.groups:
        L.append(f"    {q(g)} = '" + " + ".join(q(n) for n in p.groups[g]) + "';")
    h, s = PERIOD_NS // 2, PERIOD_NS * 95 // 100
    wave = {"cfg": "01 { '0ns' D/U; }", "pin": "01 { '0ns' D/U; }",
            "pad": f"01Z {{ '0ns' D/U/Z; }} LH {{ '0ns' Z; '{s}ns' L/H; }}",
            "pout": f"LHX {{ '0ns' X; '{s}ns' L/H/X; }}", "cout": f"LHX {{ '0ns' X; '{s}ns' L/H/X; }}"}
    bursts = any(st["w"] != "wft" for _, c in p.patterns for st, _ in c)
    if bursts:
        L += ["}", "", 'Spec "speed" {', "    // T: the time between the CLK pulses of a burst, the clock period the chip has to reach",
              f"    Category \"burst\" {{ T = '{t_ns:g}ns'; }}"]
    L += ["}", "", "Timing {", *_table(p, "wft", f"{PERIOD_NS}ns", f"{h}ns", "", wave)]
    if bursts:   # no strobe before the last pulse
        still = {**wave, "pad": "01Z { '0ns' D/U/Z; }", "pout": "X { '0ns' X; }", "cout": "X { '0ns' X; }"}
        L += [*_table(p, "launch", f"{PERIOD_NS}ns", f"{PERIOD_NS}ns-T/2", "", still), *_table(p, "fast", "T", "T/2", "", still),
              *_table(p, "capture", f"{PERIOD_NS}ns", "T/2", " 'T' D;", wave)]
    L += ["}", "", 'PatternBurst "fabtest" {', "    PatList {"]
    L += [f"        {q(n)};" for n, _ in p.patterns]
    L += ["    }", "}", "", "PatternExec { " + ('Category "burst"; ' if bursts else "") + 'PatternBurst "fabtest"; }', ""]
    with path.open("w") as fh:
        fh.write("\n".join(L) + "\n")
        for name, cycles in p.patterns:
            fh.write(f'Pattern {q(name)} {{\n    W "wft";\n')
            last, w = None, "wft"
            for st, n in cycles:
                if st["w"] != w:   # every value again in the new table
                    last, w = None, st["w"]
                    fh.write(f"    W {q(w)};\n")
                ch = [g for g in p.groups if last is None or st[g] != last[g]]
                body = "V { " + ('"CLK" = P; ' if last is None else "") + " ".join(f"{q(g)} = {st[g]};" for g in ch) + " }"
                fh.write(f"    Loop {n} {{ {body} }}\n" if n > 1 else f"    {body}\n")
                last = st
            fh.write("}\n")


def read(path: Path) -> dict:
    """fabtest.stil read back: {pattern: [(values per group and the table "w", clocks)]} (the subset
    written)."""
    text = path.read_text()
    groups = {g: [s.strip('" ') for s in body.split("+")]
              for g, body in re.findall(r'"(\w+)" = \'([^\']*)\';', text)}
    out = {}
    for name, body in re.findall(r'Pattern "([^"]+)" \{\n(.*?)\n\}', text, flags=re.S):
        cur, cyc = {}, []
        for ln in body.splitlines():
            if t := re.match(r'\s*W "(\w+)";', ln):
                cur["w"] = t.group(1)
                continue
            m = re.match(r"\s*(?:Loop (\d+) \{ )?V \{ (.*?) \}", ln)
            if not m:
                continue
            for g, v in re.findall(r'"(\w+)" = (\w+);', m.group(2)):
                if g != "CLK":
                    assert len(v) == len(groups[g]), (name, g)
                    cur[g] = v
            cyc.append((dict(cur), int(m.group(1) or 1)))
        out[name] = cyc
    return out


def clock(path: Path) -> dict:
    """{table: (period, CLK rises, CLK falls)} in ns of the file's timing tables; without a fall in the
    table CLK falls when the next cycle starts."""
    text = path.read_text().split("PatternBurst", 1)[0]
    t = re.search(r"\bT = '([\d.]+)ns';", text)

    def ns(e: str) -> float:
        v = 0.0
        for sign, num, div in re.findall(r"([+-]?)(?:([\d.]+)ns|T(?:/(\d+))?)", e):
            x = float(num) if num else float(t.group(1)) / int(div or 1)
            v += -x if sign == "-" else x
        return v
    out = {}
    for name, period, rise, fall in re.findall(
            r"""WaveformTable "(\w+)" \{\s*Period '([^']+)';.*?"CLK" \{ P \{ '0ns' D; '([^']+)' U;(?: '([^']+)' D;)? \} \}""",
            text, flags=re.S):
        out[name] = (ns(period), ns(rise), ns(fall) if fall else ns(period))
    return out


def burst_check(cycles, ck: dict) -> tuple[list[str], list[int]]:
    """The bursts of a pattern read back, timed with its own tables: ([what is wrong], [pulses of each
    vector]). Pulses of a burst T apart; half a slow cycle or more from the inputs to its first pulse and
    from its last pulse to the strobe's cycle end; nothing compared or changed inside it."""
    bad, counts, t, rises, start = [], [], 0.0, [], 0.0
    T, slow = ck["fast"][0] if "fast" in ck else 0.0, ck["wft"][0]
    last = None
    for k, (st, n) in enumerate(cycles):
        period, rise, _ = ck[st["w"]]
        if st["w"] in ("wft", "launch"):
            if rises:
                bad.append(f"cycle {k}: a burst without capture")
            rises, start = [], t
        for _ in range(n):
            rises.append(t + rise)
            t += period
            if st["w"] == "wft":
                counts.append(1)
                rises = []
        if st["w"] == "wft":
            last = st
            continue
        if st["w"] != "launch" and {g: v.translate(LHX_GO) for g, v in st.items() if g != "w"} != \
                {g: v.translate(LHX_GO) for g, v in last.items() if g != "w"}:
            bad.append(f"cycle {k}: an input changes inside a burst")
        if st["w"] != "capture" and any(set(v) & set("LH") for g, v in st.items() if g != "w"):
            bad.append(f"cycle {k}: a strobe inside a burst")
        last = st
        if st["w"] == "capture":
            gaps = [b - a for a, b in zip(rises, rises[1:])]
            if not gaps or any(abs(g - T) > 1e-6 for g in gaps) or rises[0] - start < slow / 2 or t - rises[-1] < slow / 2:
                bad.append(f"cycle {k}: pulses {[round(r - start, 3) for r in rises]} ns after the inputs, T {T:g}")
            counts.append(len(rises))
            rises = []
    return bad, counts


def expand(cycles) -> list:
    return [tuple(sorted(st.items())) for st, n in cycles for _ in range(n)]


TB = """`timescale 1ps/1ps
// fabtest stil replay: the cycles of one pattern of fabtest.stil (+mem=: clocks, cfg, pin, expected pads,
// their mask, expected ComActive / ReceiveLED, their mask, the timing table), inputs at the start of a
// cycle, outputs compared at its end; CLK as the tables of the file
module fabtest_stil_tb;
localparam NI = @NI@, NO = @NO@, NC = 37, NE_MAX = @NE@;
@DECL@
integer per [0:3], rise [0:3], fall [0:3];   // ps, per timing table (@TABLES@)
initial begin
@CLOCK@
end
eFPGA_top dut (
@CONN@
);
reg [2 + 32 + NC + NI + 2 * NO + 4 - 1:0] mem [0:NE_MAX - 1];
reg [2 + 32 + NC + NI + 2 * NO + 4 - 1:0] a;
reg [1:0] w;
reg [NI - 1:0] v;
reg [NO - 1:0] e, m;
reg [1:0] ce, cm;
wire [NO - 1:0] obs = @OBS@;
integer i, j, bad, cyc, ne, ncyc;
reg [1023:0] memf;
initial begin
    if (!$value$plusargs("mem=%s", memf)) $fatal(1, "+mem= missing");
    if (!$value$plusargs("ne=%d", ne)) $fatal(1, "+ne= missing");
    if (!$value$plusargs("ncyc=%d", ncyc)) $fatal(1, "+ncyc= missing");
    $readmemb(memf, mem);
    bad = 0; cyc = 0;
    #1000000;
    for (i = 0; i < ne; i = i + 1) begin
        a = mem[i];
        {s_data, s_clk, Rx, SelfWriteData, SelfWriteStrobe, resetn} = a[NC - 1:0];
        v = a[NC + NI - 1:NC];
        e = a[NC + NI + NO - 1:NC + NI];
        m = a[NC + NI + 2 * NO - 1:NC + NI + NO];
        ce = a[NC + NI + 2 * NO + 1:NC + NI + 2 * NO];
        cm = a[NC + NI + 2 * NO + 3:NC + NI + 2 * NO + 2];
        w = a[32 + NC + NI + 2 * NO + 5:32 + NC + NI + 2 * NO + 4];
@DRIVE@
        for (j = 0; j < a[32 + NC + NI + 2 * NO + 4 - 1:NC + NI + 2 * NO + 4]; j = j + 1) begin
            #(rise[w]) CLK = 1'b1;
            #(fall[w] - rise[w]);
            if (fall[w] < per[w]) begin
                CLK = 1'b0;
                #(per[w] - fall[w]);
            end
            if (((obs ^ e) & m) !== {NO{1'b0}} || (({ReceiveLED, ComActive} ^ ce) & cm) !== 2'b00) begin
                bad = bad + 1;
                if (bad <= 10) $display("MISMATCH cycle %0d: pads %b want %b, port %b want %b", cyc, obs, e,
                                        {ReceiveLED, ComActive}, ce);
            end
            cyc = cyc + 1;
            CLK = 1'b0;
            #0;
        end
    end
    if (cyc != ncyc) begin
        bad = bad + 1;
        $display("MISMATCH: %0d cycles replayed, %0d in fabtest.stil", cyc, ncyc);
    end
    if (bad == 0) $display("PASS %0d cycles", cyc);
    else begin
        $display("FAIL %0d mismatches in %0d cycles", bad, cyc);
        $fatal(1, "fabtest_stil_tb: mismatches");
    end
    $finish;
end
endmodule
"""


def replay(spec, export: Path, prog: dict, names: list[str], out: Path, groups: dict, tables: dict) -> str:
    """Icarus on the fabric RTL (the export's tb/files.f) with the cycles of the patterns
    `names` read back from fabtest.stil; tables: its timing (clock)."""
    from fabtest.export import pad_bits, testbench
    out.mkdir(parents=True, exist_ok=True)
    by_pad = "pad" in groups
    ins, outs = (groups["pad"], None) if by_pad else (groups["pin"], groups["pout"])
    runs = []
    for n in names:
        rows, ncyc = [], 0
        for st, c in prog[n]:
            pads = pad_bits(st["pad"]) if by_pad else st["pin"] + st["pout"].replace("X", "0").replace("L", "0").replace(
                "H", "1") + "".join("0" if x == "X" else "1" for x in st["pout"])
            ce = st["cout"].replace("X", "0").replace("L", "0").replace("H", "1")
            ck = "".join("0" if x == "X" else "1" for x in st["cout"])
            ncyc += c
            rows.append(format(TABLES.index(st["w"]), "02b") + format(c, "032b") + (st["cfg"] + pads + ce + ck)[::-1])
        (out / f"{n}.mem").write_text("\n".join(rows) + "\n")
        runs.append((n, len(rows), ncyc))
    tb = testbench(spec, ins, outs, extra=None).split("module fabtest_tb;", 1)[1]
    decl = re.search(r"localparam HDR[^\n]*\n(.*?)\n// 1 us per clock", tb, flags=re.S).group(1)
    clk = "\n".join(f"    {n}[{k}] = {round(1000 * v)};" for k, w in enumerate(TABLES)
                    for n, v in zip(("per", "rise", "fall"), tables.get(w, tables["wft"])))
    conn = re.search(r"eFPGA_top dut \(\n(.*?)\n\);", tb, flags=re.S).group(1)
    ni, no, obs = re.search(r"NI = (\d+), NO = (\d+).*?wire \[NO - 1:0\] obs = ([^;]*);", tb, flags=re.S).groups()
    drive = "\n".join(re.findall(r"^ +\S+ = v\[\d+\];$", tb, flags=re.M))
    t = TB
    for k_, v_ in {"@NI@": ni, "@NO@": no, "@NE@": str(max(r[1] for r in runs)), "@DECL@": decl,
                   "@CONN@": conn, "@DRIVE@": drive, "@OBS@": obs, "@CLOCK@": clk, "@TABLES@": " ".join(TABLES)}.items():
        t = t.replace(k_, v_)
    (out / "fabtest_stil_tb.v").write_text(t)
    tbd = export / "tb"
    for f in ("files.f", "sram_sim.v", "timescale.v"):
        shutil.copy(tbd / f, out / f)
    if (tbd / "rtl").exists() and not (out / "rtl").exists():
        (out / "rtl").symlink_to((tbd / "rtl").resolve())
    r = subprocess.run("iverilog -g2012 -s fabtest_stil_tb -o stil.vvp -c files.f sram_sim.v fabtest_stil_tb.v",
                       shell=True, cwd=out, capture_output=True, text=True)
    if r.returncode:
        return "iverilog failed: " + (r.stdout + r.stderr)[-1500:]
    res = []
    for n, ne, ncyc in runs:
        r = subprocess.run(["vvp", "-n", "stil.vvp", f"+mem={n}.mem", f"+ne={ne}", f"+ncyc={ncyc}"], cwd=out,
                           capture_output=True, text=True)
        got = [ln for ln in (r.stdout + r.stderr).splitlines() if ln.startswith(("PASS", "FAIL", "MISMATCH"))]
        res.append(f"{n}: " + (" | ".join(got[:4]) or f"no result (vvp exit status {r.returncode})"))
    return "\n".join(res)


def too_short(manifest: dict, t_ns: float) -> list[str]:
    """A warning when a good chip may fail with this T (T_min_ns: fabtest timing)."""
    low = sorted((v["T_min_ns"], n) for n, v in manifest["configs"].items() if v.get("T_min_ns", 0) > t_ns)
    return [f"  T = {t_ns:g} ns is too short for {len(low)} of {len(manifest['configs'])} configs: a good chip may fail them "
            f"({low[-1][1]} needs {low[-1][0]:g} ns; T_min_ns in manifest.json, from fabtest timing)"] if low else []


def stil(spec, work: Path, run: Path, replay_names: list[str] | None = None, prog=None,
         t_ns: float | None = None) -> str:
    """prog: the vector program of the export (stimuli.Program); t_ns: T of its bursts."""
    export = export_dir(run, prog)
    if not (export / "manifest.json").exists():
        raise SystemExit(f"fabtest stil: no {export.name} (run fabtest export first)")
    bursts = "program" in json.loads((export / "manifest.json").read_text())
    if t_ns is not None and not bursts:
        raise SystemExit("fabtest stil: --period is for an export with bursts (--model transition)")
    t_ns = BURST_T_NS if t_ns is None else t_ns
    if not 0 < t_ns <= PERIOD_NS / 2:
        raise SystemExit(f"fabtest stil: --period {t_ns:g}: above 0, at most {PERIOD_NS // 2} ns (half a slow cycle)")
    p = build(export)
    out = export / "stil"
    out.mkdir(exist_ok=True)
    f = out / "fabtest.stil"
    write(p, f, f"fabtest {spec.d.get('name', work.name)} {run.name}", t_ns)
    back, ck = read(f), clock(f)
    bad = [n for n, c in p.patterns if expand(back.get(n, [])) != expand(c)]
    clocks = {n: sum(k for _, k in c) for n, c in p.patterns}
    L = [f"fabtest stil: {len(p.patterns)} patterns, {sum(clocks.values())} cycles, {f.stat().st_size} bytes -> {f}",
         f"  round trip (read back, cycle by cycle): {'equal' if not bad else 'DIFFERS: ' + ', '.join(bad)}"]
    if bursts:
        res = {n: burst_check(back.get(n, []), ck) for n, _ in p.patterns}
        off = [f"{n}: {b}" for n, (bs, _) in res.items() for b in bs]
        nb = sum(c > 1 for _, cs in res.values() for c in cs)
        L.append(f"  bursts read back: {nb}, pulses T = {t_ns:g} ns apart"
                 + (" (a placeholder: --period, or T in the Spec block)" if t_ns == BURST_T_NS else "")
                 if not off and nb else f"  bursts: WRONG {off[:5]}")
        bad += off
    L += too_short(json.loads((export / "manifest.json").read_text()), t_ns)
    failed = False
    if replay_names:
        r = replay(spec, export, back, replay_names, out / "tb", dict(p.groups), ck)
        failed = any(not ln.split(": ", 1)[-1].startswith("PASS") for ln in r.splitlines())
        L.append("  replay on the fabric RTL, one simulation per pattern:\n    " + r.replace("\n", "\n    "))
    text = "\n".join(L) + "\n"
    atomic_write_text(out / "check.txt", text)
    if bad or failed:
        raise SystemExit(text)
    return text
