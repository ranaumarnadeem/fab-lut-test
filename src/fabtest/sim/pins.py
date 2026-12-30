"""The fabric netlist seen from shared pins (configs of route --opt pindir=1).

fabtest synth's netlist has a pad as three separate ports: O_top (into the fabric), I_top (out of
it) and T_top (1 = the pad drives). netlist() adds what the pad and the tester do with them: the pin
carries I_top while the pad drives, else the tester's value <pad>_EXT, and O_top reads the pin
(<pad>_PIN). The tester drives through a resistor, so a pad that wrongly drives wins; a pin nobody
drives has the tester's 0. Gates and net numbers of the fabric stay the same, so the fault list
holds for both netlists.
"""
from __future__ import annotations

import json
from pathlib import Path


def used_by(data: dict) -> bool:
    """Whether the config set tests through shared pins ("__pin" markers). A set of both kinds stops."""
    n = sum(any("__pin" in s for s in c.values()) for c in data["configs"])
    if n not in (0, len(data["configs"])):
        raise SystemExit(f"fabtest: {n} of {len(data['configs'])} configs test through shared pins (route --opt "
                         "pindir): the two kinds need separate runs")
    return n > 0


def netlist(work: Path, data: dict) -> Path:
    """The netlist a config set is simulated on: work/synth/netlist.json, or for shared pins
    work/synth/pins.json, made from it once."""
    src = Path(work) / "synth" / "netlist.json"
    if not used_by(data):
        return src
    from fabtest import synth
    from fabtest.util import atomic_write_text
    dst, key = src.with_name("pins.json"), f"pins2:{synth.netlist_key(work)}"
    if dst.exists():
        with dst.open() as fh:
            if key in fh.read(200):
                return dst
    atomic_write_text(dst, json.dumps(with_pins(json.loads(src.read_text()), key)))
    return dst


def with_pins(d: dict, key: str = "") -> dict:
    """d (a netlist of one module) with the pins added, in place."""
    m = next(m for m in d["modules"].values() if m.get("cells"))
    bits = [b for c in m["cells"].values() for s in c["connections"].values() for b in s]
    bits += [b for v in (*m["ports"].values(), *m["netnames"].values()) for b in v["bits"]]
    top = max(b for b in bits if isinstance(b, int))

    def gate(typ: str, y: int, **ins) -> dict:
        return {"type": typ, "parameters": {}, "attributes": {},
                "port_directions": {**{k: "input" for k in ins}, "Y": "output"},
                "connections": {**{k: [b] for k, b in ins.items()}, "Y": [y]}}
    pads = sorted(p.removesuffix("_O_top") for p in m["ports"] if p.endswith("_O_top"))
    inner = {}
    for q in pads:
        o, i, t = (m["ports"][f"{q}_{x}_top"]["bits"][0] for x in "OIT")
        inner[o] = f"{q}_O_top"
        ext, pin, nt, a1, a2, rel = range(top + 1, top + 7)
        top += 6
        # pin = T_top ? I_top : ext, known where both agree and T_top is not. I_top reaches a released pin
        # through no gate that can switch (rel = 1): with a term I_top & ext a loop through a released
        # pad could keep the simulator from ever evaluating the gate that ends it
        m["cells"].update({
            f"{q}_pin_nt": gate("$_NOT_", nt, A=t), f"{q}_pin_a1": gate("$_AND_", a1, A=t, B=i),
            f"{q}_pin_rel": gate("$_OR_", rel, A=nt, B=i), f"{q}_pin_a2": gate("$_AND_", a2, A=rel, B=ext),
            f"{q}_pin_o1": gate("$_OR_", pin, A=a1, B=a2),
            f"{q}_pin_in": gate("$_BUF_", o, A=pin)})
        del m["ports"][f"{q}_O_top"]
        m["ports"][f"{q}_EXT"] = {"direction": "input", "bits": [ext]}
        m["ports"][f"{q}_PIN"] = {"direction": "output", "bits": [pin]}
        for n, b in (("EXT", ext), ("PIN", pin), ("pin_nt", nt), ("pin_a1", a1), ("pin_a2", a2),
                     ("pin_rel", rel)):
            m["netnames"][f"{q}_{n}"] = {"hide_name": 0, "bits": [b], "attributes": {}}
    # one name per net: the former port's
    m["netnames"] = {n: v for n, v in m["netnames"].items()
                     if not (len(v["bits"]) == 1 and v["bits"][0] in inner and inner[v["bits"][0]] != n)}
    for o, n in inner.items():
        m["netnames"][n] = {"hide_name": 0, "bits": [o], "attributes": {}}
    return {"creator": key, "modules": d["modules"]}
