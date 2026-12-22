#!/usr/bin/env python3
"""The loader's FABulous 2.2 / 2.3 names and the files of a hardened project (no FABulous needed)."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from fabtest import export, fabulous_loader as fl, pipeline, project  # noqa: E402
from fabtest.patterns.config import fab_router as fr  # noqa: E402

fails = []


def check(ok: bool, what: str) -> None:
    if not ok:
        fails.append(what)


common = dict(prefix="A_", module_name="M", name="M", src=Path("Tile/T/M.v"))
b22 = NS(**common, inputs=["A_I"], outputs=["A_O"], externalInput=["A_P"], externalOutput=[], sharedPort=[("UserCLK", "IN")],
         configBit=3, belFeatureMap={"INIT": {}}, withUserCLK=True)
b23 = NS(**common, input_ports=[NS(name="A_I")], output_ports=[NS(name="A_O")], external_input_ports=[NS(name="A_P")],
         external_output_ports=[], shared_port=[("UserCLK", "IN")], config_bit=3, bel_feature_map={"INIT": {}},
         with_user_clk=True)
check(fl._bel(b22) == fl._bel(b23), "BEL of 2.2 and 2.3: same spec")
check(fl._dir(NS(tileDir="/p/Tile/T/T.csv")) == fl._dir(NS(directory=Path("/p/Tile/T"))) == "/p/Tile/T", "tile directory")
try:
    fl._get(NS(), "x")
    check(False, "unknown FABulous: refused")
except SystemExit:
    pass

with tempfile.TemporaryDirectory() as d:
    p = Path(d) / "proj"
    for f in ("fabric.csv", "Tile/T/T.v", "Fabric/eFPGA.v"):
        (p / f).parent.mkdir(parents=True, exist_ok=True)
        (p / f).write_text("module m; endmodule\n")
    h = project.project_hash(p)
    for f in ("Tile/T/macro/final_views/nl/T.nl.v", "Fabric/macro/final_views/nl/eFPGA.nl.v", "Fabric/macro/x.v"):
        (p / f).parent.mkdir(parents=True, exist_ok=True)
        (p / f).write_text("module m; endmodule\n")
    check(project.project_hash(p) == h, "hardening does not change the project's hash")
    check(export.rtl_files(NS(proj=p), Path(d) / "tb") == ["rtl/T.v", "rtl/eFPGA.v"], "replay files: no hardened netlist")


def _boom(*a, **k):
    fr.SR_PULSE, fr.OPTS = 1, {"en": 4}
    raise RuntimeError


keep, real = (fr.SR_PULSE, fr.OPTS), pipeline._route
pipeline._route = _boom
try:
    pipeline.route(None, Path("."))
except RuntimeError:
    pass
finally:
    pipeline._route = real
check((fr.SR_PULSE, fr.OPTS) == keep, "route puts the router's globals back")

for f in fails:
    print("  FAIL", f)
print(f"test_loader: {'FAIL' if fails else 'pass'} ({len(fails)} failures)")
sys.exit(1 if fails else 0)
