#!/usr/bin/env python3
"""FABulous project -> spec JSON (fabtest P1). The only module that imports FABulous.

  <FABulous venv python> fabtest/fabulous_loader.py <project copy> <out.json>

Runs FABulous's own CSV parser (2.2 or 2.3) on a COPY of the project: the parser runs
yosys on every BEL and writes <bel>.json next to it, so the user's project is never
parsed in place (fabtest/project.py makes the copy). Writes plain JSON, no FABulous
objects: fabric parameters, the tile grid (FABulous coordinates, grid[y][x]), the tile
types (directory, BELs with module name, prefix, ports, external ports, config bits,
feature names) and the supertiles. Stops with a clear message when the fabric is outside
what fabtest supports (frame based, 32 bits per frame row, 20 frames per column).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def _get(o, *names):
    """The first attribute of these names the object has: FABulous 2.3 renamed the fabric
    classes' camelCase fields (2.2 name first)."""
    for n in names:
        if hasattr(o, n):
            return getattr(o, n)
    raise SystemExit(f"fabtest: this FABulous has none of {type(o).__name__}.{' / '.join(names)} (supported: 2.2, 2.3)")


def _ports(b, old: str, new: str) -> list[str]:
    """Port names with the BEL's prefix: a list of str (2.2) or of BelPort (2.3)."""
    return [p if isinstance(p, str) else p.name for p in _get(b, old, new)]


def _dir(t) -> str:
    """The tile's directory: tileDir is its csv file (2.2), directory the directory (2.3)."""
    return str(Path(t.tileDir).parent) if hasattr(t, "tileDir") else str(t.directory)


def _bel(b) -> dict:
    return {"prefix": b.prefix, "module": b.module_name, "name": b.name, "src": str(b.src),
            "inputs": _ports(b, "inputs", "input_ports"), "outputs": _ports(b, "outputs", "output_ports"),
            "ext_in": _ports(b, "externalInput", "external_input_ports"),
            "ext_out": _ports(b, "externalOutput", "external_output_ports"),
            "shared": [str(p) for p in _get(b, "sharedPort", "shared_port")],
            "config_bits": int(_get(b, "configBit", "config_bit")),
            "features": list(_get(b, "belFeatureMap", "bel_feature_map")),
            "user_clk": bool(_get(b, "withUserCLK", "with_user_clk"))}


def main() -> None:
    proj, out = Path(sys.argv[1]).resolve(), Path(sys.argv[2])
    try:
        from loguru import logger
        logger.remove()
    except ImportError:
        pass
    from fabulous.fabulous_settings import init_context
    from fabulous.fabric_generator.parser import parse_csv
    init_context(project_dir=proj)
    fab = _get(parse_csv, "parseFabricCSV", "parse_fabric_csv")(str(proj / "fabric.csv"))
    rows, cols = _get(fab, "numberOfRows", "number_of_rows"), _get(fab, "numberOfColumns", "number_of_columns")
    frame_bits, frames = _get(fab, "frameBitsPerRow", "frame_bits_per_row"), _get(fab, "maxFramesPerCol", "max_frames_per_col")
    super_dic = _get(fab, "superTileDic", "super_tile_dic")
    mode = str(_get(fab, "configBitMode", "config_bit_mode")).split(".")[-1].lower()
    errs = []
    if mode != "frame_based":
        errs.append(f"ConfigBitMode {mode}: only frame_based is supported")
    if frame_bits != 32 or frames != 20:
        errs.append(f"FrameBitsPerRow {frame_bits} / MaxFramesPerCol {frames}: 32 / 20 expected")
    if errs:
        raise SystemExit("fabtest: unsupported fabric: " + "; ".join(errs))
    grid = [[(fab.tile[y][x].name if fab.tile[y][x] is not None else None) for x in range(cols)]
            for y in range(rows)]
    types = {}
    for name, t in _get(fab, "tileDic", "tile_dic").items():
        types[name] = {"dir": _dir(t), "bels": [_bel(b) for b in t.bels],
                       "config_bits": int(_get(t, "globalConfigBits", "global_config_bits")),
                       "supertile_part": bool(_get(t, "partOfSuperTile", "part_of_super_tile"))}
    supertiles = {}
    own = sorted(name for name, st in super_dic.items() if getattr(st, "bels", None))
    if own:   # BELs of the supertile itself (not of its sub-tiles) are not modelled (REVIEW M5)
        raise SystemExit(f"fabtest: unsupported fabric: supertiles with BELs of their own: {own}")
    for name, st in super_dic.items():
        supertiles[name] = {"dir": _dir(st),
                            "map": [[(t.name if t is not None else None) for t in row] for row in _get(st, "tileMap", "tile_map")]}
    # border rows: FABulous's top wrapper loads only rows 1 .. rows-2 through ConfigFSM
    border_cfg = sorted({grid[y][x] for y in (0, rows - 1) for x in range(cols)
                         if grid[y][x] and types[grid[y][x]]["config_bits"]})
    if border_cfg:
        raise SystemExit(f"fabtest: unsupported fabric: border-row tiles with config bits {border_cfg}")
    try:
        import importlib.metadata as md
        version = md.version("FABulous-FPGA")
    except Exception:
        version = "unknown"
    out.write_text(json.dumps({
        "project": str(proj), "fabulous_version": version,
        "params": {"rows": rows, "cols": cols,
                   "frame_bits": frame_bits, "frames": frames,
                   "mux_style": str(_get(fab, "multiplexerStyle", "multiplexer_style")).split(".")[-1].lower()},
        "grid": grid, "types": types, "supertiles": supertiles}, indent=1))
    print(f"fabulous_loader: {rows} x {cols}, {len(types)} tile types, "
          f"{len(supertiles)} supertiles -> {out}")


if __name__ == "__main__":
    main()
