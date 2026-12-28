#!/usr/bin/env python3
"""Fast fault simulation: bit-parallel C kernel (fsim.c), many faults per pass.

Strict 3-valued simulation, X-pessimistic latch / flop models, faults forced from the
first step, statuses D (detected: a definite 0 / 1 difference at an observed output),
P (possibly: X against a definite value), U / T (undetected / timeout) per (fault, config).
Every fault is simulated in every config, so the matrix is complete.
Netlist: the generic-gate JSON of fabtest synth; Stim: one config's stimulus (inputs per
step, sample flags, expected outputs); run_faults: the fault list over all stimuli,
threaded (ctypes releases the GIL during the kernel call).
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import pickle
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

from fabtest import util  # noqa: E402
from fabtest.paths import REPO as ROOT  # noqa: E402
from fabtest.patterns.faults import gen_faults  # noqa: E402
from fabtest.sim import graph  # noqa: E402
from fabtest.sim.graph import tarjan  # noqa: E402

SRC = Path(__file__).resolve().parent / "fsim.c"
LIBDIR = ROOT / "build" / "fastsim"
CFLAGS = ["-O3", "-march=native", "-shared", "-fPIC"]
TYPES = {"$_AND_": 0, "$_OR_": 1, "$_NOT_": 2, "$_BUF_": 3, "$_DLATCH_P_": 4, "$_DFFE_PP_": 5}
PINS = {"$_AND_": ("A", "B", None), "$_OR_": ("A", "B", None), "$_NOT_": ("A", None, None),
        "$_BUF_": ("A", None, None), "$_DLATCH_P_": ("E", "D", None), "$_DFFE_PP_": ("C", "E", "D")}
OUTPIN = {"$_DLATCH_P_": "Q", "$_DFFE_PP_": "Q"}
MAXW = 16   # lane words per kernel call (fixed arrays in fsim.c)
_LIB = None
_LIB_LOCK = threading.Lock()


def kernel_key() -> str:
    """What the statuses of a fault simulation depend on in the code: the kernel, this driver, the
    cell order and the pruning (stored with every run's fault simulation, faultsim/sample.json)."""
    sim = Path(__file__).resolve().parent.parent
    h = hashlib.sha1(SRC.read_bytes())
    for f in (Path(__file__), sim / "graph.py", sim / "fsim2" / "prune.py", sim / "fsim2" / "prune.c"):
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


def lib_path() -> Path:
    """build/fastsim/libfsim-<key>.so, the key: the source, compiler, flags and host CPU
    (-march=native code may not run on another one). Built once, under a lock."""
    cc = os.environ.get("CC", "gcc")

    def build(tmp: Path) -> None:
        try:
            r = subprocess.run([cc, *CFLAGS, "-o", str(tmp), str(SRC)], capture_output=True, text=True)
        except FileNotFoundError:
            raise SystemExit(f"fastsim: no C compiler {cc!r} (install gcc, or set CC)") from None
        if r.returncode != 0:
            raise SystemExit(f"fastsim: {cc} could not build the kernel:\n{r.stderr[-2000:]}")
    return util.built(LIBDIR, "libfsim", ".so", [SRC.read_bytes(), cc, util.compiler_version(cc),
                                                 " ".join(CFLAGS), util.machine_key()], build)


_I, _V, _L = ctypes.c_int, ctypes.c_void_p, ctypes.c_int64
FSIM_ARGS = ([_I] * 3 + [_V] * 9 + [_I] + [_V] * 2 + [_I]          # netlist
             + [_I, _V, _I, _V, _V, _I, _V]                         # stimulus, outputs
             + [_I, _V, _V] + [_V, _V, _L]                          # faults, results, limit
             + [_I, _V, _V, _V, _V]                                 # deposits
             + [_V, _I, _V, _V, _V, _V, _V]                         # storage tracking
             + [_V, _I, _V, _V]                                     # detmap, osc mode, dump
             + [_I, _V, _I, _V])                                    # deposit step, looked-at outputs, fair, edges


def build_lib() -> ctypes.CDLL:
    global _LIB
    with _LIB_LOCK:   # every worker thread makes an Engine: one build, one load
        if _LIB is None:
            lib = ctypes.CDLL(str(lib_path()))
            lib.fsim_run.argtypes = FSIM_ARGS
            lib.fsim_run.restype = ctypes.c_int
            _LIB = lib
    return _LIB


def osc_mode() -> str:
    """The oscillation model: "local" (default), an oscillating lane keeps being simulated
    with only its oscillating nets at X; FASTSIM_OSC=kill, the whole lane goes X. The same
    default everywhere (fabtest's pipeline used to set it on import: REVIEW CLI / env flags)."""
    m = os.environ.get("FASTSIM_OSC", "local")
    if m not in ("local", "kill"):
        raise SystemExit(f"fastsim: FASTSIM_OSC={m!r}: local or kill")
    return m


def osc_local() -> int:
    """1 for the local oscillation model: an argument of every kernel call, so threads with
    different modes cannot interfere."""
    return 1 if osc_mode() == "local" else 0


def _in(a, dtype, shape: tuple, what: str) -> np.ndarray:
    a = np.ascontiguousarray(a, dtype=dtype)
    if a.shape != shape:
        raise ValueError(f"fastsim: {what} has shape {a.shape}, the kernel needs {shape}")
    return a


def _out(a, dtype, size: int, what: str) -> np.ndarray:
    if a.dtype != dtype or not a.flags.c_contiguous or a.size < size:
        raise ValueError(f"fastsim: {what} must be a contiguous {np.dtype(dtype).name} array of {size}")
    return a


def kernel(lib, nl: "Netlist", W: int, in_nets, rows, sample, out_nets, fnet, fpol, res, gold,
           limit: int, init=None, store=None, detmap=None, dump=None, init_step: int = 0, care=None,
           edge=None) -> int:
    """One fsim_run call with its arguments checked (dtype, shape, lanes); returns its code
    (0, or -1: the fault-free lane oscillated). init: (Q nets, h, l, m) deposits, h / l / m
    [n_init, W]; store: (wr, pw or None, stq_h, stq_l), each [n_store, W]; detmap [n_out, W];
    dump: (h, l) [n_nets] (W = 1). init_step: the deposits come before this step; care: uint8
    [n_samples * n_out], 0 where an output is not looked at; edge: uint8 [n_steps], transition
    faults (fsim.c: 0 no clock edge, 1 one before a slow window, 2 before an at-speed one)."""
    if not 1 <= W <= MAXW:
        raise ValueError(f"fastsim: W={W} lane words, the kernel takes 1..{MAXW}")
    in_nets = _in(in_nets, np.int32, (len(in_nets),), "in_nets")
    out_nets = _in(out_nets, np.int32, (len(out_nets),), "out_nets")
    rows = _in(rows, np.uint8, (np.shape(rows)[0], len(in_nets)), "stimulus rows")
    n_steps = rows.shape[0]
    sample = _in(sample, np.uint8, (n_steps,), "sample flags")
    n_f = len(fnet)
    if n_f > 64 * W - 1:
        raise ValueError(f"fastsim: {n_f} faults, at most {64 * W - 1} in {W} lane words")
    fnet = _in(fnet if n_f else [0], np.int32, (max(1, n_f),), "fault nets")
    fpol = _in(fpol if n_f else [0], np.int32, (max(1, n_f),), "fault polarities")
    _out(res, np.uint8, 64 * W, "res")
    _out(gold, np.uint8, int(sample.sum()) * len(out_nets), "gold")
    p = _p
    n_init, iargs = 0, [None] * 4
    if init is not None:
        n_init = len(init[0])
        alive = [_in(init[0] if n_init else [0], np.int32, (max(1, n_init),), "deposit nets")] + \
            [_in(x, np.uint64, (max(1, n_init), W), "deposit values") for x in init[1:]]
        iargs = [p(x) for x in alive]   # `alive` holds the arrays until the call returns
    st_slot, n_store, st_net, sargs = None, 0, None, [None] * 4
    if store is not None:
        n_store = len(nl.store)
        for x, what in zip(store, ("wr", "pw", "stq_h", "stq_l")):
            if x is not None:
                _out(x, np.uint64, n_store * W, what)
        sargs = [p(x) if x is not None else None for x in store]
        st_slot, st_net = p(nl.st_slot), p(nl.st_net)
    if detmap is not None:
        _out(detmap, np.uint64, len(out_nets) * W, "detmap")
    if care is not None:
        care = _in(care, np.uint8, (int(sample.sum()) * len(out_nets),), "care flags")
    if edge is not None:
        edge = _in(edge, np.uint8, (n_steps,), "edge flags")
    dh = dl = None
    if dump is not None:
        if W != 1:
            raise ValueError("fastsim: a dump needs W = 1")
        dh, dl = (p(_out(x, np.uint64, nl.n_nets, "dump")) for x in dump)
    rc = lib.fsim_run(
        nl.n_nets, nl.n_cells, W, p(nl.type), p(nl.a), p(nl.b), p(nl.c), p(nl.out),
        p(nl.rank), p(nl.rd_off), p(nl.rd_idx), p(nl.dff_slot), nl.n_dff,
        p(nl.const_net), p(nl.const_val), nl.n_const,
        len(in_nets), p(in_nets), n_steps, p(rows), p(sample), len(out_nets), p(out_nets),
        n_f, p(fnet), p(fpol), p(res), p(gold), int(limit),
        n_init, *iargs, st_slot, n_store, st_net, *sargs,
        p(detmap) if detmap is not None else None, osc_local(), dh, dl,
        int(init_step), p(care) if care is not None else None, int(nl.mapped),
        p(edge) if edge is not None else None)
    if rc == -2:
        raise MemoryError("fastsim: the kernel ran out of memory")
    if rc == -3:
        raise ValueError("fastsim: the kernel refused its arguments")
    return rc


def _netlist_cache(path: Path) -> Path | None:
    """Cache file of a netlist JSON: keyed by its path, size and mtime and by the code that
    builds the arrays (this file, gen_faults.py, graph.py). FASTSIM_NETLIST_CACHE=0: no cache."""
    if os.environ.get("FASTSIM_NETLIST_CACHE", "1") == "0" or not path.exists():
        return None
    st = path.stat()
    h = hashlib.sha1(f"{path.resolve()}:{st.st_size}:{st.st_mtime_ns}".encode())
    for src in (Path(__file__), Path(gen_faults.__file__), Path(graph.__file__)):
        h.update(src.read_bytes())
    return ROOT / "build" / "cache" / "netlist" / f"{path.stem}-{h.hexdigest()[:16]}.pkl"


class Netlist:
    """Flat arrays of one generic-gate netlist for the kernel."""

    def __init__(self, name: str, path: Path | str | None = None):
        """name: build/netlists/netlist_<name>.json, or path: any netlist JSON (fabtest synth).
        The built arrays are cached (build/cache/netlist, keyed by the JSON and this code):
        a later load of the same netlist takes seconds instead of a minute."""
        path = Path(path) if path else ROOT / "build" / "netlists" / f"netlist_{name}.json"
        cache = _netlist_cache(path)
        if cache is not None and self._load(name, cache):
            return
        if cache is not None and not os.environ.get("FASTSIM_NETLIST_CHILD"):
            # built by a child process: the parsed JSON takes about ten times the arrays' memory,
            # and Python would keep it for the rest of this process
            subprocess.run([sys.executable, "-c", "import sys; from fabtest.sim.fastsim import fastsim; "
                            "fastsim.Netlist(sys.argv[1], sys.argv[2])", name, str(path)], capture_output=True,
                           env={**os.environ, "FASTSIM_NETLIST_CHILD": "1", "PYTHONPATH": os.pathsep.join(sys.path)})
            if self._load(name, cache):
                return   # else: built here, which raises the child's error
        self._build(name, path)
        if cache is not None:
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(f".tmp{os.getpid()}")
            with tmp.open("wb") as fh:
                pickle.dump(self.__dict__, fh, protocol=pickle.HIGHEST_PROTOCOL)
            tmp.replace(cache)

    def _load(self, name: str, cache: Path) -> bool:
        try:
            with cache.open("rb") as fh:
                self.__dict__.update(pickle.load(fh))
        except Exception:   # not there or unreadable (another numpy, a half-written file)
            return False
        self.name = name
        return True

    def _build(self, name: str, path: Path) -> None:
        self.name = name
        self.x_lost: dict[str, tuple[int, int]] = {}   # mapped: per config, (expected values that are X, all)
        _, mod = gen_faults.load_top(path, None)
        # tiles from hardened netlists (synth/hardened.py): the nets inside a standard cell
        self.mapped = any("cellint__" in n for n in mod["netnames"])
        bits = gen_faults.analyse(mod)
        maxbit = max([b for c in mod["cells"].values() for s in c["connections"].values()
                      for b in s if isinstance(b, int)] +
                     [b for p in mod["ports"].values() for b in p["bits"] if isinstance(b, int)] + [0])
        # names of bits no cell and no port touches (dangling netnames) are left out: their
        # index would point past the nets (or onto a constant net)
        self.net_bit: dict[str, int] = {}
        for b, e in bits.items():
            if not isinstance(b, int) or b > maxbit:
                continue
            label = e["names"][0][0]
            if self.net_bit.get(label, b) != b:
                raise SystemExit(f"fastsim: {path}: the net name {label} names bits {self.net_bit[label]} and {b}")
            self.net_bit[label] = b
            for a in e.get("aliases", []):
                self.net_bit.setdefault(a, b)
        self.consts: dict[str, int] = {}
        nxt = maxbit + 1

        def net(sig) -> int:
            nonlocal nxt
            if isinstance(sig, int):
                return sig
            if sig not in self.consts:
                self.consts[sig] = nxt
                nxt += 1
            return self.consts[sig]
        self.port_bits: dict[str, int] = {}
        outs = set()
        for pname, port in mod["ports"].items():
            for k, b in enumerate(port["bits"]):   # a port bit tied to "0" / "1": a constant net
                self.port_bits[f"{pname}[{k}]"] = net(b)
                if len(port["bits"]) == 1:
                    self.port_bits[pname] = net(b)
                if port["direction"] == "output":
                    outs.add(net(b))
        self.out_bits = np.array(sorted(outs), dtype=np.int64)   # the top output port nets

        names = sorted(mod["cells"])
        cells = []
        for cn in names:
            c = mod["cells"][cn]
            t = c["type"]
            if t not in TYPES:
                raise SystemExit(f"fastsim: cell type {t} not supported (generic netlists only)")
            p = PINS[t]
            conn = c["connections"]
            ins = [net(conn[x][0]) if x else -1 for x in p]
            out = net(conn[OUTPIN.get(t, "Y")][0])
            cells.append((TYPES[t], *ins, out))
        self.n_nets = nxt
        self.n_cells = len(cells)
        arr = np.array(cells, dtype=np.int32)
        self.type, self.a, self.b, self.c, self.out = (np.ascontiguousarray(arr[:, k]) for k in range(5))
        # readers (CSR)
        rd: list[list[int]] = [[] for _ in range(self.n_nets)]
        for i, (t, a, b, c, o) in enumerate(cells):
            for x in (a, b, c):
                if x >= 0:
                    rd[x].append(i)
        self.rd_off = np.zeros(self.n_nets + 1, dtype=np.int32)
        self.rd_off[1:] = np.cumsum([len(r) for r in rd])
        self.rd_idx = np.array([i for r in rd for i in r], dtype=np.int32)
        # rank: topological order of the strongly connected components; flops first
        driver = {o: i for i, (*_, o) in enumerate(cells)}
        succ = lambda i: rd[cells[i][4]]  # noqa: E731
        comps = tarjan(list(range(self.n_cells)), succ)   # reverse topological order
        rank = np.zeros(self.n_cells, dtype=np.int32)
        r = 1
        for comp in reversed(comps):
            for i in (self._order_component(comp, succ) if len(comp) > 1 else comp):
                rank[i] = r
                r += 1
        for i, (t, *_) in enumerate(cells):
            if t == TYPES["$_DFFE_PP_"]:
                rank[i] = 0
        self.rank = rank
        self.dff_slot = np.full(self.n_cells, -1, dtype=np.int32)
        k = 0
        for i, (t, *_) in enumerate(cells):
            if t == TYPES["$_DFFE_PP_"]:
                self.dff_slot[i] = k
                k += 1
        self.n_dff = k
        cv = {"0": 0, "1": 1}
        self.const_net = np.array(list(self.consts.values()) or [0], dtype=np.int32)
        self.const_val = np.array([cv.get(s, 2) for s in self.consts] or [2], dtype=np.int32)
        self.n_const = len(self.consts)
        self.driver = driver
        # storage elements (latches, flops): slot order = cell name order
        self.cell_names = names
        self.store = [i for i, (t, *_) in enumerate(cells) if t in (TYPES["$_DLATCH_P_"], TYPES["$_DFFE_PP_"])]
        self.st_slot = np.full(self.n_cells, -1, dtype=np.int32)
        for k, i in enumerate(self.store):
            self.st_slot[i] = k
        self.st_net = np.array([cells[i][4] for i in self.store] or [0], dtype=np.int32)
        self.store_names = [names[i] for i in self.store]
        self.store_is_latch = [cells[i][0] == TYPES["$_DLATCH_P_"] for i in self.store]


    @staticmethod
    def _order_component(comp: list[int], succ) -> list[int]:
        """Cells of a cyclic component in reverse DFS post-order, started from
        the cells with predecessors outside the component: most edges then go
        forward, only feedback edges go back (fewer re-evaluations)."""
        inside = set(comp)
        preds = {i: 0 for i in comp}
        for i in comp:
            for j in succ(i):
                if j in inside:
                    preds[j] += 1
        roots = sorted(comp, key=lambda i: (preds[i], i))
        seen, post = set(), []
        for root in roots:
            if root in seen:
                continue
            seen.add(root)
            stack = [(root, iter(succ(root)))]
            while stack:
                v, it = stack[-1]
                for w in it:
                    if w in inside and w not in seen:
                        seen.add(w)
                        stack.append((w, iter(succ(w))))
                        break
                else:
                    stack.pop()
                    post.append(v)
        return post[::-1]


# ---------------------------------------------------------------- stimulus

class Stim:
    """Dense stimulus of one config: input port nets, 0/1 per step, sample flags, outputs.
    edge: None, or per step the clock edges of a transition-fault program (kernel); with it the
    faults are transition faults (polarity 0 slow-to-rise, 1 slow-to-fall)."""

    def __init__(self, name, in_names, rows, sample, out_names, expected, edge=None, n_load=0, n_write=None):
        self.edge, self.n_load = edge, n_load   # n_load: the rows before the first vector
        self.n_write = n_load if n_write is None else n_write   # of these the config load, without the clocks after it
        self.name, self.in_names, self.rows, self.sample = name, in_names, rows, sample
        self.out_names, self.expected = out_names, expected


# ---------------------------------------------------------------- run

_G: dict = {}


def _p(a):
    return a.ctypes.data_as(ctypes.c_void_p)


class Engine:
    """One netlist + one set of stimuli, shared by all worker threads (ctypes
    releases the GIL during the kernel call, so threads run in parallel)."""

    def __init__(self, nl: Netlist, stims: list[Stim], W: int = 8, limit_factor: int = 20):
        if not 1 <= W <= MAXW:
            raise ValueError(f"fastsim: W={W} lane words, the kernel takes 1..{MAXW}")
        self.lib = build_lib()
        self.nl, self.W, self.limit = nl, W, limit_factor * nl.n_cells
        self.stims = stims
        self.prepared = []
        self.want: list = []   # per config the model's outputs, as the kernel's gold (2: x, not compared)
        for st in stims:
            e = None if st.expected is None else np.frombuffer("".join(st.expected).encode(), dtype=np.uint8)
            self.want.append(None if e is None else np.where(e == 120, 2, e - 48).astype(np.uint8))
            in_nets = np.array([nl.port_bits[n] for n in st.in_names], dtype=np.int32)
            out_nets = np.array([nl.port_bits[n] for n in st.out_names], dtype=np.int32)
            self.prepared.append((st, in_nets, out_nets, np.ascontiguousarray(st.rows), st.sample))

    def run_batch(self, batch: list[tuple[int, int]]) -> list[list[str]]:
        """batch: [(net bit, polarity)] (at most 64 W - 1) -> per config, a status per fault"""
        return [self.run_one(batch, ci) for ci in range(len(self.prepared))]

    def run_one(self, batch: list[tuple[int, int]], ci: int, dump=None, state: tuple | None = None) -> list[str]:
        """The batch under config ci only (run_faults runs (batch, config) pairs in parallel).
        dump: (h, l) uint64 [n_nets], filled with every net's final value (W = 1).
        state: (seed, step): a power-up state (power_state), only the outputs the model defines
        are looked at, and the fault-free lane must give every one of them.
        Oscillating faults can use up the evaluations before the fault-free lane has settled: when
        that lane settles alone, the batch is halved. (The batch can change the label of an
        undetected fault, T against U or P; not whether it is detected.)"""
        lib, nl, W = self.lib, self.nl, self.W
        fnet = [b for b, _ in batch]
        fpol = [p for _, p in batch]
        for st, in_nets, out_nets, rows, sample in self.prepared[ci:ci + 1]:
            res = np.zeros(64 * W, dtype=np.uint8)
            ns = int(sample.sum())
            gold = np.zeros(max(1, ns * len(out_nets)), dtype=np.uint8)
            kw = {}
            if state is not None:
                kw = {"init": power_state(nl, W, in_nets, state[0]), "init_step": state[1],
                      "care": np.array([e != "x" for y in st.expected for e in y], dtype=np.uint8)}
            rc = kernel(lib, nl, W, in_nets, rows, sample, out_nets, fnet, fpol, res, gold, self.limit,
                        dump=dump, edge=getattr(st, "edge", None), **kw)
            gold = gold[:ns * len(out_nets)]
            if rc == -1 and batch and dump is None:
                self.run_one([], ci, state=state)   # raises when the fault-free circuit itself does not settle
                if len(batch) == 1:
                    raise RuntimeError(f"{st.name}: the fault-free lane does not settle next to fault {batch[0]}")
                h = len(batch) // 2
                return self.run_one(batch[:h], ci, state=state) + self.run_one(batch[h:], ci, state=state)
            if rc != 0:
                raise RuntimeError(f"{st.name}: " + ("the fault-free lane did not settle" if rc == -1 else
                                                     f"kernel error {rc}"))
            self.last_gold = (gold, len(out_nets))   # fault-free outputs per sample (2 = X)
            want = self.want[ci]
            if want is not None:   # in every batch: a faulty lane must never change the fault-free one
                # "x" in the model: not compared (the gates may be defined there). On a netlist of
                # standard cells an X where the model has a value is a lost observation, not an
                # error: logic optimized across a tile loses values in three-valued simulation that
                # the chip defines, and no fault is detected at an output that is X without it
                if len(want) != len(gold):
                    raise RuntimeError(f"{st.name}: fault-free lane differs from the model at sample "
                                       f"{min(ns, len(st.expected))}")
                bad = (want != 2) & (gold != want)
                if nl.mapped and state is None:
                    bad &= gold != 2
                if bad.any():
                    raise RuntimeError(f"{st.name}: fault-free lane differs from the model at sample "
                                       f"{int(np.flatnonzero(bad)[0]) // len(out_nets)}")
                if nl.mapped and state is None and st.name not in nl.x_lost:
                    nl.x_lost[st.name] = (int(((gold == 2) & (want != 2)).sum()), int((want != 2).sum()))
            v = res[1:len(batch) + 1]
            return np.where(v & 1, "D", np.where(v & 4, "T", np.where(v & 2, "P", "U"))).tolist()


def collapse(nl: Netlist, items: list[tuple[int, int]], observed: set[int], transition: bool = False) -> list[int]:
    """Exact structural equivalence: for a gate whose input net has no other
    reader and is not observed, input SA0 of AND = output SA0, input SA1 of
    OR = output SA1, NOT input SAv = output SA(1-v), BUF input SAv = output
    SAv. Forcing such an input forces the output to the same value, so the
    whole simulation (D / P / U / T) is identical. transition: only through NOT and BUF (a late
    input of an AND is not a late output). Returns, per item, the index of its representative item."""
    parent: dict = {}

    def find(x):
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def union(x, y):
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    fanout = np.diff(nl.rd_off)
    consts = set(nl.consts.values())
    for t, a, b, c, o in zip(nl.type.tolist(), nl.a.tolist(), nl.b.tolist(), nl.c.tolist(), nl.out.tolist()):
        if t > 3 or transition and t < 2:
            continue   # latch / flop: sequential, no collapsing through it
        for x in (a, b):
            if x < 0 or x in consts or fanout[x] != 1 or x in observed:
                continue
            if t == 0:
                union((o, 0), (x, 0))
            elif t == 1:
                union((o, 1), (x, 1))
            elif t == 2:
                union((o, 1), (x, 0)); union((o, 0), (x, 1))
            else:
                union((o, 0), (x, 0)); union((o, 1), (x, 1))
    rep_of_class: dict = {}
    reps = []
    for k, it in enumerate(items):
        r = find(it)
        reps.append(rep_of_class.setdefault(r, k))
    return reps


def outputs(nl: Netlist, st: Stim, limit_factor: int = 200) -> list[str]:
    """The fault-free outputs of st at its samples: per sample a string over st.out_names
    (0 / 1 / x)."""
    eng = Engine(nl, [st], W=1, limit_factor=limit_factor)
    eng.run_one([], 0)
    gold, n = eng.last_gold
    return ["".join("x" if v == 2 else str(v) for v in gold[k * n:(k + 1) * n]) for k in range(len(gold) // n)]


def fault_free(nl: Netlist, stims: list, jobs: int = os.cpu_count() or 1, limit_factor: int = 200) -> dict:
    """Fault-free run of every stimulus, in parallel threads: name -> None (the netlist
    gives the model's expected outputs) or the error message (left out)."""
    from concurrent.futures import ThreadPoolExecutor

    def one(st):
        try:
            Engine(nl, [st], W=1, limit_factor=limit_factor).run_batch([])
            return st.name, None
        except RuntimeError as e:
            return st.name, str(e)
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
        return dict(ex.map(one, stims))


def power_state(nl: Netlist, W: int, in_nets, seed: int) -> tuple:
    """A random power-up state as kernel deposits, the same in every lane: 0 or 1 on every net but
    the inputs, the constants and the latches (the kernel sets only those X at that step). Not the
    storage alone: logic shared between muxes closes loops of gates that no configuration closes
    as a function, and a loop that starts at X stays X, though it settles from any 0 / 1."""
    held = np.zeros(nl.n_nets, dtype=bool)
    held[nl.n_nets - nl.n_const:] = True
    held[in_nets] = True
    held[[n for n, latch in zip(nl.st_net, nl.store_is_latch) if latch]] = True
    nets = np.flatnonzero(~held).astype(np.int32)
    one = np.random.default_rng(seed).integers(0, 2, len(nets)).astype(bool)
    full = ~np.uint64(0)
    h = np.repeat(np.where(one, full, np.uint64(0)).astype(np.uint64)[:, None], W, axis=1)
    return nets, h, ~h, np.full((len(nets), W), full, dtype=np.uint64)


def by_states(nl: Netlist, st: Stim, items: list[tuple[int, int]], step: int, states: int, jobs: int,
              limit_factor: int = 20) -> list[bool]:
    """Per fault (net bit, polarity): detected by st from every one of `states` random power-up
    states (power_state, at step). A state is simulated only for the faults detected from all the
    earlier ones. RuntimeError when the fault-free lane differs from the model."""
    from concurrent.futures import ThreadPoolExecutor
    reps = collapse(nl, items, {nl.port_bits[n] for n in st.out_names}, getattr(st, "edge", None) is not None)
    left = sorted(set(reps))
    for q in range(states):
        W = lane_words(len(left), 1, jobs)
        per = 64 * W - 1
        eng = Engine(nl, [st], W, limit_factor=limit_factor)
        bl = [left[k:k + per] for k in range(0, len(left), per)] or [[]]   # [] still checks the lane
        with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
            res = list(ex.map(lambda b: eng.run_one([items[k] for k in b], 0, state=(q + 1, step)), bl))
        left = [k for b, r in zip(bl, res) for k, v in zip(b, r) if v == "D"]
    hit = set(left)
    return [r in hit for r in reps]


def lane_words(n_faults: int, n_stims: int, jobs: int) -> int:
    """Lane words per kernel run: 16 (a quarter less time per fault than 8, twice the memory per
    thread) when that still leaves two runs per thread, else 8. The statuses do not depend on it."""
    return 16 if -(-n_faults // (64 * 16 - 1)) * n_stims >= 2 * jobs else 8


def run_faults(netlist: str, stims: list[Stim], faults: list[dict], jobs: int = os.cpu_count() or 1,
               W: int | None = None, do_collapse: bool = True, nl: Netlist | None = None, quiet: bool = False,
               limit_factor: int = 20):
    """Fault-simulate `faults` (dicts with net, polarity) under every stimulus.
    W: lane words (default lane_words). Returns (config names, per fault {config: status})."""
    nl = nl or Netlist(netlist)
    missing = [f["net"] for f in faults if f["net"] not in nl.net_bit]
    if missing:
        raise SystemExit(f"fault nets not in the netlist: {missing[:5]}")
    items = [(nl.net_bit[f["net"]], int(f["polarity"])) for f in faults]
    first_const = nl.n_nets - nl.n_const
    bad = [f["net"] for f, (b, _) in zip(faults, items) if not 0 <= b < first_const]
    if bad:
        raise SystemExit(f"fault nets outside the netlist's nets (or on a constant): {bad[:5]}")
    observed = {nl.port_bits[n] for st in stims for n in st.out_names}
    reps = collapse(nl, items, observed, any(getattr(s, "edge", None) is not None for s in stims)) if do_collapse else list(range(len(items)))
    todo = sorted(set(reps))
    W = W or lane_words(len(todo), len(stims), jobs)
    per = 64 * W - 1
    batches = [todo[k:k + per] for k in range(0, len(todo), per)]
    eng = Engine(nl, stims, W, limit_factor=limit_factor)
    t0 = time.time()
    from concurrent.futures import ThreadPoolExecutor
    pairs = [(bi, ci) for bi in range(len(batches)) for ci in range(len(stims))]   # all in parallel
    with ThreadPoolExecutor(max_workers=jobs) as ex:
        results = list(ex.map(lambda p: eng.run_one([items[k] for k in batches[p[0]]], p[1]), pairs))
    status: dict[int, dict[str, str]] = {}
    cfgs = [s.name for s in stims]
    for (bi, ci), res in zip(pairs, results):
        for j, k in enumerate(batches[bi]):
            status.setdefault(k, {})[cfgs[ci]] = res[j]
    dt = time.time() - t0
    if not quiet:
        print(f"{netlist}: {len(items)} faults ({len(todo)} after collapsing) x {len(cfgs)} configs "
              f"in {dt:.2f} s on {jobs} threads")
    return cfgs, [status[r] for r in reps]
