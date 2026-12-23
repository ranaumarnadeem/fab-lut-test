"""Untestable stuck-at faults: a SAT proof per fault on its tile (pysat, CaDiCaL).

A fault is UNTESTABLE when no test exists in any configuration. The check works on a
window of the flat netlist: the tile instance(s) the fault net touches (its driver's and its
readers', so a wire between two tiles takes both). Everything entering the window is free:

  - nets driven outside the window (the neighbours, the pads, the config frame registers)
  - the outputs of every latch and flop in the window (config bits, LUT flops, memories)

and the fault is detectable in the window when some assignment of those makes the fault-free
and the faulty circuit differ on a window output (a net read outside the window, or a top
output port) or on the next state of a latch / flop (E ? D : Q). UNSAT is a proof: a real
test of the fabric has a first clock where the two circuits differ while their stored state
is still equal, and that clock satisfies the window problem (the window only frees what the
fabric constrains). SAT proves nothing about the fabric (the free inputs may be unreachable).

Not decided: faults whose cone reaches a flop clock (a stuck clock is not a next-state
difference), windows over MAX_CELLS cells and solves over BUDGET conflicts, and UNSAT when the
fault's cone holds a combinational loop: the CNF allows only fixed points, so a fault that
makes a loop oscillate (no fixed point, but a visible difference on silicon) would come out
UNSAT (REVIEW S1). A loop on the fault-free side is no such case: a config whose fault-free circuit
oscillates is no test (the fault-free check leaves it out), so a fixed point exists. A net that is itself a top output port is observed (a pass-through from an
input port, with no cell on it: REVIEW S2).

Statuses: U untestable (proof), T testable in its window, C not decided. why (after a
check): dead (the cone reaches no window output and no storage element) or redundant (SAT
UNSAT: observable, but no input makes a difference).

Diagnosis (check(..., fixes=)): the same window with its config latches fixed to the values
of loaded configs, one solve per config on one CNF: which configs could detect the fault in
its tile at all (README: "What stops the testable ones").
"""
from __future__ import annotations

import numpy as np

AND, OR, NOT, BUF, LATCH, DFF = 0, 1, 2, 3, 4, 5
MAX_CELLS = 200_000
BUDGET = 20_000   # SAT conflicts per solve; over it: C (not decided)


def _has_loop(cells: list[int], out, readers) -> bool:
    """A combinational cycle among cells (edges: a cell to the readers of its output)."""
    inside = set(cells)
    state: dict[int, int] = {}   # 1 on the DFS path, 2 done
    for root in cells:
        if root in state:
            continue
        state[root] = 1
        stack = [(root, iter([int(r) for r in readers(int(out[root])) if int(r) in inside]))]
        while stack:
            c, it = stack[-1]
            nxt = next(it, None)
            if nxt is None:
                state[c] = 2
                stack.pop()
            elif state.get(nxt) == 1:
                return True
            elif nxt not in state:
                state[nxt] = 1
                stack.append((nxt, iter([int(r) for r in readers(int(out[nxt])) if int(r) in inside])))
    return False


def instances(nl) -> np.ndarray:
    """Instance index of every cell: the first component of its flat name."""
    ids: dict[str, int] = {}
    return np.array([ids.setdefault(n.split(".", 1)[0], len(ids)) for n in nl.cell_names], dtype=np.int32)


class Checker:
    def __init__(self, nl):
        from pysat.solvers import Cadical195   # noqa: F401  (fail early when pysat is missing)
        self.nl = nl
        self.inst = instances(nl)
        order = np.argsort(self.inst, kind="stable")
        bounds = np.searchsorted(self.inst[order], np.arange(self.inst.max() + 2))
        self.cells_of = [order[bounds[i]:bounds[i + 1]] for i in range(len(bounds) - 1)]
        self.drv = np.full(nl.n_nets, -1, dtype=np.int64)
        for net, cell in nl.driver.items():
            self.drv[net] = cell
        self.ins = np.stack([nl.a, nl.b, nl.c], axis=1)
        self.out_ports = {int(b) for b in nl.out_bits}   # top output port bits
        self.const = {int(n): int(v) for n, v in zip(nl.const_net, nl.const_val) if v in (0, 1)} if nl.n_const else {}
        self.why = ""
        self.budget = BUDGET
        self.hits: list[int] = []
        self.undecided: list[int] = []

    def readers(self, net: int) -> np.ndarray:
        return self.nl.rd_idx[self.nl.rd_off[net]:self.nl.rd_off[net + 1]]

    def check(self, net: int, pol: int, fix=None, fixes=None) -> str:
        """Status of fault (net, pol). fix: optional per-net values (int8: 0 / 1, other: free)
        for the free nets of the window, e.g. the config latches of one loaded config. fixes:
        a list of such arrays, solved one by one on the same CNF (assumptions) once the free
        check is T: self.hits = the indices that are T, self.undecided those over BUDGET / 10
        conflicts."""
        from pysat.solvers import Cadical195
        typ, out, ins = self.nl.type, self.nl.out, self.ins
        self.hits, self.undecided = [], []
        self.why = "dead"
        if net in self.out_ports and self.drv[net] < 0:
            return "T"   # an input wired straight to a top output: seen directly
        rd = self.readers(net)
        win = {int(self.inst[c]) for c in rd}
        if self.drv[net] >= 0:
            win.add(int(self.inst[self.drv[net]]))
        if not win:
            return "U"   # nothing reads or drives it: no effect
        if sum(len(self.cells_of[i]) for i in win) > MAX_CELLS:
            return "C"
        inwin = lambda c: int(self.inst[c]) in win   # noqa: E731

        def isfree(m: int) -> bool:
            c = self.drv[m]
            return c < 0 or typ[c] in (LATCH, DFF) or not inwin(int(c))
        # forward cone from the fault net: combinational cells; storage cells are sinks
        cone_nets, cone_cells, sinks, stack = {net}, [], set(), [net]
        while stack:
            n = stack.pop()
            for c in self.readers(n):
                c = int(c)
                if not inwin(c):
                    continue
                t = typ[c]
                if t == DFF and ins[c, 0] in cone_nets:
                    return "C"   # a clock in the cone
                if t in (LATCH, DFF):
                    sinks.add(c)
                    continue
                o = int(out[c])
                if o not in cone_nets:
                    cone_nets.add(o)
                    cone_cells.append(c)
                    stack.append(o)
        # observed nets of the cone: read outside the window or a top output port
        obs = [n for n in cone_nets if n in self.out_ports or any(not inwin(int(c)) for c in self.readers(n))]
        if not obs and not sinks:
            return "U"
        # fault-free values needed: the fanin of the cone cells and of the sinks' pins
        V: dict[int, int] = {}
        clauses: list[list[int]] = []
        nv = [0]

        def var() -> int:
            nv[0] += 1
            return nv[0]

        def good(n: int) -> int:
            """Variable of fault-free net n; encodes its fanin in the window (worklist: every
            net gets its variable before its gate, so loops close by themselves)."""
            if n in V:
                return V[n]
            V[n] = var()
            work = [n]
            while work:
                m = work.pop()
                if isfree(m):
                    if m in self.const:
                        clauses.append([V[m] if self.const[m] else -V[m]])
                    elif fix is not None and fix[m] in (0, 1):
                        clauses.append([V[m] if fix[m] else -V[m]])
                    continue
                c = self.drv[m]
                for x in ins[c]:
                    x = int(x)
                    if x >= 0 and x not in V:
                        V[x] = var()
                        work.append(x)
                gate(int(c), V, V[m])
            return V[n]

        def gate(c: int, src: dict, y: int, alt=None) -> None:
            """Clauses of cell c's output y; inputs from alt (faulty) first, else src (good)."""
            def lit(x):
                x = int(x)
                if alt is not None and x in alt:
                    return alt[x]
                return src[x] if x in src else good(x)   # during good() every input has one
            t = typ[c]
            a = lit(ins[c, 0])
            if t == AND or t == OR:
                b = lit(ins[c, 1])
                if t == AND:
                    clauses.extend([[-y, a], [-y, b], [y, -a, -b]])
                else:
                    clauses.extend([[y, -a], [y, -b], [-y, a, b]])
            elif t == NOT:
                clauses.extend([[y, a], [-y, -a]])
            else:   # BUF
                clauses.extend([[y, -a], [-y, a]])

        F: dict[int, int] = {net: var()}
        clauses.append([F[net] if pol else -F[net]])
        for c in cone_cells:
            F[int(out[c])] = var()
        for c in cone_cells:
            gate(c, V, F[int(out[c])], alt=F)
        diffs = []

        def differ(g: int, f: int) -> None:
            d = var()
            clauses.extend([[-d, g, f], [-d, -g, -f]])   # d -> g != f
            diffs.append(d)
        for n in obs:
            differ(good(n), F[n])

        def nxt(c: int, src) -> int:
            """E ? D : Q of storage cell c (latch: E, D; flop: C, E, D)."""
            e, d = (ins[c, 0], ins[c, 1]) if typ[c] == LATCH else (ins[c, 1], ins[c, 2])
            lit = lambda x: src.get(int(x)) or good(int(x))   # noqa: E731
            E, D, Q = lit(e), lit(d), lit(int(out[c]))
            y = var()
            clauses.extend([[-y, -E, D], [-y, E, Q], [y, -E, -D], [y, E, -Q]])
            return y
        for c in sinks:
            differ(nxt(c, {}), nxt(c, F))
        if not diffs:
            return "U"
        clauses.append(diffs)
        self.why = "redundant"
        with Cadical195(bootstrap_with=clauses) as s:
            s.conf_budget(self.budget)
            r = s.solve_limited()
            if r is None:
                return "C"   # over the conflict budget (e.g. a multiplier miter)
            if not r:
                if _has_loop(cone_cells, out, self.readers):
                    self.why = "loop"
                    return "C"   # no fixed point differs, but the loop may oscillate (S1)
                return "U"
            if fixes is not None:
                free = [m for m in V if m not in F and isfree(m)]
                fa = np.array(free, dtype=np.int64)
                va = np.array([V[m] for m in free], dtype=np.int64)
                for k, fx in enumerate(fixes):
                    vals = fx[fa]
                    sel = (vals == 0) | (vals == 1)
                    s.conf_budget(max(self.budget // 10, 100))
                    r = s.solve_limited(assumptions=np.where(vals[sel] == 1, va[sel], -va[sel]).tolist())
                    if r:
                        self.hits.append(k)
                    elif r is None:
                        self.undecided.append(k)   # over the budget
            return "T"
