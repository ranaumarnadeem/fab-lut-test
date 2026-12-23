"""Where fabtest finds its project, its data root and its run, set once.

Highest first: a command-line flag (or a session shell's set_db), a FABTEST_* environment
variable, the project's fabtest.toml, the user file, the default. `fabtest config` shows
every value with where it came from.

User file: $FABTEST_CONFIG, else $XDG_CONFIG_HOME/fabtest/config.toml, else
~/.config/fabtest/config.toml. It takes the sections of fabtest.toml (config.py) and:

  [paths]
  root = "~/runs/fab-lut-test"   # work dirs in <root>/build/fabtest, runs in <root>/results
  [defaults]
  suite = "recommended"          # fabtest run and fabtest route without --suite
  [tools]
  fabulous_python = ""           # as $FABTEST_FABULOUS_PY
  bit_gen = ""                   # as $FABTEST_BIT_GEN
  autombist = ""                 # as $AUTOMBIST
  yosys = ""                     # as $YOSYS

[paths] and [defaults] may also stand in a project's fabtest.toml. A path in a file is
relative to that file, a path from a flag or the environment to the current directory.

The project: the nearest directory at or above the start (-C DIR, $FABTEST_DIR, the current
directory) that is a FABulous project (fabric.csv), a work dir (spec.json) or a run (work.json).

The run, first match: -r NAME, $FABTEST_RUN, the run directory the command was started in,
the fabric's current run (`fabtest use NAME`, the file <results>/<fabric>/.current), the
fabric's only run, the run whose configs changed last. A command that writes into a run says
so when it had to take the last one.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

POINTER = ".current"
# new name: the names read by the code (kept working)
ENV_ALIASES = {"FABTEST_VENV": "FABLUT_VENV", "FABTEST_EXT": "FABLUT_EXT",
               "FABTEST_FASTSIM_OSC": "FASTSIM_OSC", "FABTEST_FASTSIM_NETLIST_CACHE": "FASTSIM_NETLIST_CACHE",
               "FABTEST_TOOLS_FABULOUS_PYTHON": "FABTEST_FABULOUS_PY", "FABTEST_TOOLS_BIT_GEN": "FABTEST_BIT_GEN",
               "FABTEST_TOOLS_AUTOMBIST": "AUTOMBIST", "FABTEST_TOOLS_YOSYS": "YOSYS"}
TOOLS = {"fabulous_python": "FABTEST_FABULOUS_PY", "bit_gen": "FABTEST_BIT_GEN", "autombist": "AUTOMBIST",
         "yosys": "YOSYS"}
SESSION_KEYS = ("root", "project", "run", "suite", "jobs", "sample", "seed", "quiet")


class Fail(SystemExit):
    """An error with its own exit status: 2 usage, 3 a precondition (no such run, no project
    here), 4 a missing tool."""

    def __init__(self, msg: str, status: int = 1):
        super().__init__(msg)
        self.status = status


_ROOT: dict = {}   # the $FABTEST_ROOT that _paths set, what it was before, and the default paths


def warn(msg: str) -> None:
    print(f"fabtest: {msg}", file=sys.stderr)


def user_file() -> Path:
    env = os.environ.get("FABTEST_CONFIG")
    if env:
        return Path(env).expanduser()
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "fabtest" / "config.toml"


def _toml(path: Path) -> dict:
    from fabtest import config
    return config.checked(path) if path.is_file() else {}


def find(start: Path) -> dict:
    """{"project", "work", "run"} (each a Path or None) of the nearest fabtest directory at or
    above start: a run (work.json), a work dir (spec.json) or a FABulous project (fabric.csv)."""
    start = Path(start).expanduser().resolve()
    for d in (start, *start.parents):
        if (d / "work.json").is_file():
            try:
                w = Path(json.loads((d / "work.json").read_text())["work"])
            except (ValueError, KeyError):
                raise Fail(f"fabtest: {d / 'work.json'} does not name a work dir", 3) from None
            return {"project": _source(w), "work": w, "run": d}
        if (d / "spec.json").is_file():
            return {"project": _source(d), "work": d, "run": None}
        if (d / "fabric.csv").is_file():
            return {"project": d, "work": None, "run": None}
    return {"project": None, "work": None, "run": None}


def _source(work: Path) -> Path | None:
    try:
        return Path(json.loads((work / "source.json").read_text())["project"])
    except (OSError, ValueError, KeyError):
        return None


class Settings:
    """The settings of one command: session (flags, set_db) over the environment over the
    project's fabtest.toml over the user file. origin[name]: where the value came from."""

    def __init__(self, session: dict | None = None, start: str | None = None):
        self.session = {k: v for k, v in (session or {}).items() if v not in (None, "")}
        self.origin: dict[str, str] = {}
        for new, old in ENV_ALIASES.items():   # the new names of old variables
            if os.environ.get(new) and not os.environ.get(old):
                os.environ[old] = os.environ[new]
        if start:
            self.start, self.origin["dir"] = Path(start), "flag"
        elif self.session.get("project"):
            self.start, self.origin["dir"] = Path(str(self.session["project"])), "session"
        elif os.environ.get("FABTEST_DIR"):
            self.start, self.origin["dir"] = Path(os.environ["FABTEST_DIR"]), "env FABTEST_DIR"
        else:
            self.start, self.origin["dir"] = Path.cwd(), "current directory"
        self.found = find(self.start)
        self.user = _toml(user_file())
        proj = self.found["project"]
        self.proj_file = proj / "fabtest.toml" if proj else None
        self.proj = _toml(self.proj_file) if self.proj_file else {}
        self._paths()
        for key, env in TOOLS.items():
            v = self.user.get("tools", {}).get(key)
            if v and not os.environ.get(env):
                os.environ[env] = os.path.expanduser(v)

    def get(self, key: str, section: str | None = None, env: str | None = None, default=None):
        """A value by precedence; remembers its origin under key."""
        env = env or f"FABTEST_{key.upper()}"
        if key in self.session:
            v, o = self.session[key], "flag"
        elif os.environ.get(env):
            v, o = os.environ[env], f"env {env}"
        elif section and self.proj.get(section, {}).get(key) not in (None, ""):
            v, o = self.proj[section][key], str(self.proj_file)
        elif section and self.user.get(section, {}).get(key) not in (None, ""):
            v, o = self.user[section][key], str(user_file())
        else:
            v, o = default, "default"
        self.origin[key] = o
        return v

    def _paths(self) -> None:
        """paths.WORK and paths.RESULTS from the root ($FABTEST_RESULTS, the old name of the
        results directory alone, still wins for it)."""
        from fabtest import paths
        if _ROOT:   # an earlier command of this process: its root is not this one's
            paths.WORK, paths.RESULTS = _ROOT["paths"]
            if os.environ.get("FABTEST_ROOT") == _ROOT["set"]:
                os.environ.pop("FABTEST_ROOT")
                if _ROOT["env"] is not None:
                    os.environ["FABTEST_ROOT"] = _ROOT["env"]
        _ROOT.clear()
        root = self.get("root", "paths")
        if root is None:
            self.root = None
            return
        _ROOT.update(env=os.environ.get("FABTEST_ROOT"), paths=(paths.WORK, paths.RESULTS))
        o = self.origin["root"]
        base = Path(o).parent if o.endswith(".toml") else Path.cwd()
        self.root = (base / Path(str(root)).expanduser()).resolve()
        os.environ["FABTEST_ROOT"] = _ROOT["set"] = str(self.root)   # the commands a step starts
        paths.WORK = self.root / "build" / "fabtest"
        if not os.environ.get("FABTEST_RESULTS"):
            paths.RESULTS = self.root / "results"

    def work(self) -> Path:
        """The work dir (made by fabtest init when the start is a FABulous project)."""
        f = self.found
        if f["work"] is not None:
            if not (f["work"] / "spec.json").is_file():
                raise Fail(f"fabtest: the work dir {f['work']} of {f['run']} is gone", 3)
            return f["work"]
        if f["project"] is not None:
            from fabtest import project
            return project.init(f["project"], quiet=True)
        raise Fail(f"fabtest: no fabtest project at or above {self.start}: cd into a FABulous project "
                   "(fabric.csv; fabtest init makes its work dir), a work dir or a run, or pass -C DIR", 3)

    def runs(self, work: Path) -> list[Path]:
        from fabtest import paths
        base = paths.RESULTS / work.name
        return sorted((p for p in base.glob("*") if (p / "configs.json").exists()),
                      key=lambda p: (p / "configs.json").stat().st_mtime)

    def pointer(self, work: Path) -> Path:
        from fabtest import paths
        return paths.RESULTS / work.name / POINTER

    def run_name(self, work: Path, writer: bool = False) -> tuple[str | None, str]:
        """(run name or None when the fabric has no run, where it came from)."""
        from fabtest import paths
        base = paths.RESULTS / work.name
        if "run" in self.session:
            return str(self.session["run"]), "flag"
        if os.environ.get("FABTEST_RUN"):
            return os.environ["FABTEST_RUN"], "env FABTEST_RUN"
        r = self.found["run"]
        if r is not None and r.parent == base.resolve():
            return r.name, "current directory"
        p = self.pointer(work)
        if p.is_file():
            name = p.read_text().strip()
            if not (base / name).is_dir():
                raise Fail(f"fabtest: the current run {name} ({p}) does not exist: fabtest use NAME, or "
                           f"fabtest use --clear (runs: {', '.join(r.name for r in self.runs(work)) or 'none'})", 3)
            return name, "current"
        runs = self.runs(work)
        if not runs:
            return None, "none"
        if len(runs) == 1:
            return runs[0].name, "only run"
        if writer:
            warn(f"no run named: taking {runs[-1].name}, the one whose configs changed last "
                 f"(of {', '.join(r.name for r in runs)}); name it with -r, or set it with fabtest use NAME")
        return runs[-1].name, "latest"

    def use(self, work: Path, name: str | None) -> None:
        from fabtest import paths
        from fabtest.util import atomic_write_text
        p = self.pointer(work)
        if name is None:
            p.unlink(missing_ok=True)
            return
        if not (paths.RESULTS / work.name / name).is_dir():
            raise Fail(f"fabtest use: no run {name} in {paths.RESULTS / work.name} "
                       f"(runs: {', '.join(r.name for r in self.runs(work)) or 'none'})", 3)
        atomic_write_text(p, name + "\n")

    def suite(self, run: Path | None = None) -> str | None:
        """--suite, $FABTEST_SUITE, the suite the run was routed with (run/suite.json),
        [defaults] suite."""
        if "suite" not in self.session and not os.environ.get("FABTEST_SUITE") and run is not None:
            try:
                self.origin["suite"] = str(run / "suite.json")
                return json.loads((run / "suite.json").read_text())["suite"]
            except (OSError, ValueError, KeyError):
                pass
        return self.get("suite", "defaults")

    def table(self, work: Path | None) -> list[tuple[str, str, str]]:
        """(name, value, origin) rows of fabtest config."""
        from fabtest import paths
        rows = [("start", str(self.start), self.origin["dir"]),
                ("project", str(self.found["project"] or "-"), "found from start"),
                ("user file", str(user_file()), "read" if user_file().is_file() else "not there"),
                ("root", str(self.root or paths.REPO), self.origin["root"] if self.root else "default (the checkout)")]
        if work is not None:
            rows.append(("work", str(work), "found from start" if self.found["work"] else "from the project"))
            rows.append(("results", str(paths.RESULTS / work.name),
                         "env FABTEST_RESULTS" if os.environ.get("FABTEST_RESULTS") else "from root"))
            name, o = self.run_name(work)
            rows.append(("run", name or "-", o))
            run = paths.RESULTS / work.name / name if name else None
            rows.append(("suite", self.suite(run) or "-", self.origin["suite"]))
            from fabtest import config
            cfg = config.load(work)
            for sec in ("faultsim", "transition", "vectors", "report", "bels"):
                for k, v in cfg[sec].items():
                    rows.append((f"{sec}.{k}", json.dumps(v), cfg.get("_origin", {}).get(f"{sec}.{k}", "default")))
        for key, env in TOOLS.items():
            rows.append((f"tools.{key}", os.environ.get(env) or "-", f"env {env}" if os.environ.get(env) else "default"))
        return rows
