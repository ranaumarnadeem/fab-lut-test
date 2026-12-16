"""BlockRAM test (fabtest memtest): a soft memory BIST in the fabric.

Storage (config MT0): autoMBIST's march-1r1w controller is loaded into the LUTs as a user
design. It drives all BlockRAM_1KB macros at once, side by side as one 512 x 16N memory
(16-bit ports: with 32-bit ones the write enable is data bit 20), and reports on pads. It runs
once per data pattern, because a solid word gives every bit the same value and hides a short
between two of them.

Port logic (config MP0, ports.v): the gates between the fabric and each SRAM macro (port
widths, byte writes, output register). MT0 uses one set-up of the ports, MP0 steps through
four. --ports grades it: every stuck-at fault of that logic, on gates (ports.py).

A separate run: nothing here reads or changes the logic configs or their coverage.

results/<fabric>/<run>/ (run: memtest, or memtest_split with --split):
  src/              the fabric top, the BlockRAM pin cells; src/<config>/: the core and
                    autoMBIST's output
  build/<config>.*  yosys, nextpnr and bit_gen output and logs
  export/           bitstreams/, vectors/, tb/run_icarus.sh as fabtest export; manifest.json
                    marks a finished build
  inject/*.json     --inject: detected faults per type, on the BlockRAM RTL
  ports/            --ports: MP0 as gates (netlist.json) and its result per fault (faults.json)
  report.txt
  stale/<time>/     an earlier build whose inputs changed (or --force)

Tools: autoMBIST ($AUTOMBIST, else `autombist`; it needs `data_backgrounds` and `reset: sync`),
nextpnr-generic and yosys ($OSS_CAD_SUITE/bin, else PATH), FABulous's bit_gen, Icarus.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fabtest.paths import ext_tool
from fabtest.util import atomic_write_json, atomic_write_text, pm95

HERE = Path(__file__).resolve().parent
RAM = "BlockRAM_1KB"
SRAM = "sram_1rw1r_32_256_8_sky130"
# every pair of bits of a 16-bit word differs in at least one of the last four
PATTERNS = ["0000", "5555", "3333", "0F0F", "00FF"]
PORT_TEST = "MP0"   # the config of the port logic
KINDS = {1: "stuck at 0", 2: "stuck at 1", 3: "no 0 to 1 change", 4: "no 1 to 0 change",
         5: "two addresses, one word", 6: "write flips a bit of another word",
         7: "short between two bits of a word", 8: "read disturbed by a write on the other port",
         9: "write disturbed by a read on the other port"}
PINS = {"rd_addr": 8, "rd_data": 32, "wr_addr": 8, "wr_data": 32, **{f"C{i}": 1 for i in range(6)}}
IO = "IO_1_bidirectional_frame_config_pass"
RESET, TAIL = 4, 4   # vectors with rst_n low before the test, vectors after done
REPLAY_LIMIT = 6 * 3600   # run_icarus.sh, seconds per config: the demo's 30,777 vectors took 134 minutes


# ------------------------------------------------------------ tools

def _tool(name: str) -> str:
    d = os.environ.get("OSS_CAD_SUITE")
    if d and (Path(d) / "bin" / name).exists():
        return str(Path(d) / "bin" / name)
    p = shutil.which(name)
    if not p:
        raise SystemExit(f"fabtest memtest: no {name} found: install the OSS CAD Suite and set "
                         "OSS_CAD_SUITE to its directory, or put it on PATH")
    return p


def _tools() -> dict:
    t = {n: _tool(n) for n in ("yosys", "nextpnr-generic")}
    t.update({n: shutil.which(n) or _tool(n) for n in ("iverilog", "vvp")})   # Icarus: the one on PATH
    bg = os.environ.get("FABTEST_BIT_GEN") or shutil.which("bit_gen") or ext_tool("bit_gen")
    if not bg:
        raise SystemExit("fabtest memtest: no bit_gen found (FABulous's venv: . scripts/env.sh, "
                         "or set $FABTEST_BIT_GEN)")
    t["bit_gen"] = str(bg)
    t["autombist"] = shlex.split(os.environ.get("AUTOMBIST") or "autombist")
    if not shutil.which(t["autombist"][0]):
        raise SystemExit("fabtest memtest: no autombist found: install autoMBIST, or set AUTOMBIST to its command")
    return t


def _call(cmd: list, log: Path, what: str, env: dict | None = None) -> str:
    """Runs a tool, its output in `log`; stops with the end of the output when it fails."""
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, env=dict(os.environ, **(env or {})))
    text = r.stdout + r.stderr
    log.write_text(text)
    if r.returncode != 0:
        tail = "\n".join(text.strip().splitlines()[-12:])
        raise SystemExit(f"fabtest memtest: {what} failed (log: {log}):\n{tail}")
    return text


# ------------------------------------------------------------ the fabric

def bels(spec) -> list[tuple[str, str, str, list[str]]]:
    """(tile, letter, type, ports) of every BEL in FABulous's bel.txt."""
    p = spec.proj / ".FABulous" / "bel.txt"
    if not p.exists():
        raise SystemExit(f"fabtest memtest: {p} missing: generate the fabric with FABulous first")
    out = []
    for line in p.read_text().splitlines():
        f = line.strip().split(",")
        if len(f) > 5 and not line.startswith("#"):
            out.append((f[0], f[3], f[4], f[5:]))
    return out


def rams(spec) -> list[dict]:
    return [m for m in spec.d["top"]["macros"] if m["module"] == RAM]


def pads(spec) -> list[tuple[int, str]]:
    """(pad number k of I_top[k] / O_top[k] / T_top[k], BEL) in pad order."""
    pm, out = spec.d["top"]["port_map"], []
    for tile, letter, typ, _ in bels(spec):
        pin = pm.get(f"Tile_{tile}_{letter}_I_top", {}).get("pin") if typ == IO else None
        m = re.fullmatch(r"I_top\[(\d+)\]", pin or "")
        if m:
            out.append((int(m.group(1)), f"{tile}.{letter}"))
    return sorted(out)


def ram_pins(spec) -> str:
    """Verilog: fab_bram #(K), the fabric side of BlockRAM K, as RAM_IO pass cells with fixed
    BELs. nextpnr names those BELs after the pin group (X9Y1.FAB2RAM_A1), not by letter."""
    wire = {}   # top-level wire bit -> (tile, pin group, lane)
    for port, to in spec.d["top"]["port_map"].items():
        m = re.fullmatch(r"Tile_(X\d+Y\d+)_((?:FAB2RAM|RAM2FAB)_\w+?)_[IO](\d)", port)
        if m and "wire" in to:
            wire[to["wire"]] = (m.group(1), m.group(2), int(m.group(3)))
    typ = {}
    for tile, _, t, ports in bels(spec):
        if re.match(r"(In|Out)Pass4", t):
            typ[tile, re.sub(r"_[IO]\d$", "", ports[0])] = t
    head = "    input wire clk, " + ", ".join(
        f"{'output' if p == 'rd_data' else 'input'} wire {f'[{w - 1}:0] ' if w > 1 else ''}{p}" for p, w in PINS.items())
    L = ["// generated by fabtest memtest: the RAM_IO cells of each BlockRAM_1KB"]
    for k, m in enumerate(rams(spec)):
        cells = defaultdict(dict)
        for p, w in PINS.items():
            bits = m["pins"].get(p) or []
            if len(bits) != w or any(b not in wire for b in bits):
                raise SystemExit(f"fabtest memtest: {m['inst']}.{p} is not wired to RAM_IO tiles")
            for i, b in enumerate(bits):
                tile, group, lane = wire[b]
                cells[tile, group][lane] = p if w == 1 else f"{p}[{i}]"
        L += [f"module fab_bram_{k} (   // {m['inst']}", head, ");"]
        for (tile, group), nets in sorted(cells.items()):
            t = typ.get((tile, group))
            if t is None:
                raise SystemExit(f"fabtest memtest: no pass BEL for {tile} {group} in bel.txt")
            side = "O" if t.startswith("In") else "I"
            con = ", ".join(f".{side}{i}({n})" for i, n in sorted(nets.items()))
            L.append(f'    (* keep, BEL="{tile}.{group}" *) {t} {group}_{tile} ({con}, .CLK(clk));')
        L.append("endmodule")
    con = ", ".join(f".{p}({p})" for p in ["clk", *PINS])
    L += ["module fab_bram #(parameter K = 0) (", head, ");", "    generate"]
    L += [f"        if (K == {k}) begin : b fab_bram_{k} u ({con}); end" for k in range(len(rams(spec)))]
    return "\n".join(L + ["    endgenerate", "endmodule", ""])


def top(spec, n_bad: int) -> str:
    """Verilog: the pads (the first four: rst_n, start, done, fail; then one flag per
    BlockRAM) and the clock around memcore. Every other pad is an input, so the test drives
    nothing it does not need."""
    L = ["// generated by fabtest memtest: the pads of the memory test", "module memtest_top;",
         "    wire clk, rst_n, start, done, fail;", f"    wire [{max(n_bad, 1) - 1}:0] bad;",
         "    (* keep *) Global_Clock clk_i (.CLK(clk));"]
    role = ["rst_n", "start", "done", "fail"] + [f"bad[{i}]" for i in range(n_bad)]
    for i, (k, bel) in enumerate(pads(spec)):
        r = role[i] if i < len(role) else None
        if r in ("rst_n", "start"):
            con = f".O({r}), .I(1'b0), .T(1'b1)"
        else:
            con = f".O(), .I({r}), .T(1'b0)" if r else ".O(), .I(1'b0), .T(1'b1)"
        L.append(f'    (* keep, BEL="{bel}" *) {IO} pad{k} ({con});')
    L += ["    memcore core (.clk(clk), .rst_n(rst_n), .start(start), .done(done), .fail(fail), .bad(bad));",
          "endmodule", ""]
    return "\n".join(L)


# ------------------------------------------------------------ the controller

def mbist_yml(n: int, patterns: list[str]) -> str:
    bg = "\n".join(f"      - 0x{p * n}" for p in patterns)
    return f"""# generated by fabtest memtest: {n} BlockRAMs side by side, patterns {', '.join(patterns)}
name: fab_mbist
reset: sync
memories:
  brams:
    module: bram_row
    addr_width: 9
    data_width: {16 * n}
    we_active_low: true
    read_latency: 0
    ports:
      rport: {{ type: r, clk: clk0, addr: addr0, dout: dout0, csb: csb0 }}
      wport: {{ type: w, clk: clk1, addr: addr1, din: din1, csb: csb1, we: web1 }}
controllers:
  mbist:
    memories: [brams]
    fail_ports: true
    data_backgrounds:
{bg}
"""


def controller(t: dict, n: int, patterns: list[str], out: Path) -> tuple[str, list[Path]]:
    """autoMBIST's controller in out/mbist/: (wrapper module, its sources)."""
    out.mkdir(parents=True, exist_ok=True)
    (out / "mbist.yml").write_text(mbist_yml(n, patterns))
    # autombist has its own Python: not with fabtest's PYTHONPATH
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    r = subprocess.run([*t["autombist"], "generate", str(out / "mbist.yml"), "--out", str(out / "mbist")],
                       capture_output=True, text=True, env=env)
    if r.returncode != 0:
        msg = (r.stdout + r.stderr).strip()
        hint = "\n(an older autoMBIST? it has to know `reset: sync`, `fail_ports` and `data_backgrounds`)" \
            if re.search(r"data_backgrounds|fail_ports|reset", msg) else ""
        raise SystemExit(f"fabtest memtest: autombist generate failed:\n{msg[-1500:]}{hint}")
    c = json.loads((out / "mbist" / "build.json").read_text())["controllers"][0]
    return c["wrapper"], [out / "mbist" / s for s in c["sources"]]


def core(n: int, wrapper: str, n_bad: int) -> str:
    """Verilog: memcore (the controller and one sticky flag per BlockRAM) and bram_row (the
    BlockRAMs as the memory autoMBIST tests)."""
    w = 16 * n
    flags = f"""    reg [{n - 1}:0] flag;
    genvar i;
    generate for (i = 0; i < {n}; i = i + 1) begin : f
        always @(posedge clk)
            if (!rst_n) flag[i] <= 1'b0;
            else if (fv && |m[16*i +: 16]) flag[i] <= 1'b1;
    end endgenerate
    assign bad = flag;
""" if n_bad else "    assign bad = fail;\n"
    return f"""// generated by fabtest memtest
module bram_row #(parameter integer ADDR_WIDTH = 9, parameter integer DATA_WIDTH = {w}) (
    input wire clk0, input wire csb0, input wire [8:0] addr0, output wire [{w - 1}:0] dout0,
    input wire clk1, input wire csb1, input wire web1, input wire [8:0] addr1, input wire [{w - 1}:0] din1
);
    // 16-bit ports (C1, C3); wr_data: [24] read half, [20] write enable, [16] write half,
    // [15:0] data. Address bit 8 picks the half: the controller reads one address while it
    // writes the next, and the two must not share a word of the macro.
    wire we = ~csb1 & ~web1;
    genvar i;
    generate for (i = 0; i < {n}; i = i + 1) begin : g
        wire [31:0] r;
        assign dout0[16*i +: 16] = r[15:0];
        fab_bram #(.K(i)) ram (.clk(clk0), .rd_addr(addr0[7:0]), .rd_data(r), .wr_addr(addr1[7:0]),
            .wr_data({{7'b0, addr0[8], 3'b0, we, 3'b0, addr1[8], din1[16*i +: 16]}}),
            .C0(1'b0), .C1(1'b1), .C2(1'b0), .C3(1'b1), .C4(1'b0), .C5(1'b0));
    end endgenerate
endmodule

module memcore (
    input wire clk, input wire rst_n, input wire start,
    output wire done, output wire fail, output wire [{max(n_bad, 1) - 1}:0] bad
);
    wire fv;
    wire [{w - 1}:0] m;
    {wrapper} ctl (
        .clk(clk), .rst_n(rst_n), .test_mode(1'b1), .bist_start(start), .bist_done(done), .bist_fail(fail),
        .func_csb(1'b1), .func_addr(9'b0), .func_din({{{w}{{1'b0}}}}), .func_we(1'b0), .func_dout(),
        .bist_fail_valid(fv), .bist_fail_addr(), .bist_fail_bitmask(m));
{flags}endmodule
"""


def port_core(n: int, n_bad: int) -> str:
    """Verilog: memcore of the port logic config (ports.v)."""
    return f"""// generated by fabtest memtest
module memcore (
    input wire clk, input wire rst_n, input wire start,
    output wire done, output wire fail, output wire [{max(n_bad, 1) - 1}:0] bad
);
    wire [{n - 1}:0] flag;
    port_test #(.N({n})) t (.clk(clk), .rst_n(rst_n), .start(start), .done(done), .fail(fail), .bad(flag));
    assign bad = {"flag" if n_bad else "fail"};
endmodule
"""


# ------------------------------------------------------------ build

def synth_place_route(spec, t: dict, name: str, src: Path, b: Path, sources: list[Path], seed: int) -> dict:
    """build/<name>.bin and what nextpnr says of it."""
    rd = " ".join(f'"{f}"' for f in sources)
    log = _call([t["yosys"], "-p", f'read_verilog -sv {rd} "{src / "rams.v"}" "{src / "top.v"}"; '
                 f'synth_fabulous -top memtest_top -json "{b / f"{name}.json"}" -extra-plib "{HERE / "cells.v"}"; stat'],
                b / f"{name}.yosys.log", "yosys")
    cells = {}   # of the last `stat`: "<count> <type>" lines, the order since Yosys 0.5x
    for m in re.finditer(r"^\s+(\d+)\s+([A-Za-z]\w*)\s*$", log[log.rindex("Printing statistics"):], re.M):
        cells[m.group(2)] = int(m.group(1))
    luts = sum(v for k, v in cells.items() if re.fullmatch(r"LUT\d", k))
    flops = sum(v for k, v in cells.items() if k.startswith("LUTFF"))
    have = sum(typ == "FABULOUS_LC" for _, _, typ, _ in bels(spec))
    if not luts:
        raise SystemExit(f"fabtest memtest: no LUT count in {b / f'{name}.yosys.log'}")
    if max(luts, flops) > have:
        raise SystemExit(f"fabtest memtest: {name} needs {luts} LUTs and {flops} flops, the fabric has {have} LUT cells"
                         + (" (--split, one config per pattern, needs fewer)" if name == "MT0" else ""))
    print(f"  {name}: {luts} LUTs, {flops} flops; the fabric has {have} LUT cells", flush=True)
    _call([t["nextpnr-generic"], "--uarch", "fabulous", "--json", b / f"{name}.json", "-o", f"fasm={b / f'{name}.fasm'}",
           "--seed", seed, "--log", b / f"{name}.nextpnr.log", "-q"], b / f"{name}.nextpnr.out",
          f"nextpnr ({luts} LUTs and {flops} flops on {have} LUT cells)", env={"FAB_ROOT": str(spec.proj)})
    mhz = re.findall(r"Max frequency for clock +'[^']*': ([\d.]+) MHz", (b / f"{name}.nextpnr.log").read_text())
    _call([t["bit_gen"], "genBitstream", b / f"{name}.fasm", spec.proj / ".FABulous" / "bitStreamSpec.bin",
           b / f"{name}.bin"], b / f"{name}.bit_gen.log", "bit_gen")
    return {"luts": luts, "flops": flops, "lut_cells": have, "clock_estimate_mhz": float(mhz[-1]) if mhz else None}


def ram_rtl(spec, b: Path) -> Path:
    """The fabric's BlockRAM_1KB without its empty SRAM black box (sram_faults.v models it)."""
    src = [f for f in sorted(spec.proj.rglob("*.v")) if re.search(rf"^\s*module\s+{RAM}\b", f.read_text(), re.M)]
    if not src:
        raise SystemExit(f"fabtest memtest: no Verilog of {RAM} in {spec.proj}")
    text = re.sub(rf"\(\*\s*blackbox\s*\*\)\s*module\s+{SRAM}\b.*?endmodule", "", src[0].read_text(), flags=re.S)
    if SRAM not in text:
        raise SystemExit(f"fabtest memtest: {src[0]} has another SRAM macro than {SRAM}: no fault model for it")
    out = b / f"{RAM}.v"
    out.write_text(text)
    return out


def sim_netlist(spec, t: dict, name: str, b: Path, sources: list[Path], n_bad: int) -> None:
    """build/<name>.vvp: memcore on the BlockRAM RTL. Through yosys to plain Verilog
    (autoMBIST's two-port RTL needs Icarus 13), the BlockRAMs as black boxes that
    memtest_sim.v models."""
    rd = " ".join(f'"{f}"' for f in sources)
    _call([t["yosys"], "-p", f'read_verilog -sv "{HERE / "ram_box.v"}" {rd}; hierarchy -check -top memcore; '
           f'proc; flatten; opt; write_verilog -noattr "{b / f"{name}.sim.v"}"'], b / f"{name}.simnet.log", "yosys")
    _call([t["iverilog"], "-g2012", "-s", "memtest_sim", f"-Pmemtest_sim.NB={max(n_bad, 1)}", "-o", b / f"{name}.vvp",
           HERE / "memtest_sim.v", HERE / "sram_faults.v", b / f"{name}.sim.v", ram_rtl(spec, b)],
          b / f"{name}.iverilog.log", "iverilog")


def trace(t: dict, name: str, b: Path, n_bad: int) -> list[tuple[str, str]]:
    """The fault-free test on the BlockRAM RTL: (rst_n start, done fail bad) per vector, the
    outputs after its clock edge. Stops when the test does not pass."""
    f = b / f"{name}.trace"
    _call([t["vvp"], "-n", b / f"{name}.vvp", f"+trace={f}", f"+reset={RESET}", f"+tail={TAIL}"], b / f"{name}.trace.log",
          "the fault-free simulation")
    rows = [tuple(x.split()) for x in f.read_text().splitlines()]
    want = "10" + "0" * max(n_bad, 1)
    if len(rows) <= RESET + TAIL or any(o != want for _, o in rows[-TAIL:]):
        raise SystemExit(f"fabtest memtest: {name}: the fault-free test does not end with done = 1 and fail = 0 "
                         f"(done fail bad = {rows[-1][1] if rows else 'none'}, {len(rows)} clocks)")
    return rows


def _key(spec, t: dict, ctl: dict, opts: list) -> str:
    """What a build is made from: the fabric, this package, the generated controllers, the
    tools, the options."""
    from fabtest import project
    h = hashlib.sha1(project.project_hash(spec.proj).encode())
    h.update((spec.proj / ".FABulous" / "bel.txt").read_bytes())
    for f in sorted(p for p in HERE.iterdir() if p.is_file()):
        h.update(f.read_bytes())
    for _, files in ctl.values():
        for f in files:
            h.update(f.read_bytes())
    h.update(json.dumps([str(Path(t[x]).resolve()) for x in ("yosys", "nextpnr-generic")] + opts).encode())
    return h.hexdigest()


def _set_aside(out: Path) -> None:
    """An earlier finished build goes to stale/<time>/; what a build that stopped left is removed."""
    old = [p for p in (out / d for d in ("src", "build", "export", "inject", "ports", "report.txt")) if p.exists()]
    if not (out / "export" / "manifest.json").exists():
        for p in old:
            shutil.rmtree(p) if p.is_dir() else p.unlink()
    elif old:
        dest = out / "stale" / time.strftime("%Y%m%d-%H%M%S")
        dest.mkdir(parents=True)
        for p in old:
            p.rename(dest / p.name)
        print(f"fabtest memtest: the earlier build is now in {dest}")


def build(spec, work: Path, out: Path, split: bool, seed: int, force: bool) -> dict:
    """Builds and exports the memory test; returns its manifest. An up-to-date build is kept."""
    from fabtest import export
    from fabtest.model.generic import GenericFabric
    t = _tools()
    names, pad = [m["inst"] for m in rams(spec)], pads(spec)
    n = len(names)
    if len(pad) < 4:
        raise SystemExit(f"fabtest memtest: {len(pad)} pads, the test needs 4 (rst_n, start, done, fail)")
    n_bad = n if n > 1 and len(pad) >= 4 + n else 0
    sets = {f"MS{i}": [p] for i, p in enumerate(PATTERNS)} if split else {"MT0": PATTERNS}
    mf = out / "export" / "manifest.json"
    with tempfile.TemporaryDirectory() as tmp:   # the controller first: it is part of the key
        ctl = {c: controller(t, n, pats, Path(tmp) / c) for c, pats in sets.items()}
        key = _key(spec, t, ctl, [split, seed])
        if mf.exists() and not force and (man := json.loads(mf.read_text())).get("inputs") == key:
            print(f"fabtest memtest: {out} is up to date")
            return man
        _set_aside(out)
        ctl = {c: (w, [out / "src" / f.relative_to(tmp) for f in files]) for c, (w, files) in ctl.items()}
        for c in sets:
            shutil.copytree(Path(tmp) / c, out / "src" / c)
    sets[PORT_TEST] = []
    (out / "src" / PORT_TEST).mkdir()
    shutil.copy(HERE / "ports.v", out / "src" / PORT_TEST)
    b, ex, src = out / "build", out / "export", out / "src"
    for d in (b, ex / "bitstreams", ex / "vectors", ex / "tb"):
        d.mkdir(parents=True, exist_ok=True)
    (src / "rams.v").write_text(ram_pins(spec))
    (src / "top.v").write_text(top(spec, n_bad))
    load = export.load_protocol(GenericFabric(spec), spec)
    k = [p for p, _ in pad]
    ins = [f"O_top[{k[0]}]", f"O_top[{k[1]}]"]
    outs = [f"I_top[{p}]" for p in k[2:4 + n_bad]]
    man = {"spec": str(work / "spec.json"), "inputs": key, "seed": seed, "load": load, "brams": names,
           "pins": {"rst_n": ins[0], "start": ins[1], "done": outs[0], "fail": outs[1], "bad": dict(zip(names, outs[2:]))},
           "tools": {"autombist": " ".join(t["autombist"]), "yosys": t["yosys"], "nextpnr": t["nextpnr-generic"]},
           "configs": {}}
    runs = []
    for c, pats in sets.items():
        wrapper, files = ctl.get(c, ("", [src / c / "ports.v"]))
        (src / c / "core.v").write_text(core(n, wrapper, n_bad) if pats else port_core(n, n_bad))
        info = synth_place_route(spec, t, c, src, b, [src / c / "core.v", *files], seed)
        sim_netlist(spec, t, c, b, [src / c / "core.v", *files], n_bad)
        rows = trace(t, c, b, n_bad)
        # the first reset clock starts from unknown flops: not compared
        table = [(i, "x" * len(outs) if j == 0 else o[:len(outs)]) for j, (i, o) in enumerate(rows)]
        bs = (b / f"{c}.bin").read_bytes()
        (ex / "bitstreams" / f"{c}.bin").write_bytes(bs)
        (ex / "bitstreams" / f"{c}.hex").write_text(export.hexfile(bs))
        export.write_vectors(ex / "vectors" / c, c, ins, outs, table, load)
        clocks, mhz = export.load_clocks(len(bs) // 4, load), info["clock_estimate_mhz"]
        man["configs"][c] = {"patterns": pats, "bin": f"bitstreams/{c}.bin", "hex": f"bitstreams/{c}.hex",
                             "vec": f"vectors/{c}.vec", "bytes": len(bs), "load_clocks": clocks, "vectors": len(rows), **info,
                             "load_s": clocks / export.CLK_HZ, "test_s": len(rows) / (mhz * 1e6) if mhz else None}
        runs.append((c, len(bs), len(rows)))
        print(f"  {c}: {'patterns ' + ', '.join(pats) if pats else 'port logic'}: {len(rows)} clocks, passes fault-free on the "
              "BlockRAM RTL", flush=True)
    export.write_testbench(spec, ex / "tb", ins, outs, load, runs, limit=REPLAY_LIMIT)
    atomic_write_json(mf, man, indent=1)
    return man


# ------------------------------------------------------------ fault injection

def fault_list(n_rams: int, per_kind: int, seed: int) -> list[tuple]:
    """Random storage faults: (kind, BlockRAM, word, bit, another word, another bit of the
    same 16-bit half)."""
    r, out = random.Random(seed), []
    for kind in KINDS:
        for _ in range(per_kind):
            ram, fa, fb = r.randrange(n_rams), r.randrange(256), r.randrange(32)
            out.append((kind, ram, fa, fb, (fa + r.randrange(1, 256)) % 256, (fb & 16) | ((fb + r.randrange(1, 16)) & 15)))
    return out


def inject(out: Path, man: dict, per_kind: int, seed: int, jobs: int) -> dict:
    """Storage faults on the BlockRAM RTL, one at a time. Detected: fail is 1 and, with flags
    on pads, exactly the flag of the fault's own BlockRAM."""
    f = out / "inject" / f"n{per_kind}_s{seed}.json"
    if f.exists() and (old := json.loads(f.read_text())).get("inputs") == man["inputs"]:
        return old
    vvp, b, n = _tools()["vvp"], out / "build", len(man["brams"])
    faults, flags = fault_list(n, per_kind, seed), bool(man["pins"]["bad"])
    first: dict[int, str] = {}   # fault -> the pattern that detects it first
    wrong: set[int] = set()
    t0 = time.time()
    for c, cfg in man["configs"].items():
        if not cfg["patterns"]:
            continue   # the port logic config uses eight words
        left = [i for i in range(len(faults)) if i not in first]

        def run(j: int) -> str:
            ids = left[j::4 * jobs]
            fl = b / f"{c}.faults{j}"
            fl.write_text("".join(" ".join(map(str, (i, *faults[i]))) + "\n" for i in ids))
            return _call([vvp, "-n", b / f"{c}.vvp", f"+faults={fl}", f"+reset={RESET}"], b / f"{c}.faults{j}.log",
                         "the fault simulation") if ids else ""
        with ThreadPoolExecutor(jobs) as pool:
            text = "\n".join(pool.map(run, range(4 * jobs)))
        got = re.findall(r"^R (\d+) (\S) (\S) (\S+) (\d+)$", text, re.M)
        if len(got) != len(left):
            raise SystemExit(f"fabtest memtest: {c}: {len(got)} of {len(left)} fault simulations finished")
        pats = cfg["patterns"]
        per = (cfg["vectors"] - RESET - TAIL) / len(pats)   # clocks per pattern
        for i, done, fail, bad, cyc in got:
            i = int(i)
            own = "".join(str(int(k == faults[i][1])) for k in range(n)) if flags else "1"
            if fail == "1" and bad == own:
                first[i] = pats[min(int(int(cyc) / per), len(pats) - 1)]
            elif not (done == "1" and fail == "0" and set(bad) == {"0"}):
                wrong.add(i)
    res = {"inputs": man["inputs"], "per_kind": per_kind, "seed": seed, "seconds": round(time.time() - t0), "kinds": {}}
    for kind, text in KINDS.items():
        ids = [i for i, x in enumerate(faults) if x[0] == kind]
        by = {p: k for p in PATTERNS if (k := sum(first.get(i) == p for i in ids))}
        res["kinds"][str(kind)] = {"fault": text, "n": len(ids), "detected": sum(i in first for i in ids),
                                   "wrong_flag_or_x": sum(i in wrong for i in ids), "first_by_pattern": by,
                                   "missed": [faults[i] for i in ids if i not in first][:20]}
    atomic_write_json(f, res, indent=1)
    return res


# ------------------------------------------------------------ report

def report(man: dict, inj: dict | None, prt: dict | None = None) -> str:
    n, cfgs = len(man["brams"]), man["configs"]
    L = [f"fabtest memtest: {n} BlockRAM{'s' * (n > 1)} ({n * 8192} bits), autoMBIST march-1r1w, "
         f"{len(cfgs)} config{'s' * (len(cfgs) > 1)}; separate from the logic coverage"]
    total = 0.0
    for c, v in cfgs.items():
        s = v["load_s"] + (v["test_s"] or 0)
        total += s
        at = f"{1000 * s:.2f} ms: the load at 50 MHz, the test at nextpnr's estimate of {v['clock_estimate_mhz']} MHz" \
            if v["test_s"] else "no clock estimate from nextpnr"
        what = "patterns " + " ".join(v["patterns"]) if v["patterns"] else "port logic, four set-ups"
        L.append(f"  {c}: {what}; {v['luts']} LUTs and {v['flops']} flops on {v['lut_cells']} "
                 f"LUT cells; {v['vectors']} clocks ({at})")
    if len(cfgs) > 1:
        L.append(f"  all configs: {1000 * total:.2f} ms")
    if n > 1 and not man["pins"]["bad"]:
        L.append("  too few pads for one flag per BlockRAM: fail does not say which one")
    if prt:
        k, t = prt["detected"], prt["faults"]
        L.append(f"  port logic, every stuck-at fault between the fabric and the SRAM macros, on gates: {k} of {t} "
                 f"({100 * k / t:.2f}%) detected by {PORT_TEST} from each of {prt['states']} power-up states")
        L += [f"    {m}: {v['detected']} of {v['faults']}" for m, v in prt["brams"].items()]
    else:
        L.append("  port logic not graded yet (--ports)")
    if not inj:
        return "\n".join(L + ["  no fault injection yet (--inject N)"]) + "\n"
    L.append(f"  storage faults on the BlockRAM RTL, {inj['per_kind']} per type at random places (seed {inj['seed']}); "
             "detected: fail" + (" and the flag of the right BlockRAM" if man["pins"]["bad"] else ""))
    nd = nt = 0
    for v in inj["kinds"].values():
        nd, nt = nd + v["detected"], nt + v["n"]
        by = ", ".join(f"{p}: {k}" for p, k in v["first_by_pattern"].items())
        L.append(f"    {v['fault']:44s} {v['detected']:5d} of {v['n']:<5d} {100 * v['detected'] / v['n']:6.2f}% +- "
                 f"{100 * pm95(v['detected'], v['n']):.2f}  first seen by {by or 'none'}"
                 + (f"; {v['wrong_flag_or_x']} with a wrong flag or X" if v["wrong_flag_or_x"] else ""))
    L.append(f"    {'all types':44s} {nd:5d} of {nt:<5d} {100 * nd / nt:6.2f}%")
    return "\n".join(L) + "\n"


def memtest(spec, work: Path, run: str | None = None, split: bool = False, seed: int = 1, inject_n: int = 0,
            inject_seed: int = 1, jobs: int = 4, force: bool = False, ports: bool = False) -> str:
    from fabtest.paths import RESULTS
    if not rams(spec):
        return f"fabtest memtest: {work.name} has no {RAM}: nothing to test\n"
    out = RESULTS / work.name / (run or ("memtest_split" if split else "memtest"))
    if (out / "configs.json").exists():
        raise SystemExit(f"fabtest memtest: {out} is a run of logic configs (use another --run)")
    out.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out / "work.json", {"work": str(Path(work).resolve())})
    print(f"fabtest memtest: run {out}", flush=True)
    man = build(spec, work, out, split, seed, force)
    if inject_n:
        inj = inject(out, man, inject_n, inject_seed, jobs)
    else:   # the largest earlier injection of this build
        old = [json.loads(p.read_text()) for p in (out / "inject").glob("*.json")]
        inj = max((r for r in old if r["inputs"] == man["inputs"]), key=lambda r: r["per_kind"], default=None)
    from fabtest.memtest import ports as portmod
    prt = portmod.grade(spec, work, out, man, jobs) if ports else portmod.stored(work, out, man)
    text = report(man, inj, prt)
    atomic_write_text(out / "report.txt", text)
    return text
