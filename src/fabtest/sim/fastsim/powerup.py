#!/usr/bin/env python3
"""Power-up check (cone-split) on the fast kernel (`fabtest powerup`).

Decides the X-only faults of a fault simulation (detected only if the storage elements
the test never writes power up in some states), with the fast kernel's lanes doing the
runs (sim/conesplit.py: cones and groups):

- X-only fault: P in some config, D in none (strict matrix).
- U = storage elements the faulty run never definitely writes (latch enable
  exactly 1, or a clean 0 -> 1 clock edge with enable 1, after the faults
  and deposits settle), union over the P configs, less the elements some
  config of the test possibly writes in the faulty run (enable 1 or X, or a
  possible clock edge): the configs run back to back, so such an element
  starts a config with what an earlier one left, not its power-up value; it
  stays X, never deposited (REVIEW 1.2). The rest of U holds its power-up
  value for the whole test, the same in every config.
- Cones per config with the end-of-run latch values of the faulty run as
  constants (written latches not in U), the fault's net pinned
  (conesplit.groups_for): independent groups of U.
- A group is decided when every assignment of its elements (the rest of U
  at X) shows a definite mismatch on the group's own outputs in some P
  config; the fault is detected iff some group is decided. Groups larger
  than max_group: per output o, the elements whose cone reaches o; still
  nothing: "group too large" (no case split). Every group decided without a
  detection: "not proven" (some assignment of each group escapes alone; the
  fault may still escape or not: no witness is built).
- A lane that oscillates (kernel timeout) gives no information, as an Icarus
  run that times out: the fault without deposits -> "timeout"; an
  assignment -> not detected by that config.

Every (fault, group, assignment) is one lane; lanes of many faults share a
kernel call (fastsim.kernel: per-lane deposits, per-output mismatch masks,
definitely-written masks, end-of-run storage values).
"""
from __future__ import annotations

import itertools
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

from fabtest.sim.fastsim import fastsim  # noqa: E402

_p = fastsim._p
MAXW = 16
LANES = 64 * MAXW - 1


class PowerUp:
    def __init__(self, nl: fastsim.Netlist, stims: list, netlist_json: Path, limit_factor: int = 20):
        from fabtest.sim import conesplit as cs
        self.cs = cs
        self.nl = nl
        self.eng = fastsim.Engine(nl, stims, W=1, limit_factor=limit_factor)
        self.lib = self.eng.lib
        self._json, self._g = netlist_json, None
        self.cfg_index = {st.name: k for k, st in enumerate(stims)}
        outs = stims[0].out_names
        if any(st.out_names != outs for st in stims):
            raise SystemExit("powerup: every config must observe the same outputs")
        self.out_bit_pos = {nl.port_bits[o]: k for k, o in enumerate(outs)}
        self.elem_cells = {k: nl.store_names[k] for k in range(len(nl.store))}
        self.q_bit = {k: int(nl.st_net[k]) for k in range(len(nl.store))}

    @property
    def g(self):   # loaded on first use (cones; not needed when every U is small)
        if self._g is None:
            self._g = self.cs.load_graph(self._json)
        return self._g

    def run(self, cfg: str, lanes: list[tuple[int, int, dict]]):
        """lanes: [(fault net bit, polarity, deposits {slot: 0/1})] (at most LANES).
        Returns (res, detmap [n_out, W], wr [n_store, W], stq_h, stq_l, pw [n_store, W]) as
        numpy; wr: definitely written, pw: possibly written (after the deposits)."""
        nl = self.nl
        if len(lanes) > LANES:   # fixed lane arrays in fsim.c
            raise ValueError(f"powerup: {len(lanes)} lanes in one call, at most {LANES}")
        st, in_nets, out_nets, rows, sample = self.eng.prepared[self.cfg_index[cfg]]
        W = max(1, (len(lanes) + 1 + 63) // 64)
        fnet = [n for n, _, _ in lanes]
        fpol = [p for _, p, _ in lanes]
        slots = sorted({sl for _, _, dep in lanes for sl in dep})
        si = {sl: k for k, sl in enumerate(slots)}
        ih = np.zeros((max(1, len(slots)), W), dtype=np.uint64)
        il = np.zeros_like(ih)
        im = np.zeros_like(ih)
        for j, (_, _, dep) in enumerate(lanes):
            lane = j + 1
            w, b = lane >> 6, np.uint64(1 << (lane & 63))
            for sl, v in dep.items():
                k = si[sl]
                im[k, w] |= b
                if v:
                    ih[k, w] |= b
                else:
                    il[k, w] |= b
        init_net = [self.q_bit[sl] for sl in slots]
        n_store = len(nl.store)
        res = np.zeros(64 * W, dtype=np.uint8)
        ns = int(sample.sum())
        gold = np.zeros(max(1, ns * len(out_nets)), dtype=np.uint8)
        wr = np.zeros((max(1, n_store), W), dtype=np.uint64)
        pw, sh, sl_ = np.zeros_like(wr), np.zeros_like(wr), np.zeros_like(wr)
        det = np.zeros((max(1, len(out_nets)), W), dtype=np.uint64)
        rc = fastsim.kernel(self.lib, nl, W, in_nets, rows, sample, out_nets, fnet, fpol, res, gold,
                            self.eng.limit, init=(init_net, ih, il, im) if slots else None,
                            store=(wr, pw, sh, sl_), detmap=det)
        if rc != 0:
            raise RuntimeError(f"{cfg}: the fault-free lane did not settle")
        return res, det, wr, sh, sl_, pw

    @staticmethod
    def lane_bit(arr2d, lane):
        return (arr2d[:, lane >> 6] >> np.uint64(lane & 63)) & np.uint64(1)

    def decide(self, faults: list[dict], p_cfgs: dict[int, list[str]], max_group: int = 12,
               verbose: bool = True, full_k: int = 10, jobs: int = 4,
               max_u: int | None = None, leave_x: bool = False) -> dict[int, dict]:
        """faults: X-only fault rows (net, polarity, id); p_cfgs: fault index -> P configs.
        max_u: faults with a larger U are not decided ("U too large", no cones).
        leave_x: elements the fault-free run never writes stay X (not enumerated):
        detected then still means detected for every power-up state, "not proven" more often.
        Returns fault index -> {verdict, k, groups}."""
        cs, nl = self.cs, self.nl
        t0 = time.time()
        bit = {i: nl.net_bit[f["net"]] for i, f in enumerate(faults)}
        pol = {i: int(f["polarity"]) for i, f in enumerate(faults)}
        need_cones = max_u is None or max_u > full_k
        u0 = set()   # never written in the fault-free run (lane 0) of some config: left at X
        # 1. per (fault, config of the test): the elements possibly written; per P config also
        # U and the end-of-run latch values
        U = defaultdict(set)
        written = defaultdict(set)   # possibly written in some config: never deposited
        consts = defaultdict(list)
        timeout = set()
        idx = sorted(p_cfgs)
        for c in self.cfg_index:
            for b0 in range(0, len(idx), LANES):
                part = idx[b0:b0 + LANES]
                res, _, wr, sh, sl, pw = self.run(c, [(bit[i], pol[i], {}) for i in part])
                if leave_x and any(c in p_cfgs[i] for i in part):
                    u0 |= set(np.nonzero(self.lane_bit(wr, 0) == 0)[0].tolist())
                for j, i in enumerate(part):
                    lane = j + 1
                    written[i] |= set(np.nonzero(self.lane_bit(pw, lane))[0].tolist())
                    if c not in p_cfgs[i]:
                        continue
                    if res[lane] & 4:
                        timeout.add(i)   # oscillates: no verdict (Icarus: run timed out)
                    w_ = self.lane_bit(wr, lane)
                    h_ = self.lane_bit(sh, lane)
                    l_ = self.lane_bit(sl, lane)
                    u_c = set(np.nonzero(w_ == 0)[0].tolist())
                    U[i] |= u_c
                    if need_cones:   # end-of-run latch values: only the cones use them
                        const = {bit[i]: pol[i]}
                        for k in np.nonzero((w_ == 1) & (h_ != l_))[0].tolist():
                            if nl.store_is_latch[k]:
                                const[self.q_bit[k]] = int(h_[k])
                        consts[i].append(const)
        for i in U:   # REVIEW 1.2: a written element does not keep its power-up value
            U[i] -= written[i]
        if leave_x:
            # sound: a lane detected with these elements still X is detected for every
            # value of them (3-valued), so only the rest of U is enumerated
            for i in U:
                U[i] -= u0
        if verbose:
            print(f"  U computed for {len(p_cfgs)} faults ({time.time() - t0:.1f} s)"
                  + (f", {len(u0)} elements never written fault-free left at X" if leave_x else ""), flush=True)
        # 2. groups and their outputs
        plan = {}
        out_bits = set(self.out_bit_pos)
        verdict = {i: {"verdict": "timeout", "k": len(U[i]), "group_sizes": []} for i in timeout}
        all_pos = set(self.out_bit_pos.values())
        n_cone = 0
        for i in p_cfgs:
            if i in timeout:
                continue
            Ul = sorted(U[i])
            if max_u is not None and len(Ul) > max_u:
                verdict[i] = {"verdict": "U too large", "k": len(Ul), "group_sizes": []}
                continue
            if len(Ul) <= full_k:
                # small U: every joint assignment of U on every output (exact, no cones needed)
                plan[i] = (Ul, [Ul], [all_pos], {e: all_pos for e in Ul})
                continue
            g = self.g
            n_cone += 1
            groups, cones = cs.groups_for(g, self.elem_cells, Ul, consts[i], out_bits, carry=None)
            gpos = [{self.out_bit_pos[b] for b in cs.group_outputs(g, set().union(*(cones[e] for e in grp)),
                                                                     out_bits)} for grp in groups]
            epos = {e: {self.out_bit_pos[b] for b in cs.group_outputs(g, cones[e], out_bits)} for e in Ul}
            plan[i] = (Ul, groups, gpos, epos)
        if verbose:
            print(f"  cones / groups for {n_cone} faults with |U| > {full_k}, the rest enumerated "
                  f"({time.time() - t0:.1f} s)", flush=True)

        def try_sets(cands: dict[int, list[tuple[list[int], set[int]]]]) -> dict[int, bool]:
            """cands: fault -> [(elements, positions)]; True for a fault when some set has
            every assignment detected on its positions in some P config."""
            jobs = []   # (fault, set index, assignment index, deposit, positions)
            n_assign = {}
            for i, sets in cands.items():
                for si, (els, pos) in enumerate(sets):
                    if not pos:
                        continue
                    assigns = list(itertools.product((0, 1), repeat=len(els)))
                    n_assign[(i, si)] = len(assigns)
                    for ai, bits in enumerate(assigns):
                        jobs.append((i, si, ai, dict(zip(els, bits)), pos))
            hit = set()
            from concurrent.futures import ThreadPoolExecutor

            def one(args):
                c, part = args
                res, det, *_ = self.run(c, [(bit[j[0]], pol[j[0]], j[3]) for j in part])
                out = []
                for k, j in enumerate(part):
                    lane = k + 1
                    if res[lane] & 4:
                        continue   # oscillates under this assignment: no information (as Icarus)
                    if any((int(det[o, lane >> 6]) >> (lane & 63)) & 1 for o in j[4]):
                        out.append((j[0], j[1], j[2]))
                return out
            with ThreadPoolExecutor(max_workers=jobs_n) as ex:
                for c in sorted({c for i in cands for c in p_cfgs[i]}):
                    todo = [j for j in jobs if c in p_cfgs[j[0]] and (j[0], j[1], j[2]) not in hit]
                    parts = [(c, todo[b0:b0 + LANES]) for b0 in range(0, len(todo), LANES)]
                    for got in ex.map(one, parts):
                        hit.update(got)
            done = defaultdict(bool)
            for (i, si), n in n_assign.items():
                if all((i, si, a) in hit for a in range(n)):
                    done[i] = True
            return done

        jobs_n = jobs
        # rounds by group rank (smallest first): a fault one group decides is not simulated further
        d1: dict = {}
        ranked = {i: sorted([(grp, pos) for grp, pos in zip(pl[1], pl[2]) if len(grp) <= max_group],
                            key=lambda gp: len(gp[0])) for i, pl in plan.items()}
        for r in range(max((len(v) for v in ranked.values()), default=0)):
            cand = {i: [v[r]] for i, v in ranked.items() if len(v) > r and not d1.get(i)}
            if not cand:
                break
            for i, ok in try_sets(cand).items():
                if ok:
                    d1[i] = True
        rest = {}
        for i, (Ul, groups, gpos, epos) in plan.items():
            if d1.get(i):
                verdict[i] = {"verdict": "detected", "method": "group", "k": len(Ul)}
            elif all(len(grp) <= max_group for grp in groups):
                verdict[i] = {"verdict": "not proven", "k": len(Ul)}
            else:
                outs = sorted({p for ps in epos.values() for p in ps})
                rest[i] = [(sorted(e for e, ps in epos.items() if o in ps), {o}) for o in outs]
                rest[i] = [(s_o, pos) for s_o, pos in rest[i] if len(s_o) <= max_group]
        d2 = try_sets(rest) if rest else {}
        for i in rest:
            verdict[i] = {"verdict": "detected", "method": "output", "k": len(plan[i][0])} if d2.get(i) else \
                {"verdict": "group too large", "k": len(plan[i][0])}
        for i in plan:
            verdict[i]["group_sizes"] = sorted(len(grp) for grp in plan[i][1])
        if verbose:
            print(f"  decided {len(verdict)} faults ({time.time() - t0:.1f} s)", flush=True)
        return verdict
