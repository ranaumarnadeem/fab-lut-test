"""Graph helpers."""
from __future__ import annotations


def tarjan(nodes: list[str], succ) -> list[list[str]]:
    """Iterative Tarjan; returns SCCs."""
    index, low, on, stack, out = {}, {}, set(), [], []
    counter = [0]
    for root in nodes:
        if root in index:
            continue
        work = [(root, iter(succ(root)))]
        index[root] = low[root] = counter[0]
        counter[0] += 1
        stack.append(root)
        on.add(root)
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter[0]
                    counter[0] += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, iter(succ(w))))
                    advanced = True
                    break
                if w in on:
                    low[v] = min(low[v], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                out.append(comp)
    return out


class LoopGraph:
    """Pure-Python twin of native LoopGraph (native/loops.cpp): node i depends on succ[i];
    set_succ changes one node, first_cycle returns the first loop SCC of tarjan (roots in
    index order), or []."""

    def __init__(self, succ: list[list[int]]):
        self.succ = [list(s) for s in succ]

    def set_succ(self, v: int, s: list[int]) -> None:
        self.succ[v] = list(s)

    def get_succ(self, v: int) -> list[int]:
        return list(self.succ[v])

    def reaches_self(self, v: int) -> bool:
        succ = self.succ
        seen, stack = set(), list(succ[v])
        while stack:
            q = stack.pop()
            if q == v:
                return True
            if q not in seen:
                seen.add(q)
                stack.extend(succ[q])
        return False

    def __len__(self) -> int:
        return len(self.succ)

    def first_cycle(self) -> list[int]:
        succ = self.succ
        for comp in tarjan(range(len(succ)), lambda n: succ[n]):
            if len(comp) > 1 or comp[0] in succ[comp[0]]:
                return comp
        return []

    def set_muxes(self, node, fan, rank, off, src, sel, moves) -> None:
        """The muxes a loop-repair move can take (native LoopGraph.set_muxes): mux m drives
        node[m], has fan[m] codes, rank[m], the input nodes src[off[m]:off[m + 1]] (-1: none),
        the selected code sel[m] (-1: none) and moves[m] moves so far."""
        self.mux = (list(node), list(fan), list(rank), list(off), list(src))
        self.sel, self.moves = list(sel), list(moves)
        self.by_node: dict = {}
        for m, v in enumerate(node):
            self.by_node.setdefault(v, []).append(m)

    def set_mux(self, m: int, sel: int, moves: int) -> None:
        self.sel[m], self.moves[m] = sel, moves

    def next_move(self) -> tuple[int, int]:
        """(mux to move or -1, size of the first loop); size 0: no loop. Of the muxes whose output
        is in the loop, whose selected input is in it and which have codes left, the smallest rank."""
        comp = self.first_cycle()
        if not comp:
            return -1, 0
        _node, fan, rank, off, src = self.mux
        inside = set(comp)
        best = -1
        for v in comp:
            for m in self.by_node.get(v, ()):
                k = self.sel[m]
                if self.moves[m] >= fan[m] - 1 or k < 0 or k >= off[m + 1] - off[m]:
                    continue
                s = src[off[m] + k]
                if s >= 0 and s in inside and (best < 0 or rank[m] < rank[best]):
                    best = m
        return best, len(comp)


def loop_graph(succ: list[list[int]]):
    """The native LoopGraph when it builds, else the Python one."""
    from fabtest import native
    mod = native.load()
    return mod.LoopGraph(succ) if mod is not None else LoopGraph(succ)
