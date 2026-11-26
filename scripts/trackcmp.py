#!/usr/bin/env python3
"""Compare two runs on the same fault sample (read-only): the measuring kit of the experiment
tracks.

  python3 scripts/trackcmp.py --work W --base RUN_A --run RUN_B [--base2 RUN_C --run2 RUN_D]
                              [--json out.json] [--no-gates] [--no-x] [--per-config]
                              [--exclude-sample RUN_S]

--exclude-sample RUN_S: leave out the faults of RUN_S's sample (e.g. the seed-1 sample that
pack, --pick or compaction chose on), so a --sample 0 pair is graded out of sample.
RUN_*: a run name in results/<fabric>/ or a run directory. Per pair (the second pair, e.g.
the same arms on another seed, is optional) it prints:
  - coverage of all sampled faults, with the 95% interval;
  - "fabric without memories": all faults minus those of the BlockRAM macros (paths of a
    RAM macro instance, the part pipeline.report gives them) and the RegFile BEL faults
    (driver cell inside the BEL: reached from its input nets, or src in RegFile_32x4.v;
    synth/faults.csv column driver);
  - per part, as fabtest report groups them (pipeline.part_of);
  - per category of the LUT4AB faults, from the driver cell (src file:line of
    LUT4c_frame_config_dffesr.v: carry Co, flop always block; LUT4c I0 mux, table mux and
    output mux, MUX8LUT, ConfigMem latches, switch matrix; EN / SR switch-matrix muxes
    LA_EN .. LH_SR, J_EN_BEG0 / J_SR_BEG0 by pack.nearest_muxes);
  - gained, lost, net and z = net / sqrt(gained + lost) (B against A);
  - kept and left-out configs (faultsim/configs.json);
  - per run the X share of the W_IO pad outputs (A_I_top, B_I_top) over the sampled
    vectors, from the model's expected outputs and (unless --no-gates) the gate-level
    fault-free run, and the vectors per config;
  - configs, vectors and tester time = configs x 60 us + configs x vectors x 20 ns.
Only status D counts. Works on drop-mode runs (faultsim --drop: "-" cells); per-config
detection counts are first detections there and labelled so.
"""
from __future__ import annotations

import csv
import json
import math
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

CFG_US, VEC_NS = 60.0, 20.0   # tester time: per config load, per vector
PADS = re.compile(r"(?:^|_)(A|B)_I_top$")
ENSR = re.compile(r"^(L[A-H]_(EN|SR)|J_(EN|SR)_BEG\d)$")
LUT4C = "LUT4c_frame_config_dffesr.v"
LUTSCOPE = re.compile(r"Inst_L([A-H])_LUT4c_frame_config_dffesr\.(.*)$")
# a LUT4c's O: LA_O .. LH_O, in the flat netlist the tile net A .. H (MUX8LUT's inputs)
LUTOUT = re.compile(r"^Tile_X\d+Y\d+_LUT4AB\.(?:(?:Inst_\w+_switch_matrix\.)?L[A-H]_O|[A-H])$")
ANON = re.compile(r"^(?:Tile_X\d+Y\d+_\w+?\.)?(?:Tile_X\d+Y\d+_\w+?\.)?(?:n\d+|\$.*)$")


def ci95(k: int, n: int) -> float:
    p = k / n if n else 0.0
    return 100 * 1.96 * math.sqrt(p * (1 - p) / n) if n else 0.0


def run_path(results: Path, r: str) -> Path:
    p = Path(r)
    if (p / "configs.json").exists():
        return p
    p = results / r
    if not (p / "configs.json").exists():
        raise SystemExit(f"trackcmp: no run {r} (looked in {results})")
    return p


def load_rows(run: Path) -> tuple[dict, list, bool]:
    """id -> (path, detected) over the run's chunks; the config columns; drop mode."""
    out, cols = {}, None
    for p in sorted((run / "faultsim").glob("chunk_*.csv")):
        with p.open() as fh:
            r = csv.reader(fh)
            head = next(r)
            if cols is None:
                cols = head[3:]
            elif head[3:] != cols:
                raise SystemExit(f"trackcmp: {p} has other configs than the first chunk")
            for row in r:
                out[row[0]] = (row[1], "D" in row[3:], row[3:])
    if not out:
        raise SystemExit(f"trackcmp: {run} has no fault simulation (faultsim first)")
    meta = json.loads((run / "faultsim" / "sample.json").read_text())
    return out, cols, bool(meta.get("drop"))


class Classifier:
    """Fault -> part (pipeline.part_of), memory (BlockRAM macro / RegFile BEL), and for
    LUT4AB faults a category from the driver cell."""

    def __init__(self, spec, work: Path, ids: set):
        from fabtest import pipeline
        from fabtest.patterns.config import pack as pk
        from fabtest.sim.fastsim import fastsim
        self.spec, self.pipeline = spec, pipeline
        self.info = {}
        with (work / "synth" / "faults.csv").open() as fh:
            for f in csv.DictReader(fh):
                if f["id"] in ids:
                    self.info[f["id"]] = f
        d = json.loads((work / "synth" / "netlist.json").read_text())
        top = next(m for m in d["modules"].values() if "cells" in m and m.get("attributes", {}).get("top")) \
            if any(m.get("attributes", {}).get("top") for m in d["modules"].values()) else next(iter(d["modules"].values()))
        self.src = {n: c.get("attributes", {}).get("src", "") for n, c in top["cells"].items()}
        del d, top
        self.nl = nl = fastsim.Netlist("fabtest", work / "synth" / "netlist.json")
        self.cell_of = {n: i for i, n in enumerate(nl.cell_names)}
        self.names = defaultdict(list)
        for n, b in nl.net_bit.items():
            self.names[int(b)].append(n)
        self.mux_of = pk.mux_nets(nl)
        self.pins = defaultdict(set)   # LUT EN / SR pin nets: the outputs of the L?_EN / L?_SR muxes
        for n, b in nl.net_bit.items():
            m = pk.LUTPIN.match(n)
            if m and m.group(4) in ("EN", "SR"):
                self.pins[int(b)].add(((int(m.group(1)) - 1, int(m.group(2))), f"L{m.group(3)}_{m.group(4)}"))
        self.pk = pk
        macros = spec.d["top"]["macros"]
        self.mem_macros = {m["module"] for m in macros if "RAM" in m["module"].upper()}
        self.mem_insts = tuple(m["inst"] + "." for m in macros if m["module"] in self.mem_macros)
        self.rf_cells = self._regfile_cells(spec)

    def _regfile_cells(self, spec) -> set:
        """Cell names inside the RegFile BELs (module name with "regfile"): every cell of the
        tile reached forward from the BEL's input nets (stopping at its output nets). The flat
        netlist keeps the tile-level nets (D0, A_ADR0, AD0, ...) or the BEL-scoped ones
        (Inst_RegFile_32x4.W_ADR[0]); both are seeds / stops. The storage flops, the address
        decoders, the read muxes and the output registers have no RegFile_32x4.v src of their own,
        so the src rule alone finds only a few of them."""
        nl = self.nl
        out: set = set()
        for ty, t in spec.d.get("types", {}).items():
            for bel in t.get("bels", []):
                if "regfile" not in bel["module"].lower():
                    continue
                pre, inst = bel.get("prefix", ""), f"Inst_{bel.get('prefix', '')}{bel['name']}"

                def names(ports):
                    s = set()
                    for p in ports:
                        s.add(pre + p)
                        m = re.match(r"(.*?)(\d+)$", p)
                        s.update({f"{inst}.{m.group(1)}[{m.group(2)}]", f"{inst}.{p}"} if m else {f"{inst}.{p}"})
                    return s
                ins, outs = names(bel["inputs"]), names(bel["outputs"])
                rx = re.compile(rf"^(Tile_X\d+Y\d+_{re.escape(ty)})\.(.+)$")
                tiles: dict = defaultdict(lambda: (set(), set()))
                for n, b in nl.net_bit.items():
                    m = rx.match(n)
                    if m and m.group(2) in ins:
                        tiles[m.group(1)][0].add(int(b))
                    elif m and m.group(2) in outs:
                        tiles[m.group(1)][1].add(int(b))
                for tn, (seed, stop) in tiles.items():
                    seen, front = set(seed), list(seed)
                    while front:
                        nxt = []
                        for b in front:
                            for c in nl.rd_idx[nl.rd_off[b]:nl.rd_off[b + 1]]:
                                name = nl.cell_names[int(c)]
                                if not name.startswith(tn + "."):
                                    continue
                                out.add(name)
                                o = int(nl.out[int(c)])
                                if o not in stop and o not in seen:
                                    seen.add(o)
                                    nxt.append(o)
                        front = nxt
        return out

    def _src(self, fid: str) -> list[tuple[str, int]]:
        """(file, line) of the driver cell's src attribute, the fabtest_top.v wrapper left out."""
        dr = self.info[fid]["driver"]
        if not dr or dr.startswith("port:"):
            return []
        out = []
        for p in self.src.get(dr.rsplit(".", 1)[0], "").split("|"):
            m = re.match(r"(?:.*/)?([^/:]+):(\d+)", p)
            if m and m.group(1) != "fabtest_top.v":
                out.append((m.group(1), int(m.group(2))))
        return out

    def part(self, fid: str) -> str:
        return self.pipeline.part_of(self.spec, self.info[fid]["path"])

    def memory(self, fid: str) -> str | None:
        """"BlockRAM" (a RAM macro's fault), "RegFile" (a RegFile BEL's), else None."""
        path = self.info[fid]["path"]
        if path.startswith(self.mem_insts) or self.part(fid) in self.mem_macros:
            return "BlockRAM"
        dr = self.info[fid]["driver"]
        if (dr and dr.rsplit(".", 1)[0] in self.rf_cells) or any("RegFile_32x4" in f for f, _ in self._src(fid)):
            return "RegFile"
        return None

    def _named(self, bit: int) -> list[str]:
        return [n for n in self.names.get(bit, ()) if not ANON.match(n)]

    def _scope(self, bit: int) -> str | None:
        """The first named place met forward from bit (combinational readers, a few levels):
        a LUT output (the LUT4c output mux), a net inside a LUT4c (table mux, I0 mux), a LUT
        input pin or a switch-matrix net / mux output ("switch matrix"), MUX8LUT."""
        nl = self.nl
        seen, front = {bit}, [bit]
        for _ in range(8):
            for b in front:
                for n in self._named(b):
                    if LUTOUT.match(n):
                        return "LUT4c output mux"
                    m = LUTSCOPE.search(n)
                    if m:
                        rest = m.group(2)
                        if rest.startswith("inst_cus_mux161") or rest == "LUT_out":
                            return "LUT4c table mux"
                        if rest.startswith("cus_mux21_I0mux") or rest == "I0mux":
                            return "LUT4c I0 mux"
                        if rest.startswith("cus_mux21_O") or rest == "O":
                            return "LUT4c output mux"
                        if re.match(r"I\[\d\]$|EN$|SR$", rest):   # a LUT input pin: driven by the switch matrix
                            return "switch matrix"
                if b in self.mux_of:
                    return "switch matrix"
                for n in self._named(b):
                    if "Inst_MUX8LUT_frame_config_mux." in n:
                        return "MUX8LUT"
                    if "_switch_matrix." in n:
                        return "switch matrix"
            nxt = []
            for b in front:
                for c in nl.rd_idx[nl.rd_off[b]:nl.rd_off[b + 1]]:
                    o = int(nl.out[c])
                    if nl.type[c] not in (4, 5) and o not in seen:
                        seen.add(o)
                        nxt.append(o)
            front = nxt
            if not front:
                break
        return None

    def category(self, fid: str) -> str:
        f = self.info[fid]
        if not f["driver"] or f["driver"].startswith("port:"):
            return "tile port"
        src = self._src(fid)
        files = {s for s, _ in src}
        if LUT4C in files:
            line = next(n for s, n in src if s == LUT4C)
            if line == 113:
                return "LUT4c carry (Co)"
            if 115 <= line <= 120:
                return "LUT4c flop (always block)"
        if any(s.startswith("MUX8LUT") for s in files):
            return "MUX8LUT"
        if ("models_pack.v", 12) in src or re.search(r"\.ConfigBits\[\d+\]$", f["path"]):
            return "ConfigMem latch"
        bit = int(self.nl.net_bit[f["net"]])
        k = self._scope(bit)
        if k and k != "switch matrix":
            return k
        near = self.pk.nearest_muxes(self.nl, self.mux_of, bit, pins=self.pins)
        if near and all(ENSR.match(o) for _, o in near):
            return "switch matrix EN / SR"
        if k == "switch matrix" or near:
            return "switch matrix"
        if LUT4C in files:
            return "LUT4c other"
        return "LUT4AB other"


_MODELS: dict = {}


def run_model(spec, run: Path):
    """The model with the run's random vector count (sample.json "vectors", e.g. simulated
    under FABTEST_VECTORS_RANDOM), so two runs of other counts are each profiled with their
    own vectors (54 for a sample.json without the key, the work dir's count without one)."""
    from fabtest import pipeline
    v = n0 = spec.cfg["vectors"]["random"]
    try:
        v = int(json.loads((run / "faultsim" / "sample.json").read_text()).get("vectors", 54))   # older: 54
    except (OSError, ValueError, TypeError):
        pass
    if v not in _MODELS:
        if v == n0:
            _MODELS[v] = pipeline.model(spec)
        else:
            from fabtest.model.generic import GenericFabric
            _MODELS[v] = GenericFabric(spec, n_rand=v)
    return _MODELS[v]


def x_profile(spec, work: Path, run: Path, gates: bool, nl=None) -> list[dict]:
    """Per config of the run: vectors applied, sampled vectors, X share of the W_IO pad
    outputs (A_I_top / B_I_top) in the model's expected outputs and (gates) in the gate-level
    fault-free run."""
    from fabtest import pipeline
    from fabtest.sim import stimuli
    from fabtest.sim.fastsim import fastsim
    ff = run_model(spec, run)
    data = json.loads((run / "configs.json").read_text())
    out = []
    for c in range(len(data["configs"])):
        sels, _o, _l = stimuli.config_setup(ff, data, c)
        nv = len(stimuli.config_vectors(ff, data, c, sels))
        st = stimuli.build_stim(ff, data, c)
        o = [k for k, n in enumerate(st.out_names) if PADS.search(n)]
        ns = int(st.sample.sum())
        e = {"config": st.name, "vectors": nv, "sampled": ns, "pad_outputs": len(o)}
        if st.expected is not None and o:
            e["x_model"] = round(100 * sum(row[k] == "x" for row in st.expected for k in o) / (len(st.expected) * len(o)), 3)
        if gates and o:
            try:
                g = fastsim.outputs(nl, st)
                e["x_gates"] = round(100 * sum(row[k] == "x" for row in g for k in o) / (len(g) * len(o)), 3)
            except RuntimeError as err:   # the fault-free lane oscillates: the config is left out anyway
                e["x_gates"] = None
                e["gates_error"] = str(err)
        out.append(e)
    return out


def compare(spec, work: Path, ra: Path, rb: Path, cl_cache: dict, gates: bool, do_x: bool, per_config: bool,
            L: list) -> dict:
    A, ca, dropa = load_rows(ra)
    B, cb, dropb = load_rows(rb)
    if EXCLUDE:   # --exclude-sample: the faults another run's sample holds (out-of-sample grading)
        A = {k: v for k, v in A.items() if k not in EXCLUDE[1]}
        B = {k: v for k, v in B.items() if k not in EXCLUDE[1]}
        L.append(f"trackcmp: the {len(EXCLUDE[1])} faults of {EXCLUDE[0]}'s sample left out")
    if set(A) != set(B):
        raise SystemExit(f"trackcmp: {ra.name} and {rb.name} are not on the same fault sample "
                         f"({len(A)} / {len(B)} faults, {len(set(A) ^ set(B))} ids differ)")
    ids = set(A)
    key = frozenset(ids)
    if key not in cl_cache:
        cl_cache.clear()
        cl_cache[key] = Classifier(spec, work, ids)
    cl = cl_cache[key]
    n = len(ids)
    res: dict = {"base": ra.name, "run": rb.name, "faults": n, "drop": {"base": dropa, "run": dropb}}
    da = sum(v[1] for v in A.values())
    db = sum(v[1] for v in B.values())
    gained = sum(1 for i in ids if B[i][1] and not A[i][1])
    lost = sum(1 for i in ids if A[i][1] and not B[i][1])
    z = (gained - lost) / math.sqrt(gained + lost) if gained + lost else 0.0
    nm = [i for i in ids if cl.memory(i) is None]
    mem = Counter(cl.memory(i) for i in ids if cl.memory(i))
    nma, nmb = sum(A[i][1] for i in nm), sum(B[i][1] for i in nm)
    gnm = sum(1 for i in nm if B[i][1] and not A[i][1])
    lnm = sum(1 for i in nm if A[i][1] and not B[i][1])
    res["all"] = {"base": [da, round(100 * da / n, 3), round(ci95(da, n), 3)],
                  "run": [db, round(100 * db / n, 3), round(ci95(db, n), 3)],
                  "gained": gained, "lost": lost, "net": gained - lost, "z": round(z, 3)}
    znm = (gnm - lnm) / math.sqrt(gnm + lnm) if gnm + lnm else 0.0
    res["without_memories"] = {"faults": len(nm), "excluded": dict(mem),
                               "base": [nma, round(100 * nma / max(len(nm), 1), 3), round(ci95(nma, len(nm)), 3)],
                               "run": [nmb, round(100 * nmb / max(len(nm), 1), 3), round(ci95(nmb, len(nm)), 3)],
                               "gained": gnm, "lost": lnm, "net": gnm - lnm, "z": round(znm, 3)}
    w = max(len(ra.name), len(rb.name), 8)
    L.append(f"trackcmp: {ra.name} -> {rb.name}, {n} sampled faults"
             + ("" if not (dropa or dropb) else
                f" (drop mode: {', '.join(r.name for r, d in ((ra, dropa), (rb, dropb)) if d)})"))
    L.append(f"  {'all':26s} {ra.name:>{w}s} {100 * da / n:6.2f}% +- {ci95(da, n):.2f}   "
             f"{rb.name:>{w}s} {100 * db / n:6.2f}% +- {ci95(db, n):.2f}")
    L.append(f"  {'fabric without memories':26s} {ra.name:>{w}s} {100 * nma / max(len(nm), 1):6.2f}% +- "
             f"{ci95(nma, len(nm)):.2f}   {rb.name:>{w}s} {100 * nmb / max(len(nm), 1):6.2f}% +- {ci95(nmb, len(nm)):.2f}"
             f"   ({len(nm)} faults; left out: {', '.join(f'{k} {v}' for k, v in sorted(mem.items())) or 'none'})")
    L.append(f"  gained {gained}, lost {lost}, net {gained - lost:+d}, z {z:+.2f}"
             f"   (without memories: gained {gnm}, lost {lnm}, net {gnm - lnm:+d}, z {znm:+.2f})")

    def table(title: str, keyf, subset) -> dict:
        tot, xa, xb, g, lo = Counter(), Counter(), Counter(), Counter(), Counter()
        for i in subset:
            k = keyf(i)
            tot[k] += 1
            xa[k] += A[i][1]
            xb[k] += B[i][1]
            g[k] += B[i][1] and not A[i][1]
            lo[k] += A[i][1] and not B[i][1]
        L.append(f"  {title:30s} {'faults':>7s} {ra.name[:10]:>10s} {rb.name[:10]:>10s} {'gained':>7s} {'lost':>6s} {'net':>6s}")
        out = {}
        for k in sorted(tot, key=lambda k: -tot[k]):
            L.append(f"    {k:28s} {tot[k]:7d} {100 * xa[k] / tot[k]:9.2f}% {100 * xb[k] / tot[k]:9.2f}% "
                     f"{g[k]:7d} {lo[k]:6d} {g[k] - lo[k]:+6d}")
            out[k] = {"faults": tot[k], "base": xa[k], "run": xb[k], "gained": g[k], "lost": lo[k]}
        return out
    res["parts"] = table("part", cl.part, ids)
    lut = [i for i in ids if cl.part(i) == "LUT4AB"]
    if lut:
        cat = {i: cl.category(i) for i in lut}
        res["lut4ab_categories"] = table("LUT4AB category", cat.get, lut)
    for tag, r, cols, drop in (("base", ra, ca, dropa), ("run", rb, cb, dropb)):
        kc = json.loads((r / "faultsim" / "configs.json").read_text()) if (r / "faultsim" / "configs.json").exists() else {}
        rows = A if tag == "base" else B
        per = [sum(v[2][k] == "D" for v in rows.values()) for k in range(len(cols))]
        e = {"kept": kc.get("kept", cols), "left_out": kc.get("left_out", []), "detections_per_config": dict(zip(cols, per)),
             "per_config_is_first_detection": drop}
        if do_x:
            x = x_profile(spec, work, r, gates, cl.nl)
            e["x"] = x
            kept = set(e["kept"])
            xk = [c for c in x if c["config"] in kept]
            nv = sum(c["vectors"] for c in xk)
            e["configs"], e["vectors"] = len(xk), nv
            e["tester_us"] = round(len(xk) * CFG_US + nv * VEC_NS / 1000, 3)
            xm = [c["x_model"] for c in xk if c.get("x_model") is not None]
            xg = [c["x_gates"] for c in xk if c.get("x_gates") is not None]
            e["x_model_mean"] = round(sum(xm) / len(xm), 3) if xm else None
            e["x_gates_mean"] = round(sum(xg) / len(xg), 3) if xg else None
            worst = max(xk, key=lambda c: c.get("x_gates") or c.get("x_model") or 0, default=None)
            L.append(f"  {r.name}: {len(xk)} configs kept" + (f", left out {', '.join(e['left_out'])}" if e["left_out"] else "")
                     + f"; {nv} vectors ({nv / max(len(xk), 1):.1f} per config, "
                     f"{sum(c['sampled'] for c in xk) / max(len(xk), 1):.1f} sampled); tester time {e['tester_us']:.1f} us; "
                     f"pad X share model {e['x_model_mean'] if xm else '-'}%"
                     + (f", gates {e['x_gates_mean']}%" if xg else "")
                     + (f" (worst {worst['config']}: model {worst.get('x_model')}%"
                        + (f", gates {worst['x_gates']}%" if worst.get("x_gates") is not None else "") + ")"
                        if worst else ""))
            if per_config:
                L.append(f"    {'config':8s} {'vectors':>7s} {'sampled':>7s} {'X model':>8s} {'X gates':>8s} "
                         f"{'D first' if drop else 'D':>8s}")
                for c in x:
                    L.append(f"    {c['config']:8s} {c['vectors']:7d} {c['sampled']:7d} {str(c.get('x_model', '-')):>8s} "
                             f"{str(c.get('x_gates', '-')):>8s} {e['detections_per_config'].get(c['config'], '-')!s:>8s}"
                             + ("" if c["config"] in kept else "  left out"))
        else:
            L.append(f"  {r.name}: {len(e['kept'])} configs kept" + (f", left out {', '.join(e['left_out'])}" if e["left_out"] else ""))
        res[tag + "_configs"] = e
    return res


EXCLUDE: tuple = ()   # --exclude-sample RUN: (RUN, the fault ids of its sample)


def main() -> int:
    global EXCLUDE
    args = sys.argv[1:]
    val = ("--work", "--base", "--run", "--base2", "--run2", "--json", "--exclude-sample")
    opt = {}
    i = 0
    while i < len(args):
        if args[i] in val and i + 1 < len(args):
            opt[args[i]] = args[i + 1]
            i += 2
            continue
        if args[i] not in ("--no-gates", "--no-x", "--per-config"):
            raise SystemExit(f"trackcmp: unknown argument {args[i]} (see the docstring)")
        i += 1
    if not all(k in opt for k in ("--work", "--base", "--run")) or (("--base2" in opt) != ("--run2" in opt)):
        print(__doc__)
        return 2
    from fabtest import spec as specmod
    from fabtest.paths import RESULTS
    work = Path(opt["--work"])
    spec = specmod.load(work)
    results = RESULTS / work.name
    if "--exclude-sample" in opt:
        ex = run_path(results, opt["--exclude-sample"])
        EXCLUDE = (ex.name, set(load_rows(ex)[0]))
    t0 = time.time()
    pairs = [(opt["--base"], opt["--run"])] + ([(opt["--base2"], opt["--run2"])] if "--base2" in opt else [])
    L: list[str] = []
    out, cache = [], {}
    for a, b in pairs:
        out.append(compare(spec, work, run_path(results, a), run_path(results, b), cache,
                           "--no-gates" not in args, "--no-x" not in args, "--per-config" in args, L))
    if len(out) == 2:
        both = all(r["without_memories"]["net"] > 0 for r in out)
        L.append(f"trackcmp: net without memories {out[0]['without_memories']['net']:+d} / "
                 f"{out[1]['without_memories']['net']:+d}: {'positive on both pairs' if both else 'not positive on both pairs'}")
    L.append(f"trackcmp: {time.time() - t0:.0f} s")
    print("\n".join(L))
    if "--json" in opt:
        Path(opt["--json"]).write_text(json.dumps({"work": str(work), "pairs": out}, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
