"""Observation levers of the test config router (fab_router), every one behind a route --opt
(fab_router.opt); with none of them given, fab_router does not call into this module.

  chainvar=MASK  chain variety per config (backbone's chain block, chain_block):
                 1 chains per row from a cycle (chaincyc, digits, default 2341) by config and row,
                 2 row direction reversed on odd configs (west to east),
                 4 link pin rotated: the pin (bias + link) % n of fab_router.link_pins first;
                 any nonzero MASK: a chain end without a free pad falls back to any observed net
                 (REVIEW R2). 7 = all three. 8: LUT letters of a tile in a stride order
                 (1, 3, 5, 7 by config and row) instead of a rotation only.
                 Bits 16 and up (chain_block_x; with none of them the T5 block runs unchanged):
                 16 the knobs (chains per row, direction per row, stride, letter offset, link pin
                 per link) from independent stable hashes of (config, row, chain, knob) instead of
                 bias modulo small numbers; 32 the same knobs from a full-period schedule (a
                 multiplicative mixed-radix counter: every knob combination once before a repeat;
                 32 wins over 16); 64 chain si ends at pad (si + h) % 4 of its row, h a per config
                 and row hash; 128 unequal chain lengths (hash cut points, every chain >= 2 LUTs
                 where the row allows); 256 / 512 per config (hash) the LUTs grouped as one snake
                 through all rows (256) or by columns (512) instead of rows, both: one of the three;
                 1024 the letters of every tile in a hash permutation (tile runs kept); 2048 the
                 whole row's LUT order a hash permutation (tile runs broken); 4096 no change (forces
                 chain_block_x with the T5 knobs: a refactor check, must equal the T5 block).
  ofill=1        observation-directed fill (fill_loop): free muxes from the observed frontier
                 backwards, the code chosen to bring an unobserved mux with open work into view.
  fillonly=P     configs from the P-th of the pass on: backbone and fill only, no targeted cover.
  order=1        hard-first target order (order_key): static SCOAP-style costs in routing units
                 (static_costs) plus the learned share of configs in which a mux output was
                 observed (learn); order=2: the learned part only.
  retry=F        a target that failed in two configs (hist >= 2) is tried with max_pop x F.
  reobs=N        after the targeted covers, a cover route for every free unobserved mux (closed
                 items or failed covers), least observed mux and code first, N codes at most
                 (reobserve; n-detect for the gate-level mux faults).
  rlog=1         route log per config (observed muxes, covers tried / failed) in configs.json.
  jitter=N       Cfg.route cost of a free mux + N / 10 x a per-config hash (set_jitter).
  jitback=1      with jitter: the same costs on drive_input's backward paths (Python only).
  loopedges=1    loop-only edges for the combinational BEL ops of the other tile types and an
                 uncapped loop check (loop_edges; REVIEW 1.5; native router.cpp set_loop). On by
                 default with the SR pulse, off without it (fab_router.loop_edges_on).
                 loopcap=1 with it: the edges only, reaches keeps the max_reach cap.
  uncap=1        the uncapped loop check alone (no loop edges); loopcap / uncap split the
                 two parts of loopedges.
  novel=N        novelty cost (set_novel): in Cfg.route a free (mux, code) costs N / 10 x f(count)
                 more, count = earlier configs of the run in which that code was selected with
                 the mux output observed (novelk=1: the mux output observed with any code);
                 f by novelf: 0 min(count, 4) / 4, 1 log1p(count), 2 count / configs so far.
                 Native: Router.set_codecost. Only configs route_all keeps are counted.
  fillnovel=1    fill: among the codes of a free mux, the least often observed (count as novel) first.
  bestof=K       K candidates per config (best_of), candidate j with the chain shape of bias + 3j
                 (chain_block) and the jitter hash of bias + 110597 j; the one showing the most
                 open items is kept (the others leave no trace in hist / open_work / counts).
"""
from __future__ import annotations

import heapq
import math
from collections import defaultdict, deque

from fabtest.patterns.config import pindir


def _fr():
    from fabtest.patterns.config import fab_router
    return fab_router


CAND = 0   # bestof: the candidate being built (0: the config as without bestof)


# ---------------------------------------------------------------- chain variety (chainvar)

def chain_block(cfg, bias: int) -> tuple[int, int]:
    """The backbone's chains with variety per config (opt chainvar, see the module doc).
    Returns (links, fails) as the default chain block counts them."""
    fr = _fr()
    bias = bias + 3 * CAND   # bestof: candidate j takes the chain shape of bias + 3j
    sc = fr.sc
    arr = cfg.g.arr
    mask = int(fr.opt("chainvar"))
    cyc = [int(c) for c in str(fr.opt("chaincyc", 2341)) if c.isdigit() and c != "0"] or [fr.CHAINS]
    if mask >> 4:
        return chain_block_x(cfg, bias, mask, cyc)
    rev = bool(mask & 2) and bias % 2 == 1
    links = fails = 0
    for ri, y in enumerate(sorted({t[1] for t in arr.lut_tiles})):
        row = sorted((t for t in arr.lut_tiles if t[1] == y), key=lambda t: t[0] if rev else -t[0])
        st = (1, 3, 5, 7)[(bias // 2 + ri) % 4] if mask & 8 else 1   # 8: letter order by a stride
        order = [(t, sc.LUTS[(k * st + bias) % 8]) for t in row for k in range(8)
                 if sc.LUTS[(k * st + bias) % 8] not in cfg.lut_const.get(t, {})]
        n = len(order)
        nch = cyc[(bias + ri) % len(cyc)] if mask & 1 else fr.CHAINS
        nch = max(1, min(nch, n)) if n else 0
        segs = [order[i * n // nch:(i + 1) * n // nch] for i in range(nch)]
        pads = pindir.end_pads(cfg, y, _PADS) \
            if arr.fabric else []
        for si, seg in enumerate(segs):
            if not seg:
                continue
            for li, ((ta, xa), (tb, xb)) in enumerate(zip(seg, seg[1:])):
                js = fr.link_pins(cfg, tb, xb)
                src = arr.canon(ta, f"L{xa}_O")
                pins = {arr.canon(tb, f"L{xb}_I{j}") for j in js}
                ok = False
                if mask & 4 and len(js) > 1:
                    ok = fr.route_to(cfg, src, {arr.canon(tb, f"L{xb}_I{js[(bias + li) % len(js)]}")})
                if ok or (pins and fr.route_to(cfg, src, pins)):
                    links += 1
                else:
                    fails += 1
            end = arr.canon(seg[-1][0], f"L{seg[-1][1]}_O")
            ok = bool(pads) and nch > 1 and fr.route_to(cfg, end, {pads[si % len(pads)]})
            if not ok:   # REVIEW R2: no free pad (or one chain): any observed net
                ok = fr.route_net(cfg, end)
            if not ok:
                fails += 1
    return links, fails


_M64 = (1 << 64) - 1
# knob ids of the chain hashes (_hv)
K_NCH, K_DIR, K_STR, K_OFF, K_PIN, K_PAD, K_CUT, K_MODE, K_PERM, K_RPERM = range(1, 11)
_PADS = ("A_I_top", "B_I_top", "A_T_top", "B_T_top")


def _hv(*xs: int) -> int:
    """A stable 64-bit hash of a tuple of integers (splitmix style; never Python's hash())."""
    x = 0x243F6A8885A308D3
    for v in xs:
        x = ((x ^ (int(v) & _M64)) * 0x9E3779B97F4A7C15) & _M64
        x ^= x >> 31
    x = (x * 0xBF58476D1CE4E5B9) & _M64
    return x ^ (x >> 29)


def _knobs(mask: int, bias: int, gi: int, cyc: list) -> tuple:
    """(chains, reversed, stride, letter offset, pin offset or None = per link hash) of chain
    group gi in the config bias: bit 32 a schedule, 16 hashes, else T5's bias modulo forms."""
    fr = _fr()
    if mask & 32:
        rad = (len(cyc), 2, 4, 8, 4)
        n = 1
        for r in rad:
            n *= r
        a = 389
        while _gcd(a, n) != 1:
            a += 2
        m = (bias * a + gi * 677) % n
        d = []
        for r in rad:
            d.append(m % r)
            m //= r
        ci, dr, si, off, pr = d
    elif mask & 16:
        ci, dr = _hv(bias, gi, K_NCH) % len(cyc), _hv(bias, gi, K_DIR) & 1
        si, off, pr = _hv(bias, gi, K_STR) % 4, _hv(bias, gi, K_OFF) % 8, None
    else:
        ci, dr, si, off, pr = (bias + gi) % len(cyc), bias % 2, (bias // 2 + gi) % 4, bias, bias
    nch = cyc[ci] if mask & 1 else fr.CHAINS
    return nch, bool(mask & 2) and dr == 1, (1, 3, 5, 7)[si] if mask & 8 else 1, off, pr


def _gcd(a: int, b: int) -> int:
    while b:
        a, b = b, a % b
    return a


def _perm(items: list, *key: int) -> list:
    """items in a Fisher-Yates order drawn from _hv(*key, i)."""
    p = list(items)
    for i in range(len(p) - 1, 0, -1):
        j = _hv(*key, i) % (i + 1)
        p[i], p[j] = p[j], p[i]
    return p


def chain_block_x(cfg, bias: int, mask: int, cyc: list) -> tuple[int, int]:
    """chain_block with the variety bits 16 and up (module doc). With the T5 knobs (bits 16 /
    32 off) and none of 64..2048 it routes exactly what chain_block does (bit 4096 checks it)."""
    fr = _fr()
    sc = fr.sc
    arr = cfg.g.arr
    links = fails = 0
    ys = sorted({t[1] for t in arr.lut_tiles})
    xs = sorted({t[0] for t in arr.lut_tiles})
    modes = ["rows"] + (["snake"] if mask & 256 else []) + (["cols"] if mask & 512 else [])
    mode = modes[_hv(bias, K_MODE) % len(modes)] if len(modes) > 1 else "rows"

    def letters(t, st, off) -> list:
        if mask & 1024:
            ls = _perm(sc.LUTS, bias, t[0], t[1], K_PERM)
        else:
            ls = [sc.LUTS[(k * st + off) % 8] for k in range(8)]
        return [(t, x) for x in ls if x not in cfg.lut_const.get(t, {})]

    # groups: (group index, [(tile, LUT)] in chain order, chains, pin offset, pads of the row or None)
    groups = []
    if mode == "rows":
        for ri, y in enumerate(ys):
            nch, rev, st, off, pr = _knobs(mask, bias, ri, cyc)
            row = sorted((t for t in arr.lut_tiles if t[1] == y), key=lambda t: t[0] if rev else -t[0])
            pads_row = pindir.end_pads(cfg, y, _PADS) if arr.fabric else []
            groups.append((ri, [o for t in row for o in letters(t, st, off)], nch, pr, pads_row))
    elif mode == "snake":   # boustrophedon through all rows: consecutive tiles stay adjacent
        order, nch, pr = [], 0, None
        for ri, y in enumerate(ys):
            n_r, rev, st, off, p_r = _knobs(mask, bias, ri, cyc)
            if ri == 0:
                rev0, pr = rev, p_r
            east = rev0 != (ri % 2 == 1)   # west to east on this row
            row = sorted((t for t in arr.lut_tiles if t[1] == y), key=lambda t: t[0] if east else -t[0])
            order += [o for t in row for o in letters(t, st, off)]
            nch += n_r
        groups.append((100, order, nch, pr, None))
    else:   # columns
        for xi, x in enumerate(xs):
            nch, rev, st, off, pr = _knobs(mask, bias, 200 + xi, cyc)
            col = sorted((t for t in arr.lut_tiles if t[0] == x), key=lambda t: -t[1] if rev else t[1])
            groups.append((200 + xi, [o for t in col for o in letters(t, st, off)], nch, pr, None))
    used: set = set()
    for gi, order, nch, pr, pads in groups:
        if mask & 2048:
            order = _perm(order, bias, gi, K_RPERM)
        n = len(order)
        nch = max(1, min(nch, n)) if n else 0
        if mask & 128 and nch > 1 and n >= 2 * nch:   # unequal chains, each >= 2 LUTs
            w = [1 + _hv(bias, gi, K_CUT, i) % 997 for i in range(nch)]
            extra, tot, acc, cuts = n - 2 * nch, sum(w), 0, [0]
            for i in range(nch):
                acc += w[i]
                cuts.append(2 * (i + 1) + extra * acc // tot)
            segs = [order[cuts[i]:cuts[i + 1]] for i in range(nch)]
        else:
            segs = [order[i * n // nch:(i + 1) * n // nch] for i in range(nch)]
        hp = _hv(bias, gi, K_PAD) if mask & 64 else 0
        for si, seg in enumerate(segs):
            if not seg:
                continue
            for li, ((ta, xa), (tb, xb)) in enumerate(zip(seg, seg[1:])):
                js = fr.link_pins(cfg, tb, xb)
                src = arr.canon(ta, f"L{xa}_O")
                pins = {arr.canon(tb, f"L{xb}_I{j}") for j in js}
                ok = False
                if mask & 4 and len(js) > 1:
                    j0 = js[(pr + li) % len(js)] if pr is not None else js[_hv(bias, gi, si, li, K_PIN) % len(js)]
                    ok = fr.route_to(cfg, src, {arr.canon(tb, f"L{xb}_I{j0}")})
                if ok or (pins and fr.route_to(cfg, src, pins)):
                    links += 1
                else:
                    fails += 1
            end = arr.canon(seg[-1][0], f"L{seg[-1][1]}_O")
            if pads is not None:   # rows: the row's own pads, chain si at (si + h) % 4
                ok = bool(pads) and nch > 1 and fr.route_to(cfg, end, {pads[(si + hp) % len(pads)]})
            else:   # snake / columns: a free pad of the rows nearest to the chain end
                only = cfg.__dict__.get("pin_out")   # --opt pindir
                cand = [p for p in fr.pads_near(arr, seg[-1][0][1], _PADS)
                        if p not in used and (only is None or p in only)][:4] \
                    if arr.fabric else []
                pick = cand[hp % len(cand)] if cand else None
                ok = pick is not None and nch > 1 and fr.route_to(cfg, end, {pick})
                if ok:
                    used.add(pick)
            if not ok:   # REVIEW R2: no free pad (or one chain): any observed net
                ok = fr.route_net(cfg, end)
            if not ok:
                fails += 1
    return links, fails


# ---------------------------------------------------------------- observation-directed fill (ofill)

def fill_loop(g, cfg, open_work: dict, bias: int, todo: list, used) -> None:
    """fab_router.fill's selection loop, observation-directed (opt ofill): free muxes whose
    output is observed first (the frontier; it grows backwards as their sources get observed),
    the code by (open code, its source is an unobserved mux with open work, source not used in
    the tile, rotation); the unobserved rest after, keyed as fill does. Loop repair as fill."""
    fr = _fr()
    MM = fr.MM
    om = cfg._open_muxes(open_work)
    pending = set(todo)
    front: deque = deque()
    infront: set = set()
    rest: deque = deque()
    for i in todo:
        if cfg.obs_has(g.net_of[i]):
            front.append(i)
            infront.add(i)
        else:
            rest.append(i)
    walked: set = set()

    def promote(net) -> None:   # the free muxes behind a newly observed net join the frontier
        stack = [net]
        while stack:
            n = stack.pop()
            if n in walked:
                continue
            walked.add(n)
            j = g.mux_of.get(n)
            if j is not None and j in pending and j not in cfg.sel:
                if j not in infront:
                    front.append(j)
                    infront.add(j)
                continue
            if j is not None and j in cfg.sel:
                s = g.src(j, cfg.sel[j])
                if s is not None:
                    stack.append(s)
            if n not in cut:
                stack.extend(g.fixed_pred.get(n, ()))

    # the cut nets (Cfg.cut; a NativeCfg keeps them in C++): constant LUT outputs, cut carry nodes
    cut = fr._const_nets(cfg) | set(cfg.__dict__.get("_lutcut", ()))

    def view(s) -> bool:   # s brings open work into view: an unobserved mux with open work
        j = g.mux_of.get(s)
        if j is None or j not in om or cfg.obs_has(s):
            return False
        return j not in cfg.sel or bool(open_work.get((*j, cfg.sel[j])))

    def view_any(s) -> bool:   # ofill=2: any unobserved mux output (n-detect: closed muxes too)
        return g.mux_of.get(s) is not None and not cfg.obs_has(s)

    any_mode = int(fr.opt("ofill")) >= 2
    tries = 0
    while front or rest:
        if front:
            i = front.popleft()
            infront.discard(i)
        else:
            i = rest.popleft()
        if i in cfg.sel:
            pending.discard(i)
            continue
        seen = cfg.obs_has(g.net_of[i])
        fan = MM(i).fan_in
        u = used[i[0]]
        ks = sorted((k for k in range(fan) if not g.forbidden(i, k)),
                    key=lambda k: (not open_work.get((*i, k)),
                                   not (seen and g.src(i, k) is not None and view(g.src(i, k))),
                                   any_mode and not (seen and g.src(i, k) is not None and view_any(g.src(i, k))),
                                   g.src(i, k) in u, (k + bias) % fan))
        if not ks:
            pending.discard(i)
            continue
        ok = next((k for k in ks if cfg.assign(i, k)), None)
        if ok is not None:
            u.add(g.src(i, ok))
            pending.discard(i)
            if seen and g.src(i, ok) is not None:
                promote(g.src(i, ok))
            continue
        tries += 1
        if tries > 20000:
            raise SystemExit(f"{i}: loop repair did not converge")
        k = ks[0] if tries <= 5000 else ks[(tries // 2) % len(ks)]
        on_loop = [x for x in cfg.path_muxes(g.net_of[i], g.src(i, k)) if x != i
                   and MM(x).model != "direct" and x not in getattr(cfg, "pinned", ())]
        if not on_loop:
            raise SystemExit(f"{i}: every input closes a loop")
        victim = on_loop[0] if tries <= 5000 else on_loop[(tries // 50) % len(on_loop)]
        del cfg.sel[victim]
        pending.add(victim)
        if not cfg.assign(i, k):
            (front if seen else rest).appendleft(i)
        else:
            pending.discard(i)
            if seen and g.src(i, k) is not None:
                promote(g.src(i, k))
        if cfg.obs_has(g.net_of[victim]):
            if victim not in infront:
                front.append(victim)
                infront.add(victim)
        else:
            rest.append(victim)


# ---------------------------------------------------------------- hard-first order (order, retry)

def static_costs(g) -> tuple[dict, dict]:
    """(CO, CC) of a Graph, once: CO[net] the cheapest routing cost from net to a border
    output, CC[net] from a border input to net (fixed edges at their cost, a mux at 1; SCOAP
    observability / controllability in routing units)."""
    c = g.__dict__.get("_scoap")
    if c is not None:
        return c
    fr = _fr()
    fpc = fr._fixed_pred_cost(g)
    mux_in = defaultdict(list)   # mux output net -> its source nets
    for i in g.real:
        for k in range(fr.MM(i).fan_in):
            s = g.src(i, k)
            if s is not None and not g.forbidden(i, k):
                mux_in[g.net_of[i]].append(s)

    def dijkstra(starts, nbrs) -> dict:
        dist = {n: 0.0 for n in starts}
        pq = [(0.0, n) for n in sorted(starts)]
        heapq.heapify(pq)
        while pq:
            d, n = heapq.heappop(pq)
            if d > dist.get(n, 1e18):
                continue
            for b, cost in nbrs(n):
                nd = d + cost
                if nd < dist.get(b, 1e18):
                    dist[b] = nd
                    heapq.heappush(pq, (nd, b))
        return dist

    co = dijkstra(set(g.out_nets),
                  lambda n: [(a, cost) for a, cost in fpc.get(n, ())] + [(s, 1.0) for s in mux_in.get(n, ())])
    cc = dijkstra(set(g.arr.border_in),
                  lambda n: list(g.fixed.get(n, ())) + [(g.net_of[i], 1.0) for i, _k in g.readers.get(n, ())])
    g.__dict__["_scoap"] = (co, cc)
    return co, cc


def learn(g, cfg) -> None:
    """After a config: per mux, configs seen and configs in which its output was observed;
    per (mux, code), configs in which the mux selected the code with its output observed."""
    st = g.__dict__.setdefault("_learn", {"n": 0, "obs": defaultdict(int), "code": defaultdict(int)})
    st["n"] += 1
    for i in g.real:
        if cfg.obs_has(g.net_of[i]):
            st["obs"][i] += 1
            if i in cfg.sel:
                st["code"][(i, cfg.sel[i])] += 1


def reobserve(g, cfg, open_work: dict, bias: int) -> tuple[int, int]:
    """opt reobs=N, after the targeted covers: every free mux whose output is not observed
    (its model items are closed or its covers failed), least often observed first, gets a code
    (least often observed with that code first, N codes at most) and a cover route to an
    observed net, as try_cover does for open work (the gate-level mux faults need more than
    the model items: n-detect). Returns (covers tried, covers routed)."""
    fr = _fr()
    MM = fr.MM
    st = g.__dict__.get("_learn") or {"obs": {}, "code": {}}
    n_try = int(fr.opt("reobs"))
    nid = len(g.ids)
    free = sorted((i for i in g.real if i not in cfg.sel and not cfg.obs_has(g.net_of[i])),
                  key=lambda i: (st["obs"].get(i, 0), (g.pos[i] + bias * 7) % nid))
    tried = got = 0
    for i in free:
        if i in cfg.sel or cfg.obs_has(g.net_of[i]):
            continue
        fan = MM(i).fan_in
        ks = sorted((k for k in range(fan) if not g.forbidden(i, k)),
                    key=lambda k: (st["code"].get((i, k), 0), (k + bias) % fan))
        for k in ks[:n_try]:
            tried += 1
            if cfg.try_cover(i, k, open_work):
                got += 1
                break
    return tried, got


def difficulty(g, i, open_work: dict) -> int:
    """Hard-first rank of mux i (bigger: harder), in tenths of a routing unit: order=1 the
    static cost (CO of its output + the cheapest CC of its open codes' sources) plus 10 x the
    share of past configs that did not observe its output; order=2 the learned share only."""
    fr = _fr()
    mode = int(fr.opt("order"))
    st = g.__dict__.get("_learn")
    miss = 1.0 - (st["obs"].get(i, 0) / st["n"] if st and st["n"] else 0.0)
    if mode == 2:
        return int(100 * miss)
    co, cc = static_costs(g)
    o = co.get(g.net_of[i], 50.0)
    ks = [k for k in range(fr.MM(i).fan_in) if open_work.get((*i, k))]
    srcs = [g.src(i, k) for k in ks]
    c = min((cc.get(s, 50.0) for s in srcs if s is not None), default=0.0)
    return int(round(10 * (o + c + 10 * miss)))


def set_jitter(g, cfg, bias: int) -> list:
    """opt jitter=N: every free mux costs N / 10 x a per-config hash in [0, 1) more in
    Cfg.route (native: Router.set_jitter), so ties and near ties between paths break
    differently in every config and the covers take other muxes and codes."""
    eps = int(_fr().opt("jitter")) / 10.0
    bias = bias + 110597 * CAND   # bestof: candidate j hashes another seed
    vals = [eps * (((p * 2654435761) ^ (bias * 40503 + 12345)) % 1009) / 1009.0 for p in range(len(g.ids))]
    cfg.__dict__["_jit"] = vals
    r = cfg.__dict__.get("_r")
    if r is not None:
        r.set_jitter(vals)
    return vals


def loop_edges(g, bitwise=None) -> dict:
    """opt loopedges (REVIEW 1.5): g.loop, net -> BEL outputs it reaches combinationally in
    the other tile types (bel_ops: DSP MULADD, RegFile read address), the edges the Graph
    does not route through but a loop can close through. Cfg.succ (reaches, path_muxes)
    follows them, route / _mark / drive_input do not; reaches is then uncapped. bitwise
    (default: route --opt dsppass=2 on a graph with the MULADD edges): a MULADD Q bit k from
    input bits 0..k only (op Mb)."""
    from fabtest.model import fabric
    arr = g.arr
    if bitwise is None:
        bitwise = int(_fr().opt("dsppass")) >= 2 and getattr(g, "dsppass", False)
    loop: dict = defaultdict(list)
    for t in getattr(arr, "other_tiles", ()):
        for n, (op, a) in sorted(arr.bel_ops(t).items()):
            b = arr.canon(t, n)
            for p in fabric._deps("Mb" if bitwise and op == "M" else op, a):
                if b not in loop[p]:
                    loop[p].append(b)
    g.loop = dict(loop)
    return g.loop


# ---------------------------------------------------------------- novelty (novel, fillnovel, bestof)

def _nov(g) -> dict:
    """Run state of the novelty counts: configs kept, per mux / per (mux, code) the kept configs
    in which the code was selected with the mux output observed."""
    return g.__dict__.setdefault("_nov", {"n": 0, "mux": defaultdict(int), "code": defaultdict(int)})


def share_state(g0, g) -> None:
    """build_config, a config routed on another graph than route_all's g0 (T2's carry graph,
    lutmodes.graph_for; same ids and positions): the run state of g0 is used and updated there
    too, the novelty counts (_nov) and the learned observation shares (_learn, order / reobs)."""
    g.__dict__["_nov"] = _nov(g0)
    g.__dict__["_learn"] = g0.__dict__.setdefault("_learn", {"n": 0, "obs": defaultdict(int),
                                                             "code": defaultdict(int)})


def used_codes(g, cfg) -> list:
    """(mux, code) of every selected real mux whose output is observed (after the fill)."""
    return [(i, cfg.sel[i]) for i in g.real if i in cfg.sel and cfg.obs_has(g.net_of[i])]


def novel_commit(g, used) -> None:
    """route_all, for a config it keeps: its observed codes join the counts."""
    st = _nov(g)
    st["n"] += 1
    for i, k in used:
        st["mux"][i] += 1
        st["code"][(i, k)] += 1


def code_count(g, i, k) -> int:
    return _nov(g)["code"].get((i, k), 0)


def set_novel(g, cfg) -> list:
    """opt novel=N: per (mux, code) the extra Cfg.route cost N / 10 x f(count) of a free mux
    (see the module doc); cfg._cc, indexed [g.pos[i]][k] (native: Router.set_codecost)."""
    fr = _fr()
    eps = int(fr.opt("novel")) / 10.0
    mode, per_mux = int(fr.opt("novelf")), int(fr.opt("novelk")) == 1
    st = _nov(g)
    n = st["n"]

    def f(c: int) -> float:
        if mode == 1:
            return math.log1p(c)
        if mode == 2:
            return c / n if n else 0.0
        return min(c, 4) / 4.0
    cc = []
    for i in g.ids:
        fan = fr.MM(i).fan_in
        if per_mux:
            cc.append([eps * f(st["mux"].get(i, 0))] * fan)
        else:
            cc.append([eps * f(st["code"].get((i, k), 0)) for k in range(fan)])
    cfg.__dict__["_cc"] = cc
    r = cfg.__dict__.get("_r")
    if r is not None:
        r.set_codecost(cc)
    return cc


def best_of(g, arr, open_work: dict, hist: dict, bias: int, seed, k: int, fill_work: dict | None = None):
    """opt bestof=K: K candidates of the config (CAND 0..K-1), each graded as route_all grades
    a config; the one with the most newly shown open items is kept (the first on a tie).
    Nothing of the others reaches hist / open_work / the novelty counts (route_all commits the
    returned one). Returns (sels, shown, scores); g.last_seed / last_rlog / last_used are the
    kept candidate's."""
    global CAND
    fr = _fr()
    best = None
    scores = []
    try:
        for j in range(k):
            CAND = j
            sels = fr.build_config(g, open_work, hist, bias, seed, fill_work)
            shown = fr.grade_as_driven(arr, sels)
            full = open_work if fill_work is None else fill_work
            sc = sum(len(full[key] & items) for key, items in shown.items() if key in full)
            scores.append(sc)
            if best is None or sc > best[0]:
                best = (sc, sels, shown, getattr(g, "last_seed", None), getattr(g, "last_rlog", None),
                        getattr(g, "last_used", None))
    finally:
        CAND = 0
    _sc, sels, shown, g.last_seed, lr, g.last_used = best
    if lr is not None:
        g.last_rlog = lr
    return sels, shown, scores


def route_log(g, cfg, tried: int, failed: int) -> dict:
    """rlog: observed share of the real muxes and the covers tried / failed of a config."""
    nobs = sum(1 for i in g.real if cfg.obs_has(g.net_of[i]))
    return {"obs_muxes": nobs, "real_muxes": len(g.real), "covers": tried, "cover_fails": failed}
