#!/usr/bin/env python3
"""A stored config set with per-config vector markers (zero churn: the same configs, other
vectors), for faultsim --configs-from.

  python3 scripts/vecmark.py --work W --from CONFIGS.json --out OUT.json
                             [--seed] [--idx0 N] [--tail zero|flush] [--tail-len N]

Every config c gets "__vec" on the first W_IO tile, as fabtest route --opt vseed / vtail
would write it: --seed: {"seed": idx0 + c} (stimuli.base_vectors draws the random part from
Random(9100 + 7919 * seed); seed 0 is the shared sequence); --tail: the last vectors a
structured tail (stimuli.tail_vectors). A config that already has a "__vec" marker is
refused. The last pass's opts record vseed / vtail (so a route --extend of the set inherits
them). The vector count stays the fabric's ([vectors] random or FABTEST_VECTORS_RANDOM).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--work", required=True)
    ap.add_argument("--from", dest="src", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", action="store_true")
    ap.add_argument("--idx0", type=int, default=0)
    ap.add_argument("--tail", choices=("zero", "flush"))
    ap.add_argument("--tail-len", type=int, default=0)
    a = ap.parse_args()
    if not a.seed and not a.tail:
        raise SystemExit("vecmark: nothing to mark (--seed and / or --tail)")
    from fabtest import pipeline
    from fabtest import spec as specmod
    from fabtest.sim import stimuli
    ff = pipeline.model(specmod.load(Path(a.work)))
    io0 = ff.tn(ff.io_tiles[0])
    data = json.loads(Path(a.src).read_text())
    for c, cfg in enumerate(data["configs"]):
        if any("__vec" in s for s in cfg.values()):
            raise SystemExit(f"vecmark: config {c} already has a __vec marker")
        m = {**({"seed": a.idx0 + c} if a.seed else {}), **({"tail": a.tail} if a.tail else {}),
             **({"len": a.tail_len} if a.tail_len else {})}
        cfg.setdefault(io0, {})["__vec"] = m
    if a.tail:   # the tail kind is known before writing
        stimuli.tail_vectors(len(ff.border_in), a.tail, 1)
    if data.get("passes"):
        o = data["passes"][-1].setdefault("opts", {})
        o.update({**({"vseed": 1} if a.seed else {}), **({"vtail": a.tail} if a.tail else {}),
                  **({"vtail_len": a.tail_len} if a.tail_len else {})})
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(data, indent=0) + "\n")
    print(f"vecmark: {len(data['configs'])} configs -> {a.out} (marker on {io0})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
