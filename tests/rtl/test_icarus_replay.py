#!/usr/bin/env python3
"""RTL gate: exported test configs replay on the generated eFPGA_top RTL (Icarus Verilog).

  python3 tests/rtl/test_icarus_replay.py [--only 0,1] [--configs-from JSON]

Exports the configs into a scratch run (build/tests/rtl) and runs its tb/run_icarus.sh: the
bitstream is loaded through the ConfigFSM (SelfWriteData), the vectors applied, and every
expected output checked. Then two runs of the first config that must FAIL with exit status 1
(the testbench cannot pass silently): every checked output expected inverted, and the load
without the pause after each frame (REVIEW 1.1, E5). About 75 s per run on the demo.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import SETS, TEST_RUNS, demo_work  # noqa: E402


def main() -> None:
    args = sys.argv[1:]
    opt = {k: args[i + 1] for i, k in enumerate(args) if k.startswith("--")}
    only = [int(v) for v in opt.get("--only", "0,1").split(",")]
    from fabtest import export, spec
    w = demo_work()
    run = TEST_RUNS / "rtl"
    if run.exists():
        shutil.rmtree(run)
    run.mkdir(parents=True)
    shutil.copy(opt.get("--configs-from", SETS["v3"]), run / "configs.json")
    export.export(spec.load(w), w, run, only=only)
    r = subprocess.run([str(run / "export" / "tb" / "run_icarus.sh")], capture_output=True, text=True)
    print(r.stdout[-3000:], r.stderr[-2000:], sep="")
    ok = r.returncode == 0 and r.stdout.count("PASS") == len(only)
    neg = negatives(run, f"FF{only[0]:02d}") if ok else []
    for n in neg:
        print("  " + n)
    ok = ok and not neg
    print(f"test_icarus_replay: {'pass' if ok else 'FAIL'} ({len(only)} configs, 2 runs that must fail)")
    sys.exit(0 if ok else 1)


def negatives(run: Path, name: str) -> list[str]:
    """Runs of config `name` that must fail; the problems (empty: both failed as they must)."""
    import json
    from fabtest import export
    ex = run / "export"
    tb = ex / "tb"
    m = json.loads((ex / "manifest.json").read_text())
    c = m["configs"][name]
    lines = (ex / "vectors" / f"{name}.vec").read_text().splitlines()
    ins = next(ln for ln in lines if ln.startswith("INPUTS ")).split()[1:]
    outs = next(ln for ln in lines if ln.startswith("OUTPUTS ")).split()[1:]
    flip = str.maketrans("01", "10")
    table = [(ln.split()[1], ln.split()[2].translate(flip)) for ln in lines if ln.startswith("V ")]
    export.write_vectors(tb / "neg_expect", name, ins, outs, table, m["load"])
    t0 = (tb / "fabtest_tb.v").read_text()
    idle = f"IDLE = {m['load']['idle_clocks_after_frame']}"
    assert idle in t0, idle
    (tb / "neg_tb.v").write_text(t0.replace(idle, "IDLE = 0"))
    cases = {"expected outputs inverted": ("fabtest_tb.vvp", "neg_expect.mem"),
             "no pause after a frame": ("neg_tb.vvp", f"../vectors/{name}.mem")}
    subprocess.run(["iverilog", "-g2012", "-s", "fabtest_tb", "-o", "neg_tb.vvp", "-c", "files.f", "sram_sim.v",
                    "neg_tb.v"], cwd=tb, check=True, capture_output=True)
    bad = []
    for what, (vvp, mem) in cases.items():
        r = subprocess.run(["vvp", "-n", vvp, f"+hex=../bitstreams/{name}.hex", f"+vec={mem}",
                            f"+nbytes={c['bytes']}", f"+nv={c['vectors']}"], cwd=tb, capture_output=True, text=True)
        res = next((ln for ln in r.stdout.splitlines() if ln.startswith(("PASS", "FAIL"))), "no result")
        print(f"  {what}: {res} (exit status {r.returncode})")
        if r.returncode == 0 or not res.startswith("FAIL"):
            bad.append(f"{what}: did not fail ({res}, exit status {r.returncode})")
    return bad


if __name__ == "__main__":
    main()
