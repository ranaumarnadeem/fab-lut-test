#!/usr/bin/env python3
"""Shared pins (route --opt pindir=1): the exported pad patterns on the fabric's RTL, F1.

Routes four configs with the recommended options of the last 48 and pindir=1, gives two of them a second
reset pulse and exports them. Every pad is one wire:
the chip drives it strongly while T_top = 1, the tester through a resistor. Checks, all on the
exported files:
  - each line of a .vec holds the config's vector: driven pads the stimulus, compared pads the model's value,
    and no pad is compared in a clock in which the tester drives it;
  - tb/run_icarus.sh passes: loaded through SelfWriteData, tested through the pads;
  - one config loaded through the bitbang port instead: CLK, resetn, s_clk, s_data and the pads only;
  - one config of the STIL file, read back;
  - what must fail does: the expected values inverted, and a tester that does not let go of its pads.
About 30 s; SKIP without F1 or Icarus.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, SKIP, TEST_RUNS  # noqa: E402

N = 4


def vvp(tb: Path, *args: str) -> str:
    """The PASS / FAIL line of a testbench run."""
    r = subprocess.run(["vvp", "-n", *args], cwd=tb, capture_output=True, text=True, timeout=600)
    return next((ln for ln in r.stdout.splitlines() if ln.startswith(("PASS", "FAIL"))), f"no result: {r.stdout[-300:]}{r.stderr[-300:]}")


def check_vec(ex, st, sp, path: Path) -> list[str]:
    """The .vec against the stimulus and the expected values of the fault simulation."""
    lines = path.read_text().splitlines()
    pads = next(ln.split()[1:] for ln in lines if ln.startswith("PADS "))
    rows = [dict(zip(pads, ln.split()[1])) for ln in lines if ln.startswith("V ")]
    name = dict(ex.chip_pads(sp))
    rst, exp, bad = name[st.pads["reset"]], iter(st.expected), []
    if [p for p, c in rows[0].items() if c != "Z"] != [rst] or rows[0][rst] != "1":
        bad.append(f"first line {rows[0]}")
    if len(rows) != 1 + (len(st.rows) - st.n_load) // 3:
        bad.append(f"{len(rows)} lines")
    for k, row in enumerate(rows[1:]):
        r = st.n_load + 3 * k
        tester = {name[n.removesuffix("_EXT")]: int(v) for n, v in zip(st.in_names, st.rows[r]) if n.endswith("_EXT")}
        want = dict(zip((name[n.removesuffix("_PIN")] for n in st.out_names), next(exp))) if st.sample[r + 2] else {}
        for p, c in row.items():
            ok = int(c) == tester[p] and want.get(p, "x") == "x" if c in "01" else \
                want.get(p, "x") == {"L": "0", "H": "1", "Z": "x"}[c] and tester[p] == 0
            if not ok:
                bad.append(f"vector {k} {p}: {c}, tester {tester[p]}, expected {want.get(p)}")
    return bad


def bitbang_load(ex, tb: Path, binary: bytes) -> tuple[int, int]:
    """tb/bitbang.mem for fabtest_ports_tb: a reset and the .bin through s_clk / s_data. (clocks, lines)"""
    from fabtest import cfgtest
    s = cfgtest.Stim(["CLK", *ex.PORT_INS])
    s.reset()
    s.bitbang([int.from_bytes(binary[i:i + 4], "big") for i in range(0, len(binary), 4)])
    rows, _ = s.arrays()
    return ex.write_port_vectors(tb / "bitbang", [], SimpleNamespace(in_names=s.ins, rows=rows), ["xx"] * s.clocks)


def main() -> None:
    import tomllib
    works = sorted(p for p in (ROOT / "build" / "fabtest").glob("F1-*") if (p / "synth" / "netlist.json").exists())
    if not works or not shutil.which("iverilog"):
        print(f"test_pins_icarus: SKIP ({'no Icarus' if works else 'no F1 work dir'})")
        sys.exit(SKIP)
    from fabtest import export as ex, pipeline, spec
    from fabtest.export import stil
    from fabtest.sim import stimuli
    d = TEST_RUNS / "pins_rtl"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    sp = spec.load(works[0])
    opts = tomllib.loads((ROOT / "src/fabtest/suites/recommended.toml").read_text())["opts"]
    pipeline.route(sp, d, N, 2, False, sr_pulse=True, mem_init=True, opts={**opts, "pindir": 1, "wioreg": 1})
    # configs 1 and 2 get a second reset pulse: with wioreg=1 the pads let go one clock after it rises
    data = json.loads((d / "configs.json").read_text())
    for c in (1, 2):
        m = next(s for s in data["configs"][c].values() if "__rst" in s)
        m["__rst_at"] = [m.get("__rst_at", 0), m.get("__rst_at", 0) + 3]
    (d / "configs.json").write_text(json.dumps(data))
    ex.export(sp, works[0], d)   # checks every config against the gates (sim/pins.py)
    ff, bad = pipeline.model(sp), []
    out, tb = d / "export", d / "export" / "tb"
    m = json.loads((out / "manifest.json").read_text())
    names = [f"FF{c:02d}" for c in range(N)]
    if list(m["configs"]) != names or not all(v["checked_outputs"] for v in m["configs"].values()):
        bad.append(f"exported: {list(m['configs'])}, left out {m['left_out']}")
    for c, n in enumerate(names):
        bad += [f"{n}.vec: {b}" for b in check_vec(ex, stimuli.build_stim(ff, data, c), sp, out / "vectors" / f"{n}.vec")[:3]]
    r = subprocess.run(["bash", "run_icarus.sh"], cwd=tb, capture_output=True, text=True, timeout=900)
    print("  " + r.stdout.strip().replace("\n", "\n  "))
    if r.returncode or f"{N} of {N} pass" not in r.stdout:
        bad.append("run_icarus.sh")

    # the runs that need their own files: bitbang load, inverted values, a tester that never lets go
    n0, nv = names[0], m["configs"][names[0]]["vectors"]
    rows = [ln.split()[1] for ln in (out / "vectors" / f"{n0}.vec").read_text().splitlines() if ln.startswith("V ")]
    for f, rs in (("inverted", [r.translate(str.maketrans("LH", "HL")) for r in rows]),
                  ("holding", [r.translate(str.maketrans("LHZ", "100")) for r in rows])):
        (tb / f"{f}.mem").write_text("\n".join(ex.pad_bits(r)[::-1] for r in rs) + "\n")
    clocks, lines = bitbang_load(ex, tb, (out / "bitstreams" / f"{n0}.bin").read_bytes())
    (tb / "bb_tb.v").write_text(ex.testbench(sp, m["pins"]["pads"], None, "fabtest_ports_tb.v.in",
                                             {"@NP_MAX@": str(lines), "@NV_MAX@": "4096"}))
    subprocess.run(["iverilog", "-g2012", "-s", "fabtest_ports_tb", "-o", "bb.vvp", "-c", "files.f", "sram_sim.v", "bb_tb.v"],
                   cwd=tb, check=True, capture_output=True)
    par = ["fabtest_tb.vvp", f"+hex=../bitstreams/{n0}.hex", f"+nbytes={m['configs'][n0]['bytes']}", f"+nv={nv}"]
    with ThreadPoolExecutor(3) as pool:
        bb = pool.submit(vvp, tb, "bb.vvp", "+ports=bitbang.mem", f"+np={lines}", f"+clocks={clocks}",
                         f"+vec=../vectors/{n0}.mem", f"+nv={nv}")
        inv, hold = (pool.submit(vvp, tb, *par, f"+vec={f}.mem") for f in ("inverted", "holding"))
        print(f"  {n0} loaded through bitbang ({clocks} clocks): {bb.result()}")
        print(f"  {n0} inverted: {inv.result()}\n  {n0} tester holds its pads: {hold.result()[:90]}")
    if not bb.result().startswith("PASS"):
        bad.append("bitbang load")
    if not inv.result().startswith(f"FAIL {sum(1 for r in rows if set(r) & set('LH'))} mismatches"):
        bad.append("inverted values: every compared vector must fail")
    if not hold.result().startswith("FAIL the chip and the tester drive a pad"):
        bad.append("a tester that never lets go must fail")
    print("  " + stil.stil(sp, works[0], d, [names[1]]).strip().replace("\n", "\n  "))   # exits when it fails
    for b in bad:
        print("  " + b)
    print(f"test_pins_icarus: {'FAIL' if bad else 'pass'} ({N} configs: .vec, RTL replay, bitbang load, STIL)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
