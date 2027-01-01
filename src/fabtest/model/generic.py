"""GenericFabric: the fabric model from a fabtest spec and the BEL plugins (fabtest P3).

model/fullfabric.FullFabric with the tile-type checks replaced by the plugin registry
(fabtest/bels): BEL ops, RegFile pins and macro pins (BlockRAM_1KB) come from the plugins
matched to the spec's BELs and eFPGA_top macros; a BEL or macro no plugin models stays
opaque (outputs tainted). The lut kind still needs the type name LUT4AB.
"""
from __future__ import annotations

import re
from pathlib import Path


from fabtest.model import fullfabric  # noqa: E402

from fabtest import bels as belreg  # noqa: E402
from fabtest.bels import base, std  # noqa: E402


class GenericFabric(fullfabric.FullFabric):
    def __init__(self, spec, n_rand: int | None = None, macros: bool = True):
        """n_rand: random vectors per config (default: fabtest.toml [vectors] random, 54)."""
        self.spec = spec
        if n_rand is None:
            n_rand = (getattr(spec, "cfg", None) or {}).get("vectors", {}).get("random", 54)
        self.kinds = belreg.classify(spec)
        for typ, k in self.kinds.items():
            if k["kind"] == "lut" and typ != "LUT4AB":
                raise SystemExit(f"fabtest: tile type {typ} is a LUT4AB but named otherwise (not supported yet)")
            if typ in ("LUT4AB", "W_IO") and k["kind"] == "generic":
                why = k["why"] or ("its BELs are not the standard set (" +
                                   ", ".join(sorted(f"{p}{m}" for p, m, _ in k["plugins"])) + ")")
                raise SystemExit(f"fabtest: {typ}: {why} (not supported yet)")
        why = [f"{typ}: {k['why']}" for typ, k in self.kinds.items() if k["why"]]
        if why and not any(k["kind"] == "io" for k in self.kinds.values()):
            raise SystemExit(f"fabtest: no I/O tile fabtest can use ({'; '.join(why)})")
        self._macros_on = macros
        super().__init__(n_rand=n_rand, bram=macros and bool(spec.d["top"]["macros"]), spec=spec)
        self.unmodelled = self._unmodelled()

    def _io_types(self) -> dict:
        from fabtest.model import wio_model as wm
        return {typ: wm.IoTile(self.spec.type_dir(typ), typ) for typ, k in self.kinds.items() if k["kind"] == "io"}

    # ------------------------------------------------------------ plugins

    def bels(self, typ: str) -> list:
        c = self.__dict__.setdefault("_bels", {})
        if typ not in c:
            gt = self.gen.get(typ)
            c[typ] = [] if gt is None else [(belreg.for_module(b.module, self.spec.d.get("opaque", ())), b)
                                            for b in base.bels_of(gt, self.spec.types[typ])]
            if self.kinds[typ]["kind"] == "generic" and self.kinds[typ]["why"]:
                c[typ] = [(belreg.OPAQUE, b) for _, b in c[typ]]
        return c[typ]

    def _rf_pins(self) -> dict:
        out = {}
        for t in self.tiles:
            for plug, b in self.bels(self.types[t]):
                p = plug.pins(self, t, b)
                if p is not None and plug.name == "regfile32x4":
                    if t in out:   # the memory model and the router key a RegFile by its tile (M3)
                        raise SystemExit(f"fabtest: tile {self.tn(t)}: two RegFile BELs in one tile are not supported")
                    out[t] = p
        return out

    def macro_net(self, wire: str, fabric_out: bool) -> str:
        """Fabric net of a macro pin wire: the eFPGA port on that wire, at the fabric side of
        the pass BEL behind it."""
        inv = self.__dict__.setdefault("_wire_port", {m["wire"]: p for p, m in self.spec.d["top"]["port_map"].items()
                                                       if "wire" in m})
        port = inv[wire]
        X, Y, loc = re.match(r"Tile_X(\d+)Y(\d+)_(\w+)", port).groups()
        t = (int(X) - 1, int(Y))
        typ = self.types[t]
        for b in self.spec.types[typ]["bels"]:
            if loc in b["ext_in"] or loc in b["ext_out"]:
                # a pass BEL forced opaque ([bels] opaque) passes nothing (REVIEW M1)
                plug = belreg.for_module(b["module"], self.spec.d.get("opaque", ()))
                if not hasattr(plug, "fabric_side"):
                    raise KeyError(loc)
                return self.canon(t, plug.fabric_side(b, loc))
        raise KeyError(loc)

    def tile_of(self, net: str):
        tn = net.split("/", 1)[0]
        return next(t for t in self.tiles if self.tn(t) == tn)

    def _bram_pins(self) -> dict:
        """Macro index (spec order, per plugin) -> bound pins; only BlockRAM_1KB so far."""
        out = {}
        self.macro_status = {}
        k = 0
        for m in self.spec.d["top"]["macros"]:
            plug = None if m["module"] in self.spec.d.get("opaque", ()) else std.macro_for(m["module"])
            data = plug.bind(self, m) if plug else None
            self.macro_status[m["inst"]] = plug.name if data else "opaque"
            if data is not None and plug.name == "blockram_1kb":
                out[k] = data
                k += 1
        return out

    def bel_ops(self, t) -> dict:
        c = self.__dict__.setdefault("_belops", {})
        if t in c:
            return c[t]
        typ = self.types.get(t)
        if typ is None or self.kinds.get(typ, {}).get("kind") != "generic":
            return {}
        ops = {}
        for plug, b in self.bels(typ):
            ops.update(plug.ops(self, t, b))
        tn = self.tn(t)
        for k, p in getattr(self, "bram_pins", {}).items():
            if any(self.tn(x) == tn for x in p["tiles"]):
                ops.update(std.BlockRam1kb().ops(self, t, (k, p)))
        c[t] = ops
        return ops

    def pass_bits(self, t) -> list:
        """[(tile config bit, "in" / "out", fabric-side net)] of the register bits of tile t's
        pass BELs (bels/std.Pass4.reg_pins; the bits from the tile's ConfigMem wiring)."""
        c = self.__dict__.setdefault("_passbits", {})
        if t in c:
            return c[t]
        typ = self.types.get(t)
        gt = self.gen.get(typ)
        out = []
        if gt is not None and self.kinds.get(typ, {}).get("kind") == "generic":
            for (plug, b), sb in zip(self.bels(typ), self.spec.types[typ]["bels"]):
                if plug.name != "pass4" or b.inst not in getattr(gt, "bel_bits", {}):
                    continue
                kind, pins = plug.reg_pins(sb)
                lo, hi = gt.bel_bits[b.inst]
                if hi - lo + 1 != len(pins):
                    raise SystemExit(f"{typ}: {b.inst}: {hi - lo + 1} config bits for {len(pins)} pins")
                out += [(lo + k, kind, self.canon(t, p)) for k, p in enumerate(pins)]
        c[t] = out
        return out

    def pass_regs(self, sels: dict) -> tuple[set, set]:
        """The registered pass bits of a config ("__bel" markers): ({(BlockRAM k, rd_data bit i)}
        read through a registered InPass, {OutPass fabric-side input nets} registered towards a
        BlockRAM pin). An InPass bit not on a bound BlockRAM's read data is an X source either
        way; a "__bel" bit that is no pass register bit stops (the model has no meaning for it)."""
        ins, outs = set(), set()
        rd = None
        for t in self.tiles:
            m = sels.get(t, {}).get("__bel", 0)
            if not m:
                continue
            if rd is None:
                rd = {n: (k, i) for k, p in getattr(self, "bram_pins", {}).items() for i, n in enumerate(p["rd_data"])}
            left = m
            for lo, hi, _p in self.muladd_bits(t):   # MULADD mode bits: dsp_modes
                left &= ~(((1 << (hi - lo + 1)) - 1) << lo)
            for b, kind, net in self.pass_bits(t):
                if (m >> b) & 1:
                    left &= ~(1 << b)
                    if kind == "out":
                        outs.add(net)
                    elif net in rd:
                        ins.add(rd[net])
            if left:
                raise SystemExit(f"{self.tn(t)}: \"__bel\" bits {bin(left)} are not pass register bits (not modelled)")
        return ins, outs

    def muladd_bits(self, t) -> list:
        """[(lo, hi, pins)] of tile t's MULADD BELs: their tile config bits (ConfigBits[k] = bit
        lo + k: 0 A_reg, 1 B_reg, 2 C_reg, 3 ACC, 4 signExtension, 5 ACCout) and the fabric nets
        of their pins (bels/std.Muladd.mode_pins: A, B, C, clr), with "sign": its sign_mode."""
        c = self.__dict__.setdefault("_muladdbits", {})
        if t in c:
            return c[t]
        typ = self.types.get(t)
        gt = self.gen.get(typ)
        out = []
        if gt is not None and self.kinds.get(typ, {}).get("kind") == "generic":
            for (plug, b), sb in zip(self.bels(typ), self.spec.types[typ]["bels"]):
                if plug.name != "muladd" or b.inst not in getattr(gt, "bel_bits", {}):
                    continue
                pins = plug.mode_pins(self, t, b)
                lo, hi = gt.bel_bits[b.inst]
                if pins is None or hi - lo + 1 != 6:
                    continue
                pins["sign"] = plug.sign_mode(Path(sb["src"]).read_text())
                out.append((lo, hi, pins))
        c[t] = out
        return out

    def dsp_modes(self, sels: dict) -> dict:
        """The MULADD modes of a config ("__bel" markers on DSP tiles, route --opt dspmode):
        {tuple of the op M input nets (A, B, C): (mode bits ConfigBits[5:0], pins)} for the
        MULADDs with a non-zero mode (fabric.seq_expected models them; mode 0 stays op M)."""
        out = {}
        for t in self.tiles:
            m = sels.get(t, {}).get("__bel", 0)
            if not m:
                continue
            for lo, hi, pins in self.muladd_bits(t):
                mode = (m >> lo) & ((1 << (hi - lo + 1)) - 1)
                if mode & 16 and pins["sign"] is None:
                    raise SystemExit(f"{self.tn(t)}: a MULADD whose signExtension fabtest does not know: not modelled")
                if mode:
                    out[tuple(pins["A"] + pins["B"] + pins["C"])] = (mode, pins)
        return out

    def _unmodelled(self) -> dict:
        """type -> [(BEL instance, plugin, fabric-side outputs without an op)] for the report
        (outputs to external tile ports, e.g. OutPass to a macro, are not counted)."""
        out = {}
        for typ in sorted(set(self.types.values())):
            ts = [t for t in self.tiles if self.types[t] == typ]
            for plug, b in self.bels(typ):
                inner = [n for q, n in b.pins_out.items() if b.prefix + q in b.internal_out]
                # every tile of the type: ops can differ per tile (a RAM_IO at a BlockRAM; REVIEW M9)
                miss = max((sum(1 for n in inner if n not in self.bel_ops(t)) for t in ts), default=len(inner))
                if miss:
                    out.setdefault(typ, []).append((b.inst, plug.name, miss))
        return out
