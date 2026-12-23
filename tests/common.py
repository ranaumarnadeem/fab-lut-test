"""Shared locations of the demo tests (imported by every test: puts src/ on sys.path)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

# the tests check stimulus generation itself: never from the stimulus cache
os.environ.setdefault("FABTEST_STIM_CACHE", "0")
# nor with the settings of whoever runs them (fabtest.settings: user file, root, run, suite)
os.environ["FABTEST_CONFIG"] = os.devnull
for _k in ("FABTEST_ROOT", "FABTEST_RUN", "FABTEST_DIR", "FABTEST_SUITE"):
    os.environ.pop(_k, None)

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from fabtest.paths import BUILD, DEMO, GOLDEN  # noqa: E402

DEMO_PROJECT = DEMO                                  # the FABulous demo project ($FABTEST_DEMO)
SETS = {s: GOLDEN / "configs" / f"{s}.json" for s in ("muladd", "regfile", "v2", "v3")}
TEST_RUNS = BUILD / "tests"                          # scratch runs of the tests (not results/)
SKIP = 77                                            # exit code of a test that could not run (run_all: SKIP)


def demo_work() -> Path:
    """The demo's fabtest work dir (fabtest init, cached by project hash)."""
    from fabtest import project
    return project.init(DEMO_PROJECT)
