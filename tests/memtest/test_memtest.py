#!/usr/bin/env python3
"""fabtest memtest on the demo.

  python3 tests/memtest/test_memtest.py

Always: the data patterns separate every pair of bits, the fault list, the pin cells and pads
of the demo, a fabric without BlockRAM. With autoMBIST, nextpnr, yosys and Icarus (else SKIP):
solid words alone miss every short inside a word and find the stuck-at faults; the command
builds the test, finds two faults of every type and names their BlockRAM; the port config finds
every port logic fault but the 16 per BlockRAM that no input can show (SKIP without an up-to-date
fabtest synth of the demo); a second call keeps the build; the last vector is done = 1 and
nothing else.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import ROOT, SKIP, TEST_RUNS, demo_work  # noqa: E402

from fabtest import memtest, spec  # noqa: E402

BASE = TEST_RUNS / "memtest"
fails: list[str] = []


def check(ok: bool, what: str) -> None:
    if not ok:
        fails.append(what)


def unit(s) -> None:
    w = [int(p, 16) for p in memtest.PATTERNS]
    check(all(any((x >> a ^ x >> b) & 1 for x in w) for a in range(16) for b in range(a)),
          "the patterns separate every pair of bits of a word")
    fl = memtest.fault_list(7, 50, 1)
    check(fl == memtest.fault_list(7, 50, 1) and len(fl) == 50 * len(memtest.KINDS), "fault list: repeatable")
    check(all(fa != fo and fb != fn and fb // 16 == fn // 16 for _, _, fa, fb, fo, fn in fl),
          "fault list: another word, another bit of the same half")
    text, known = memtest.ram_pins(s), {f"{t}.{re.sub(r'_[IO][0-9]$', '', p[0])}" for t, _, _, p in memtest.bels(s)}
    cells = re.findall(r'BEL="([^"]+)"', text)
    check(len(cells) == 7 * 22 == len(set(cells)) and set(cells) <= known, f"pin cells: {len(cells)} of 154, each BEL once")
    check([k for k, _ in memtest.pads(s)] == list(range(28)), "28 pads in order")
    t = memtest.top(s, 7)
    check(memtest.port_core(7, 0).count("assign bad = fail;") == 1, "too few pads: fail instead of the flags")
    check(t.count(".T(1'b0)") == 9 and t.count(".T(1'b1)") == 19, "only done, fail and the 7 flags are driven")
    none = SimpleNamespace(d={"top": {"macros": []}})
    check("nothing to test" in memtest.memtest(none, Path("no_ram")), "a fabric without BlockRAM")


def solid_words(s, t: dict) -> None:
    """The controller with pattern 0000 only: no short inside a word is found."""
    out = BASE / "solid"
    shutil.rmtree(out, ignore_errors=True)
    b = out / "build"
    b.mkdir(parents=True)
    wrapper, files = memtest.controller(t, 7, ["0000"], out / "src")
    (out / "core.v").write_text(memtest.core(7, wrapper, 7))
    memtest.sim_netlist(s, t, "S0", b, [out / "core.v", *files], 7)
    rows = memtest.trace(t, "S0", b, 7)
    man = {"inputs": "test", "brams": list(range(7)), "pins": {"bad": {"flag": 1}},
           "configs": {"S0": {"patterns": ["0000"], "vectors": len(rows)}}}
    k = memtest.inject(out, man, 4, 1, 4)["kinds"]
    check(k["7"]["detected"] == 0, f"solid words: {k['7']['detected']} of 4 shorts found, expected none")
    check(k["1"]["detected"] == k["2"]["detected"] == 4, "solid words: every stuck-at fault found")


def command(w: Path) -> str:
    """The command; returns why the port logic was not graded, if so."""
    env = dict(os.environ, FABTEST_RESULTS=str(BASE / "results"))
    shutil.rmtree(BASE / "results", ignore_errors=True)
    cmd = [str(ROOT / "scripts" / "fabtest"), "memtest", str(w), "--inject", "2", "--jobs", "4"]
    r = subprocess.run(cmd, capture_output=True, text=True, env=env)
    check(r.returncode == 0 and "18 of 18" in r.stdout, "memtest --inject 2: every fault found\n" + (r.stdout + r.stderr)[-1500:])
    if r.returncode:
        return ""
    ex = BASE / "results" / w.name / "memtest" / "export"
    man = json.loads((ex / "manifest.json").read_text())
    for c in ("MT0", "MP0"):
        vec = [x for x in (ex / "vectors" / f"{c}.vec").read_text().splitlines() if x.startswith("V ")]
        check(vec[-1] == "V 11 1" + "0" * 8 and len(vec) == man["configs"][c]["vectors"], f"{c}, the last vector: done only")
    check(len(man["pins"]["bad"]) == 7, "one flag per BlockRAM")
    t0 = (ex / "manifest.json").stat().st_mtime_ns
    r = subprocess.run([*cmd, "--ports"], capture_output=True, text=True, env=env)
    check("up to date" in r.stdout and (ex / "manifest.json").stat().st_mtime_ns == t0, "a second call keeps the build")
    if r.returncode and "run fabtest synth" in r.stderr:
        return r.stderr.strip().splitlines()[-1]
    check(r.returncode == 0, "memtest --ports\n" + (r.stdout + r.stderr)[-1500:])
    if r.returncode:
        return ""
    p = json.loads((ex.parent / "ports" / "faults.json").read_text())
    check(all(v == {"faults": 1864, "detected": 1848} for v in p["brams"].values()) and len(p["brams"]) == 7,
          f"port logic: 1848 of 1864 in each BlockRAM, got {p['brams']}")
    check(len({(x.split(".", 1)[1], pol) for x, pol in p["missed"]}) == 16, "port logic: the same 16 missed in each BlockRAM")
    return ""


def main() -> None:
    w = demo_work()
    s = spec.load(w)
    unit(s)
    why, what = "", "unit checks pass; SKIP the rest"
    try:
        t = memtest._tools()
        with tempfile.TemporaryDirectory() as tmp:
            memtest.controller(t, 1, memtest.PATTERNS, Path(tmp))
    except SystemExit as e:
        why = str(e).splitlines()[0]
    if not why:
        solid_words(s, t)
        why, what = command(w), "storage checks pass; SKIP the port logic"
    for f in fails:
        print("  FAIL " + f)
    if why and not fails:
        print(f"test_memtest: {what} ({why})")
        sys.exit(SKIP)
    print(f"test_memtest: {'pass' if not fails else 'FAIL'} ({len(fails)} failures)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
