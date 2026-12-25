"""X diagnosis of a routed config set (fabtest xreport): where the X at the pads comes from.

Per config the clocked three-valued model (fabric.seq_expected, partial, with a trace) is
run on the config's own vectors (stimuli.config_vectors), and for every vector:
  - which W_IO pad outputs (A_I_top / B_I_top) are X;
  - the sources of each X, walked back through the ops of the model to nets that carry X
    by themselves: a flop that was never defined ("power-up <tile>": no reset reached it,
    or it loaded X before the SR pulse), a BlockRAM read ("BRAM <k>": a word not yet
    written, a read-during-write, an X C bit or address), a RegFile entry, an undriven net
    ("ring", "XU"), an unmodelled BEL output ("unmodelled <tile>"). A flop's sources are
    carried through time: the sources of what it loaded (or of its X SR / EN) at the
    clock it became X.
With gates, the gate-level fault-free run (fastsim.outputs) of the same stimulus gives the
gates' X per pad and vector, and the samples where the model is X but the gates are
defined (model pessimism: lost observations) are listed with their sources.

This file is outside model/ on purpose: it is not part of the stimulus code hash.
"""
from __future__ import annotations

import json
import re
from collections import Counter

from fabtest.model import fabric
from fabtest.model import sm_configs as sc

PADS = re.compile(r"(?:^|[_/])(A|B)_I_top$")


def _isx(x) -> bool:
    return bool(x[0] and x[1])


def _zero(tt: int, ins: list) -> bool:
    """A LUT with X inputs whose every table entry the defined inputs allow is 0: 0 in the
    gates (an AND / OR mux tree is zero-dominant in three-valued logic), X in fabric._lut3."""
    for e in range(1 << len(ins)):
        if all((h if (e >> j) & 1 else l) for j, (h, l) in enumerate(ins)) and (tt >> e) & 1:
            return False
    return True


def _tile_of(n: str) -> str:
    return n.split("/", 1)[0]


def rst_at(ff, sels: dict):
    """The vector of the config's SR pulse (stimuli.config_vectors), None without one."""
    for t in getattr(ff, "io_tiles", ()):
        s = sels.get(t, {})
        if "__rst" in s:
            at = s.get("__rst_at", 0)
            return min(at) if isinstance(at, list) else at
    return None


def config_x(ff, data: dict, c: int, nl=None) -> dict:
    """X profile and X sources of config c (see the module docstring); nl: the gate-level
    netlist (fastsim.Netlist) for the gates' X, None: the model only."""
    from fabtest.sim import stimuli
    sels, _order, luts = stimuli.config_setup(ff, data, c)
    vecs = stimuli.config_vectors(ff, data, c, sels)
    ops = ff.ops(sels, luts)
    opmap = {n: (op, a) for n, op, a in ops}
    deps = {n: fabric._deps(op, a) for n, op, a in ops}
    rings = set(getattr(ff, "rings", ()))
    seeds = set(getattr(ff, "x_seeds", ()))
    regs = [(t, x) for t in ff.lut_tiles for x in sc.LUTS if luts[t][x][2]]
    flop_of = {ff.canon(t, f"L{x}_O"): (t, x) for (t, x) in regs}
    fin = {(t, x): (fabric.lut_index_nets(ff, t, x, luts[t][x][1]), ff.canon(t, f"L{x}_SR"),
                    ff.canon(t, f"L{x}_EN")) for (t, x) in regs}
    outs = fabric.observed(ff, sels)   # the pad outputs; the shared pins of route --opt pindir
    pads = [k for k, n in enumerate(outs) if outs is not ff.border_out or PADS.search(n)]
    origin = {f: frozenset({f"power-up {ff.tn(f[0])}"}) for f in regs}

    def label_c(n):
        if n in rings:
            return frozenset({"ring"})
        if n in seeds:
            return frozenset({f"unmodelled {_tile_of(n)}"})
        return frozenset({n if n == "XU" else f"const {n}"})

    def srcs(v, n0, memo, fsrc):
        """Sources of the X on net n0 (values v), memo per evaluation."""
        stack, on = [n0], set()
        while stack:
            m = stack[-1]
            if m in memo:
                stack.pop()
                continue
            on.add(m)
            ent = opmap.get(m)
            if ent is None:
                memo[m] = frozenset({f"? {m}"})
                stack.pop()
                continue
            op, a = ent
            if op == "q" and m in flop_of:
                memo[m] = fsrc[flop_of[m]]
            elif op == "c":
                memo[m] = label_c(m)
            elif op == "Q":
                memo[m] = frozenset({f"BRAM {a[1][0]}"})
            elif op == "r":   # W_IO A_Q / B_Q before the first edge
                memo[m] = frozenset({f"W_IO register {m}"})
            elif op == "F" and not any(_isx(v[p]) for p in a[0][1:]):
                memo[m] = frozenset({f"RegFile {ff.tn(a[1][0])}"})
            else:
                xs = [p for p in deps.get(m, ()) if p in v and _isx(v[p])]
                pend = [p for p in xs if p not in memo and p not in on]
                if pend:
                    stack.extend(pend)
                    continue
                out = frozenset()
                for p in xs:
                    out = out | memo.get(p, frozenset({"loop"}))
                if op in ("M", "Mb"):   # pessimism candidates of the model: any X input, every output X
                    out = out | {"via DSP"}
                elif op == "F":
                    out = out | {"via RegFile address"}
                elif op == "l" and _zero(a[1], [v[p] for p in a[0]]):
                    out = out | {"via LUT that is 0 in the gates"}
                memo[m] = out or frozenset({f"? {m}"})
            stack.pop()
        return memo[n0]

    xpad = Counter()             # pad output index -> X vectors
    xvec: list[int] = []         # per vector: X pad outputs
    by_src = Counter()           # source -> X pad samples it reaches
    model_x: list[set] = []      # per vector: the X pad outputs

    def trace(k, pre, post):
        nonlocal origin
        memo: dict = {}
        new = {}
        for f in regs:
            if not _isx(post[ff.canon(f[0], f"L{f[1]}_O")]):
                new[f] = frozenset()
                continue
            ins, srn, enn = fin[f]
            if _isx(pre[enn]):
                new[f] = srcs(pre, enn, memo, origin)
            elif not pre[enn][0]:   # EN = 0: holds its X
                new[f] = origin[f]
            elif _isx(pre[srn]):
                new[f] = srcs(pre, srn, memo, origin)
            else:
                s = frozenset()
                for p in ins:
                    if _isx(pre[p]):
                        s = s | srcs(pre, p, memo, origin)
                new[f] = s or origin[f]
        origin = new
        memo2: dict = {}
        xs = set()
        for j in pads:
            n = outs[j]
            if _isx(post[n]):
                xs.add(j)
                xpad[j] += 1
                for s in srcs(post, n, memo2, origin):
                    by_src[s] += 1
        model_x.append(xs)
        xvec.append(len(xs))
        post_src.append({j: srcs(post, outs[j], memo2, origin) for j in xs})

    post_src: list[dict] = []
    flags, _exp = fabric.seq_expected(ff, sels, None, vecs, luts, partial=True, trace=trace)
    nv, npad = len(vecs), len(pads)
    ra = rst_at(ff, sels)
    after = [k for k in range(nv) if (ra is None or k > ra) and xvec[k]]
    e = {"config": f"FF{c:02d}", "vectors": nv, "sampled": int(sum(flags)), "pads": npad, "rst_at": ra,
         "x_model": round(100 * sum(xvec) / max(nv * npad, 1), 3),
         "x_vectors_after_pulse": len(after), "first_x_after_pulse": after[0] if after else None,
         "last_x": max((k for k in range(nv) if xvec[k]), default=None),
         "per_pad": {outs[j]: round(100 * xpad[j] / nv, 1) for j in pads},
         "per_vector": "".join("." if n == 0 else str(min(n, 9)) for n in xvec),
         "sources": dict(by_src.most_common())}
    if nl is not None and pads:
        from fabtest.sim.fastsim import fastsim
        st = stimuli.build_stim(ff, data, c)
        try:
            rows = fastsim.outputs(nl, st)
        except RuntimeError as err:   # the fault-free check fails: the config is left out anyway
            e["gates_error"] = str(err)
            return e
        oi = pads   # st.out_names in the order of outs (as trackcmp.x_profile reads them)
        samp = [k for k in range(nv) if flags[k]]
        gx = [0] * nv
        pess, pess_src = 0, Counter()
        for row, k in zip(rows, samp):
            for j, o in zip(pads, oi):
                if row[o] == "x":
                    gx[k] += 1
                elif j in model_x[k]:
                    pess += 1
                    for s in post_src[k][j]:
                        pess_src[s] += 1
        e["x_gates"] = round(100 * sum(gx) / max(nv * npad, 1), 3)
        e["per_vector_gates"] = "".join("." if n == 0 else str(min(n, 9)) for n in gx)
        e["pessimistic"] = pess
        e["pessimistic_sources"] = dict(pess_src.most_common())
    return e


def xreport(spec, work, run, only=None, gates: bool = False, top: int = 6) -> tuple[str, list]:
    """Text report and per-config entries (config_x) of run's configs (only: indices)."""
    from fabtest import pipeline
    ff = pipeline.model(spec)
    data = json.loads((run / "configs.json").read_text())
    nl = None
    if gates:
        from fabtest.sim.fastsim import fastsim
        nl = fastsim.Netlist("fabtest", pipeline.netlist_of(work, run))
    out, L = [], [f"fabtest xreport: {run.name}, {len(data['configs'])} configs"
                  f"{' (model and gates)' if gates else ' (model)'}",
                  "  per vector: . = no pad output X, n = n pad outputs X; pulse = the SR pulse vector",
                  f"  unknown seeds (unmodelled BEL outputs, W_IO A_Q / B_Q): {len(getattr(ff, 'x_seeds', ()))}; "
                  f"muxes with every input unknown (X whatever the code): {len(getattr(ff, 'x_muxes', ()))}"
                  + (f" ({', '.join(sorted(ff.x_muxes)[:8])})" if getattr(ff, "x_muxes", None) else "")]
    for c in range(len(data["configs"])):
        if only is not None and c not in only:
            continue
        e = config_x(ff, data, c, nl)
        out.append(e)
        g = f", gates {e['x_gates']:.1f}% (model X / gates defined: {e['pessimistic']})" if "x_gates" in e else \
            f", gates: {e['gates_error']}" if "gates_error" in e else ""
        L.append(f"  {e['config']}: pad X model {e['x_model']:.1f}%{g}; pulse {e['rst_at']}, "
                 f"X after it in {e['x_vectors_after_pulse']} vectors (first {e['first_x_after_pulse']}), "
                 f"last X {e['last_x']}")
        L.append(f"    model {e['per_vector']}")
        if "per_vector_gates" in e:
            L.append(f"    gates {e['per_vector_gates']}")
        src = list(e["sources"].items())[:top]
        if src:
            L.append("    sources: " + ", ".join(f"{s} {n}" for s, n in src))
        ps = list(e.get("pessimistic_sources", {}).items())[:top]
        if ps:
            L.append("    pessimistic: " + ", ".join(f"{s} {n}" for s, n in ps))
    if out:
        mean = sum(e["x_model"] for e in out) / len(out)
        worst = max(out, key=lambda e: e["x_model"])
        L.append(f"  mean pad X model {mean:.2f}%, worst {worst['config']} {worst['x_model']:.1f}%"
                 + (f"; gates mean {sum(e['x_gates'] for e in out if 'x_gates' in e) / max(sum('x_gates' in e for e in out), 1):.2f}%"
                    if gates else ""))
        tot = Counter()
        for e in out:
            tot.update(e["sources"])
        kinds = Counter()
        for s, n in tot.items():
            kinds[s.split(" ")[0]] += n
        L.append("  X pad samples by source kind: " + ", ".join(f"{k} {n}" for k, n in kinds.most_common()))
    return "\n".join(L) + "\n", out
