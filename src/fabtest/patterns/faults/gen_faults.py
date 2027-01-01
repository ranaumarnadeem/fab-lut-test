#!/usr/bin/env python3
"""Enumerate single stuck-at faults from a flattened yosys JSON netlist.

Stem faults: every net bit gets SA0 and SA1. A net is one yosys signal bit;
after the synth scripts' `rename -enumerate` each bit has exactly one name,
which is also its name in the written Verilog, so `force dut.<ref>` hits the
whole net (stem).

Skipped: constant bits, nets with no sink (unused wrapper input bits such as
FrameData[8]), and any net listed with --exclude (e.g. UserCLK).

Branch faults: on a netlist where every fanout branch is its own net
`<stem>__br<k>` (fabtest synth does not make these), those nets are typed
"branch", the rest "stem". On a plain netlist all faults are stems.

Every fault label (path, polarity) is unique: two nets with one label stop the run.
"""
import argparse
import csv
import json
import re
import sys
from pathlib import Path

SIMPLE_ID = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
BRANCH_RE = re.compile(r"__br\d+$")


def vref(name: str) -> str:
    """Verilog reference for a net name as written by write_verilog."""
    return name if SIMPLE_ID.match(name) else f"\\{name} "


_DIRS: dict = {}   # one port_directions dict per kind of cell


def _slim(o: dict) -> dict:
    """Of a cell and of a net name only what the fault list and the kernel read: a large
    fabric's netlist takes a fraction of the memory."""
    if "connections" in o and "type" in o:
        d = o.get("port_directions") or {}
        return {"type": sys.intern(o["type"]), "port_directions": _DIRS.setdefault(tuple(d.items()), d),
                "connections": o["connections"]}
    if "hide_name" in o and "bits" in o:
        return {k: o[k] for k in ("bits", "offset", "upto") if k in o}
    return o


def load_top(path: Path, top: str | None) -> tuple[str, dict]:
    design = json.loads(path.read_bytes(), object_hook=_slim)
    mods = design["modules"]
    if top is None:
        tops = [n for n, m in mods.items() if m.get("attributes", {}).get("top")]
        if len(tops) != 1:
            raise SystemExit(f"cannot pick top module from {sorted(mods)}")
        top = tops[0]
    return top, mods[top]


ARRAY_OUT = re.compile(r"[^.]+\.(N1BEG|N2BEG|N2BEGb|N4BEG|NN4BEG|E1BEG|E2BEG|E2BEGb|EE4BEG|E6BEG|"
                       r"S1BEG|S2BEG|S2BEGb|S4BEG|SS4BEG|W1BEG|W2BEG|W2BEGb|WW4BEG|W6BEG|Co|UserCLKo|"
                       r"FrameData_O|FrameStrobe_O)(\[\d+\])?$")
TILE_PORT = re.compile(r"[^.]+\.\w+(\[\d+\])?$")   # <instance>.<port>[bit]: a port of a tile instance
# an output of a sub-tile inside a supertile, <supertile>.Tile_X<i>Y<j>_<out>: the driver side
# where the rules above leave several names (a kept clk_buf of a supertile's sub-tile, the buffers a
# hardened supertile has on its frame wires)
SUPER_OUT = re.compile(r"[^.]+\.Tile_X\d+Y\d+_(UserCLKo|N1BEG|N2BEG|N2BEGb|N4BEG|NN4BEG|E1BEG|E2BEG|E2BEGb|"
                       r"EE4BEG|E6BEG|S1BEG|S2BEG|S2BEGb|S4BEG|SS4BEG|W1BEG|W2BEG|W2BEGb|WW4BEG|W6BEG|Co|"
                       r"FrameData_O|FrameStrobe_O)(\[\d+\])?$")


def analyse(mod: dict) -> dict:
    """Per signal bit: name ref, drivers, sinks."""
    bits: dict[int, dict] = {}

    def entry(b: int) -> dict:
        return bits.setdefault(b, {"names": [], "drivers": [], "sinks": []})

    for name, nn in mod["netnames"].items():
        w = len(nn["bits"])
        offset = nn.get("offset", 0)
        upto = nn.get("upto", 0)
        for k, b in enumerate(nn["bits"]):
            if not isinstance(b, int):
                continue
            if w == 1:
                ref, label = vref(name), name
            else:
                idx = offset + (w - 1 - k if upto else k)
                ref, label = f"{vref(name)}[{idx}]", f"{name}[{idx}]"
            entry(b)["names"].append((label, ref))

    for pname, port in mod["ports"].items():
        for k, b in enumerate(port["bits"]):
            if not isinstance(b, int):
                continue
            w = len(port["bits"])
            idx = port.get("offset", 0) + (w - 1 - k if port.get("upto", 0) else k)
            pin = f"port:{pname}[{idx}]" if w > 1 else f"port:{pname}"
            if port["direction"] == "input":
                entry(b)["drivers"].append(pin)
            elif port["direction"] == "output":
                entry(b)["sinks"].append(pin)
            else:
                raise SystemExit(f"inout port {pname} not supported")

    for cname, cell in mod["cells"].items():
        dirs = cell.get("port_directions")
        if not dirs:
            raise SystemExit(f"cell {cname} ({cell['type']}) has no port directions")
        for pin, sig in cell["connections"].items():
            for k, b in enumerate(sig):
                if not isinstance(b, int):
                    continue
                label = f"{cname}.{pin}" + (f"[{k}]" if len(sig) > 1 else "")
                if dirs[pin] == "output":
                    entry(b)["drivers"].append(label)
                elif dirs[pin] == "input":
                    entry(b)["sinks"].append(label)
                else:
                    raise SystemExit(f"{cname}.{pin}: inout not supported")
    # A bit with several names is a port alias: a port-to-port pass-through
    # (a tile's FrameData -> FrameData_O) or an output port and the
    # flattened wrapper's wire behind it. Keep the driver-side name, the one
    # write_verilog puts on the right of `assign <port> = ...;`: the input
    # port if there is one, else the single non-port name. A force on it
    # reaches the aliases.
    inputs = {n for n, p in mod["ports"].items() if p["direction"] == "input"}
    ports = set(mod["ports"])
    for b, e in bits.items():
        if len(e["names"]) > 1:
            base = lambda nm: nm[0].split("[")[0]  # noqa: E731
            pick = [nm for nm in e["names"] if base(nm) in inputs]
            if not pick:
                pick = [nm for nm in e["names"] if base(nm) not in ports]
            if len(pick) > 1:
                # tile array (rtl/gen_array.py): an inter-tile net is named by the
                # receiving tile's input port and the driving tile's output port;
                # keep the driver side
                # names inside a tile first (as the single tile picks them),
                # else the driving tile's output port (a pass-through chain:
                # the tile whose logic drives it)
                inner = [nm for nm in pick if "." in nm[0] and not TILE_PORT.match(nm[0])]
                drv = [nm for nm in pick if ARRAY_OUT.match(nm[0])]
                if len(drv) > 1:
                    names = {nm[0] for nm in e["names"]}
                    def driven_inside(nm):   # the instance has an internal name ending in this port
                        inst, port = nm[0].split(".", 1)
                        return any(n.startswith(inst + ".Inst_") and n.endswith("." + port) for n in names)
                    drv = [nm for nm in drv if driven_inside(nm)]
                if len(inner) == 1:
                    pick = inner
                elif not inner and len(drv) == 1:
                    pick = drv
            if len(pick) > 1:
                sup = [nm for nm in pick if SUPER_OUT.match(nm[0])]
                if len(sup) == 1:
                    pick = sup
            if len(pick) != 1:
                raise SystemExit(f"bit {b} has names {e['names']}; rerun synth with rename")
            e["aliases"] = [nm[0] for nm in e["names"] if nm is not pick[0]]
            e["names"] = pick
    return bits


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("netlist_json", type=Path)
    ap.add_argument("--top")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--exclude", action="append", default=[], help="net name to skip")
    args = ap.parse_args()

    _, mod = load_top(args.netlist_json, args.top)
    bits = analyse(mod)
    # analyse() assumes write_verilog writes `assign <port> = <name>;`. When it
    # writes the reverse (`assign <name> = <port>;`, the port driven directly
    # by a cell), a force on <name> reaches nothing: force the right-hand side.
    alias_src = {}
    vfile = args.netlist_json.with_suffix(".v")
    if vfile.exists():
        for lhs, rhs in re.findall(r"^\s*assign\s+(\\\S+|[\w$]+(?:\[\d+\])?)\s*=\s*(\\\S+|[\w$]+(?:\[\d+\])?)\s*;",
                                   vfile.read_text(), re.M):
            alias_src[lhs.strip()] = rhs.strip()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    fields = ["id", "path", "polarity", "type", "net", "force_ref", "driver", "fanout", "pin"]
    seen, dup, count = set(), set(), {"stem": 0, "branch": 0}
    fh = args.out.open("w", newline="")   # written as it goes: millions of rows on a large fabric
    w = csv.writer(fh)
    w.writerow(fields)
    skipped = {"no_sink": [], "excluded": []}
    for b in sorted(bits):
        e = bits[b]
        if len(e["names"]) != 1:
            raise SystemExit(f"bit {b} has names {e['names']}; rerun synth with rename")
        label, ref = e["names"][0]
        if label in args.exclude:
            skipped["excluded"].append(label)
            continue
        if not e["sinks"]:
            skipped["no_sink"].append(label)
            continue
        if len(e["drivers"]) != 1:
            raise SystemExit(f"net {label} has drivers {e['drivers']}")
        if ref.strip() in alias_src:
            src = alias_src[ref.strip()]
            ref = src + " " if src.startswith("\\") else src
        ftype = "branch" if BRANCH_RE.search(label) else "stem"
        (dup if label in seen else seen).add(label)
        pin = e["sinks"][0] if ftype == "branch" else ""
        path = label if ftype == "stem" else f"{label}->{pin}"
        for pol in (0, 1):
            w.writerow([sum(count.values()), path, pol, ftype, label, ref, e["drivers"][0], len(e["sinks"]), pin])
            count[ftype] += 1
    fh.close()
    if dup:
        raise SystemExit(f"{len(dup)} fault labels name more than one net, e.g. {sorted(dup)[:5]}")
    print(f"{args.out}: {sum(count.values())} faults ({count['stem']} stem, {count['branch']} branch); "
          f"skipped no_sink={skipped['no_sink']} excluded={skipped['excluded']}")


if __name__ == "__main__":
    main()
