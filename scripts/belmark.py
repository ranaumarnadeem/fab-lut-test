#!/usr/bin/env python3
"""A stored config set with BEL-mode markers added (zero churn: the same routes, other BEL
modes), for faultsim --configs-from or scripts/belsim.py.

  python3 scripts/belmark.py --work W --from CONFIGS.json --out OUT.json --opt KEY=VAL ...

The markers are the ones fabtest route --opt KEY=VAL writes in fill (after routing), applied
to config c as route would to the config routed with bias c:
  m8=P [m8off=K]  MUX8LUT wide modes "__m8" (lutmodes.m8_modes: every P-th config, K earlier
                  in each period, modes 1..3 rotated by config and tile, a tile whose mode
                  would close a combinational loop keeps mode 0).
  passreg=P [passoff=K] [passkind=1|2|3]  RAM_IO pass registers "__bel" (lutmodes.pass_regs:
                  every P-th config, K earlier in each period; 1 InPass, 2 OutPass, 3 both
                  register bits of every RAM_IO tile).
  dspmode=P [dspoff=K] [dspbits=N]  DSP MULADD modes "__bel" (lutmodes.dsp_modes: every P-th
                  config, K earlier in each period; ConfigBits[5:0] = N of every MULADD, default 48; no ACC /
                  ACCout where clr depends on a MULADD Q unless dspclrloop=1).
The route side is the same function: route --opt m8=P writes the same marker in fill. Route
there grades the config with the marker, so the configs routed after an m8 config differ;
the overlay keeps them (the routes of every config stay as stored).
Options that change routes (e.g. carrytop, carrysv: the carry setup is part of routing) are
refused: scripts/belroute.py re-routes configs for those. A config that already has one of
the markers is refused, so is a result with a combinational loop (no loop moves here: they
would change routes). The last pass's opts record the options (so a route --extend of the
set inherits them). Prints the configs changed (indices), one line.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

OVERLAY = {"m8": "__m8", "passreg": "__bel", "dspmode": "__bel"}   # option -> marker it writes
AUX = {"m8off": "m8", "passoff": "passreg", "passkind": "passreg", "dspoff": "dspmode", "dspbits": "dspmode", "dspclrloop": "dspmode"}   # option -> the overlay option it modifies
ROUTED = ("carrytop", "carrysv", "carry", "carryk", "carrylate", "carrydrv")


def parse_opts(items: list) -> dict:
    out = {}
    for s in items or ():
        k, _, v = s.partition("=")
        out[k] = int(v) if v.lstrip("-").isdigit() else (v or 1)
    return out


def apply(ff, data: dict, opts: dict) -> list[int]:
    """Add the markers of opts to every config of data (in place); returns the changed indices."""
    from fabtest.patterns.config import fab_router as fr
    from fabtest.patterns.config import lutmodes
    bad = [k for k in opts if k in ROUTED]
    if bad:
        raise SystemExit(f"belmark: {', '.join(bad)} change routes (use scripts/belroute.py)")
    unknown = [k for k in opts if k not in OVERLAY and k not in AUX]
    if unknown:
        raise SystemExit(f"belmark: unknown overlay option {', '.join(unknown)} (known: {', '.join([*OVERLAY, *AUX])})")
    for k, base in AUX.items():
        if k in opts and base not in opts:
            raise SystemExit(f"belmark: {k} only with {base}")
    old = dict(fr.OPTS)
    fr.OPTS = dict(opts)
    g = SimpleNamespace(arr=ff)
    changed = []
    try:
        for c, cfg in enumerate(data["configs"]):
            have = sorted({m for m in OVERLAY.values() if any(m in s for s in cfg.values())})
            if have:
                raise SystemExit(f"belmark: config {c} already has {', '.join(have)}")
            sels = {t: dict(cfg.get(ff.tn(t), {})) for t in ff.tiles}
            n = 0
            if "m8" in opts:
                n += lutmodes.m8_modes(g, sels, c)
            if "passreg" in opts:
                n += lutmodes.pass_regs(g, sels, c)
            if "dspmode" in opts:
                n += lutmodes.dsp_modes(g, sels, c)
            if not n:
                continue
            if ff.cycles(sels):
                raise SystemExit(f"belmark: config {c}: the markers close a combinational loop")
            for t, s in sels.items():
                for m in OVERLAY.values():
                    if m in s:
                        cfg.setdefault(ff.tn(t), {})[m] = s[m]
            changed.append(c)
    finally:
        fr.OPTS = old
    return changed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--work", required=True)
    ap.add_argument("--from", dest="src", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--opt", action="append", metavar="KEY=VAL", required=True)
    a = ap.parse_args()
    opts = parse_opts(a.opt)
    from fabtest import pipeline
    from fabtest import spec as specmod
    ff = pipeline.model(specmod.load(Path(a.work)))
    data = json.loads(Path(a.src).read_text())
    changed = apply(ff, data, opts)
    if data.get("passes"):
        data["passes"][-1].setdefault("opts", {}).update(opts)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(data, indent=0) + "\n")
    print(f"belmark: {len(changed)} of {len(data['configs'])} configs changed -> {a.out}: "
          f"{','.join(map(str, changed))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
