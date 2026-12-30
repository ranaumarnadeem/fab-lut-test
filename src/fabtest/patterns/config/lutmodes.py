"""LUT4AB BEL features the plain router configs never use (track T2), all opt-in (--opt):

  comb=K      every K-th chain LUT combinational (ff bit 0; marker "__comb": tile -> letters),
              K = 1: every LUT of every config. The chains are routed as before (the router
              graph treats every LUT as combinational already): the configs stay the same,
              only the LUT modes change, so it is a zero-churn design.
  combcfg=P   every P-th config fully combinational (every chain LUT "__comb"), routes as before.
  combpad=1   with combcfg: those configs take no reset pad (sr_pad None, no SR tree): the pad
              is a stimulus pad again; the BlockRAM init values are kept (mem-init without a
              reset pad) and the BlockRAM output register is on (C5 = 1). Re-routes.
  srmix=P     every P-th config: the last srk LUTs of every chain back to SR = GND (sr_mix).
              srmixoff=K: those configs K earlier in each period (as enoff).
  en=P        every P-th config: an EN tree. A combinational helper LUT ORs the reset pad and
              enk (default 2) other pads (its unused inputs from a constant 0); its output is
              routed (wires only) to J_EN_END0 of every LUT4AB tile it reaches and the tile's
              eight L*_EN muxes select it (code 1): EN = 1 at the reset pulse, 0 in about
              1 / 2^enk of the later vectors (the flops hold). No pad consumed.
              enoff=K: the EN configs K earlier in each period (off the carry configs).
              enfix=1: the EN tree routes with the BlockRAM far-route cap (BRAM_MAX_POP)
              instead of the route cap (on F4 the route cap leaves 4-6 of 15 tiles unreached).
              enrot=1: the tree enters each tile through a J_EN_BEG0 leg rotated by the EN
              config and the tile (the 8:1 mux's legs are otherwise those of the nearest route,
              so most legs are never selected with EN routed); a leg it cannot reach falls back
              to the nearest route.
              enpads=N: the helper takes 1 to enk other pads from the first N of the rotation,
              skipping a pad it cannot reach (default: exactly the first enk, and one pad it
              cannot reach drops the EN tree of the config: on the demo 1 of the 6 EN configs
              in 24 gets its tree; near the west edge the pins' routes leave few pads a way to
              the helper LUTs). With enpads a config whose helper fails logs en_tiles 0.

  carry=P     every P-th config is routed on the carry graph (fab_router.Graph(carry=True); the
              other configs keep the plain graph, so they do not churn) with carry-mode LUTs
              ("__ci": I0 from Ci): every carryk-th (default 2) LUT along each carry column
              (rotated by the config), the column's bottom LUT excepted. X stopper: that bottom
              LUT, whose Ci is undriven, gets a constant 0 on I1 and I2 (Co = maj(X, 0, 0) = 0),
              so the column's carry chain is X-free; it stays a chain LUT (I1 = I2 = 0 cancel
              nothing in the XOR), its link lands on I0 / I3. A column whose stopper cannot be
              routed keeps only the LUTs CI_MIN_DEPTH stages up (as pack). carrydrv=0: the
              previous LUT's I1 / I2 of a carry LUT are not driven from pads (default: driven,
              fab_router.drive_input, after the chains). Routes on the carry graph never enter
              a cut net (as --opt cutfix=1, which then need not be given for the others).
              carrytop=1: no depth cap along a column (default: a LUT more than 98 stages
              up never gets carry mode; on the demo that drops 13 of 112 LUTs per column).
              carrysv=1: the stopper constant alternates over the carry configs (0 in the
              1st, 3rd, ..; 1 in the 2nd, 4th, ..: Co = maj(X, 1, 1) = 1), so the bottom
              LUT's Co is tested for stuck-at-0 too (a 1 is a LUT with its inputs from a 0).
              carrylate=1: the stoppers, carry LUTs and cuts after the RegFile / BlockRAM
              routes (after_pins) instead of before them; a stopper is not put on a helper LUT.
              carrylate=2 (auto): early as carrylate=0; a carry config whose RegFile / BlockRAM
              section then has failed routes is built again late and the build with fewer
              such fails is kept (ties: early). F1 (no pin fails) stays carrylate=0, F4 late.

  m8=P        every P-th config: MUX8LUT wide modes ("__m8" = c0 + 2 c1 per LUT4AB tile, 1..3
              rotated by config and tile), chosen in fill after routing: a tile whose mode
              would close a combinational loop (exact check on the config's dependencies) keeps
              mode 0. The router graph keeps the mode-0 edges; the grade is exact.
              m8off=K: the m8 configs K earlier in each period (as enoff).

  passreg=P   every P-th config: the RAM_IO pass registers on ("__bel" per tile: bit b = tile
              config bit b, set in fill after routing; bels/std.Pass4.reg_pins). passkind=1
              the InPass bits (BlockRAM read data one clock later), 2 the OutPass bits (every
              BlockRAM pin one clock later), 3 both (default). passoff=K: those configs K
              earlier in each period (as enoff). Routes unchanged; the router's two-valued grade
              ignores the registers (as the BlockRAM timing), fabric.seq_expected models them.
  wioreg=1    every config: the W_IO registered pad inputs A_Q / B_Q may be selected (by default
              unknown, never selected). Each is a UserCLK flop of its pad, X until the first edge
              (op r, "__wq" on each W_IO tile; fab_router.Graph, fabric.Array.ops): the router
              and its grade read it as the pad, fabric.seq_expected one edge later. wioreg=N:
              the direct input A_O / B_O costs N - 1 more in a route, so paths start at the flop
              where that is not much longer (at-speed bursts: only the flop launches a new value).
              From N = 2 on, routes of wires only from a pad (reset, EN and pindir trees) start at
              its flop.

  dspmode=P   every P-th config: the DSP MULADD modes ("__bel" on each DSP tile with a MULADD,
              its ConfigBits[5:0] = dspbits, default 48: signExtension + ACCout; 1, 2, 4 the
              A / B / C registers, 8 ACC, 16 signExtension, 32 ACCout; with ACC the accumulator
              is defined only after a clr = 1 edge). dspoff=K: those configs K earlier in each period.
              A MULADD whose clr depends on some MULADD Q (through the config, LUT flops
              included) drops ACC / ACCout (the X would loop); dspclrloop=1 keeps them.
              Routes unchanged; the grade keeps mode 0, fabric.seq_expected models the modes.
  dspclr=1    with dspmode, after the chains: each MULADD's clr from a border pad (wires only,
              pinned) through one leg of its clr mux, the leg turning every second dspmode
              config, so clr is defined, toggles and depends on no MULADD Q; of each two configs
              on a leg the second drops ACC (ACCout kept: the accumulator is the registered sum
              and clr stuck at 0 no longer leaves it X). dspclrtry=N legs tried per MULADD (4).
  dsppass=1   the routing graph gets an edge from each MULADD C bit to its Q bit (Q = A * B + C:
              a C bit flips its Q bit), in every config but the dspmode ones (registered); the
              router then observes through the MULADD and drives its Q outputs. dsppass=2 also
              "__mbit": Q bit k depends on input bits 0..k only (op Mb), so a leg from a Q bit to
              a higher C bit of the same MULADD is no loop.
  dspxfix=1 with dspmode, after the config is complete: a MULADD with ACC / ACCout whose output
              is still X at the end drops ACC / ACCout, and a second SR pulse ("__rst_at" list)
              follows the last vector with an X MULADD output (dsp_xfix). The DSP registers
              take no reset, so a pulse before they settle leaves the LUT flops X for good.
  dspxdrop=1  with xpulse: each dspmode config is built again with the MULADDs whose output is
              still X 8 vectors after the pulse without state (A / B / C registers, ACC,
              ACCout), repeated for the MULADDs then X (dsp_xdrop), and if that is not enough
              with every MULADD X after the pulse without state; the first of the two that
              leaves at least a quarter fewer X border outputs is kept. The registers take no
              reset, and a loop through the LUT flops keeps their power-up X to the end of the
              config (on the demo 50 to 90 % of the pad outputs X in some dspmode configs).
  xpulse=1    dspmode and passreg configs (the RAM_IO pass flops take no reset either): the second
              SR pulse with the fewest X border outputs over the config's own sequence, of none,
              first pulse + 1..3 and the dspxfix pulse (reg_xpulse). Replaces dspxfix.

What the fault simulation applies is in the config's sels ("__comb"; the EN tree is plain
mux selects and a "__lut" table); nothing here is read at simulation time.
"""
from __future__ import annotations

from fabtest.model import sm_configs as sc


def _opt(key, default=0):
    from fabtest.patterns.config import fab_router as fr
    return fr.opt(key, default)


def all_comb(bias: int) -> bool:
    """Config `bias` fully combinational (combcfg=P: every P-th config, the last of each P)."""
    p = int(_opt("combcfg"))
    return p > 0 and bias % p == p - 1


def free_pad(bias: int) -> bool:
    """Config `bias` takes no reset pad (combpad with an all-comb config)."""
    return bool(_opt("combpad")) and all_comb(bias)


def comb_luts(cfg, bias: int) -> dict:
    """tile -> letters of the LUTs made combinational in config `bias` (comb / combcfg); the
    constant and helper LUTs ("__lut") are combinational anyway and not listed. Chain position
    as the backbone's chain order: per row east to west, within a tile LA..LH rotated by bias."""
    k = int(_opt("comb"))
    allc = all_comb(bias)
    if k <= 0 and not allc:
        return {}
    arr = cfg.g.arr
    out: dict = {}
    for y in sorted({t[1] for t in arr.lut_tiles}):
        row = sorted((t for t in arr.lut_tiles if t[1] == y), key=lambda t: -t[0])
        p = 0
        for t in row:
            for j in range(8):
                x = sc.LUTS[(j + bias) % 8]
                if x in cfg.lut_const.get(t, {}):
                    continue
                if allc or (p + bias) % k == 0:
                    out.setdefault(t, set()).add(x)
                p += 1
    return out


def after_chains(cfg, bias: int) -> dict:
    """Backbone hook after the chains and the SR tree: the LUT modes of the config (cfg.lut_comb,
    written by fill as "__comb") and the EN tree. Returns report entries."""
    rep = {}
    cfg.lut_comb = comb_luts(cfg, bias)
    if cfg.lut_comb:
        rep["comb_luts"] = sum(len(v) for v in cfg.lut_comb.values())
    if getattr(cfg, "en_src", None) is not None:
        rep["en_tiles"], rep["en_fails"] = en_tree(cfg)
    elif getattr(cfg, "en_failed", False) and int(_opt("enpads")):   # a helper that failed, logged
        rep["en_tiles"], rep["en_fails"] = 0, len(cfg.g.arr.lut_tiles)
    if int(_opt("dspclr")) and dsp_config(bias):
        rep["dsp_clr"] = dsp_clr(cfg, bias)
    p = int(_opt("srmix"))
    if p > 0 and bias % p == (p - 1 - int(_opt("srmixoff"))) % p and getattr(cfg, "sr_tiles", None):
        rep["sr_gnd"] = sr_mix(cfg, bias)
    if getattr(cfg, "t2_carry", None) is not None:
        rep.update(cfg.t2_carry)
        if int(_opt("carrydrv", 1)):
            rep["carry_drv"] = carry_drive(cfg)
    return rep


def after_pins(cfg, bias: int, fails: int = 0) -> None:
    """Backbone hook after the RegFile / BlockRAM pins (before the chains): the X stopper's
    routes pinned, the EN helper LUT; with carrylate the carry setup first. fails: the
    RegFile / BlockRAM section's failed routes (carrylate=2)."""
    cfg.t2_pinfails = fails
    if _late():
        cfg.t2_pin = set()
        carry_setup(cfg, bias, late=True)
    cfg.pinned = set(getattr(cfg, "pinned", ())) | getattr(cfg, "t2_pin", set())
    en_helper(cfg, bias)


# ---------------------------------------------------------------- carry

def carry_config(bias: int) -> bool:
    p = int(_opt("carry"))
    return p > 0 and bias % p == p - 1


_AUTO_LATE = [False]   # carrylate=2: set while carry_auto builds a config again late


def _late() -> bool:
    """Carry setup after the RegFile / BlockRAM routes (carrylate=1, or carrylate=2 in the
    second build of carry_auto)."""
    c = int(_opt("carrylate"))
    return c == 1 or (c == 2 and _AUTO_LATE[0])


def keep_state(src, dst) -> None:
    """carry_auto: a config seeded again gets the per-config route costs build_config set on
    src before the seed (observe.py: --opt jitter _jit, --opt novel _cc). A NativeCfg's C++
    router (shared by the graph) keeps them anyway; they are set on it again. Without those
    options nothing is set."""
    for key, setter in (("_jit", "set_jitter"), ("_cc", "set_codecost")):
        v = src.__dict__.get(key)
        if v is None:
            continue
        dst.__dict__[key] = v
        r = dst.__dict__.get("_r")
        if r is not None:
            getattr(r, setter)(v)


def carry_auto(cfg, rep, seed, bias: int):
    """build_config hook after the seed (backbone): carrylate=2 in a carry config on the T2
    carry graph whose RegFile / BlockRAM section failed some routes: the config is seeded
    again with the carry setup late, and the seed with fewer such fails is kept (ties:
    the early one). Returns (cfg, rep)."""
    if int(_opt("carrylate")) != 2 or not getattr(cfg.g, "t2_carry", False) \
            or not getattr(cfg, "t2_pinfails", 0) or not isinstance(rep, dict):
        return cfg, rep
    from fabtest.patterns.config import fab_router as fr
    new = fr.make_cfg(cfg.g, bias)
    new.bias, new._open_work = cfg.bias, cfg._open_work
    keep_state(cfg, new)
    _AUTO_LATE[0] = True
    try:
        rep2 = seed(new, bias)
    finally:
        _AUTO_LATE[0] = False
    if new.t2_pinfails < cfg.t2_pinfails:
        rep2 = {**rep2, "carry_late": 1, "pinfails_early": cfg.t2_pinfails}
        return new, rep2
    # early kept: seeded once more, since a NativeCfg shares its graph's C++ router state
    old = fr.make_cfg(cfg.g, bias)
    old.bias, old._open_work = cfg.bias, cfg._open_work
    keep_state(cfg, old)
    rep = seed(old, bias)
    return old, {**rep, "pinfails_late": new.t2_pinfails}


def graph_for(g, bias: int):
    """The routing graph of config `bias`: the carry graph in carry configs (built once per
    plain graph); with dsppass the graph without the MULADD edges in the dspmode configs (the
    registered modes have no C -> Q path; built once, with op-level MULADD loop edges); else g
    itself."""
    if getattr(g, "dsppass", False) and dsp_config(bias):
        gn = g.__dict__.get("_dsp_nopass")
        if gn is None:
            from fabtest.patterns.config import fab_router as fr
            gn = g._dsp_nopass = fr.Graph(g.arr, **g.kinds, dsppass=False)
            gn.t2_carry = getattr(g, "t2_carry", False)
            if g.__dict__.get("loop") is not None:
                from fabtest.patterns.config import observe
                observe.loop_edges(gn, bitwise=False)
        return gn
    if not carry_config(bias) or getattr(g, "ci_nodes", None):
        return g
    gc = g.__dict__.get("_t2_carry_graph")
    if gc is None:
        from fabtest.patterns.config import fab_router as fr
        gc = g._t2_carry_graph = fr.Graph(g.arr, carry=True)
        gc.t2_carry = True
    return gc


def _cap() -> int:
    """Depth cap of _depths: 99 (a LUT more than 98 stages up never gets carry mode), or
    none with carrytop=1 (the top LUTs of a long column, e.g. rows Y1 / Y2 of the demo's
    112-LUT columns, get carry mode too)."""
    return 10 ** 9 if int(_opt("carrytop")) else 99


def _depths(g) -> tuple[dict, dict]:
    """Per LUT its stage along the carry column (0: the bottom LUT, Ci not from a Co) and
    the column's bottom LUT (a loop: depth _cap())."""
    cap = _cap()
    depth, root = {}, {}
    for k0 in list(g.ci_prev) + [k for k in g.ci_nodes if k not in g.ci_prev]:
        path, k = [], k0
        while k not in depth and k in g.ci_prev and k not in path:
            path.append(k)
            k = g.ci_prev[k]
        if k not in depth:
            depth[k], root[k] = (0, k) if k not in g.ci_prev else (cap, k)
        d, r = depth[k], root[k]
        for p in reversed(path):
            d = min(d + 1, cap)
            depth[p], root[p] = d, r
    return depth, root


def carry_setup(cfg, bias: int, late: bool = False) -> None:
    """Backbone hook after the EN / SR defaults: in a carry config on the T2 carry graph (no
    carry LUTs given), the X stoppers, then the carry-mode LUTs and the graph cuts as the
    backbone sets them for ci (I0a cut for a carry LUT, I0b for every other). carrylate=1:
    called from after_pins instead (late=True), after the RegFile / BlockRAM routes, so the
    stoppers' constants and the cuts do not take their wires (F4: a BlockRAM data bit missed
    in every carry config, its read data X in the chains)."""
    from fabtest.patterns.config import fab_router as fr
    g = cfg.g
    if _late() != late:
        return
    if not getattr(g, "t2_carry", False) or any(cfg.lut_ci.values()):
        return
    arr = g.arr
    depth, root = _depths(g)
    kk = max(1, int(_opt("carryk", 2)))
    rot = bias // max(1, int(_opt("carry")))
    want = {k for k, d in depth.items() if 0 < d < _cap() and (d + rot) % kk == 0}
    before = cfg.sel.mark()
    stopped, failed = set(), set()
    sv = rot % 2 if int(_opt("carrysv")) else 0   # carrysv=1: stopper value 0 / 1 alternating
    for r in sorted({root[k] for k in want}):
        t, x = r
        if late and x in cfg.lut_const.get(t, {}):   # a RegFile / BlockRAM helper LUT: no stopper
            failed.add(r)
        elif fr.route_const(cfg, sv, [arr.canon(t, f"L{x}_I{j}") for j in (1, 2)], t, bias):
            stopped.add(r)
        else:
            failed.add(r)
    ci = {k for k in want if (root[k] in stopped or depth[k] >= fr.CI_MIN_DEPTH)
          and k[1] not in cfg.lut_const.get(k[0], {})}
    cfg.t2_pin = cfg.sel.since(before)
    cuts = set()
    for k, (a, b) in g.ci_nodes.items():
        cuts.add(a if k in ci else b)
        if k in ci:
            cfg.lut_ci.setdefault(k[0], set()).add(k[1])
    cuts |= fr._const_nets(cfg)   # the stoppers' constant LUTs
    cfg.set_cut(cuts)
    cfg.__dict__["_lutcut"] = {n for k, ab in g.ci_nodes.items() for n in ab if n in cuts}
    cfg.t2_carry = {"carry_luts": len(ci), "stoppers": len(stopped), "stopper_fails": len(failed)}


def carry_drive(cfg) -> int:
    """After the chains: I1 / I2 of the LUT before each carry-mode LUT driven by a pad-driven
    signal (fab_router.drive_input), so its Co varies. Returns the inputs driven."""
    from fabtest.patterns.config import fab_router as fr
    g, arr = cfg.g, cfg.g.arr
    n = 0
    for t, xs in sorted(cfg.lut_ci.items()):
        for x in sorted(xs):
            p = g.ci_prev.get((t, x))
            if p is None:
                continue
            for j in (1, 2):
                n += bool(fr.drive_input(cfg, arr.canon(p[0], f"L{p[1]}_I{j}")))
    return n


# ---------------------------------------------------------------- EN tree

OR_TT = 0xFFFE   # 4-input OR


def en_config(bias: int) -> bool:
    """EN config: the last of every en configs, enoff earlier (enoff: off the carry configs)."""
    p = int(_opt("en"))
    return p > 0 and bias % p == (p - 1 - int(_opt("enoff"))) % p


def en_helper(cfg, bias: int) -> bool:
    """EN source of an en config (before the chains, so its LUT leaves them): a helper LUT
    with table OR over the reset pad and enk other border inputs (wires only), its other
    inputs from a constant 0 (an X input gives X in the model's LUT and the gates). Sets
    cfg.en_src (the LUT output net); False when no helper LUT could be wired."""
    from fabtest.patterns.config import fab_router as fr
    cfg.en_src = None
    cfg.en_failed = False
    if not en_config(bias) or getattr(cfg, "sr_pad", None) is None:
        return False
    arr = cfg.g.arr
    nk = max(1, min(3, int(_opt("enk", 2))))
    others = fr._rot(fr.stim_pads(cfg), bias)
    ntry = max(nk, int(_opt("enpads")))   # enpads=N: the nk others from the first N, skipping
    srcs = [cfg.sr_pad] + others[:ntry]   # the pads no route reaches
    from fabtest.model import wio_model as wm
    py = arr.io_tiles[arr.border_in.index(cfg.sr_pad) // len(wm.PADS_IN)][1]
    before0 = cfg.sel.mark()
    # helper tiles: the westmost LUT4AB tiles near the reset pad's row (the pads are west)
    cand = sorted(arr.lut_tiles, key=lambda t: (t[0], abs(t[1] - py), t[1]))[:3]
    # sources per helper LUT: the reset pad and nk others; with enpads a second pass takes a
    # LUT with fewer others (at least 1) when no LUT gets all nk
    for need in ([nk + 1, 2] if ntry > nk and nk > 1 else [nk + 1]):
        for t, x in fr._free_luts(cfg, fr._rot(cand, bias), bias):
            before = cfg.sel.mark()
            n_before = {v: len(cfg.consts[v]) for v in (0, 1)}
            pins = [arr.canon(t, f"L{x}_I{i}") for i in range(4)]
            ok = True
            used = []
            for j, s in enumerate(srcs):
                if len(used) == nk + 1:
                    break
                got = next((p for p in pins if p not in used and fr.route_to(cfg, s, {p}, True)), None)
                if got is None and (j == 0 or ntry == nk):   # the reset pad, or without enpads: no skip
                    ok = False
                    break
                if got is not None:
                    used.append(got)
            ok = ok and len(used) >= need
            rest = [p for p in pins if p not in used]
            if ok and rest and not fr.route_const(cfg, 0, rest, t, bias):
                ok = False
            if ok:
                cfg.lut_const.setdefault(t, {})[x] = {"tt": OR_TT}
                cfg.en_src = arr.canon(t, f"L{x}_O")
                cfg.en_lut = (t, x)
                cfg.pinned = set(getattr(cfg, "pinned", ())) | (cfg.sel.since(before0))
                return True
            fr._undo(cfg, before)
            fr._drop_consts(cfg, n_before)
    cfg.en_failed = True
    return False


def _en_leg(cfg, src: str, t) -> bool:
    """enrot: route src (wires only) to the source of the tile's J_EN_BEG0 leg rotated by the
    EN config and the tile, and select that leg. False (nothing kept) when the leg's source
    is a constant, forbidden or not reachable, or the mux is taken."""
    from fabtest.patterns.config import fab_router as fr
    g = cfg.g
    jm = (t, "J_EN_BEG0")
    if jm not in g.pos or jm in cfg.sel:
        return False
    n = len(fr.MM(jm).inputs)
    p = max(1, int(_opt("en")))
    k = (cfg.bias // p + 3 * t[0] + 5 * t[1]) % n
    s = g.src(jm, k)
    if s is None or g.forbidden(jm, k):
        return False
    before = cfg.sel.mark()
    if (s == src or fr.route_to(cfg, src, {s}, True)) and cfg.assign(jm, k):
        return True
    fr._undo(cfg, before)
    return False


def en_tree(cfg) -> tuple[int, int]:
    """Route cfg.en_src to J_EN_END0 of every LUT4AB tile (wires only, nearest first) and select
    it (code 1) on the tile's eight EN muxes; a tile it does not reach keeps EN = VCC. The
    tree and the helper's input routes are pinned. Returns (tiles reached, not reached)."""
    from fabtest.patterns.config import fab_router as fr
    arr, g = cfg.g.arr, cfg.g
    src = cfg.en_src
    t0 = cfg.en_lut[0]
    before0 = cfg.sel.mark()
    got = miss = 0
    cap = g.max_pop
    if int(_opt("enfix")):   # the far-route cap of the BlockRAM pins (as T4's srfix for the SR tree)
        g.max_pop = fr.BRAM_MAX_POP
    cfg.en_tiles = set()
    for t in sorted(arr.lut_tiles, key=lambda t: (abs(t[0] - t0[0]) + abs(t[1] - t0[1]), t[1], t[0])):
        ens = [(t, f"L{x}_EN") for x in sc.LUTS]
        tgt = g.src(ens[0], 1) if ens[0] in g.pos else None   # J_EN_END0 (code 0: VCC)
        if tgt is None:
            continue
        before = cfg.sel.mark()
        if not (int(_opt("enrot")) and _en_leg(cfg, src, t)) and not fr.route_to(cfg, src, {tgt}, True):
            miss += 1
            continue
        for i in ens:
            if i in cfg.sel:
                del cfg.sel[i]
        if all(cfg.assign(i, 1) for i in ens):
            cfg.en_tiles.add(t)
            got += 1
            continue
        for i in ens:
            if i in cfg.sel:
                del cfg.sel[i]
            cfg.assign(i, 0)
        fr._undo(cfg, before)
        miss += 1
    g.max_pop = cap
    cfg.pinned = set(getattr(cfg, "pinned", ())) | (cfg.sel.since(before0))
    return got, miss



# ---------------------------------------------------------------- MUX8LUT wide modes

def m8_modes(g, sels: dict, bias: int) -> int:
    """fill hook (before the loop check): MUX8LUT modes of an m8 config into sels ("__m8"),
    each tile's mode kept only when none of its outputs then depends on itself. Returns the
    tiles set."""
    p = int(_opt("m8"))
    if p <= 0 or bias % p != (p - 1 - int(_opt("m8off"))) % p:   # m8off: as enoff
        return 0
    arr = g.arr
    deps = arr.deps(sels)
    news = []
    for j, t in enumerate(sorted(arr.lut_tiles)):
        mode = 1 + (bias // p + j) % 3
        news.append((t, mode, {arr.canon(t, o): [arr.canon(t, q) for q in ins]
                               for o, ins in sc.mux8_deps(mode & 1, mode >> 1).items()}))
    # the dependency graph once (sim/graph.loop_graph: native when it builds); a tile's mode
    # replaces its outputs' dependencies, put back when one of them then depends on itself
    from fabtest.sim.graph import loop_graph
    names = set(deps)
    for v in deps.values():
        names.update(v)
    for _t, _m, new in news:
        names.update(new)
        for v in new.values():
            names.update(v)
    names = sorted(names)
    idx = {nm: i for i, nm in enumerate(names)}
    lg = loop_graph([[idx[q] for q in deps.get(nm, ())] for nm in names])
    n = 0
    for t, mode, new in news:
        old = {}
        for o, ins in new.items():
            i = idx[o]
            old[i] = lg.get_succ(i)
            lg.set_succ(i, [idx[q] for q in ins])
        if any(lg.reaches_self(idx[out]) for out in new if not out.split("/")[-1].startswith("M8_")):
            for i, s in old.items():
                lg.set_succ(i, s)
            continue
        sels[t]["__m8"] = mode
        n += 1
    return n


def pass_config(bias: int) -> bool:
    """Whether config bias has the RAM_IO pass registers on (--opt passreg / passoff, as enoff)."""
    p = int(_opt("passreg"))
    return p > 0 and bias % p == (p - 1 - int(_opt("passoff"))) % p


def pass_regs(g, sels: dict, bias: int) -> int:
    """fill hook: the RAM_IO pass register bits of a passreg config into sels ("__bel", ORed
    with a marker already there). Returns the tiles set."""
    if not pass_config(bias):
        return 0
    kind = int(_opt("passkind", 3))
    arr = g.arr
    if not hasattr(arr, "pass_bits"):
        return 0
    n = 0
    for t in arr.tiles:
        m = 0
        for b, k, _net in arr.pass_bits(t):
            if (kind & 1 and k == "in") or (kind & 2 and k == "out"):
                m |= 1 << b
        if m:
            s = sels.setdefault(t, {})
            s["__bel"] = s.get("__bel", 0) | m
            n += 1
    return n


def dsp_modes(g, sels: dict, bias: int) -> int:
    """fill hook: the MULADD mode bits of a dspmode config into sels ("__bel", ORed with a
    marker already there). Returns the tiles set."""
    if not dsp_config(bias):
        return 0
    p = int(_opt("dspmode"))
    bits = int(_opt("dspbits", 48))
    if not 0 < bits < 64:
        raise SystemExit(f"dspbits={bits}: MULADD ConfigBits[5:0], 1..63")
    if int(_opt("dspclr")) and (bias // p) % 2 and bits & 8:   # dspclr: every second, no ACC
        bits = (bits & ~8) | 32
    arr = g.arr
    if not hasattr(arr, "muladd_bits"):
        return 0
    qdep = None
    if bits & 40 and not int(_opt("dspclrloop")):   # ACC / ACCout: the accumulator needs a defined clr
        qdep = _clr_from_q(arr, sels)
    n = 0
    for t in arr.tiles:
        m = 0
        for lo, _hi, pins in arr.muladd_bits(t):
            b = bits & ~40 if qdep is not None and pins["clr"] in qdep else bits
            m |= b << lo
        if m:
            s = sels.setdefault(t, {})
            s["__bel"] = s.get("__bel", 0) | m
            n += 1
    return n


def dsp_mbit(g, sels: dict, bias: int) -> int:
    """fill hook, dsppass=2 (configs routed on the MULADD edges, not the dspmode ones): "__mbit"
    on every DSP tile with a MULADD, so that the model takes Q bit k from bits 0..k of the
    inputs (op Mb: loop checks and evaluation; the self-feedback legs, a Q bit to a higher C
    bit of the same MULADD, are no loop). Returns the tiles marked."""
    if int(_opt("dsppass")) < 2 or not getattr(g, "dsppass", False) or dsp_config(bias) \
            or not hasattr(g.arr, "muladd_bits"):
        return 0
    n = 0
    for t in g.arr.tiles:
        if g.arr.muladd_bits(t):
            sels[t]["__mbit"] = 1
            n += 1
    return n


def dsp_config(bias: int) -> bool:
    """A dspmode config (dspmode=P, dspoff=K)."""
    p = int(_opt("dspmode"))
    return p > 0 and bias % p == (p - 1 - int(_opt("dspoff"))) % p   # dspoff: as enoff


def dsp_clr(cfg, bias: int) -> int:
    """dspclr=1 (dspmode configs, after the chains): each MULADD's clr from a border pad through
    one leg of its clr mux, wires only, pinned. The leg turns every second dspmode config (from
    a per-MULADD offset), so two configs in a row use the same leg, the second without ACC
    (dsp_modes); a leg no pad reaches gives way to the next, up to dspclrtry legs. The reset pad
    is left out (clr = 1 only at the pulse, while the MULADD inputs are still X). Returns the
    MULADDs reached."""
    from fabtest.patterns.config import fab_router as fr
    arr, g = cfg.g.arr, cfg.g
    r0 = (bias // int(_opt("dspmode"))) // 2
    ntry = max(1, int(_opt("dspclrtry", 4)))
    npad = max(1, int(_opt("dspclrpads", 3)))
    pads = fr.stim_pads(cfg)
    before0 = cfg.sel.mark()
    got = 0
    cap = g.max_pop
    g.max_pop = fr.BRAM_MAX_POP   # the far-route cap of the BlockRAM pins (as enfix)
    for n, t in enumerate(t for t in arr.tiles if arr.muladd_bits(t)):
        i = (t, "clr")
        if i not in g.pos:
            continue
        ks = [k for k in range(len(fr.MM(i).inputs)) if g.src(i, k) is not None and not g.forbidden(i, k)]
        if not ks:
            continue
        start = (r0 + 5 * n) % len(ks)
        for j in range(min(ntry, len(ks))):
            k = ks[(start + j) % len(ks)]
            before = cfg.sel.mark()
            if not any(fr.route_to(cfg, pad, {g.src(i, k)}, True) for pad in fr._rot(pads, bias + n)[:npad]):
                continue
            old = cfg.sel[i] if i in cfg.sel else None
            if old is not None:
                del cfg.sel[i]
            if cfg.assign(i, k):
                got += 1
                break
            fr._undo(cfg, before)
            if old is not None:
                cfg.sel[i] = old
    g.max_pop = cap
    cfg.pinned = set(getattr(cfg, "pinned", ())) | (cfg.sel.since(before0))
    return got


def _clr_from_q(arr, sels: dict) -> set:
    """The MULADD clr nets of the config that depend on some MULADD Q (through the config's ops
    and the LUT flops): an accumulator mode there would feed its X back into clr and stay X."""
    from fabtest.model import fabric
    ops = arr.ops(sels)
    deps = {n: fabric._deps(op, a) for n, op, a in ops}
    for t in arr.lut_tiles:   # a LUT flop output depends on the LUT's inputs, EN and SR
        for x in sc.LUTS:
            o = arr.canon(t, f"L{x}_O")
            deps[o] = list(deps.get(o, ())) + [arr.canon(t, f"L{x}_{p}") for p in ("I0", "I1", "I2", "I3", "Ci", "EN", "SR")]
    qs = {n for n, op, _a in ops if op in ("M", "Mb")}
    out = set()
    for t in arr.tiles:
        for _lo, _hi, pins in arr.muladd_bits(t):
            seen, st = set(), [pins["clr"]]
            while st:
                x = st.pop()
                if x in seen:
                    continue
                seen.add(x)
                st += deps.get(x, ())
            if seen & qs:
                out.add(pins["clr"])
    return out


def dsp_xfix(arr, sels: dict, bias: int, margin: int = 1) -> int | None:
    """dspxfix=1 (after the config is complete, dspmode configs with a reset pad): the MULADD
    registers take no reset and stay X for some vectors after power-up (one more per registered
    MULADD down a chain). When the SR pulse comes before they settle, the LUT flops load that X
    just after their reset and the LUT feedback loops keep it to the end of the config. Here the
    config's own sequence (clocked model, fabric.seq_expected) gives the last vector L with an X
    MULADD output; a second pulse at L + margin ("__rst_at" list, as rst2) clears the flops
    again once the MULADDs are defined. Before that, a MULADD with ACC / ACCout whose output is
    still X in the last `tail` vectors (its clr never takes a defined 1) drops ACC / ACCout.
    Returns the vector of the added pulse, None if none."""
    if not hasattr(arr, "dsp_modes"):
        return None
    if not any(mode & 47 for mode, _p in arr.dsp_modes(sels).values()):   # registers / ACC / ACCout: state
        return None
    rt = next((t for t in getattr(arr, "io_tiles", ()) if "__rst" in sels.get(t, {})), None)
    if rt is None:
        return None
    from fabtest.model import fabric
    from fabtest.sim import stimuli
    tail = 8

    def run():
        dm = arr.dsp_modes(sels)
        data = {"configs": {bias: {arr.tn(t): s for t, s in sels.items() if s}}}
        s2, _order, luts = stimuli.config_setup(arr, data, bias)
        vecs = stimuli.config_vectors(arr, data, bias, s2)
        qn = {}
        for n, op, a in arr.ops(s2, luts):
            if op in ("M", "Mb") and tuple(a[0]) in dm:
                qn.setdefault(tuple(a[0]), []).append(n)
        last, late = [-1], set()

        def tr(k, _pre, post):
            for key, ns in qn.items():
                if any(post[n][0] and post[n][1] for n in ns if n in post):
                    last[0] = k
                    if k >= len(vecs) - tail:
                        late.add(key)
        fabric.seq_expected(arr, s2, None, vecs, luts, partial=True, trace=tr,
                            reads=[n for ns in qn.values() for n in ns])
        return last[0], late, len(vecs)

    last, late, nv = run()
    acc_late = False
    for t in arr.tiles:
        m = sels.get(t, {}).get("__bel", 0)
        if not m:
            continue
        for lo, _hi, pins in arr.muladd_bits(t):
            mode = (m >> lo) & 63
            if tuple(pins["A"] + pins["B"] + pins["C"]) in late and mode & 40:
                m &= ~(40 << lo)
                acc_late = True
        if m:
            sels[t]["__bel"] = m
        else:
            del sels[t]["__bel"]
    if acc_late:
        last, _late, nv = run()
    at = sels[rt].get("__rst_at", 0)
    ats = list(at) if isinstance(at, list) else [at]
    v = last + margin
    if last < 0 or v <= max(ats) or v >= nv - 1:
        return None
    sels[rt]["__rst_at"] = sorted(set(ats) | {v})
    return v


def reg_xpulse(arr, sels: dict, bias: int, near: tuple = (1, 2, 3)) -> int | None:
    """xpulse=1 (after the config is complete): a config with BEL state that takes no reset
    (dspmode MULADD registers / ACC, passreg RAM_IO pass flops) and a reset pad gets the second
    SR pulse that leaves the fewest X border outputs over its own sequence (clocked model):
    candidates none, the first pulse + 1..3 (pass flops settle in one or two edges) and the
    dsp_xfix pulse (after the last X MULADD output; its ACC / ACCout drop is kept). Ties: the
    earlier candidate. dspxdrop=1: the same search again after dsp_xdrop (two variants), kept
    when it leaves at least a quarter fewer X outputs. Returns the vector of the added pulse,
    None if none."""
    rt = next((t for t in getattr(arr, "io_tiles", ()) if "__rst" in sels.get(t, {})), None)
    if rt is None:
        return None
    dsp = hasattr(arr, "dsp_modes") and any(mode & 47 for mode, _p in arr.dsp_modes(sels).values())
    pas = hasattr(arr, "pass_regs") and any(arr.pass_regs(sels))
    if not (dsp or pas):
        return None
    from fabtest.model import fabric
    from fabtest.sim import stimuli
    at0 = sels[rt].get("__rst_at", 0)
    ats = list(at0) if isinstance(at0, list) else [at0]
    vd = dsp_xfix(arr, sels, bias) if dsp else None
    sels[rt]["__rst_at"] = at0
    nv = len(arr.vecs)
    outs = fabric.observed(arr, sels)

    class _Lost(Exception):
        pass

    def search(vd):
        cands = [None] + [max(ats) + k for k in near] + ([vd] if vd is not None else [])
        cands = [v for i, v in enumerate(cands) if v not in cands[:i] and (v is None or v < nv - 1)]
        # The choice is min over (X outputs, index in cands). The candidates are simulated with the
        # likely winners first (pulse + 2, + 1, + 3, the dsp_xfix pulse, none) so that the bound is
        # tight early; a run stops once it cannot beat the best (the count only grows), with ties
        # decided by the index in cands, so the result is the same as simulating all in order.
        rank = {v: i for i, v in enumerate(cands)}
        pref = [max(ats) + 2, max(ats) + 1, max(ats) + 3, vd, None]
        order = list(dict.fromkeys([v for v in pref if v in rank] + cands))   # each candidate once
        best, best_n = None, None
        for v in order:
            sels[rt]["__rst_at"] = at0 if v is None else sorted(set(ats) | {v})
            data = {"configs": {bias: {arr.tn(t): s for t, s in sels.items() if s}}}
            s2, _order, luts = stimuli.config_setup(arr, data, bias)
            vecs = stimuli.config_vectors(arr, data, bias, s2)
            n = [0]

            def tr(_k, _pre, post):
                n[0] += sum(1 for o in outs if post[o][0] and post[o][1])
                if best_n is not None and (n[0] > best_n or (n[0] == best_n and rank[v] > rank[best])):
                    raise _Lost   # the count only grows: this candidate cannot win any more
            try:
                fabric.seq_expected(arr, s2, None, vecs, luts, partial=True, trace=tr, reads=outs)
            except _Lost:
                continue
            if best_n is None or (n[0], rank[v]) < (best_n, rank[best]):
                best, best_n = v, n[0]
        return best, best_n

    best, best_n = search(vd)
    if dsp and int(_opt("dspxdrop")):   # the MULADD state that stays X, dropped if far fewer X outputs
        keep = {t: sels[t]["__bel"] for t in arr.tiles if sels.get(t, {}).get("__bel")}

        def restore():
            for t in arr.tiles:
                if t in keep:
                    sels[t]["__bel"] = keep[t]
                elif "__bel" in sels.get(t, {}):
                    del sels[t]["__bel"]
        # the MULADDs still X 8 vectors after the pulse first, then every one X after it (the
        # X a registered MULADD gives the flops just after the pulse can stay in a flop loop)
        for after in (max(ats) + 8, max(ats)):
            restore()
            sels[rt]["__rst_at"] = at0
            if not dsp_xdrop(arr, sels, bias, after):
                continue
            vd2 = dsp_xfix(arr, sels, bias)
            sels[rt]["__rst_at"] = at0
            b2, n2 = search(vd2)
            if 4 * n2 < 3 * best_n:   # at least a quarter fewer X outputs
                best = b2
                break
        else:
            restore()
    sels[rt]["__rst_at"] = at0 if best is None else sorted(set(ats) | {best})
    return best


def dsp_xdrop(arr, sels: dict, bias: int, after: int, rounds: int = 4) -> bool:
    """dspxdrop=1 (reg_xpulse): each MULADD whose output is still X after vector `after` (the
    config's own sequence, its pulses as they are) drops its state (A / B / C registers, ACC,
    ACCout; signExtension kept), again for the MULADDs then X (up to `rounds`). The registers
    take no reset, and a loop through the LUT flops keeps their power-up X to the end of the
    config. Returns whether any MULADD dropped."""
    from fabtest.model import fabric
    from fabtest.sim import stimuli
    dropped = False
    for _round in range(rounds):
        dm = arr.dsp_modes(sels)
        data = {"configs": {bias: {arr.tn(t): s for t, s in sels.items() if s}}}
        s2, _order, luts = stimuli.config_setup(arr, data, bias)
        vecs = stimuli.config_vectors(arr, data, bias, s2)
        qn = {}
        for n, op, a in arr.ops(s2, luts):
            if op in ("M", "Mb") and tuple(a[0]) in dm:
                qn.setdefault(tuple(a[0]), []).append(n)
        xs = set()

        def tr(k, _pre, post):
            if k > after:
                for key, ns in qn.items():
                    if key not in xs and any(post[n][0] and post[n][1] for n in ns if n in post):
                        xs.add(key)
        fabric.seq_expected(arr, s2, None, vecs, luts, partial=True, trace=tr,
                            reads=[n for ns in qn.values() for n in ns])
        step = False
        for t in arr.tiles:
            m = sels.get(t, {}).get("__bel", 0)
            if not m:
                continue
            m0 = m
            for lo, _hi, pins in arr.muladd_bits(t):
                if tuple(pins["A"] + pins["B"] + pins["C"]) in xs:
                    m &= ~(47 << lo)
            if m != m0:
                step = True
                if m:
                    sels[t]["__bel"] = m
                else:
                    del sels[t]["__bel"]
        if not step:
            break
        dropped = True
    return dropped


# ---------------------------------------------------------------- SR = GND on some LUTs

def sr_mix(cfg, bias: int) -> int:
    """srmix=P (every P-th config, after the SR tree): the last srk (default 2) LUTs of every
    chain (the backbone's chain order) back to SR = GND (code 0) where the tree reached their
    tile: their flops take no reset, so the SR mux's code 0 and its select bit at 0 are used.
    An unreset flop is X until a defined value is clocked in, and that X moves down the chain
    one LUT per clock: near the chain end it costs at most srk clocks. Returns the SR muxes
    set to GND."""
    from fabtest.patterns.config import fab_router as fr
    arr = cfg.g.arr
    kk = max(1, int(_opt("srk", 2)))
    pick = []
    for y in sorted({t[1] for t in arr.lut_tiles}):
        row = sorted((t for t in arr.lut_tiles if t[1] == y), key=lambda t: -t[0])
        order = [(t, sc.LUTS[(k + bias) % 8]) for t in row for k in range(8)
                 if sc.LUTS[(k + bias) % 8] not in cfg.lut_const.get(t, {})]
        n_ = len(order)
        for i in range(fr.CHAINS):
            pick += order[i * n_ // fr.CHAINS:(i + 1) * n_ // fr.CHAINS][-kk:]
    n = 0
    for t, x in pick:
        if t in cfg.sr_tiles:
            i = (t, f"L{x}_SR")
            if cfg.sel.get(i) == 1:
                del cfg.sel[i]
                if cfg.assign(i, 0):
                    n += 1
                else:
                    cfg.assign(i, 1)
    return n
