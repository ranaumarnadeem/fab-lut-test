#!/usr/bin/env python3
"""The router's stall rule (fab_router.route_all): a config without gain is tried again as the
next config kind (RETRY_STEP), so one kind with nothing left to show cannot end the route; the
route ends after 3 configs in a row without gain, or a whole kind period (--opt carry=4: 4);
--opt keep=1 keeps every config.

On the demo model with build_config and the grade stubbed (a config shows one open item, or
none when its bias is a "bad" kind): no routing, a few seconds.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import demo_work  # noqa: E402


def main() -> None:
    from fabtest import pipeline, spec
    from fabtest.patterns.config import fab_router as fr
    ff = pipeline.model(spec.load(demo_work()))
    tried, shown, bad = [], {}, [None]

    def build(g, open_work, hist, bias, seed=None):
        tried.append(bias)
        key = next(k for k, v in open_work.items() if v)
        shown["now"] = {} if bad[0](bias) else {key: {next(iter(open_work[key]))}}
        return {t: {} for t in ff.tiles}

    fr.build_config = build
    fr.grade_as_driven = lambda arr, sels, **kw: shown["now"]
    step = fr.RETRY_STEP
    cases = [   # (name, bad kind, OPTS, configs asked, configs expected, biases tried)
        ("one bad kind", lambda b: b % 4 == 1, {}, 4, 4, [0, 1, 1 + step, 2, 3]),
        ("nothing to show", lambda b: True, {}, 4, 0, [0, step, 2 * step]),
        ("nothing, kind period 4", lambda b: True, {"carry": 4}, 4, 0, [0, step, 2 * step, 3 * step]),
        ("nothing, every config kept", lambda b: True, {"keep": 1}, 4, 4, [0, 1, 2, 3]),
    ]
    fails = 0
    for name, kind, opts, n, want, want_tried in cases:
        tried.clear()
        bad[0] = kind
        fr.OPTS = dict(opts)
        configs, *_ = fr.route_all(ff, n, verbose=False)
        ok = len(configs) == want and tried == want_tried
        fails += not ok
        print(f"  {name}: {len(configs)} configs, biases tried {tried}: {'ok' if ok else 'FAIL'}")
    fr.OPTS = {}
    print(f"test_route_stall: {'pass' if not fails else 'FAIL'} ({len(cases)} cases)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
