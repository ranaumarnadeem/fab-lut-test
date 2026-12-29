"""Clocked chain stimuli of a routed config set (the fault-simulated form of every config).

config_setup: per config the selects, the frame order and the LUT functions (all LUTs
registered XOR / XNOR by config parity, the RegFile / BRAM pinning LUTs combinational);
build_stims: fastsim.Stim per config (fabric.stim_clocked, partial expected values),
cached in build/cache/stims.
"""
from __future__ import annotations

import hashlib
import json
import os
import pickle
import random
from pathlib import Path

import numpy as np

from fabtest.model import fabric
from fabtest.model import sm_configs as sc


def config_setup(ff, data: dict, c: int) -> tuple[dict, list, dict]:
    """Config c of a config set as fault-simulated: (sels per tile, frame order, LUTs: tile ->
    LUT -> (table, i0_from_ci, ff, reset value)). All LUTs registered XOR (even c) / XNOR (odd
    c), I0 from Ci for the carry-mode LUTs ("__ci", fabtest pack), combinational for "__comb"
    (route --opt comb / combcfg) and for the "__lut" tables. A constant
    LUT (RegFile / BRAM pinning) puts out its flop, enabled, with the constant as table and as reset value:
    straight from the table it glitches whenever its inputs change, and a loop through it may never settle.
    fabric.SETTLE clocks bring every constant in place before the first vector. c: the config's number, or its "__n" marker (numbered)."""
    inv = {ff.tn(t): t for t in ff.tiles}
    sels = {inv[n]: s for n, s in data["configs"][c].items()}
    for t in ff.tiles:
        sels.setdefault(t, {})
    c = next((s["__n"] for s in sels.values() if "__n" in s), c)
    tt = sc.cell.XNOR_TT if c % 2 else sc.cell.XOR_TT
    luts = {t: {x: (tt, 0, 1, 0) for x in sc.LUTS} for t in ff.lut_tiles}
    for t in ff.lut_tiles:
        for x in sels[t].get("__ci", ()):
            luts[t][x] = (tt, 1, 1, 0)
        for x in sels[t].get("__comb", ()):   # combinational chain LUTs (route --opt comb / combcfg)
            luts[t][x] = (luts[t][x][0], luts[t][x][1], 0, 0)
        if sels[t].get("__srp"):   # SR pulse (route --sr-pulse): reset values 0 / 1 by config and LUT
            for k, x in enumerate(sc.LUTS):
                a, i0, f, _rv = luts[t][x]
                if f:
                    luts[t][x] = (a, i0, f, (c + k) % 2)
        for x, val in sels[t].get("__lut", {}).items():
            if isinstance(val, dict) and val.get("ff"):   # a registered helper (route --opt brtog), reset to 0
                luts[t][x] = (val["tt"], 0, 1, 0)
                sels[t] = {**sels[t], f"L{x}_EN": 0}
            elif isinstance(val, dict):
                luts[t][x] = (val["tt"], 0, 0, 0)
            else:
                luts[t][x] = (0xFFFF if val else 0, 0, 1, int(bool(val)))
                sels[t] = {**sels[t], f"L{x}_EN": 0}   # 0: VCC
    return sels, sc.frame_order(c % sc.F), luts


def numbered(ff, cfg: dict, c: int) -> dict:
    """cfg, config c of its run, for another place in a config set (fabtest compact): a "__n" marker on
    a W_IO tile keeps its number, which its LUT functions and frame order depend on, so that its
    stimulus and the faults it detects stay the same."""
    if any("__n" in s for s in cfg.values()):
        return cfg
    t = ff.tn(ff.io_tiles[0])
    return {**cfg, t: {**cfg.get(t, {}), "__n": c}}


def reset_pad(ff, sels: dict) -> int | None:
    """Index in ff.border_in of the config's reset pad ("__rst" on its W_IO tile: fabtest
    route --sr-pulse), None in an ordinary config."""
    for t in getattr(ff, "io_tiles", ()):
        p = sels.get(t, {}).get("__rst")
        if p is not None:
            return ff.border_in.index(f"PAD/{ff.out_or_pad(t, p)}")
    return None


VEC_BASE, VEC_STEP = 9100, 7919   # the shared random sequence is Random(9100): seed 0 keeps it


def vec_marker(ff, sels: dict) -> dict | None:
    """The config's "__vec" marker (on a W_IO tile: route --opt vseed / vtail, or
    scripts/vecmark.py), None when it has none."""
    for t in getattr(ff, "io_tiles", ()):
        m = sels.get(t, {}).get("__vec")
        if m is not None:
            return m
    return None


def tail_vectors(nb: int, kind: str, n: int) -> list[int]:
    """n structured tail vectors over nb pads: "zero" all 0 (a low-activity flush), "flush"
    all 0, all 1, walking one, walking zero, repeated."""
    full = (1 << nb) - 1
    if kind == "zero":
        pat = [0]
    elif kind == "flush":
        pat = [0, full] + [1 << j for j in range(nb)] + [full ^ (1 << j) for j in range(nb)]
    else:
        raise SystemExit(f"fabtest: unknown vector tail {kind!r} (zero, flush)")
    return [pat[k % len(pat)] for k in range(n)]


def base_vectors(ff, sels: dict) -> list[int]:
    """The vectors of a config before init values and the reset pulse: the fabric's own
    (2 x W counting, then n random from Random(9100)); with a "__vec" marker the random part
    from Random(9100 + 7919 * seed) ("seed") and its last "len" vectors a structured tail
    ("tail", tail_vectors). The count stays ff.NS."""
    m = vec_marker(ff, sels)
    if m is None:
        return list(ff.vecs)
    nb, nc = len(ff.border_in), 2 * ff.W
    vecs = list(ff.vecs)
    if m.get("seed"):
        rnd = random.Random(VEC_BASE + VEC_STEP * int(m["seed"]))
        vecs[nc:] = [rnd.getrandbits(nb) for _ in range(len(vecs) - nc)]
    if m.get("tail"):
        n = min(int(m.get("len") or 2 * nb + 2), len(vecs) - nc)
        vecs[len(vecs) - n:] = tail_vectors(nb, m["tail"], n)
    return vecs


def config_vectors(ff, data: dict, c: int, sels: dict) -> list[int]:
    """The vectors of config c: the fabric's own (base_vectors: a "__vec" marker gives the
    config its own random part or a structured tail); the BlockRAM pads' init values ("__ini" on
    their W_IO tiles: route --mem-init) in the first vectors; with a reset pad, that pad 1 in
    vector "__rst_at" (default the first; a list: 1 in each of those vectors, route --opt rst2)
    and 0 in every other (the SR pulse); with "__pin" markers (route --opt pindir) 1 up to the
    first of them, and so with a "__rst_hold" marker (route --opt brtog)."""
    vecs = base_vectors(ff, sels)
    at, hold = 0, False
    for t in getattr(ff, "io_tiles", ()):
        s = sels.get(t, {})
        hold = hold or bool(s.get("__rst_hold"))
        at = s.get("__rst_at", at) if "__rst" in s else at
        for p, bits in s.get("__ini", {}).items():
            j = ff.border_in.index(f"PAD/{ff.out_or_pad(t, p)}")
            for k, b in enumerate(bits):
                vecs[k] = vecs[k] | (1 << j) if b else vecs[k] & ~(1 << j)
    j = reset_pad(ff, sels)
    if j is not None:
        ats = set(at) if isinstance(at, list) else {at}
        if hold:
            ats |= set(range(min(ats)))
        dirs = fabric.pin_dirs(ff, sels)
        if dirs is not None:   # "__pin": the reset pad also releases the driving pads, so it is high
            ats |= set(range(min(ats)))   # from the first vector
            drv = sum(1 << i for i, v in enumerate(dirs.values()) if v == "o")
            fall = next(k for k in range(len(vecs) + 1) if k not in ats)
            # then the tester lets their pins go (0) for good: at a second pulse the pads may release a clock
            # late (the reset pad's input flop, --opt wioreg=1) and would drive against it
            vecs = [v if k < fall else v & ~drv for k, v in enumerate(vecs)]
        vecs = [v | (1 << j) if k in ats else v & ~(1 << j) for k, v in enumerate(vecs)]
    return vecs


def lut_bits(luts: dict) -> dict:
    """config_setup LUTs -> tile -> LUT -> config bits (as fabric.stim_clocked)."""
    return {t: {x: sc.cell.make_bits(tt, ff=f, i0_from_ci=i0, reset_value=rv) for x, (tt, i0, f, rv) in c.items()}
            for t, c in luts.items()}


_CODE_HASH = None


def _code_hash() -> str:
    """Hash of the code a stimulus depends on (model, BEL plugins, this file)."""
    global _CODE_HASH
    if _CODE_HASH is None:
        pkg = Path(__file__).resolve().parent.parent
        h = hashlib.sha1()
        for f in sorted([*(pkg / "model").glob("*.py"), *(pkg / "bels").glob("*.py"), Path(__file__).resolve()]):
            h.update(f.read_bytes())
        from fabtest.paths import RTL
        for f in sorted(RTL.rglob("*")):   # the repo's tile copies (the demo default model)
            if f.is_file():
                st = f.stat()
                h.update(f"{f}:{st.st_size}:{st.st_mtime_ns}".encode())
        _CODE_HASH = h.hexdigest()
    return _CODE_HASH


_CODE_KEY = None


def code_key() -> str:
    """Content hash of the same code as _code_hash (model, BEL plugins, this file, rtl/), by
    path relative to the package / rtl/ and content only: a fault simulation's sample.json
    keeps it ("stim"), so another checkout or a touched file of the same code is not stale."""
    global _CODE_KEY
    if _CODE_KEY is None:
        from fabtest.paths import RTL
        pkg = Path(__file__).resolve().parent.parent
        h = hashlib.sha1()
        for f in sorted([*(pkg / "model").glob("*.py"), *(pkg / "bels").glob("*.py"), Path(__file__).resolve()]):
            h.update(f"{f.relative_to(pkg)}:".encode() + f.read_bytes())
        for f in sorted(RTL.rglob("*")):
            if f.is_file():
                h.update(f"rtl/{f.relative_to(RTL)}:".encode() + f.read_bytes())
        _CODE_KEY = h.hexdigest()
    return _CODE_KEY


def _fabric_key(ff) -> str:
    """What the model of ff is built from: the spec (or the demo default), its options."""
    spec = getattr(ff, "spec", None)
    if spec is None and getattr(ff, "type_dir", None) is not None:
        src = json.dumps(sorted((k, str(v)) for k, v in ff.type_dir.items()))
    else:
        src = json.dumps(spec.d, sort_keys=True) if spec is not None else "array"
    return hashlib.sha1(f"{type(ff).__name__}:{ff.name}:{ff.n_rand}:{getattr(ff, 'bram', None)}:{src}".encode()).hexdigest()


class Program:
    """How a config's vectors are clocked and which faults they are graded for.

    clocking "step": one clock per vector, every output read (the stuck-at program). "free": the
    same, and the clock runs at speed throughout. "burst": the inputs are held for a burst of clocks
    at speed, then the clock stops, the outputs are read and the next vector is set; the bursts take
    the lengths of `burst` in turn. Two lengths, because with the inputs held for B clocks a chain
    of flops changes at only one clock of the burst per stage, and what changes at the last one is
    not tested. faults: "stuck" or "transition" (a net's rise, polarity 0, or fall, 1, one clock late)."""

    def __init__(self, faults: str = "stuck", clocking: str = "step", burst: tuple = ()):
        if faults not in ("stuck", "transition") or clocking not in ("step", "free", "burst"):
            raise SystemExit(f"fabtest: fault model {faults!r}, clocking {clocking!r}: stuck or transition; free or burst")
        if clocking == "burst" and (not burst or min(burst) < 1 or max(burst) < 2):
            raise SystemExit("fabtest: burst lengths: at least one of 2 clocks or more, e.g. 2,3")
        if (faults == "transition") != (clocking != "step") and not (faults == "stuck" and clocking == "burst"):
            raise SystemExit(f"fabtest: {faults} faults are not graded with clocking {clocking!r}")
        self.faults, self.clocking = faults, clocking
        self.burst = tuple(burst) if clocking == "burst" else ()

    @property
    def dir(self) -> str:
        """Where a run keeps the fault simulation."""
        if self.clocking == "step":
            return "faultsim"
        name = "-".join([self.clocking, *map(str, self.burst)])
        return f"transition/{name}" + ("-stuck" if self.faults == "stuck" else "")

    def meta(self) -> dict:
        """The entry in sample.json (none for the stuck-at program: as before)."""
        if self.clocking == "step":
            return {}
        return {"program": {"faults": self.faults, "clocking": self.clocking, "burst": list(self.burst)}}

    def clocks(self, n: int) -> list[int]:
        """The clocks of each of n vectors."""
        return [self.burst[k % len(self.burst)] for k in range(n)] if self.burst else [1] * n


STEP = Program()


def _clocked(st, clocks: list[int], prog: Program):
    """st, made of every vector repeated for its clocks, as the program: the outputs read after a
    vector's last clock only, and the clock edges for the kernel (fsim.c: 1 slow window, 2 at speed)."""
    exp, sample, expected = iter(st.expected), st.sample.copy(), []
    edge = np.zeros(len(sample), dtype=np.uint8)
    r = st.n_load
    for n in clocks:
        for i in range(n):
            last = i == n - 1
            if sample[r + 2]:
                e = next(exp)
                if last:
                    expected.append(e)
                else:
                    sample[r + 2] = 0
            edge[r + 1] = 2 if prog.clocking == "free" or not last else 1
            r += 3
    if r != len(sample):
        raise RuntimeError(f"{st.name}: {r} rows for the program, {len(sample)} in the stimulus")
    st.sample, st.expected = sample, expected
    st.edge = edge if prog.faults == "transition" else None
    return st


def _stim_cache(ff, data: dict, c: int, prog: Program = STEP) -> Path | None:
    if os.environ.get("FABTEST_STIM_CACHE", "1") == "0":
        return None
    from fabtest.paths import BUILD
    how = f"{prog.dir}:" if prog.meta() else ""
    key = hashlib.sha1(f"{_code_hash()}:{_fabric_key(ff)}:{c}:{how}".encode()
                       + json.dumps(data["configs"][c], sort_keys=True).encode()).hexdigest()
    return BUILD / "cache" / "stims" / f"{key}.pkl"


def build_stim(ff, data: dict, c: int, prog: Program = STEP):
    """fastsim.Stim of config c under prog (cached in build/cache/stims: keyed by the code, the fabric
    model and the config; FABTEST_STIM_CACHE=0: always built)."""
    cache = _stim_cache(ff, data, c, prog)
    if cache is not None and cache.exists():
        try:
            with cache.open("rb") as fh:
                return pickle.load(fh)
        except Exception:   # unreadable (another numpy, a half-written file): built again
            pass
    sels, order, luts = config_setup(ff, data, c)
    vecs = config_vectors(ff, data, c, sels)
    clocks = prog.clocks(len(vecs))
    st = fabric.stim_clocked(ff, f"FF{c:02d}", sels, order, None, [v for v, n in zip(vecs, clocks) for _ in range(n)],
                             luts, partial=True)
    if prog.clocking != "step":
        st = _clocked(st, clocks, prog)
    if cache is not None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(f".tmp{os.getpid()}")
        with tmp.open("wb") as fh:
            pickle.dump(st, fh, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(cache)
    return st


_STIM_JOB = None


def _stim_one(c: int):
    ff, data, prog = _STIM_JOB
    return build_stim(ff, data, c, prog)


def build_stims_at(ff, data: dict, cs: list[int], jobs: int = 1, prog: Program = STEP) -> list:
    """[build_stim(ff, data, c) for c in cs], in order. jobs > 1: the stimuli not in the cache
    are built in forked workers (main process only; each writes the cache file, the result is
    the same as built here)."""
    import multiprocessing as mp
    miss = [c for c in cs if (p := _stim_cache(ff, data, c, prog)) is None or not p.exists()]
    if jobs <= 1 or len(miss) <= 1 or mp.parent_process() is not None:
        return [build_stim(ff, data, c, prog) for c in cs]
    global _STIM_JOB
    _STIM_JOB = (ff, data, prog)
    try:
        with mp.get_context("fork").Pool(min(jobs, len(miss))) as pool:
            built = dict(zip(miss, pool.map(_stim_one, miss, chunksize=1)))
    finally:
        _STIM_JOB = None
    return [built[c] if c in built else build_stim(ff, data, c, prog) for c in cs]


def build_stims(ff, cfg_path: Path, only: list[int] | None = None, quiet: bool = False,
                jobs: int = 1, prog: Program = STEP) -> list:
    """Clocked chain stimuli of a config set; only: these config indices; jobs: see build_stims_at."""
    data = json.loads(Path(cfg_path).read_text())
    cs = [c for c in range(len(data["configs"])) if only is None or c in only]
    stims = build_stims_at(ff, data, cs, jobs, prog)
    if not quiet:
        for c, st in zip(cs, stims):
            print(f"  FF{c:02d}: {int(st.sample.sum())} samples", flush=True)
    return stims
