"""fabtest shell: a Tcl session over the fabtest commands.

  fabtest shell                 a prompt
  fabtest -f flow.tcl           run a script; it stops at the first failing command, with the
                                file and line, and fabtest exits with that command's status
  fabtest shell -f flow.tcl -i  the script, then a prompt

Every fabtest command is a Tcl command with the arguments of the command line (route
--configs 24, sim --sample 2000, check clock --only 0-7); Tcl's own `info` keeps its name,
fabtest info is `fabric`. Session settings, in place of flags on every line:

  set_db root ~/runs/myfabric       where work dirs and runs go
  set_db project /path/to/project   as -C
  set_db run r1                     as -r
  set_db suite recommended          as --suite (run, route)
  set_db jobs 8   set_db sample 2000   set_db seed 1   set_db quiet 1
  get_db run                        a value ("" when not set); get_db: all of them

They last for the session only: nothing but the results is written. A command returns its
result as a Tcl dict (the --json fields), e.g. [dict get [report] coverage]; the result text
goes to stdout as on the command line. Tcl is the one Python ships (tkinter.Tcl(), no
window); Debian and Ubuntu have it in the package python3-tk.
"""
from __future__ import annotations

import sys

RENAMED = {"info": "fabric"}   # fabtest command: its name in the shell (Tcl has its own)


def _tcl(v):
    """A result value as a Tcl value: dicts as key / value lists."""
    if isinstance(v, dict):
        return tuple(x for k, val in v.items() for x in (str(k), _tcl(val)))
    if isinstance(v, (list, tuple)):
        return tuple(_tcl(x) for x in v)
    if v is None:
        return ""
    if isinstance(v, bool):
        return int(v)
    return v


def run(file: str | None, session: dict, interactive: bool = True) -> int:
    """The shell; its exit status."""
    try:
        import tkinter
    except ImportError:
        from fabtest.settings import Fail
        raise Fail("fabtest shell: this Python has no Tcl (tkinter): on Debian / Ubuntu `apt install "
                   "python3-tk` (the one-shot commands do not need it)", 4) from None
    from fabtest import cli, settings
    tcl = tkinter.Tcl()
    session = {k: v for k, v in session.items() if k in settings.SESSION_KEYS}
    state = {"status": 0}

    def fabtest(name, *args):
        data, status = cli.execute([name, *map(str, args)], session)
        if status:
            raise settings.Fail(f"fabtest {name}: failed (exit status {status})", status)
        return _tcl(data)

    def set_db(key=None, *value):
        if key not in settings.SESSION_KEYS or len(value) != 1:
            raise ValueError(f"set_db NAME VALUE, NAME one of: {', '.join(settings.SESSION_KEYS)}")
        if value[0] == "":
            session.pop(key, None)
        else:
            session[key] = value[0]
        return value[0]

    def get_db(key=None):
        if key is None:
            return _tcl(session)
        if key not in settings.SESSION_KEYS:
            raise ValueError(f"get_db NAME, NAME one of: {', '.join(settings.SESSION_KEYS)}")
        return session.get(key, "")

    def helptext(*args):
        if args:
            try:
                cli.execute([args[0], "-h"])
            except SystemExit:
                pass
            return ""
        print(__doc__)
        return ""

    funcs = {"set_db": set_db, "get_db": get_db, "help": helptext}

    def py(name, *args):
        """(1, result) or (0, error message): the Tcl proc of a command turns the second into
        a Tcl error, with its message, catchable, and with the script line in errorInfo."""
        state["status"] = 0
        try:
            return 1, (funcs[name](*args) if name in funcs else fabtest(name, *args))
        except SystemExit as e:   # a failed step
            state["status"] = getattr(e, "status", e.code if isinstance(e.code, int) else 1) or 1
            return 0, e.code if isinstance(e.code, str) else f"fabtest {name}: exit status {state['status']}"
        except ValueError as e:
            return 0, str(e)
        except Exception as e:   # the message, not an empty Tcl error
            state["status"] = 1
            return 0, f"fabtest {name}: {type(e).__name__}: {e}"

    tcl.createcommand("::fabtest_py", py)
    for n in [n for n in cli.CMDS if n not in cli.OLD] + list(funcs):
        tcl.eval("proc %s args { lassign [::fabtest_py %s {*}$args] ok val; "
                 "if {!$ok} { return -code error $val }; return $val }" % (RENAMED.get(n, n), n))
    if file:
        try:
            tcl.call("source", file)
        except tkinter.TclError as e:
            sys.stdout.flush()
            info = tcl.eval("set ::errorInfo") if tcl.eval("info exists ::errorInfo") == "1" else ""
            where = [ln.strip() for ln in info.splitlines() if ln.strip().startswith("(file")]
            print(f"{e}\n    {where[-1] if where else file}", file=sys.stderr)
            return state["status"] or 1
        if not interactive:
            return 0
    return _prompt(tcl, tkinter)


def _prompt(tcl, tkinter) -> int:
    try:
        import readline  # noqa: F401  (line editing and history for input())
    except ImportError:
        pass
    tty = sys.stdin.isatty()
    if tty:
        print("fabtest shell (Tcl): help, set_db NAME VALUE, exit")
    buf = ""
    while True:
        try:
            line = input(("fabtest> " if not buf else "       > ") if tty else "")
        except EOFError:
            return 0
        except KeyboardInterrupt:
            buf = ""
            print()
            continue
        buf += line + "\n"
        if tcl.eval("info complete {%s}" % buf.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")) != "1":
            continue
        cmd, buf = buf, ""
        try:
            out = tcl.eval(cmd)
        except tkinter.TclError as e:
            print(e, file=sys.stderr)
            continue
        except SystemExit as e:
            return e.code if isinstance(e.code, int) else 0
        except KeyboardInterrupt:
            print("interrupted", file=sys.stderr)
            continue
        if out and tty:
            print(out)
