"""Late clocks: a clock buffer that is slow, so that every flop behind it gets its clock late.

The fault list and the kernel know late values, not late edges. Here every flop is split into the
half that samples and the half that puts the value out, each with its own clock, once on time and
once late. A lane's fault picks the late clocks for the flops behind one net of the clock network;
the order of the four edges (program) says what the lateness does. The kernel is unchanged.

Effects, by how late the buffer is (T: the time between two clocks of a burst):
  hold     later than the data takes: at any clock speed a late flop samples values that the flops
           on time have already changed. Nothing arrives too late.
  setup    earlier than that: every flop samples what it should, but what a late flop puts out
           misses the next clock of a burst in the flops on time.
  both     later than the data takes, and what is put out then misses the next clock of a burst:
           a little less than T.
  no-rise  a rise slower than the pulse is long: the late flops get no clock in a burst.
  no-fall  a fall slower than the pause: a burst is one clock for them.
A real buffer has these effects only on the paths that are short (hold) or long (setup) enough for
its delay; here they are on all paths between the flops on time and the late ones.
"""
from __future__ import annotations

import copy

import numpy as np

EFFECTS = ("hold", "setup", "both", "no-rise", "no-fall")
CLOCKS = ("late.sample", "late.out", "late.sample_late", "late.out_late")   # the split netlist's clock inputs
AND, OR, NOT, DFF = 0, 1, 2, 5


def split(nl, root: int, nets: list[int]):
    """nl with split flops and the late clocks. root: the clock input's net; nets: the nets of the
    clock network that can be late. Returns (the netlist, {net: its select net}: the fault on a
    net is stuck-at-1 on its select)."""
    flops = np.flatnonzero(nl.type == DFF)
    typ, a, b, c, out, rank = (x.tolist() for x in (nl.type, nl.a, nl.b, nl.c, nl.out, nl.rank))
    n = nl.n_nets

    def net() -> int:
        nonlocal n
        n += 1
        return n - 1

    def cell(t, x, y, o, r) -> int:
        typ.append(t); a.append(x); b.append(y); c.append(-1); out.append(o); rank.append(r)
        return o
    zero, one = net(), net()
    ports = [net() for _ in CLOCKS]
    sel = {x: net() for x in sorted(nets)}
    parent = {x: int(nl.a[nl.driver[x]]) if x in nl.driver else None for x in nl_clocks(nl, root)}
    for x in {a[i] for i in flops.tolist()}:
        inv = False
        while parent.get(x) is not None:
            inv ^= int(nl.type[nl.driver[x]]) == NOT
            x = parent[x]
        if x != root or inv:
            raise SystemExit("fabtest: late clocks: a flop does not run on the rising edge of the one clock input")
    top = max(rank) + 1
    late: dict[int, int] = {}

    def is_late(x: int) -> int:
        """The net that is 1 when x's clock is late: x or a net before it is the slow one."""
        if x not in late:
            up = is_late(parent[x]) if parent[x] is not None else zero
            late[x] = cell(OR, up, sel[x], net(), top) if x in sel else up
        return late[x]
    pins: dict[int, tuple[int, int]] = {}
    for i in flops.tolist():
        x = a[i]
        if x not in pins:
            z = is_late(x)
            if z == zero:
                pins[x] = ports[0], ports[1]
            else:
                on = cell(NOT, z, -1, net(), top + 1)
                pins[x] = tuple(cell(OR, cell(AND, on, ports[k], net(), top + 2),
                                     cell(AND, z, ports[k + 2], net(), top + 2), net(), top + 3) for k in (0, 1))
        q, m = out[i], net()
        a[i], out[i] = pins[x][0], m   # samples
        typ.append(DFF); a.append(pins[x][1]); b.append(one); c.append(m); out.append(q); rank.append(0)
    # the constants stay the last nets (Netlist)
    const = [*nl.const_net[:nl.n_const].tolist(), zero, one, *sel.values()]
    last = np.zeros(n, dtype=bool)
    last[const] = True
    to = np.empty(n + 1, dtype=np.int32)
    to[np.flatnonzero(~last)] = np.arange(n - len(const))
    to[const] = np.arange(n - len(const), n)
    to[-1] = -1   # no pin
    s = copy.copy(nl)
    s.type, s.rank = (np.ascontiguousarray(x, dtype=np.int32) for x in (typ, rank))
    s.a, s.b, s.c, s.out = (np.ascontiguousarray(to[x]) for x in (a, b, c, out))
    s.n_nets, s.n_cells = n, len(typ)
    s.port_bits = {k: int(to[x]) for k, x in [*nl.port_bits.items(), *zip(CLOCKS, ports)]}
    s.const_net = to[const]
    s.const_val = np.append(nl.const_val[:nl.n_const], [0, 1] + [0] * len(sel)).astype(np.int32)
    s.n_const = len(const)
    sel = {x: int(to[y]) for x, y in sel.items()}
    s.dff_slot = np.full(s.n_cells, -1, dtype=np.int32)
    ff = np.flatnonzero(s.type == DFF)
    s.dff_slot[ff] = np.arange(len(ff), dtype=np.int32)
    s.n_dff = len(ff)
    pin = np.concatenate([s.a, s.b, s.c])
    who = np.tile(np.arange(s.n_cells, dtype=np.int32), 3)[pin >= 0]
    pin = pin[pin >= 0]
    s.rd_idx = who[np.argsort(pin, kind="stable")]
    s.rd_off = np.concatenate([[0], np.cumsum(np.bincount(pin, minlength=n))]).astype(np.int32)
    return s, sel


def nl_clocks(nl, root: int) -> set:
    from fabtest.pipeline import clock_nets
    return clock_nets(nl) | {root}


def program(st, clock: str, effect: str):
    """The stimulus st (its edge flags say which windows are at speed) for the split netlist: every
    clock becomes the edges of the four clocks in the order that the effect gives them."""
    j = st.in_names.index(clock)
    edge = st.edge if st.edge is not None else np.zeros(len(st.rows), dtype=np.uint8)
    rows, sample = [], []
    MO, SO, ML, SL = range(4)
    behind = False   # the late flops still have to put out (setup) or to get (both) the last clock
    clk, first = 0, True   # first: the next clock is the first of its burst

    def put(row, on=None, look=0):
        rows.append(np.append(row, [int(k == on) for k in range(4)]))
        sample.append(look)
    for r, row in enumerate(st.rows):
        was, clk = clk, int(row[j])
        row = row.copy()
        row[j] = 0
        if clk <= was:
            put(row, None, int(st.sample[r]))
            continue
        fast, burst = edge[r] == 2, edge[r] > 0
        if effect == "hold":
            order = [MO, SO, ML, SL]
        elif effect == "setup":
            order = [MO, *([SL] if behind else []), ML, SO, *([] if fast else [SL])]
        elif effect == "both":
            order = [MO, *([ML, SL] if behind else []), SO, *([] if fast else [ML, SL])]
        elif burst and (effect == "no-rise" or not first):
            order = [MO, SO]
        else:
            order = [MO, ML, SO, SL]
        behind, first = bool(fast), not fast
        for k in order:
            put(row, k)
        if st.sample[r]:
            put(row, None, 1)
    out = copy.copy(st)
    out.rows, out.sample = np.array(rows, dtype=np.uint8), np.array(sample, dtype=np.uint8)
    out.in_names, out.edge = [*st.in_names, *CLOCKS], None
    return out


def grade(nl, stims: list, clock: str, nets: list[int], effects=EFFECTS, jobs: int = 4, state: int = 0) -> dict:
    """{effect: {net: [status per config]}} (fastsim: D, P, T, U) for a late clock at each of nets.
    state: the seed of a random power-up state (fastsim.power_state; 0: unknown, X). A flop that
    gets no clock keeps it, and only then the simulation can tell what comes out.
    The fault-free lane has to give the model's outputs in every config, or RuntimeError."""
    from concurrent.futures import ThreadPoolExecutor

    from fabtest.sim.fastsim import fastsim
    s, sel = split(nl, nl.port_bits[clock], nets)
    nets = sorted(nets)
    per = 64 * fastsim.MAXW - 1
    parts = [nets[k:k + per] for k in range(0, len(nets), per)]
    W = min(fastsim.MAXW, (max(map(len, parts)) + 64) // 64)

    def one(job):
        e, c, part = job
        eng = fastsim.Engine(s, [program(stims[c], clock, e)], W)
        return eng.run_one([(sel[x], 1) for x in part], 0, state=(state, stims[c].n_write) if state else None)
    work = [(e, c, p) for e in effects for c in range(len(stims)) for p in parts]
    out = {e: {x: [""] * len(stims) for x in nets} for e in effects}
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        for (e, c, part), res in zip(work, ex.map(one, work)):
            for x, v in zip(part, res):
                out[e][x][c] = v
    return out


def check(spec, work, run, states: int = 4, only: list[int] | None = None, jobs: int = 4, burst=(2, 3)) -> str:
    """Every buffer of the clock network slow, one at a time, in the run's configs (only: these) with
    their vectors as bursts: which effects of it the outputs show. A buffer that an effect only possibly
    shows (P: an output depends on a flop's power-up value) counts when each of `states` random
    power-up states shows it in some config (an estimate, as in check clock). run/lateclock.json."""
    import json
    import math
    import re
    import time
    from collections import Counter
    from concurrent.futures import ThreadPoolExecutor

    from fabtest import pipeline, synth
    from fabtest.sim import stimuli
    from fabtest.sim.fastsim import fastsim
    from fabtest.util import atomic_write_text
    t0 = time.time()
    nl = fastsim.Netlist("fabtest", pipeline.netlist_of(work, run))
    prog = stimuli.Program("transition", "burst", tuple(burst))
    fc = run / "faultsim" / "configs.json"   # a config the fault simulation left out is not in the test
    out = set(json.loads(fc.read_text()).get("left_out") or ()) if fc.exists() else set()
    stims = [s for s in pipeline._stims(spec, run / "configs.json", only=only, jobs=jobs, prog=prog) if s.name not in out]
    if not stims:
        raise SystemExit("fabtest check clock --late: no such config in the run")
    clock, = [n for n in stims[0].in_names if n.startswith("UserCLK")]
    nets = sorted(x for x in nl_clocks(nl, nl.port_bits[clock]) if x in nl.driver)
    if not nets:
        raise SystemExit("fabtest check clock --late: the clock network has no buffers")
    s, sel = split(nl, nl.port_bits[clock], nets)
    W = min(fastsim.MAXW, (len(nets) + 64) // 64)
    per = 64 * W - 1

    def one(job):   # (effect, config, power-up state or 0, nets) -> a status per net
        e, c, q, part = job
        eng = fastsim.Engine(s, [program(stims[c], clock, e)], W)
        state = (q, stims[c].n_write) if q else None
        return [v for k in range(0, len(part), per)
                for v in eng.run_one([(sel[x], 1) for x in part[k:k + per]], 0, state=state)]

    def sweep(todo: dict, maybe=None) -> dict:
        """todo {(effect, state): the nets to find}: config by config, a found net is left out from
        then on. maybe: only where (effect, net) is possibly found. -> {(effect, net): configs with P}"""
        poss: dict = {}
        step = max(1, math.ceil(jobs / max(1, len(todo))))
        for k in range(0, len(stims), step):
            runs = [(e, c, q, [x for x in left if maybe is None or c in maybe.get((e, x), ())])
                    for (e, q), left in todo.items() for c in range(k, min(k + step, len(stims)))]
            runs = [r for r in runs if r[3]]
            for (e, c, q, part), res in zip(runs, ex.map(one, runs)):
                for x, v in zip(part, res):
                    if v == "D":
                        todo[e, q].discard(x)
                    elif v == "P":
                        poss.setdefault((e, x), set()).add(c)
        return poss
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        left = {(e, 0): set(nets) for e in EFFECTS}
        maybe = sweep(left)
        again = {(e, q): {x for x in left[e, 0] if (e, x) in maybe} for e in EFFECTS for q in range(1, states + 1)}
        sweep(again, maybe)
    names: dict[int, list] = {}
    for n, b in nl.net_bit.items():
        names.setdefault(b, []).append(n)

    def name(x: int) -> str:
        """x in a tile (its buffer there, or the tile it goes to)."""
        return min(names[x], key=lambda n: ("clknet" not in n, "." not in n, not n.endswith("UserCLKo"), len(n), n))

    def where(n: str) -> str:
        return re.sub(r"^Tile_X\d+Y\d+_", "", n.split(".")[0])
    res = {}
    for e in EFFECTS:
        sure = len(nets) - len(left[e, 0])
        miss = {x for x in left[e, 0] if not states or (e, x) not in maybe or any(x in again[e, q] for q in range(1, states + 1))}
        res[e] = {"found": len(nets) - len(miss), "from_states": len(nets) - len(miss) - sure, "missed": sorted(map(name, miss))}
    atomic_write_text(run / "lateclock.json", json.dumps({
        "buffers": len(nets), "configs": len(stims), "states": states, "burst": list(burst), "effects": res,
        "netlist": synth.netlist_key(work), "kernel": fastsim.kernel_key()}, indent=0))
    L = [f"fabtest check clock --late: {len(nets)} clock buffers, one slow at a time, {len(stims)} configs in bursts of "
         f"{' and '.join(map(str, burst))} clocks ({time.time() - t0:.0f} s)"]
    for e, r in res.items():
        by = Counter(map(where, r["missed"]))
        L.append(f"  {e:8s} {r['found']:4d} of {len(nets)}"
                 + (f", {r['from_states']} of them from {states} random power-up states" if r["from_states"] else "")
                 + (f"; missed: {', '.join(f'{n} in {k}' for k, n in by.most_common())}" if by else ""))
    return "\n".join(L) + "\n"
