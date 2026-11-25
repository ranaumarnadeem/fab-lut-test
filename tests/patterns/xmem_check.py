#!/usr/bin/env python3
"""route --opt meminit=2 / rst2 and fabtest xreport on the F1 validation fabric.

  python3 tests/patterns/xmem_check.py [--work build/fabtest/F1-<hash>]

Routes 2 configs with --mem-init --opt meminit=2 --opt idx0=11 (config 0: byte write and the
output register, config 1: 32-bit write and the output register) into build/tests/xmem/ and
checks: the pulse vector (8 and 2) and the init lengths (8 and 2) in the configs; xreport
finds no pad X after the pulse and at most the init share before it; a second route with
--opt rst2=30 has "__rst_at" [8, 30] / [2, 30] and the reset pad 1 in both vectors.
SKIP (77) when no F1 work dir is there.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from common import ROOT, SKIP, TEST_RUNS  # noqa: E402


def route(work: Path, base: Path, name: str, extra: list) -> dict:
    env = dict(os.environ, FABTEST_RESULTS=str(base))
    r = subprocess.run([str(ROOT / "scripts" / "fabtest"), "route", str(work), "--configs", "2",
                        "--run", name, "--mem-init", "--opt", "meminit=2", "--opt", "idx0=11", *extra],
                       capture_output=True, text=True, env=env)
    if r.returncode != 0:
        print((r.stdout + r.stderr)[-2500:])
        raise SystemExit(f"xmem_check: route {name} failed")
    return json.loads((base / work.name / name / "configs.json").read_text())


def rfinit_check() -> list[str]:
    """rfinit=1 role choice (fab_router.rf_init_roles) on made-up pads: a pad that has a
    BlockRAM role keeps it, the other bit gets a different counter role, one pad on both bits
    counts alone, a write-enable role (all 1) on an address pad is a miss."""
    from types import SimpleNamespace
    from fabtest.patterns.config import fab_router as fr
    cfg = SimpleNamespace(mem_init={"pa": [j & 1 for j in range(8)], "we": [1] * 8})
    miss = fr.rf_init_roles(cfg, [["pa", "p1"], ["p1", "p2"], ["p3", "p3"], [None, None], ["we", None]])
    want = {"pa": [j & 1 for j in range(8)], "p1": [(j >> 1) & 1 for j in range(8)],
            "p2": [j & 1 for j in range(8)], "p3": [j & 1 for j in range(8)]}
    bad = [f"rfinit: {q} role {cfg.mem_init.get(q)} (want {r})" for q, r in want.items() if cfg.mem_init.get(q) != r]
    if miss != 1:
        bad.append(f"rfinit: {miss} RegFiles missing a word (want 1: the write-enable pad)")
    # two BlockRAMs, the default roles (1, 2, 4) on both, two RegFiles on their address pads and
    # on their even pads: bram_triples gives the second BlockRAM other masks, still independent
    n = fr.MEM_INIT_N
    dflt = {0: [j & 1 for j in range(n)], 1: [(j >> 1) & 1 for j in range(n)], 2: [(j >> 2) & 1 for j in range(n)]}
    cfg = SimpleNamespace(mem_init={f"{x}{k}": dflt[i] for k in range(2) for i, x in enumerate("aeo")})
    miss = fr.rf_init_roles(cfg, [["a0", "a1"], ["e0", "e1"]], [["a0", "e0", "o0"], ["a1", "e1", "o1"]])
    for k in range(2):
        combos = {tuple(cfg.mem_init[f"{x}{k}"][j] for x in "aeo") for j in range(n)}
        if len(combos) != 8:
            bad.append(f"rfinit: BlockRAM {k} roles give {len(combos)} of 8 combinations")
    if cfg.mem_init["a0"] != dflt[0] or miss:
        bad.append(f"rfinit: BlockRAM 0 roles changed or {miss} RegFiles missing a word (want 0)")
    # a free pad f on two RegFiles, [f, g] (g free) and [f, h] (h has role j & 1): rfinit=1 gives
    # f the first role (a miss on [f, h]), rfinit=2 chooses the free pads together (no miss)
    for v, want_miss in ((1, 1), (2, 0)):
        fr.OPTS = {"rfinit": v}
        try:
            cfg = SimpleNamespace(mem_init={"h": [j & 1 for j in range(n)]})
            miss = fr.rf_init_roles(cfg, [["f", "g"], ["f", "h"]])
        finally:
            fr.OPTS = {}
        if miss != want_miss:
            bad.append(f"rfinit={v}: {miss} RegFiles missing a word (want {want_miss})")
    return bad


def main() -> None:
    args = sys.argv[1:]
    works = [Path(args[args.index("--work") + 1])] if "--work" in args else \
        sorted((ROOT / "build" / "fabtest").glob("F1-*"))
    works = [w for w in works if (w / "spec.json").exists() and (w / "synth" / "netlist.json").exists()]
    if not works:
        print("xmem_check: SKIP (no F1 work dir: tests/fabrics/test_fabrics.py F1 makes one)")
        sys.exit(SKIP)
    work = works[0]
    base = TEST_RUNS / "xmem"
    if base.exists():
        shutil.rmtree(base)
    bad = []
    d = route(work, base, "mi2", [])
    for c, (want_at, want_n) in enumerate(((8, 8), (2, 2))):
        ats = [s["__rst_at"] for s in d["configs"][c].values() if "__rst" in s]
        lens = {len(b) for s in d["configs"][c].values() for b in s.get("__ini", {}).values()}
        if ats != [want_at] or lens != {want_n}:
            bad.append(f"config {c}: pulse {ats}, init lengths {sorted(lens)} (want {want_at}, {want_n})")
    from fabtest import spec as specmod
    from fabtest.sim import xdiag
    os.environ["FABTEST_RESULTS"] = str(base)
    _text, out = xdiag.xreport(specmod.load(work), work, base / work.name / "mi2")
    for e in out:
        if e["x_vectors_after_pulse"] or e["x_model"] > 100 * e["rst_at"] / e["vectors"] + 1e-9:
            bad.append(f"{e['config']}: X after the pulse {e['x_vectors_after_pulse']}, share {e['x_model']}")
    d2 = route(work, base, "rst2", ["--opt", "rst2=30"])
    from fabtest import pipeline
    from fabtest.sim import stimuli
    ff = pipeline.model(specmod.load(work))
    for c, want in enumerate(([8, 30], [2, 30])):
        sels, _o, _l = stimuli.config_setup(ff, d2, c)
        ats = [s["__rst_at"] for s in sels.values() if "__rst" in s]
        j = stimuli.reset_pad(ff, sels)
        ones = [k for k, v in enumerate(stimuli.config_vectors(ff, d2, c, sels)) if (v >> j) & 1]
        if ats != [want] or ones != want:
            bad.append(f"rst2 config {c}: __rst_at {ats}, reset pad 1 in {ones} (want {want})")
    bad += rfinit_check()
    print(f"  {work.name}: meminit=2 pulses / init lengths, xreport ({len(out)} configs), rst2, rfinit roles")
    for b in bad:
        print(f"  FAIL {b}")
    print(f"xmem_check: {'pass' if not bad else 'FAIL'}")
    sys.exit(0 if not bad else 1)


if __name__ == "__main__":
    main()
