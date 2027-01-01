"""Gate-level netlist and fault list of a FABulous fabric (fabtest P2).

From the spec (fabtest/spec.py) and the project copy:
  1. every module eFPGA.v instantiates (the tile types and the supertiles, all their
     .v sources from the tile directories, plus Fabric/models_pack.v) to generic gates
     with synth/synth_generic.ys.in, storage legalized to $_DFFE_PP_ / $_DLATCH_P_, XOR
     decomposed (as synth/build_fullfabric.sh did);
  2. when eFPGA_top.v has macros (e.g. BlockRAM_1KB): a wrapper fabtest_top = eFPGA plus
     the macro instances, wired as in eFPGA_top (the config logic is left out: the test
     drives FrameData / FrameStrobe); a macro's source from Fabric/<module>.v, blackboxes
     inside it with a known model (fabtest/models/) replaced by the model, which carries
     no faults; a macro without source is left out, its outputs X (undriven);
  3. flattened; xgen cells removed (their output undriven: X in the fast kernel, as the
     SRAM model's read during a write of the same address); every net bit with more than
     one name keeps one (the name inside the instance that drives it), as gen_faults needs;
  4. patterns/faults/gen_faults.py; faults inside models and on the X sources left out.
With --netlist the tiles come from their hardened netlists instead of step 1 (hardened.py).
Outputs in <work>/synth/: netlist.json (+ netlist.key.json, its content hash), faults.csv,
tiles/*.json, logs.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fabtest.paths import REPO as ROOT  # noqa: E402
from fabtest.paths import SYNTH, ext_tool  # noqa: E402
from fabtest.synth import hardened  # noqa: E402
from fabtest.util import atomic_open, atomic_write_json, sha1_file  # noqa: E402
TEMPLATE = SYNTH / "synth_generic.ys.in"
MODELS = {"sram_1rw1r_32_256_8_sky130": ROOT / "rtl" / "bram" / "sram_model.v"}


def q(p) -> str:
    """A path in a yosys script, quoted (a checkout or work dir path may hold spaces)."""
    return f'"{p}"'


PATCH = ("techmap -map synth/mux_decompose.v",
         f"dfflegalize -cell $_DFFE_PP_ 01 -cell $_DLATCH_P_ x\n"
         f"techmap -map {q(SYNTH / 'xor_decompose.v')} t:$_XOR_ t:$_XNOR_\n"
         f"simplemap\ntechmap -map {q(SYNTH / 'mux_decompose.v')}")


def yosys() -> str:
    env = os.environ.get("YOSYS")
    if env:
        return env
    for cand in (ext_tool("yowasp-yosys"), shutil.which("yowasp-yosys"), shutil.which("yosys")):
        if cand and Path(cand).exists():
            return str(cand)
    raise SystemExit("fabtest: no yosys found (pip install yowasp-yosys, or set $YOSYS)")


def top_yosys(spec) -> str:
    """The yosys that flattens the top. YoWASP is a 32-bit program: above about 200 tiles the
    flat netlist does not fit in its 4 GB, so a native yosys on the PATH takes this step (the
    netlist is the same: the modules are synthesized before it, canonical() orders the rest)."""
    y, nat = yosys(), shutil.which("yosys")
    large = len(spec.d["grid"]) * len(spec.d["grid"][0]) > 200
    if "yowasp" in Path(y).name and large:
        if nat:
            return nat
        print("fabtest synth: this fabric may need more than the 4 GB YoWASP yosys can use: "
              "install a native yosys if this step fails", flush=True)
    return y


_YOSYS_VERSION = None


def yosys_version() -> str:
    """`yosys -V` (part of the cache keys: another yosys may give another netlist)."""
    global _YOSYS_VERSION
    if _YOSYS_VERSION is None:
        try:
            r = subprocess.run([yosys(), "-V"], capture_output=True, text=True, timeout=300)
            _YOSYS_VERSION = (r.stdout.strip() or r.stderr.strip()).splitlines()[-1] if (r.stdout or r.stderr) else "?"
        except (OSError, subprocess.TimeoutExpired):
            _YOSYS_VERSION = "?"
    return _YOSYS_VERSION


def _techmap_key() -> str:
    """The techmaps the scripts name by path (their content is part of the tile cache key)."""
    h = hashlib.sha1()
    for f in sorted(SYNTH.glob("*.v")):
        h.update(f.name.encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


# ------------------------------------------------------------ netlist key

KEYFILE = "netlist.key.json"


def legacy_key(p: Path) -> str:
    """The key older fabtest stored with a fault simulation: size and mtime (seconds)."""
    st = p.stat()
    return f"{st.st_size}:{int(st.st_mtime)}"


def _stat(p: Path) -> str:
    st = p.stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


def _read_key(out: Path) -> dict:
    try:
        return json.loads((out / KEYFILE).read_text())
    except (OSError, ValueError):
        return {}


def _write_key(out: Path, sha: str, aliases: list) -> None:
    p = out / "netlist.json"
    atomic_write_json(out / KEYFILE, {"sha1": sha, "stat": _stat(p), "legacy": legacy_key(p),
                                      "aliases": sorted(set(aliases))})


def _key_of(out: Path) -> str:
    """Content hash of out/netlist.json: from the key file while the file is unchanged,
    else hashed again (a touched but identical file keeps its earlier keys as aliases)."""
    k = _read_key(out)
    p = out / "netlist.json"
    if k.get("stat") == _stat(p):
        return k["sha1"]
    sha = sha1_file(p)
    same = k.get("sha1") == sha
    _write_key(out, sha, (k.get("aliases", []) + [k["legacy"]] if same and k.get("legacy") else []))
    return sha


def netlist_key(work: Path) -> str:
    """The key of the work dir's netlist that results are stored with (its content hash)."""
    return _key_of(Path(work) / "synth")


def netlist_ok(work: Path, stored: str | None) -> bool:
    """A key stored with a result names the current netlist: its content hash, its older
    size:mtime key, or a key of an identical earlier netlist (a re-synth with the same
    result keeps the fault simulations made with it). None (no key stored): True."""
    if stored is None:
        return True
    out = Path(work) / "synth"
    if stored == _key_of(out):
        return True
    return stored in _read_key(out).get("aliases", ()) or stored == legacy_key(out / "netlist.json")


def write_netlist(out: Path, d: dict) -> None:
    """out/netlist.json (atomic) and its key file. When the new netlist equals the one it
    replaces byte for byte, the old one's keys stay valid (aliases)."""
    p = out / "netlist.json"
    prev = None
    if p.exists():
        sha0 = _key_of(out)
        prev = (sha0, [legacy_key(p)] + _read_key(out).get("aliases", []))
    atomic_write_json(p, d)
    sha = sha1_file(p)
    _write_key(out, sha, prev[1] if prev and prev[0] == sha else [])


# The tiles' clk_buf stay buffer cells: each tile's clock segment (UserCLK -> UserCLKo) is in
# the fault list. FABTEST_KEEP_CLKBUF=0: they become wires (the whole clock tree one net)
KEEP_CLKBUF = os.environ.get("FABTEST_KEEP_CLKBUF", "1") == "1"


def _script(top: str, sources: list[Path], out: Path) -> str:
    # the header makes the techmap contents and the yosys version part of the tile cache key
    s = f"# fabtest: techmaps {_techmap_key()}, {yosys_version()}\n" + TEMPLATE.read_text()
    if KEEP_CLKBUF:
        s = s.replace("\nflatten\n", f"\ntechmap -map {q(SYNTH / 'clkbuf_keep.v')} t:clk_buf\nflatten\n", 1)
    s = s.replace("@TOP@", top).replace("@SOURCES@", " ".join(q(p) for p in sources))
    s = s.replace("@TAGS@", "").replace("@CHECK@", "").replace("@OUT@", str(out))
    lines = [PATCH[1] if ln.startswith(PATCH[0]) else ln for ln in s.split("\n")]
    return "\n".join(lines)


def _run(top: str, sources: list[Path], outdir: Path, spec=None) -> Path:
    """One module to generic gates; spec: a hardened tile, from <work>/hardened/ instead."""
    out = outdir / top
    j = out.with_suffix(".json")
    ys = outdir / f"{top}.ys"
    script = _script(top, sources, out) if spec is None else \
        f"# {yosys_version()}\n" + hardened.script(top, spec.work, SYNTH / "xor_decompose.v", out)
    h = hashlib.sha1()
    for p in sources:
        h.update(p.name.encode() + b"\0" + p.read_bytes())
    script = f"# sources {h.hexdigest()}\n" + script   # by content: a copied project keeps old file times
    if j.exists() and ys.exists() and ys.read_text() == script:
        return j   # up to date: the same script and sources
    # <top>.ys is the record of a finished run: removed first and written only after yosys
    # succeeded, so a json left by an interrupted run is never taken as up to date
    ys.unlink(missing_ok=True)
    tmp = outdir / f"{top}.ys.tmp"
    tmp.write_text(script)
    r = subprocess.run([yosys(), "-q", "-l", str(outdir / f"{top}.log"), "-s", str(tmp)],
                       cwd=ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        log = (outdir / f"{top}.log").read_text()[-3000:] if (outdir / f"{top}.log").exists() else r.stderr
        raise SystemExit(f"fabtest synth: yosys failed on {top}:\n{log}")
    if spec is not None:
        t = spec.types.get(top)
        hardened.tidy(j, top, t["config_bits"] if t else None)
    tmp.replace(ys)
    return j


def _top_modules(spec) -> list[str]:
    """Module types eFPGA.v instantiates (tile types not inside a supertile, supertiles)."""
    text = re.sub(r"`ifdef EMULATION.*?`endif", "", (spec.proj / "Fabric" / "eFPGA.v").read_text(), flags=re.S)
    return sorted(set(re.findall(r"(?:\(\*\s*keep\s*\*\)\s*)?\b(\w+)\s+Tile_X\d+Y\d+_\w+\s*\(", text)) - {"module"})


def _sources(spec, mod: str) -> list[Path]:
    models = spec.proj / "Fabric" / "models_pack.v"
    src = [models] if models.exists() else []
    if mod in spec.supertiles:
        d = Path(spec.supertiles[mod]["dir"])
        src.append(d / f"{mod}.v")
        for row in spec.supertiles[mod]["map"]:
            for sub in row:
                if sub:
                    src += sorted(Path(spec.types[sub]["dir"]).glob("*.v")) + spec.bel_sources(sub)
        return list(dict.fromkeys(src))
    return src + sorted(Path(spec.types[mod]["dir"]).glob("*.v")) + spec.bel_sources(mod)


def _wrapper(spec, out: Path, have_src: set[str]) -> str | None:
    """fabtest_top: eFPGA + the macro instances of eFPGA_top (those with a source)."""
    top = spec.d["top"]
    if not top["macros"]:
        return None
    text = (spec.proj / "Fabric" / "eFPGA_top.v").read_text()
    efpga = spec.d["efpga"]["ports"]
    params = re.search(r"module\s+eFPGA\s*#\s*\((.*?)\)\s*\(", (spec.proj / "Fabric" / "eFPGA.v").read_text(), re.S)
    pmap = top["port_map"]
    # eFPGA ports on a wire bus that reaches a macro become internal (bits no macro reads
    # dangle, as in eFPGA_top); others (FrameData / FrameStrobe, chip pins) stay ports
    mbus = {b.split("[")[0] for mi in top["macros"] if mi["module"] in have_src
            for bits in mi["pins"].values() for b in bits}
    internal = {p.split("[")[0] for p, m in pmap.items() if "wire" in m and m["wire"].split("[")[0] in mbus}
    keep = [p for p in efpga if p not in internal]
    wires = {}
    for p, m in pmap.items():
        if "wire" in m and p.split("[")[0] in internal:
            b = m["wire"].split("[")[0]
            k = int(m["wire"].split("[")[1][:-1]) if "[" in m["wire"] else 0
            wires[b] = max(wires.get(b, 0), k + 1)
    inst = re.search(r"\neFPGA\s+(\w+)\s*\((.*?)\n\);", text, re.S)
    conns = re.findall(r"\.(\w+)\(([^)]*)\)", inst.group(2))
    L = ["// generated by fabtest/synth.py: eFPGA + the macros of eFPGA_top",
         f"module fabtest_top #({params.group(1).strip()}) (" if params else "module fabtest_top ("]
    L.append(",\n".join(f"    {efpga[p][0]} {'[%d:0] ' % (efpga[p][1] - 1) if efpga[p][1] > 1 else ''}{p}" for p in keep)
             + ",\n    input XSRC")
    L.append(");")
    L += [f"wire [{w - 1}:0] {b};" for b, w in sorted(wires.items())]
    L.append("wire CLK = UserCLK;")
    L.append("eFPGA eFPGA_inst (")
    L.append(",\n".join(f"    .{p}({e if p in internal else p})" for p, e in conns if p in efpga))
    L.append(");")
    for m in top["macros"]:
        if m["module"] not in have_src:
            continue
        blk = re.search(rf"\n{m['module']}\s+(?:#\s*\(.*?\)\s*)?{m['inst']}\s*\(.*?\n\);", text, re.S)
        L.append(blk.group(0).strip())
    L.append("endmodule")
    path = out / "fabtest_top.v"
    path.write_text("\n".join(L) + "\n")
    return str(path)


# Nets the tile scripts name n<k> (`rename -enumerate`) and the yosys-internal names left with
# a `$` (some carry a source path). Yosys numbers these nets in no fixed order from run to run,
# while the cells keep their names.
AUTO = re.compile(r"(^|\.)n\d+$|\$")


def rename_auto(m: dict) -> int:
    """Name each auto net after the cell output that drives it, <cell>_<port>, so the same
    circuit gets the same net names, and so the same fault list, from every synthesis. An auto
    name on a bit no cell drives (a constant, a port, an X source) is dropped."""
    drv = {}
    for cn, c in m["cells"].items():
        for p, d in c.get("port_directions", {}).items():
            if d == "output":
                sig = c["connections"][p]
                for k, b in enumerate(sig):
                    if isinstance(b, int):
                        drv[b] = f"{cn}_{p}" + (f"_{k}" if len(sig) > 1 else "")
    out = {n: v for n, v in m["netnames"].items() if not AUTO.search(n)}
    named = {b for v in out.values() for b in v["bits"]}
    n = 0
    for name, v in m["netnames"].items():
        if not AUTO.search(name):
            continue
        for b in v["bits"]:
            if not isinstance(b, int) or b not in drv or b in named:
                continue
            if drv[b] in out:
                raise SystemExit(f"fabtest synth: {name}: the net name {drv[b]} is taken")
            # hdlname holds the old name: it goes too
            attrs = {k: a for k, a in v.get("attributes", {}).items() if k != "hdlname"}
            out[drv[b]] = {"hide_name": 0, "bits": [b], "attributes": attrs}
            named.add(b)
            n += 1
    m["netnames"] = out
    return n


def canonical(m: dict, work: Path) -> None:
    """A fixed byte form of a flattened module: cells and net names sorted, the bits numbered
    in that order, source paths relative to the work dir and to the tool checkout. A
    re-synthesis of the same circuit, from any work dir, then writes the same netlist.json
    (and keeps the results stored with its content hash)."""
    work = Path(work).resolve()
    pre = [str(work) + "/", os.path.relpath(work, ROOT) + "/", str(ROOT) + "/"]

    def rel(attrs: dict) -> None:
        s = attrs.get("src")
        if s:
            for p in pre:
                s = s.replace(p, "")
            attrs["src"] = s
    rel(m.get("attributes", {}))
    remap: dict[int, int] = {}

    def num(bits: list) -> list:
        return [remap.setdefault(b, len(remap) + 2) if isinstance(b, int) else b for b in bits]
    for p in m["ports"].values():
        p["bits"] = num(p["bits"])
    m["netnames"] = {n: m["netnames"][n] for n in sorted(m["netnames"])}
    for v in m["netnames"].values():
        v["bits"] = num(v["bits"])
        rel(v.get("attributes", {}))
    m["cells"] = {n: m["cells"][n] for n in sorted(m["cells"])}
    for c in m["cells"].values():
        c["connections"] = {p: num(s) for p, s in c["connections"].items()}
        rel(c.get("attributes", {}))


def _fix_names(m: dict, macros: list) -> tuple[int, int]:
    """xgen cells and undriven read nets -> input XSRC[] (X sources, no faults); auto nets
    named by their driver; one name per net bit."""
    x = [c for c, v in m["cells"].items() if v["type"] == "xgen"]
    xbits = [m["cells"][c]["connections"]["y"][0] for c in x]
    for c in x:
        del m["cells"][c]
    # undriven nets that are read (inputs FABulous leaves open at the fabric edge, e.g. the
    # west-going wires into the east column): X sources as well
    driven = {b for p in m["ports"].values() if p["direction"] == "input" for b in p["bits"] if isinstance(b, int)}
    read = set()
    for c in m["cells"].values():
        for p, d in c.get("port_directions", {}).items():
            bits = {b for b in c["connections"][p] if isinstance(b, int)}
            (driven if d == "output" else read).update(bits)
    xbits += sorted(read - driven - set(xbits))
    if xbits:
        old = m["ports"].get("XSRC", {}).get("bits", [])
        m["ports"]["XSRC"] = {"direction": "input", "bits": old + xbits}
        m["netnames"]["XSRC"] = {"hide_name": 0, "bits": old + xbits, "attributes": {}}
    m["netnames"] = {re.sub(r"^eFPGA_inst\.", "", n): v for n, v in m["netnames"].items()}
    m["cells"] = {re.sub(r"^eFPGA_inst\.", "", n): v for n, v in m["cells"].items()}
    rename_auto(m)
    drv = {}
    for cn, c in m["cells"].items():
        for p, d in c.get("port_directions", {}).items():
            if d == "output":
                for b in c["connections"][p]:
                    if isinstance(b, int):
                        drv[b] = cn.rsplit(".", 1)[0] + "." if "." in cn else ""
    ports = set(m["ports"])
    names: dict[int, list[str]] = {}
    for n, v in m["netnames"].items():
        for b in v["bits"]:
            if isinstance(b, int):
                names.setdefault(b, []).append(n)
    # only nets the wrapper adds names to (a name outside every tile instance): tile-to-tile
    # nets keep all their names, gen_faults resolves those itself
    macro_ports = {f"{mi['inst']}.{pin}" for mi in macros for pin in mi["pins"]}

    def is_port(n):
        base = n.split("[")[0]
        return base in macro_ports or ".memory_cell." in n and base.rsplit(".", 1)[-1][:-1] in (
            "addr", "din", "dout", "clk", "csb", "web", "wmask")
    keep: dict[int, str] = {}
    for b, ns in names.items():
        pre = drv.get(b)
        if len(ns) < 2 or any(n in ports for n in ns):
            continue
        if all(n.startswith("Tile_") for n in ns) and pre is not None:
            continue   # driven tile-to-tile net: gen_faults picks the driver's name
        # (undriven: a ring of wires through the tiles, e.g. 4-wires bouncing between the
        # N / S term tiles of a short fabric; no driver to pick a name: keep one here)
        # a name inside the driver's instance, but not inside a model (keep mem_dout over
        # memory_cell.dout0: model cells are left out of the fault list)
        inside = ([n for n in ns if pre and n.startswith(pre) and ".memory_cell." not in n]
                  or [n for n in ns if ".memory_cell." not in n] or ns)
        keep[b] = min(inside, key=lambda n: (is_port(n), n.count("."), len(n), n))
    # a name goes when none of its bits keeps it and every bit keeps another one; a bus
    # where only some bits go is split into one name per bit first
    gone = 0
    for n in list(m["netnames"]):
        v = m["netnames"][n]
        bits = v["bits"]
        drop = [isinstance(b, int) and b in keep and keep[b] != n for b in bits]
        if not any(drop):
            continue
        if all(drop):
            del m["netnames"][n]
            gone += 1
            continue
        off = v.get("offset", 0)
        del m["netnames"][n]
        for k, (b, d) in enumerate(zip(bits, drop)):
            if not d:
                m["netnames"][f"{n}[{k + off}]"] = {"hide_name": v.get("hide_name", 0), "bits": [b],
                                                    "attributes": v.get("attributes", {})}
        gone += 1
    return len(x), gone


def stamp_hash(work: Path) -> str:
    """What the netlist and fault list are built from: spec.json, the project's RTL (a BEL
    edit can leave the spec as it was), the synthesis code, the macro models (MODELS) and
    the yosys version."""
    from fabtest import project
    h = hashlib.sha1((work / "spec.json").read_bytes())
    h.update(project.project_hash(work / "project").encode())
    h.update(yosys_version().encode())
    here = Path(__file__).resolve().parent
    for f in sorted([*here.glob("*"), here.parent / "patterns" / "faults" / "gen_faults.py", *MODELS.values()]):
        if f.is_file() and f.suffix in (".py", ".in", ".v"):
            h.update(f.name.encode())
            h.update(f.read_bytes())
    if KEEP_CLKBUF:
        h.update(b"keep clk_buf")
    for f in hardened.files(work):
        h.update(f.name.encode())
        h.update(f.read_bytes())
    return h.hexdigest()


def build(spec, work: Path, jobs: int = 4, force: bool = False, netlist: str | None = None,
          cells: Path | None = None) -> Path:
    """netlist: a hardened project (its tiles replace the RTL ones, also in later calls), or
    "rtl" to go back to the RTL; cells: the PDK's liberty file."""
    from fabtest import project
    out = work / "synth"
    if netlist == "rtl":
        shutil.rmtree(hardened.folder(work), ignore_errors=True)
    elif netlist is not None:
        if cells is None:
            raise SystemExit("fabtest synth: --netlist needs --cells LIB, the PDK's liberty file")
        hardened.store(work, Path(netlist), Path(cells), _top_modules(spec), yosys())
    hard = hardened.active(work)
    h = stamp_hash(work)
    if not force and project.stamp_ok(work, "synth", h) and (out / "netlist.json").exists() \
            and (out / "faults.csv").exists():
        print(f"fabtest synth: {out} is up to date")
        return out
    (work / "stamps" / "synth.json").unlink(missing_ok=True)   # stopped halfway: not up to date
    tiles = out / "tiles"
    tiles.mkdir(parents=True, exist_ok=True)
    mods = _top_modules(spec)
    # a hardened tile's sources: its netlist and the gates of the PDK's cells
    jobs_l = [(m, [hardened.folder(work) / f"{m}.v", hardened.folder(work) / "cells.json"], spec) if hard
              else (m, _sources(spec, m)) for m in mods]
    macro_src = {}
    for m in spec.d["top"]["macros"]:
        src = spec.proj / "Fabric" / f"{m['module']}.v"
        if src.exists():
            macro_src[m["module"]] = src
    for mod, src in macro_src.items():
        jobs_l.append((mod, [src]))
    for name, model in MODELS.items():
        if any(name in p.read_text() for p in macro_src.values()):
            jobs_l.append((name, [model]))
    print(f"fabtest synth: {len(jobs_l)} modules ({', '.join(j[0] for j in jobs_l)})"
          + (", tiles from the hardened netlists" if hard else ""), flush=True)
    with ThreadPoolExecutor(max_workers=jobs) as ex:
        res = list(ex.map(lambda j: _run(j[0], j[1], tiles, *j[2:]), jobs_l))
    # a macro's json also holds its blackboxes: the models replace them
    for mod in macro_src:
        p = tiles / f"{mod}.json"
        d = json.loads(p.read_text())
        d["modules"] = {k: v for k, v in d["modules"].items() if k == mod or k not in MODELS}
        atomic_write_json(p, d)
    wrap = _wrapper(spec, out, set(macro_src))
    top = "fabtest_top" if wrap else "eFPGA"
    ys = out / "top.ys"
    ys.write_text("\n".join([f"read_json {q(p)}" for p in res] +
                            [f"read_verilog -defer {q(spec.proj / 'Fabric' / 'eFPGA.v')}" + (f" {q(wrap)}" if wrap else ""),
                             f"hierarchy -top {top}", "flatten -noscopeinfo", "stat",
                             f"write_json {q(out / 'raw.json')}"]) + "\n")
    r = subprocess.run([top_yosys(spec), "-q", "-l", str(out / "top.log"), "-s", str(ys)], cwd=ROOT,
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"fabtest synth: yosys failed on the top:\n{(out / 'top.log').read_text()[-3000:]}")
    d = json.loads((out / "raw.json").read_bytes())
    m = d["modules"][top]
    nx, gone = _fix_names(m, spec.d["top"]["macros"])
    canonical(m, work)
    d["modules"] = {top: m}
    write_netlist(out, d)
    (out / "raw.json").unlink()
    ncell = len(m["cells"])
    print(f"fabtest synth: {ncell} cells, {nx} X sources, {gone} alias names removed", flush=True)
    del d, m   # gigabytes on a large fabric, and faults reads the netlist again
    faults(out)
    project.stamp(work, "synth", h)
    return out


def faults(out: Path) -> Path:
    allf = out / "faults_all.csv"
    r = subprocess.run([sys.executable, str(ROOT / "src" / "fabtest" / "patterns" / "faults" / "gen_faults.py"), str(out / "netlist.json"),
                        "--out", str(allf)], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"fabtest synth: gen_faults failed:\n{r.stdout[-2000:]}{r.stderr[-2000:]}")
    import csv
    model_inst = re.compile(r"\.memory_cell\.")
    n = kept = 0
    with allf.open(newline="") as src, atomic_open(out / "faults.csv", "w", newline="") as fh:
        r, w = csv.reader(src), csv.writer(fh)
        w.writerow(next(r))
        for n, row in enumerate(r, 1):   # id, path, ...
            if not model_inst.search(row[1]) and not row[1].startswith("XSRC") and not hardened.CELLINT.search(row[1]):
                w.writerow([kept, *row[1:]])
                kept += 1
    allf.unlink()
    print(f"fabtest synth: {kept} faults (of {n}; nets inside models or cells and X sources left out)", flush=True)
    return out / "faults.csv"
