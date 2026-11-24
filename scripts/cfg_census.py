#!/usr/bin/env python3
"""Config-bit census of a run (read-only): every tile config bit that is 0 in all configs or
1 in all configs of the run, grouped by feature. A bit that never takes one of its values is
an undetectable ConfigMem latch fault plus untested logic behind it: the fabric-independent
measure of "features no config uses".

  python3 scripts/cfg_census.py --work W --run RUN [--run RUN2 ...] [--json out.json] [--bits]

RUN: a run name in results/<fabric>/ or a run directory (its configs.json). The config words
are built as the fault simulation builds them (stimuli.config_setup, stimuli.lut_bits, the
tile type's config_word). Features:
  LUT4AB: LUT table, ff bit (output mux), I0 mux (Ci), reset value, MUX8LUT mode, other BEL
  bits, EN / SR muxes (L*_EN, L*_SR), J_EN / J_SR muxes, switch matrix;
  W_IO: Config_access bits, switch matrix; other tile types: switch matrix, BEL config bits.
Per feature: bits (tiles x bits), never set (0 in all), never cleared (1 in all), both.
--bits also lists the never set / never cleared bits of the small features (all but LUT
table and switch matrix) per tile type and bit.
"""
from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

ENSR = re.compile(r"^L[A-H]_(EN|SR)$")
JENSR = re.compile(r"^J_(EN|SR)_BEG\d$")


def run_path(results: Path, r: str) -> Path:
    p = Path(r)
    return p if (p / "configs.json").exists() else results / r


def bit_features(ff) -> dict:
    """tile type -> tile bit -> (feature, detail)."""
    from fabtest.model import configs as cell
    from fabtest.model import sm_configs as sc
    from fabtest.model import wio_model as wm
    out = {}
    for typ in sorted(set(ff.types.values())):
        f = {}
        if typ == "LUT4AB":
            for o, m in sc.MUXES.items():
                name = "EN / SR mux" if ENSR.match(o) else "J_EN / J_SR mux" if JENSR.match(o) else "switch matrix"
                for s in m.sel:
                    f[s.tile_bit] = (name, f"{o}.{s.pin}")
            for bel, (lo, hi) in sc.TILE.bels.items():
                m = re.match(r"Inst_L([A-H])_LUT4c", bel)
                for b in range(lo, hi + 1):
                    k = b - lo
                    if m:
                        x = m.group(1)
                        name = ("LUT table" if k < 16 else "ff bit" if k == cell.FF_BIT else
                                "I0 mux (Ci)" if k == cell.I0MUX_BIT else "reset value" if k == cell.RV_BIT else "LUT other")
                        f[b] = (name, f"L{x}[{k}]")
                    else:
                        f[b] = ("MUX8LUT mode" if "MUX8" in bel.upper() else "other BEL", f"{bel}[{k}]")
            bits = sc.TILE.configmem
        elif typ == "W_IO":
            for o, m in wm.MUXES.items():
                for s in m.sel:
                    f[s.tile_bit] = ("switch matrix", f"{o}.{s.pin}")
            for k in range(wm.N_CBITS):
                f[k] = ("Config_access", f"cbit{k}")
            bits = wm.TILE.configmem
        else:
            gt = ff.gen[typ]
            for o, m in gt.muxes.items():
                for s in m.sel:
                    f[s.tile_bit] = ("switch matrix", f"{o}.{s.pin}")
            bits = gt.configmem
        for b in bits:
            f.setdefault(b, ("BEL config", f"bit{b}"))
        if bits:
            out[typ] = f
    return out


def words(ff, data: dict, c: int) -> dict:
    """tile -> tile bit -> value of config c, as the fault simulation writes it."""
    from fabtest.model import sm_configs as sc
    from fabtest.model import wio_model as wm
    from fabtest.sim import stimuli
    sels, _order, luts = stimuli.config_setup(ff, data, c)
    lb = stimuli.lut_bits(luts)
    out = {}
    for t in ff.tiles:
        typ = ff.types[t]
        if typ == "LUT4AB":
            out[t] = sc.config_word(sels[t], lb.get(t))
        elif typ == "W_IO":
            out[t] = wm.config_word(sels[t], sels[t].get("__cbits", 0))
        elif ff.gen[typ].configmem:
            out[t] = ff.gen[typ].config_word(sels[t])
    return out


def census(ff, data: dict) -> dict:
    feats = bit_features(ff)
    seen = {}   # (tile, bit) -> 1 set seen | 2 clear seen
    for c in range(len(data["configs"])):
        for t, w in words(ff, data, c).items():
            for b, v in w.items():
                seen[(t, b)] = seen.get((t, b), 0) | (1 if v else 2)
    agg = defaultdict(lambda: {"bits": 0, "never_set": 0, "never_cleared": 0, "both": 0})
    detail = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))   # (typ, feat) -> detail -> [tiles never set, never cleared, tiles]
    for (t, b), s in seen.items():
        typ = ff.types[t]
        name, d = feats[typ][b]
        a = agg[(typ, name)]
        a["bits"] += 1
        a["never_set"] += s == 2
        a["never_cleared"] += s == 1
        a["both"] += s == 3
        dd = detail[(typ, name)][d]
        dd[0] += s == 2
        dd[1] += s == 1
        dd[2] += 1
    return {"features": {f"{k[0]}|{k[1]}": v for k, v in sorted(agg.items())},
            "detail": {f"{k[0]}|{k[1]}": {d: v for d, v in sorted(dv.items())} for k, dv in sorted(detail.items())},
            "configs": len(data["configs"])}


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    work, runs, js, show = None, [], None, False
    i = 0
    while i < len(args):
        if args[i] == "--work":
            work = Path(args[i + 1]); i += 2
        elif args[i] == "--run":
            runs.append(args[i + 1]); i += 2
        elif args[i] == "--json":
            js = Path(args[i + 1]); i += 2
        elif args[i] == "--bits":
            show = True; i += 1
        else:
            print(__doc__)
            return 2
    if work is None or not runs:
        print(__doc__)
        return 2
    from fabtest import pipeline
    from fabtest import spec as specmod
    from fabtest.paths import RESULTS
    spec = specmod.load(work)
    ff = pipeline.model(spec)
    res = {}
    for r in runs:
        p = run_path(RESULTS / work.name, r)
        res[r] = census(ff, json.loads((p / "configs.json").read_text()))
    keys = sorted({k for v in res.values() for k in v["features"]})
    hdr = f"{'tile type | feature':40s} {'bits':>7s}" + "".join(f" {r[:22]:>22s}" for r in runs)
    print("cfg_census: never set / never cleared config bits (tiles x bits) per run")
    print(f"{'':48s}" + "".join(f" {'(' + str(res[r]['configs']) + ' configs) unset/uncl':>22s}" for r in runs))
    print(hdr)
    for k in keys:
        n = max(res[r]["features"].get(k, {}).get("bits", 0) for r in runs)
        cells = []
        for r in runs:
            a = res[r]["features"].get(k)
            cells.append(f" {a['never_set']:>10d} / {a['never_cleared']:<9d}" if a else f" {'-':>22s}")
        print(f"{k.replace('|', ' | '):40s} {n:7d}" + "".join(cells))
    if show:
        for r in runs:
            print(f"\n{r}: never set (tiles) / never cleared (tiles) of the small features, per bit")
            for k, dv in res[r]["detail"].items():
                if k.split("|")[1] in ("LUT table", "switch matrix"):
                    continue
                for d, (ns, nc, nt) in dv.items():
                    if ns or nc:
                        print(f"  {k.replace('|', ' | '):34s} {d:28s} {ns:3d} / {nc:3d} of {nt}")
    if js is not None:
        js.write_text(json.dumps(res, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
