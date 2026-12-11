#!/usr/bin/env python3
"""Routing goes on from its checkpoint as one continuous run would (REVIEW R4, 1.7).

On the demo: 4 configs routed in one go; 2 then --extend 2 (route_state.json gives the
router's search state back): the same 4 configs and log; 2 then a resumed 2 (as fabtest run
after an interruption: the last pass goes on in the same entry): configs.json byte-identical.
About 2 min.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import TEST_RUNS, demo_work  # noqa: E402


def main() -> None:
    from fabtest import pipeline, spec
    w = demo_work()
    s = spec.load(w)
    base = TEST_RUNS / "resume"
    if base.exists():
        shutil.rmtree(base)
    runs = {k: base / k for k in ("one", "extend", "resume")}
    ff = pipeline.model(s)
    pipeline.route(s, runs["one"], 4, 2, ff=ff)
    pipeline.route(s, runs["extend"], 2, 2, ff=ff)
    pipeline.route(s, runs["extend"], 2, 2, extend=True, ff=ff)
    pipeline.route(s, runs["resume"], 2, 2, ff=ff)
    pipeline.route(s, runs["resume"], 2, 2, extend=True, ff=ff, resume=True)
    d = {k: json.loads((r / "configs.json").read_text()) for k, r in runs.items()}
    bad = []
    for k in ("extend", "resume"):
        for part in ("configs", "log"):
            if d[k][part] != d["one"][part]:
                diff = next((j for j, (a, b) in enumerate(zip(d[k][part], d["one"][part])) if a != b), None)
                bad.append(f"{k}: {part} differ (first at {diff})")
    if (runs["resume"] / "configs.json").read_bytes() != (runs["one"] / "configs.json").read_bytes():
        bad.append("resume: configs.json not byte-identical to the continuous run")
    for b in bad:
        print("  " + b)
    print(f"test_route_resume: {'pass' if not bad else 'FAIL'} (4 configs: continuous, extended, resumed)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
