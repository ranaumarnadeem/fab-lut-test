"""Pad directions (route --opt pindir=1): configs that test the fabric through shared pins.

Without the option every pad input is driven and every pad output, output enable and pad config
bit is read at the same time (a register block next to the fabric does that). A tester at the
chip's pins has one wire per pad. In a pindir config:

  - the reset pad is high from the first vector to the reset pulse (stimuli.config_vectors) and
    is routed to the T input of the driving pads (T = 1 releases a pad): every pad is an input
    while the memories get their start values, then the driving pads drive the pin;
  - the driving pads are every second pad, the other half in the next config, never the reset
    pad; the other pads have T = VCC and stay inputs;
  - only the pins of the driving pads are observed; chains end there, no test signal and
    (where enough inputs are left) no memory pin comes from them;
  - the T tree enters each pad's T mux through a leg rotated by the config.

The marker "__pin" on each I/O tile, one letter per pad ("o" drives, "i" input), tells
the model (fabric.Array.ops): an "o" pad's fabric-side input A_O / B_O is the pin, the pad's own
output while it drives and the tester's value while T = 1, so a path from a pad back to
itself is a loop like any other. Fault simulation needs the same wires in the netlist
(sim/pins.py).
"""
from __future__ import annotations

MIN_INPUTS = 6   # fewer input pads than this: the memory pins may take a driving pad too (init values only)


def _fr():
    from fabtest.patterns.config import fab_router as fr
    return fr


def on() -> bool:
    return bool(int(_fr().opt("pindir")))


def drivers(arr, bias: int) -> list[int]:
    """Indices in arr.border_in of the pads that drive in config `bias`: every second one, the other
    half in the next config; the turn slips every fourth config, so that the halves meet every
    kind of config (EN, carry, ..: every P-th)."""
    fr = _fr()
    r = fr.sr_pad(arr, bias)
    if r is None:
        raise SystemExit("fabtest route: --opt pindir=1 needs the reset pulse (--sr-pulse or --mem-init, no combpad)")
    turn = bias + bias // 4
    return [j for j, n in enumerate(arr.border_in) if (j + turn) % 2 == 0 and n != r]


def _pad(arr, j: int) -> tuple:
    t, p = arr.pad_at[j]
    return t, p.removesuffix("_O_top")


def outs(g, bias: int) -> list | None:
    """The nets config `bias` observes: the driving pads' outputs; None without the option."""
    if not on():
        return None
    return [g.arr.canon(t, f"{p}_I_top") for t, p in (_pad(g.arr, j) for j in drivers(g.arr, bias))]


def end_pads(cfg, y: int, names) -> list:
    """The pad outputs a chain of row y may end at, nearest first, at most as many as the
    row has (I and T of each pad): with pindir only
    the driving pads', and of the row's own one if it has one."""
    fr = _fr()
    arr = cfg.g.arr
    pads = fr.pads_near(arr, y, names)
    d = cfg.__dict__.get("pin_out")
    if d is None:
        return pads[:2 * len(arr.pads(arr.io_tiles[0]))]
    pads = [n for n in pads if n in d]
    return pads[:1]


def setup(cfg, bias: int) -> None:
    """Backbone, before any route: which pads drive, and the T muxes. cfg.pin_out: the driving pads'
    outputs; cfg.pin_drv: their names in arr.border_in; cfg.pin_avoid: the nets no memory pin takes."""
    for k in ("pin_out", "pin_drv", "pin_avoid", "pin_mark"):
        cfg.__dict__.pop(k, None)
    if not on():
        return
    fr = _fr()
    g, arr = cfg.g, cfg.g.arr
    drv = set(drivers(arr, bias))
    cap, g.max_pop = g.max_pop, fr.BRAM_MAX_POP
    miss = 0
    for j in range(len(arr.border_in)):
        t, p = _pad(arr, j)
        i = (t, next(o for o, m in arr.MT(t).items() if m.net == f"{p}_T"))
        if j not in drv:
            cfg.assign(i, fr.const_code(i, "VCC"))
            continue
        legs = [k for k in range(fr.MM(i).fan_in) if g.src(i, k) is not None and not g.forbidden(i, k)]
        for k in fr._rot(legs, bias // 2 + j):
            before = cfg.sel.mark()
            if fr.route_to(cfg, cfg.sr_pad, {g.src(i, k)}, True) and cfg.assign(i, k):
                break
            fr._undo(cfg, before)
        else:   # not reached: an input in this config
            cfg.assign(i, fr.const_code(i, "VCC"))
            drv.discard(j)
            miss += 1
    g.max_pop = cap
    pads = [_pad(arr, j) for j in sorted(drv)]
    cfg.pin_out = {arr.canon(t, f"{p}_I_top") for t, p in pads}
    cfg.pin_drv = {arr.border_in[j] for j in drv}
    few = len(arr.border_in) - 1 - len(drv) < MIN_INPUTS
    cfg.pin_avoid = set() if few else cfg.pin_drv | {arr.canon(t, f"{p}_O") for t, p in pads}
    cfg.pin_mark = {t: "".join("o" if (t, p) in pads else "i" for p in arr.pads(t)) for t in arr.io_tiles}
    cfg.pin_miss = miss


def mark(cfg, sels: dict) -> None:
    """fill: the "__pin" markers."""
    for t, m in getattr(cfg, "pin_mark", {}).items():
        sels[t]["__pin"] = m
