"""fabtest doctor: are the tools there that the steps need?

One line per tool with its version or what is missing, and the steps that need it. Exit status
1 when a tool every run needs is missing; the optional ones (memtest, untestable, pack, timing) only
say which step they stop.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

FABULOUS_OK = ("2.2", "2.3")   # the versions fabulous_loader.py reads


def _run(cmd: list[str], timeout: int = 120) -> str | None:
    """First non-empty output line of cmd, None when it cannot be run or fails."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode:
        return None
    lines = [ln.strip() for ln in (r.stdout + r.stderr).splitlines() if ln.strip()]
    return lines[0] if lines else ""


def checks() -> list[tuple[str, bool, str | None, str]]:
    """(tool, required, version or None when missing, needed by)."""
    from fabtest import project, synth
    out = []
    v = sys.version_info
    out.append(("Python 3.11+", True, f"{v.major}.{v.minor}.{v.micro}" if v >= (3, 11) else None, "everything"))
    for mod, req, need in (("numpy", True, "everything"), ("pybind11", True, "the native router"),
                           ("pysat", False, "untestable, cfgtest --untestable (pip install python-sat)"),
                           ("ortools", False, "pack with --solver cpsat (else greedy)")):
        spec = importlib.util.find_spec(mod)
        ver = None
        if spec is not None:
            try:
                ver = getattr(__import__(mod), "__version__", "installed")
            except Exception:   # noqa: BLE001  (a broken install counts as missing)
                ver = None
        out.append((mod, req, ver, need))
    cc, cxx = os.environ.get("CC", "gcc"), os.environ.get("CXX", "c++")
    out.append((f"C compiler ({cc})", True, _run([cc, "--version"]) if shutil.which(cc) else None,
                "the fault simulation kernel"))
    out.append((f"C++ compiler ({cxx})", True, _run([cxx, "--version"]) if shutil.which(cxx) else None,
                "the native router"))
    try:
        y = synth.yosys()
        yv = synth.yosys_version()
        out.append(("Yosys", True, f"{yv} ({y})" if yv != "?" else None, "synth, cfgtest"))
    except SystemExit:
        out.append(("Yosys", True, None, "synth, cfgtest (pip install yowasp-yosys, or set $YOSYS)"))
    for t in ("iverilog", "vvp"):
        out.append((f"Icarus {t}", True, _run([t, "-V"]) if shutil.which(t) else None,
                    "the export's replay (tb/run_icarus.sh)"))
    fp = project.fabulous_python()
    fv = _run([fp, "-c", "import importlib.metadata as m; print('FABulous', m.version('FABulous-FPGA'))"])
    if fv and fv.startswith("FABulous") and not fv.split()[-1].startswith(FABULOUS_OK):
        fv += f": NOT TESTED with fabtest (supported: {', '.join(FABULOUS_OK)})"
    out.append(("FABulous", True, f"{fv} ({fp})" if fv and fv.startswith("FABulous") else None,
                "init (. scripts/env.sh, or set $FABTEST_FABULOUS_PY)"))
    oss = os.environ.get("OSS_CAD_SUITE")
    npr = str(Path(oss) / "bin" / "nextpnr-generic") if oss and (Path(oss) / "bin" / "nextpnr-generic").exists() \
        else shutil.which("nextpnr-generic")
    out.append(("nextpnr-generic", False, _run([npr, "--version"]) if npr else None,
                "memtest (the OSS CAD Suite: set $OSS_CAD_SUITE)"))
    ab = (os.environ.get("AUTOMBIST") or "autombist").split()[0]
    out.append(("autoMBIST", False, (_run([ab, "--version"]) or "installed") if shutil.which(ab) else None,
                "memtest (set $AUTOMBIST)"))
    sta = os.environ.get("FABTEST_STA") or shutil.which("sta")
    out.append(("OpenSTA", False, _run([sta, "-version"]) if sta else None,
                "timing (sta on the PATH, or set $FABTEST_STA)"))
    tk = importlib.util.find_spec("tkinter") is not None and importlib.util.find_spec("_tkinter") is not None
    out.append(("Tcl (tkinter)", False, "installed" if tk else None,
                "the session shell, fabtest shell (Debian / Ubuntu: apt install python3-tk)"))
    return out


def doctor(rows=None) -> tuple[str, bool]:
    """The report and whether every required tool is there."""
    rows = rows or checks()
    w = max(len(r[0]) for r in rows)
    L = ["fabtest doctor:"]
    for name, req, ver, need in rows:
        st = "ok" if ver is not None else "MISSING" if req else "missing (optional)"
        L.append(f"  {name:{w}}  {st:18}  " + (ver[:90] if ver is not None else f"needed by {need}"))
    ok = all(ver is not None for _, req, ver, _ in rows if req)
    L.append("  all required tools found" if ok else "  a required tool is missing (see above)")
    return "\n".join(L) + "\n", ok
