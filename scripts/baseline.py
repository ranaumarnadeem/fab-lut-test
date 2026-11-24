#!/usr/bin/env python3
"""Baseline summary of a set of runs (read-only): one trackcmp per run against a base run.

  python3 scripts/baseline.py --work W --base RUN [--runs R1,R2,...] [--replicates R1,R2,...]
                              [--out results/<fabric>/b0_baseline] [--no-gates]

For every run (default: the base and every b0_* run with a finished fault simulation) it
records the coverage of all sampled faults and of the fabric without memories, the sha1 of
configs.json, the pass options, kept / left-out configs, and the full trackcmp output of
the run against the base. A run on another fault sample than the base (e.g. --sample 0) is
compared with itself, so its own tables are still printed. --replicates names the neutral
route replicates (the base is added): their mean, spread and pairwise churn against the base
give the noise level the tracks compare with. Writes <out>.json and <out>.txt. The X column
is the mean pad X share of the kept configs from the gates (from the model, marked m, with
--no-gates).
"""
from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


def _sample_key(run: Path) -> tuple:
    s = json.loads((run / "faultsim" / "sample.json").read_text())
    return s.get("seed"), s.get("n"), s.get("of")


def _trackcmp(work: Path, base: Path, run: Path, gates: bool) -> tuple[str, dict]:
    with tempfile.TemporaryDirectory() as td:
        js = Path(td) / "t.json"
        cmd = [sys.executable, str(ROOT / "scripts" / "trackcmp.py"), "--work", str(work),
               "--base", str(base), "--run", str(run), "--json", str(js)] + ([] if gates else ["--no-gates"])
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"baseline: trackcmp {base.name} -> {run.name} failed:\n{r.stdout}{r.stderr}")
        return r.stdout, json.loads(js.read_text())["pairs"][0]


def main() -> int:
    args = sys.argv[1:]
    opt, flags, i = {}, set(), 0
    while i < len(args):
        if args[i] in ("--work", "--base", "--runs", "--replicates", "--out") and i + 1 < len(args):
            opt[args[i]] = args[i + 1]
            i += 2
        elif args[i] == "--no-gates":
            flags.add(args[i])
            i += 1
        else:
            raise SystemExit(f"baseline: unknown argument {args[i]} (see the docstring)")
    if "--work" not in opt or "--base" not in opt:
        print(__doc__)
        return 2
    from fabtest.paths import RESULTS
    work = Path(opt["--work"]).resolve()
    res = RESULTS / work.name
    base = res / opt["--base"]
    if "--runs" in opt:
        names = [n for n in opt["--runs"].split(",") if n]
    else:
        names = sorted(p.name for p in res.glob("b0_*") if (p / "faultsim" / "configs.json").exists())
    if base.name not in names:
        names.insert(0, base.name)
    out = Path(opt.get("--out") or res / "b0_baseline")
    bkey = _sample_key(base)
    T: list[str] = [f"baseline: work {work}", f"baseline: base run {base.name} (sample seed {bkey[0]}, "
                    f"{bkey[1] or bkey[2]} of {bkey[2]} faults)", ""]
    J: dict = {"work": str(work), "base": base.name, "runs": {}}
    rows = []
    for n in names:
        r = res / n
        cj = (r / "configs.json").read_bytes()
        d = json.loads(cj)
        same = _sample_key(r) == bkey
        text, p = _trackcmp(work, base if same else r, r, "--no-gates" not in flags)
        e = {"sha1": hashlib.sha1(cj).hexdigest(), "passes": d.get("passes", []),
             "sample": dict(zip(("seed", "n", "of"), _sample_key(r))), "compared_with": p["base"],
             "faults": p["faults"], "drop": p["drop"]["run"],
             "all": p["all"]["run"], "without_memories": p["without_memories"]["run"],
             "without_memories_faults": p["without_memories"]["faults"],
             "excluded": p["without_memories"]["excluded"],
             "vs_base": {k: p["all"][k] for k in ("gained", "lost", "net", "z")} if same else None,
             "vs_base_without_memories": {k: p["without_memories"][k] for k in ("gained", "lost", "net", "z")} if same else None,
             "kept": p["run_configs"]["kept"], "left_out": p["run_configs"]["left_out"],
             "x_model_mean": p["run_configs"].get("x_model_mean"), "x_gates_mean": p["run_configs"].get("x_gates_mean"),
             "tester_us": p["run_configs"].get("tester_us"), "trackcmp": p}
        J["runs"][n] = e
        rows.append((n, e))
        T += [f"==== {n}" + ("" if same else f" (own sample: compared with itself)"), text.rstrip(), ""]
    S = ["run                    configs kept  all %        w/o mem %     net vs base (w/o mem)  X gates %  sha1"]

    def pc(k: int, n: int, ci: float, exact: bool) -> str:
        return f"{100 * k / max(n, 1):6.2f}" + (" exact" if exact else f"+-{ci:.2f}")
    for n, e in rows:
        vb = e["vs_base_without_memories"]
        ex = e["sample"]["n"] == e["sample"]["of"]   # --sample 0: every fault, no sampling error
        S.append(f"{n:22s} {len(e['kept']):4d}/{len(e['kept']) + len(e['left_out']):<4d} "
                 f"{pc(e['all'][0], e['faults'], e['all'][2], ex)}  "
                 f"{pc(e['without_memories'][0], e['without_memories_faults'], e['without_memories'][2], ex)}  "
                 + (f"{vb['net']:+5d} (z {vb['z']:+.2f})      " if vb else "  (other sample)      ")
                 + f"{e['x_gates_mean'] if e['x_gates_mean'] is not None else str(e['x_model_mean']) + ' m':>8}"
                 f"   {e['sha1'][:12]}")
    reps = [x for x in opt.get("--replicates", "").split(",") if x]
    if reps:
        reps = [base.name] + [x for x in reps if x != base.name]
        a = [J["runs"][x]["all"][1] for x in reps]
        m = [J["runs"][x]["without_memories"][1] for x in reps]

        def sd(v):
            mu = sum(v) / len(v)
            return mu, math.sqrt(sum((x - mu) ** 2 for x in v) / (len(v) - 1)) if len(v) > 1 else 0.0
        (ma, sa), (mm, sm) = sd(a), sd(m)
        churn = [J["runs"][x]["vs_base"] for x in reps[1:]]
        J["replicates"] = {"runs": reps, "all_mean": round(ma, 3), "all_sd": round(sa, 3),
                           "all_min": min(a), "all_max": max(a), "wom_mean": round(mm, 3), "wom_sd": round(sm, 3),
                           "wom_min": min(m), "wom_max": max(m), "churn_vs_base": churn}
        S += ["", f"neutral replicates {', '.join(reps)}:",
              f"  all {ma:.2f}% (sd {sa:.2f}, {min(a):.2f} .. {max(a):.2f}); without memories {mm:.2f}% "
              f"(sd {sm:.2f}, {min(m):.2f} .. {max(m):.2f})",
              "  churn against the base: " + "; ".join(f"{x}: +{c['gained']} / -{c['lost']} (net {c['net']:+d}, z {c['z']:+.2f})"
                                                     for x, c in zip(reps[1:], churn))]
    T = T[:3] + S + [""] + T[3:]
    out.with_suffix(".json").write_text(json.dumps(J, indent=1) + "\n")
    out.with_suffix(".txt").write_text("\n".join(T) + "\n")
    print("\n".join(S))
    print(f"baseline: {out.with_suffix('.json')}, {out.with_suffix('.txt')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
