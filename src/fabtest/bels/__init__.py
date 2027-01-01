"""BEL plugin registry (fabtest P3).

Every BEL of a tile type is matched, by module name, to one plugin; a BEL no plugin
matches gets `opaque`: its outputs carry X whatever the config (tainted, never routed
through), and its faults are reported as untested. A tile type then gets a kind:

  lut      the LUT4AB model (model/sm_model.py, fabric.M): 8 x lut4c + mux8lut
  io       an I/O tile (model/wio_model.IoTile): n x io_pad + n x config_access
  generic  model/tile_model.TileType, BEL ops from the plugins

lut needs the tile to equal the hand model (mux sources and select bits; the place of each bit in
the frames may differ); a variant falls back to generic with its BELs opaque, as does an I/O tile
wio_model cannot read.
"""
from __future__ import annotations

import re
from pathlib import Path

from fabtest.bels.base import Plugin
from fabtest.bels import std

from fabtest.paths import REPO as ROOT  # noqa: E402
REGISTRY: list[Plugin] = std.PLUGINS
OPAQUE = std.OPAQUE


def for_module(module: str, opaque=()) -> Plugin:
    """The plugin of a BEL module; opaque: modules forced opaque (fabtest.toml [bels])."""
    if module in opaque:
        return OPAQUE
    for p in REGISTRY:
        if re.fullmatch(p.modules, module):
            return p
    return OPAQUE


def same_tile(a, b) -> list[str]:
    """Differences between two parsed tiles (model/tile_parse.Tile): config bits, mux sources
    and select bits, tile ports. Where the config memory keeps each bit does not count."""
    out = []
    if set(a.configmem) != set(b.configmem):
        out.append("config bits")
    if set(a.muxes) != set(b.muxes):
        out.append("mux outputs")
    else:
        for o, m in a.muxes.items():
            n = b.muxes[o]
            if (m.inputs, m.sel, m.kind) != (n.inputs, n.sel, n.kind):
                out.append(f"mux {o}")
                break
    if (a.tile_inputs, a.tile_outputs) != (b.tile_inputs, b.tile_outputs):
        out.append("tile ports")
    if (a.sm_base, a.port_net, a.bels) != (b.sm_base, b.port_net, b.bels):
        out.append("switch-matrix wiring or BEL config bits")
    return out


def classify(spec) -> dict:
    """type -> {"kind", "plugins": [(prefix, module, plugin name)], "why"}."""
    from fabtest.model import tile_parse as tp, wio_model
    out = {}
    forced = spec.d.get("opaque", ())
    for name, ty in spec.types.items():
        bels = ty["bels"]
        plugs = [(b["prefix"], b["module"], for_module(b["module"], forced).name) for b in bels]
        names = sorted(for_module(b["module"]).name for b in bels)
        kind, why = "generic", ""
        if names == sorted(["lut4c"] * 8 + ["mux8lut"]):
            kind = "lut"
        elif names and names == sorted(["io_pad", "config_access"] * (len(names) // 2)):
            kind = "io"
        if kind != "generic" and any(b["module"] in forced for b in bels):
            kind, why = "generic", "BELs forced opaque in fabtest.toml"
        elif kind == "lut":
            diff = same_tile(tp.parse_tile(Path(ty["dir"]), name), tp.parse_tile(ROOT / "rtl", "LUT4AB"))
            if diff:
                why = f"differs from the LUT4AB model: {', '.join(diff)}"
        elif kind == "io":
            try:
                wio_model.IoTile(Path(ty["dir"]), name)
            except SystemExit as e:
                why = str(e)
        if why and kind != "generic":
            kind, plugs = "generic", [(p, m, OPAQUE.name) for p, m, _ in plugs]
        out[name] = {"kind": kind, "plugins": plugs, "why": why}
    return out
