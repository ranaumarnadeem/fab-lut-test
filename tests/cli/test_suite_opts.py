#!/usr/bin/env python3
"""Suite files: a pass's own [pass.opts] over the suite's [opts], only for that pass; the
recommended suite parses. No demo needed, under a second.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import common  # noqa: E402,F401  (src on sys.path)
from fabtest import config  # noqa: E402

TOML = """name = "t"
sr_pulse = true
[opts]
en = 4
carry = 4
[[pass]]
configs = 3
[[pass]]
configs = 2
chains = 1
[pass.opts]
en = 1
enrot = 1
"""

BAD = """name = "b"
[[pass]]
configs = 2
[pass.opts]
en = "1"
"""


def main() -> None:
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "t.toml"
        p.write_text(TOML)
        s = config.suite(str(p))
        a, b = s["passes"]
        assert a == {"configs": 3, "chains": 2, "sr_pulse": 1, "opts": {"en": 4, "carry": 4}}, a
        assert b == {"configs": 2, "chains": 1, "sr_pulse": 1, "opts": {"en": 1, "carry": 4, "enrot": 1}}, b
        q = Path(d) / "b.toml"
        q.write_text(BAD)
        try:
            config.suite(str(q))
            raise AssertionError("a string option was accepted")
        except SystemExit:
            pass
    rec = config.suite("recommended")
    assert rec["passes"], rec
    print("test_suite_opts: pass ([pass.opts] merge, bad value refused, recommended parses)")


if __name__ == "__main__":
    main()
