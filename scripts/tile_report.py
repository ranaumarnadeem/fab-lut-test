#!/usr/bin/env python3
"""Tables from the Stage 0b tile testbench results (scripts/tile_exp.py npz files).

  tile_report.py <tile> <set> [<set> ...] [--residue SET] [--missed CSV] [--compact SET]
A set may be a union: B+M. Per family (BEL-pin mux group, jump muxes, output muxes, pass
muxes, select latches, legs): faults and detected (strict D) per set.
  --residue SET   the undetected faults of a set by family and mux, with the SAT verdict when
                  results/sm0/tiles/<tile>_sat_<SET>.json exists
  --missed CSV    the rows of the miss list (results/sm0/missed_sm.csv) of this tile type, folded
                  to the representative instance: rows detected per set
  --compact SET   greedy choice of the set's mini-configs: how many reach its coverage
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tilebench as tb  # noqa: E402
import tile_exp as te  # noqa: E402

GROUP = {"rf": "RegFile", "ram": "RAM_IO", "dsp": "DSP"}


def group(o: str) -> str:
    o = re.sub(r"^pass:", "", o)
    o = re.sub(r"\[\d+\]$", "", o)
    o = re.sub(r"_[IO]\d$", "", o)
    return re.sub(r"\d+$", "", o)


def families(win: tb.Win) -> dict:
    """flat bit -> (family, mux, role) for the sm population, ("sel", bit) for the selects."""
    own = win.owners()
    fam = {}
    for b, (t, o, role) in own.items():
        if o.startswith("pass:"):
            fam[b] = (f"pass {group(o)}", o[5:], role)
            continue
        m = win.muxes[(t, o)]
        if m.sink == "bel_input":
            f = f"pin {group(o)}"
        elif m.sink == "jump":
            f = "jump"
        else:
            f = "pin (top2bot)" if o.startswith("top2bot") else "out"
        fam[b] = (f, o, role)
    for (t, o, i), b in win.sel_bit.items():
        m = win.muxes.get((t, o))
        if m is None:
            continue
        f = "sel pin" if m.sink == "bel_input" or o.startswith("top2bot") else "sel jump" if m.sink == "jump" \
            else "sel out"
        fam.setdefault(("sel", b), (f, o, f"S{i}"))
    return fam


def load(tag: str, name: str):
    z = np.load(te.OUT / f"{tag}_{name}.npz", allow_pickle=False)
    return z["bit"], z["pol"], z["pop"], z["st"], json.loads(str(z["meta"])), \
        (z["steps"] if "steps" in z else None)


def load_union(tag: str, s: str):
    st_all, meta_all, steps_all = [], [], []
    for p in s.split("+"):
        bit, pol, pop, st, meta, steps = load(tag, p)
        st_all.append(st)
        meta_all += meta if meta else [{}] * st.shape[1]
        steps_all += list(steps) if steps is not None else [0] * st.shape[1]
    return bit, pol, pop, np.concatenate(st_all, axis=1), meta_all, steps_all


def key_fam(fam: dict, b: int, pop: str):
    if pop == "sm":
        return fam.get(int(b), ("?", "?", "?"))
    if pop == "sel":
        return fam.get(("sel", int(b)), ("sel ?", "?", "?"))
    return ("leg (border net)", "", "")


def fold(ctx, tag: str, path: Path) -> list:
    """Miss-list rows of this tile type -> (row, flat bit on the representative instance, polarity)."""
    out = []
    for r in csv.DictReader(path.open()):
        if r["tile_group"] != GROUP[tag]:
            continue
        n = r["net"]
        if tag == "rf":
            n = re.sub(r"^Tile_X\d+Y\d+_RegFile\.", "Tile_X3Y5_RegFile.", n)
        elif tag == "ram":
            n = re.sub(r"^Tile_X(\d+)Y(\d+)_RAM_IO\.",
                       lambda m: f"Tile_X9Y{7 if int(m.group(2)) % 2 else 8}_RAM_IO.", n)
        else:
            n = re.sub(r"^Tile_X\d+Y\d+_DSP\.", "Tile_X6Y5_DSP.", n)
        out.append((r, ctx.nl.net_bit.get(n), int(r["polarity"])))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("tile")
    ap.add_argument("sets", nargs="+")
    ap.add_argument("--residue")
    ap.add_argument("--missed")
    ap.add_argument("--compact")
    ap.add_argument("--work", default=os.environ.get("DEMO_WORK"))
    ap.add_argument("--max", type=int, default=60)
    a = ap.parse_args()
    ctx = tb.Ctx(a.work)
    win = te.window(ctx, a.tile)
    fam = families(win)
    data = {}
    for s in a.sets + [x for x in (a.residue, a.compact) if x and x not in a.sets]:
        bit, pol, pop, st, meta, steps = load_union(a.tile, s)
        data[s] = (bit, pol, pop, (st == "D").any(axis=1), (st == "P").any(axis=1), st, meta, steps)
    bit, pol, pop = data[a.sets[0]][:3]
    fams = [key_fam(fam, b, p)[0] for b, p in zip(bit, pop)]
    order = sorted(set(fams), key=lambda f: (f.startswith("sel"), f.startswith("leg"), f))
    print(f"### {a.tile}: detected (strict D) per family\n")
    print("| family | faults | " + " | ".join(a.sets) + " |")
    print("|---|---:|" + "---:|" * len(a.sets))
    for f in order + ["all sm"]:
        m = np.array([(x == f) if f != "all sm" else (p == "sm") for x, p in zip(fams, pop)])
        row = [f, str(int(m.sum()))]
        for s in a.sets:
            d = int(data[s][3][m].sum())
            row.append(f"{d} ({100 * d / max(1, m.sum()):.1f}%)")
        print("| " + " | ".join(row) + " |")
    info = ["mini-configs"] + [str(data[s][5].shape[1]) for s in a.sets]
    cyc = ["vector cycles each"] + ["/".join(sorted({str(m.get("cycles", "?")) for m in data[s][6]})) for s in a.sets]
    pads = ["signals driven"] + ["/".join(sorted({str(m.get("pads", "?")) for m in data[s][6]})) for s in a.sets]
    for r in (info, cyc, pads):
        print("| " + r[0] + " | | " + " | ".join(r[1:]) + " |")
    if a.missed:
        rows = fold(ctx, a.tile, Path(a.missed))
        idx = {(int(b), int(p)): k for k, (b, p, q) in enumerate(zip(bit, pol, pop)) if q == "sm"}
        nf = [r for r, b, p in rows if b is None or (b, p) not in idx]
        ok = [(r, idx[(b, p)]) for r, b, p in rows if b is not None and (b, p) in idx]
        print(f"\n### {a.tile}: the {len(rows)} missed rows of {GROUP[a.tile]} folded to the representative "
              f"instance ({len({k for _, k in ok})} distinct faults, {len(nf)} not in the sm population)\n")
        print("| family | class | rows | " + " | ".join(a.sets) + " |")
        print("|---|---|---:|" + "---:|" * len(a.sets))
        c = Counter((fams[k], r["class"]) for r, k in ok)
        tot = Counter()
        for (f, cl), n in sorted(c.items()):
            row = [f, cl, str(n)]
            for s in a.sets:
                d = sum(1 for r, k in ok if fams[k] == f and r["class"] == cl and data[s][3][k])
                tot[s] += d
                row.append(str(d))
            print("| " + " | ".join(row) + " |")
        print("| all | | " + str(len(ok)) + " | " +
              " | ".join(f"{tot[s]} ({100 * tot[s] / max(1, len(ok)):.1f}%)" for s in a.sets) + " |")
        for r in nf[:5]:
            print("  not found:", r["net"], r["site_kind"])
    if a.residue:
        det, anyp = data[a.residue][3], data[a.residue][4]
        satp = te.OUT / f"{a.tile}_sat_{a.residue}.json"
        sat = json.loads(satp.read_text()) if satp.exists() else {}
        c = Counter()
        rows = []
        for k in np.nonzero(~det)[0]:
            f, o, role = key_fam(fam, bit[k], pop[k])
            sv = sat.get(f"{int(bit[k])}:{int(pol[k])}", ["", ""])
            verdict = {"U": f"proven untestable ({sv[1]})", "T": "testable in the window (SAT)",
                       "C": "not decided"}.get(sv[0], "no SAT run")
            c[(f, "X only" if anyp[k] else "no effect", verdict)] += 1
            rows.append((f, o, role, f"SA{pol[k]}", "P" if anyp[k] else "U", sv[0],
                         min(ctx.names_of[int(bit[k])], key=len).split(".", 1)[-1][-60:]))
        print(f"\n### {a.tile}: residue of {a.residue}: {int((~det).sum())} faults\n")
        print("| family | seen | SAT on the window | faults |")
        print("|---|---|---|---:|")
        for (f, w, v), n in sorted(c.items()):
            print(f"| {f} | {w} | {v} | {n} |")
        print()
        for r in sorted(rows)[:a.max]:
            print("   ", *r)
    if a.compact:
        _, _, pop_c, det, _, st, meta, steps = data[a.compact]
        m = pop_c == "sm"
        D = (st[m] == "D")
        left = D.any(axis=1)
        total = int(left.sum())
        picked, cov = [], []
        while left.any():
            gain = (D & left[:, None]).sum(axis=0)
            j = int(gain.argmax())
            picked.append(j)
            left &= ~D[:, j]
            cov.append(total - int(left.sum()))
        print(f"\n### {a.tile}: greedy choice within {a.compact} (sm faults, {total} detected by all "
              f"{D.shape[1]} mini-configs)\n")
        print("| share of the set's coverage | mini-configs | vector cycles | kernel steps (with config write) |")
        print("|---:|---:|---:|---:|")
        for share in (0.9, 0.95, 0.99, 0.999, 1.0):
            k = next(i for i, x in enumerate(cov) if x >= share * total) + 1
            print(f"| {100 * share:.1f}% | {k} | {sum(meta[j].get('cycles', 0) for j in picked[:k])} | "
                  f"{sum(int(steps[j]) for j in picked[:k])} |")


if __name__ == "__main__":
    main()
