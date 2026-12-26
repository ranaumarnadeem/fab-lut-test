"""fabtest status: what a work dir holds, and the latest results of each of its runs.

Reads only what the steps wrote (stamps, report.txt, manifest.json, cfgtest/report.txt,
memtest/report.txt); it never builds or simulates anything.
"""
from __future__ import annotations

import json
import time
from pathlib import Path


def _age(p: Path) -> str:
    s = time.time() - p.stat().st_mtime
    return f"{s / 86400:.0f} d" if s >= 86400 else f"{s / 3600:.0f} h" if s >= 3600 else f"{s / 60:.0f} min"


def _line(f: Path, start: str) -> str | None:
    if not f.exists():
        return None
    return next((ln.strip() for ln in f.read_text().splitlines() if ln.strip().startswith(start)), None)


def status(work: Path, current: str | None = None, origin: str = "") -> str:
    from fabtest import paths, project
    L = [f"fabtest status: {work}"]
    src = json.loads((work / "source.json").read_text()).get("project") if (work / "source.json").exists() else None
    if src:
        L.append(f"  project      {src}")
    st = work / "stamps"
    for step, what in (("init", "spec.json"), ("synth", "synth/netlist.json"), ("cfgtest", "cfgtest/netlist.json")):
        f = st / f"{step}.json"
        L.append(f"  {step:12} " + (f"built {_age(f)} ago ({what})" if f.exists() else "not built"))
    if src and (st / "init.json").exists() and Path(src).exists():
        from fabtest import config
        h = project.project_hash(Path(src)) + config.file_hash(Path(src))
        if not project.stamp_ok(work, "init", h):
            L.append("               the project changed since init: run fabtest init again")
    runs = paths.RESULTS / work.name
    dirs = sorted((d for d in runs.iterdir() if d.is_dir() and d.name != "memtest"), key=lambda d: d.stat().st_mtime) if runs.exists() else []
    L.append(f"  runs in {runs}: {len(dirs)}" + ("" if dirs else " (fabtest route or run makes one)"))
    for d in dirs:
        parts = []
        k = d / "faultsim" / "configs.json"
        if k.exists():
            parts.append(f"{len(json.loads(k.read_text()).get('kept', []))} configs")
        a = _line(d / "report.txt", "all ")
        if a:
            parts.append("faults " + a.split(":", 1)[1].strip())
        for t in sorted((d / "transition").glob("*/report.txt")):
            parts.append(f"transition {t.parent.name} " + (_line(t, "all ") or ":?").split(":", 1)[1].strip())
        m = d / "export" / "manifest.json"
        if m.exists():
            mm = json.loads(m.read_text())
            pt = mm.get("port_test")
            parts.append(f"export {len(mm.get('configs', {}))} configs" + (" + port test" if pt else "")
                         + (" + LED" if pt and pt.get("led") else "") + (" + STIL" if (d / "export" / "stil").exists() else ""))
        for m in sorted(d.glob("export-*/manifest.json")):
            parts.append(f"{m.parent.name} {len(json.loads(m.read_text()).get('configs', {}))} configs"
                         + (" + STIL" if (m.parent / "stil").exists() else ""))
        c = _line(d / "cfgtest" / "report.txt", "all ")
        if c:
            v = c.split()
            parts.append(f"cfgtest {v[3]} ({v[2]} strict)" if len(v) > 3 else "cfgtest done")
        u = _line(d / "cfgtest" / "report.txt", "coverage of the faults not proven")
        if u:
            parts.append("testable " + u.split(":", 1)[1].split()[0])
        L.append(f"  {'*' if d.name == current else ' '} {d.name:16} {_age(d)} ago: " + ("; ".join(parts) or "configs only"))
    if current and dirs:
        L.append(f"  * the run a command takes without -r ({origin}; fabtest use NAME sets it)")
    mt = runs / "memtest" / "report.txt"
    if mt.exists():
        L.append(f"  memtest      report {_age(mt)} ago ({mt})")
    return "\n".join(L) + "\n"
