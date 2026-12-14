"""
mydbg.py - validate a Python project you did not write line by line (for example one an AI wrote):
           step through, record and replay only the project's own code, skipping libraries (pandas, numpy, ...).

1) STEP (like pdb, but `s` never enters library code)
      python mydbg.py step my_model.py [script args...]
   or start from a point inside your code:   from mydbg import set_trace; set_trace()

   The target can be a script, a module, or an installed command (e.g. a CLI):
      python mydbg.py step my_model.py --year 2026
      python mydbg.py step -m mypkg.cli run --config cfg.yaml
      python mydbg.py step creditloss run --config cfg.yaml      (run from your project folder)

2) RECORD (clickable HTML report + every call's real inputs/outputs saved to disk)
      python mydbg.py record my_model.py [script args...]
      python mydbg.py record creditloss run --config config/eqb_public.yaml
         -> trace.html         open in a browser
         -> trace_calls/       one .pkl per call of your functions + index.csv
      options (put them BEFORE the script name):
        --out FILE        report file                          (default trace.html)
        --root DIR        what counts as "your code"           (default: script's folder)
        --max-calls N     calls per function recorded+saved    (default 20; 0 = all)
        --max-lines N     code lines shown per call            (default 2000)
        --all             record every call and every code line (the default; skips the question)
        --calls-only      FAST: record only calls + inputs/outputs, no code lines
        --detail A,B      calls only, plus code lines inside these functions/files (and what they call)
      With none of these three, mydbg asks at the start (when run in a terminal).
        --skip A,B        leave out files/functions (e.g. src/utils/trace.py,log);
                          calls made inside them are still recorded
        --max-mb N        don't save a single object bigger than N MB (default 200)
        --rows N          DataFrame preview rows in report     (default 5)

   Web apps (e.g. several Flask apps in code/<app>/app.py): start them all, each recorded,
      python mydbg.py record-apps code            (Ctrl+C when done -> mydbg_traces/<app>.html)
      options: --only a,b   --app-file NAME(S)   --out-dir DIR   --root DIR (default: the code folder)
               (the app file in each folder is found automatically: the .py file that creates a Flask
               app and starts it, in any subfolder; or list the files you run in Spyder:
               python mydbg.py record-apps f1/x.py f2/sub/y.py ...   or   --apps-file my_apps.txt)
               --out-dir DIR (where the reports go; default mydbg_traces in the folder you run from, or MYDBG_OUT_DIR)
               --sessions-dir DIR (where named sessions live; default next to the reports folder, or set
               MYDBG_SESSIONS_DIR)
               --cwd DIR (run every app in DIR, e.g. the project folder, if your code opens files
               relative to it; default: each app in its own folder, like Spyder)
               --session NAME (run saved session(s) instead of clicking: NAME, a,b, all, or no
               name to choose from the list); reports go to mydbg_traces/runs/NAME/
               and the recording options above
      Save the clicks of a recorded session, by name, as a script that repeats them without a browser:
      python mydbg.py make-script mydbg_traces --name NAME   -> mydbg_sessions/NAME/ (all browser requests)
      python mydbg.py sessions [project folder]                                 list saved sessions

3) REPLAY a saved call (in Python / Jupyter / Spyder):
      from mydbg import load_call, list_calls
      list_calls()                          # table of all saved calls
      c = load_call(7)                      # or load_call("trace_calls/00007_add_features.pkl")
      c.inputs      c.globals      c.output      c.raised
      c.rerun()                             # run the function again on the saved inputs
      c.rerun(lags=5)                       # ... with some inputs changed
      c.check()                             # rerun and compare with the saved output
      c.debug()                             # step through it in pdb with the saved inputs

pdb commands:  n next | s step in | r run to return | c continue | l / ll list
               p x / pp x print | b file:line | u/d up/down | w where | q quit
"""
import os
import sys
import pdb
import csv
import dis
import html
import time
import types
import pickle
import reprlib
import datetime
import importlib
import importlib.util
import itertools
import threading
from collections import Counter

_THIS = os.path.abspath(__file__)
# Windows + Anaconda (numpy/scipy built with Intel MKL): the Intel Fortran runtime installs its own Ctrl+C /
# Ctrl+Break handler that aborts the process at once ("forrtl: error (200): program aborting due to
# control-C event"), before mydbg can write the report. This switch tells it not to; it must be set before
# numpy/scipy are imported, so it is set here, when mydbg starts.
os.environ.setdefault("FOR_DISABLE_CONSOLE_CTRL_HANDLER", "1")
_EXCLUDE = ("site-packages", "dist-packages", f"{os.sep}.venv{os.sep}",
            f"{os.sep}venv{os.sep}", f"{os.sep}env{os.sep}")
_CO_VARARGS, _CO_VARKW = 0x04, 0x08
_CO_GENLIKE = 0x20 | 0x80 | 0x200          # generator / coroutine / async generator


class _Filter:
    def __init__(self, root, also=()):
        # normcase: on Windows the same file can show up as C:\Users\... and c:\users\...
        self.root = os.path.normcase(os.path.abspath(root)).rstrip(os.sep) + os.sep
        self.also = {os.path.normcase(os.path.abspath(f)) for f in also if f}
        self._cache = {}

    def __call__(self, filename):
        r = self._cache.get(filename)
        if r is None:
            f = os.path.normcase(os.path.abspath(filename))
            if filename.startswith("<") or f == os.path.normcase(_THIS):
                r = False                          # <frozen ...>, <string>
            elif f in self.also:
                r = True                           # e.g. the file of the function you replay
            elif not f.startswith(self.root):
                r = False                          # outside root
            else:
                rel = os.sep + f[len(self.root):]
                r = not any(x in rel for x in _EXCLUDE)
            self._cache[filename] = r
        return r


# ---------------------------------------------------------------- step mode
_BANNER = ("[mydbg] debugger: n next line | n 5 five lines | s step into | fin finish this function | "
           "loop finish this loop | to 42 run to line 42 | c continue | v show variables | "
           "watch x stop when x changes | p x print | q quit | cmds all commands")

_LOOP_CACHE = {}


def _innermost_loop(frame):
    """The innermost for/while loop (ast node) around the frame's current line, inside its function."""
    import ast
    fn = frame.f_code.co_filename
    try:
        mtime = os.path.getmtime(fn)
    except OSError:
        return None
    key = (fn, mtime)
    if key not in _LOOP_CACHE:
        try:
            with open(fn, encoding="utf-8") as f:
                tree = ast.parse(f.read(), fn)
        except (OSError, SyntaxError):
            return None
        _LOOP_CACHE[key] = [n for n in ast.walk(tree) if isinstance(n, (ast.For, ast.While, ast.AsyncFor))]
    code = frame.f_code
    lines = [ln for _, _, ln in code.co_lines() if ln] if hasattr(code, "co_lines") else [code.co_firstlineno]
    lo, hi = code.co_firstlineno, max(lines or [code.co_firstlineno])
    cur = frame.f_lineno
    inside = [n for n in _LOOP_CACHE[key] if n.lineno <= cur <= n.end_lineno and lo <= n.lineno <= hi]
    return max(inside, key=lambda n: n.lineno) if inside else None


class ProjectPdb(pdb.Pdb):
    """pdb that only ever stops in files under `root`, with extra commands:
    fin (finish function), loop (finish loop), to N, n N, v (variables), watch x."""

    def __init__(self, root, also=(), **kw):
        super().__init__(**kw)
        self._mine = _Filter(root, also)
        self._finish_frame = None
        self._count, self._count_frame = 0, None
        self._watch, self._watch_frame, self._watching = {}, None, False

    def stop_here(self, frame):
        if not self._mine(frame.f_code.co_filename):
            return False
        return super().stop_here(frame)

    # -- events
    def user_call(self, frame, argument_list):
        return          # `s` lands on the function's first line, without a separate --Call-- stop

    def user_line(self, frame):
        if self._count > 0:                                   # `n 5`
            if frame is self._count_frame:
                self._count -= 1
                self.set_next(frame)
                return
            self._count = 0                                   # left the function: stop here
        if self._watching:                                    # `watch x` + `c`
            if frame is not self._watch_frame or not self._watch_changed(frame):
                self.set_step()
                return
            self._watching = False
        super().user_line(frame)

    def user_return(self, frame, return_value):
        if self._finish_frame is frame:                       # `fin`
            self._finish_frame = None
            self.message(f"finished {frame.f_code.co_name}() -> {_short(return_value, 300)}")
            self.set_step()                                   # stop at the next line of your code (the caller)
            return
        if self._watching:
            if frame is self._watch_frame:
                self._watching = False
                self.message(f"{frame.f_code.co_name}() finished without the watched values changing; "
                             f"returned {_short(return_value, 200)}")
                self._watch, self._watch_frame = {}, None
            else:
                self.set_step()
                return
        super().user_return(frame, return_value)

    # -- commands
    def do_cmds(self, arg):
        """cmds: list mydbg's extra commands."""
        self.message("\n".join([
            "  n            next line (does not go into calls)",
            "  n 5          run the next 5 lines of this function",
            "  s            step into the call on this line (your code only)",
            "  fin          finish this function: show what it returns, stop back in the caller",
            "  loop         finish the loop you are in: stop at the first line after it",
            "  to 42        run until line 42 of this function",
            "  c            continue to the next breakpoint (or, after `watch`, until a value changes)",
            "  v            show this function's variables, one line each",
            "  watch x, df.shape   stop (with `c`) when any of these changes in this function; `unwatch` to clear",
            "  p x / pp x   print a value       l / ll   show code       w   where am I    u / d  up / down",
            "  b 42         breakpoint at line 42                        q   quit",
        ]))

    def do_next(self, arg):
        """n [N]: run the next line, or the next N lines of this function."""
        if arg.strip():
            try:
                n = int(arg)
            except ValueError:
                self.error("usage: n or n 5")
                return
            if n > 1:
                self._count, self._count_frame = n - 1, self.curframe
        return super().do_next("")
    do_n = do_next

    def do_finish(self, arg):
        """fin: finish this function, show what it returns, and stop back in the caller."""
        self._finish_frame = self.curframe
        self.set_return(self.curframe)
        return 1
    do_fin = do_finish

    def do_loop(self, arg):
        """loop: finish the innermost loop you are in, and stop at the first line after it."""
        node = _innermost_loop(self.curframe)
        if node is None:
            self.error("not inside a for/while loop here (use `fin` to finish the function)")
            return
        kind = "while" if node.__class__.__name__ == "While" else "for"
        self.message(f"finishing the {kind} loop on line {node.lineno} (lines {node.lineno}-{node.end_lineno})")
        self.set_until(self.curframe, node.end_lineno + 1)
        return 1
    do_fl = do_loop

    def do_to(self, arg):
        """to N: run until line N of this function (or until it returns)."""
        try:
            n = int(arg)
        except ValueError:
            self.error("usage: to 42")
            return
        self.set_until(self.curframe, n)
        return 1

    def do_v(self, arg):
        """v: show this function's variables, one line each (DataFrames as shape + columns)."""
        loc = self.curframe_locals if hasattr(self, "curframe_locals") else self.curframe.f_locals
        rows = [(k, val) for k, val in loc.items() if _interesting(k, val)]
        if not rows:
            self.message("(no variables)")
        w = max((len(k) for k, _ in rows), default=0)
        for k, val in rows:
            self.message(f"  {k.ljust(w)} = {_short(val, 160)}")
    do_vars = do_v

    def _watch_eval(self, frame, expr):
        try:
            return _short(eval(expr, frame.f_globals, frame.f_locals), 200)
        except Exception as e:
            return f"<{type(e).__name__}>"

    def _watch_changed(self, frame):
        changed = False
        for expr, old in list(self._watch.items()):
            new = self._watch_eval(frame, expr)
            if new != old:
                self.message(f"watch: {expr} changed just before line {frame.f_lineno}\n    was {old}\n    now {new}")
                self._watch[expr] = new
                changed = True
        return changed

    def do_watch(self, arg):
        """watch x[, y, df.shape]: with `c`, stop when any of these changes in this function."""
        if not arg.strip():
            self.message("watching: " + (", ".join(self._watch) or "(nothing)"))
            return
        if self._watch_frame is not self.curframe:
            self._watch = {}
        self._watch_frame = self.curframe
        for expr in [x.strip() for x in arg.split(",") if x.strip()]:
            self._watch[expr] = self._watch_eval(self.curframe, expr)
            self.message(f"watching {expr} = {self._watch[expr]}")
        self.message("now type c: it stops when a watched value changes")

    def do_unwatch(self, arg):
        """unwatch: stop watching."""
        self._watch, self._watch_frame, self._watching = {}, None, False
        self.message("not watching anything")

    def do_continue(self, arg):
        if self._watch and self._watch_frame is not None:
            self._watching = True
            self.set_step()
            return 1
        return super().do_continue(arg)
    do_c = do_cont = do_continue


def set_trace(root=None):
    frame = sys._getframe().f_back
    root = root or os.path.dirname(os.path.abspath(frame.f_code.co_filename))
    print(_BANNER)
    ProjectPdb(root).set_trace(frame)


# ------------------------------------------------------------ value display
def _short(v, maxlen=120):
    """One-line summary of any value (never prints a whole DataFrame)."""
    try:
        if isinstance(v, Unsaved):
            return repr(v)
        mod = type(v).__module__
        if mod.startswith("pandas"):
            if hasattr(v, "columns"):
                cols = list(v.columns)
                more = f" +{len(cols) - 8}" if len(cols) > 8 else ""
                return f"DataFrame{v.shape} cols={cols[:8]}{more}"
            if hasattr(v, "dtype") and hasattr(v, "shape"):
                return f"{type(v).__name__}{v.shape} dtype={v.dtype} head={list(getattr(v, 'iloc', v)[:3])}"
        if mod.startswith("numpy") and getattr(v, "shape", ()) != ():
            return f"ndarray{v.shape} dtype={v.dtype}"
        r = reprlib.Repr()
        r.maxstring = r.maxother = maxlen
        r.maxlist = r.maxdict = r.maxtuple = r.maxset = 8
        s = r.repr(v)
    except Exception as e:
        s = f"<repr failed: {type(e).__name__}>"
    return s if len(s) <= maxlen else s[:maxlen] + "..."


def _value_html(v, rows):
    """Summary + (for tables/arrays) a click-to-open preview, captured NOW."""
    summary = html.escape(_short(v, 200))
    preview = None
    try:
        mod = type(v).__module__
        if mod.startswith("pandas") and hasattr(v, "head"):
            obj = v.to_frame() if not hasattr(v, "columns") else v
            obj = obj.iloc[:rows, :15]
            preview = obj.to_html(border=0, classes="df", max_cols=15)
            if hasattr(v, "dtypes") and hasattr(v, "columns"):
                dt = ", ".join(f"{c}: {t}" for c, t in list(v.dtypes.items())[:15])
                preview += f'<div class="dtypes">dtypes: {html.escape(dt)}</div>'
        elif mod.startswith("numpy") and getattr(v, "ndim", 0) >= 1:
            import numpy as np
            preview = "<pre>" + html.escape(np.array2string(v[:rows], threshold=60, max_line_width=110)) + "</pre>"
        elif isinstance(v, (dict, list, tuple, set)) and len(v) > 8:
            import pprint
            txt = pprint.pformat(v if not isinstance(v, dict) else dict(list(v.items())[:30]),
                                 width=100, compact=True)
            preview = "<pre>" + html.escape(txt[:3000]) + "</pre>"
    except Exception:
        preview = None
    if preview:
        return f'<details class="val"><summary><code>{summary}</code></summary>{preview}</details>'
    return f"<code>{summary}</code>"


# ---------------------------------------------------------- saving values
class Unsaved:
    """Placeholder for a value that could not be pickled (open file, DB connection, lambda, ...).
    For a function, `code` = (file, first line, qualname), so replay can stand in for it."""

    def __init__(self, text, code=None):
        self.text = text
        self.code = code

    def __repr__(self):
        return f"<not saved: {self.text}>"

    def __getattr__(self, name):                 # used during replay: say clearly what is missing
        if name.startswith("__"):
            raise AttributeError(name)
        raise NotSaved(f"{self.text} was not saved, so .{name} can't be used in replay. "
                       f"Set it first, e.g.  s = c.inputs['self'];  s.<that attribute> = ...;  c.rerun(self=s)")

    def __call__(self, *a, **k):
        raise NotSaved(f"{self.text} was not saved, so it can't be called in replay. Pass it yourself in rerun(...)")


class NotSaved(AttributeError):
    """A replayed call used a value that could not be saved during the recording."""


class _Partial:
    """An object saved attribute by attribute, each attribute in its own pickle: an attribute that can't be
    saved (a DB connection, a lock) or can't be loaded later (e.g. a function that no longer exists, or a
    package version that differs) is missing on its own, the rest of the object still loads."""

    def __init__(self, cls, blobs):
        self.cls, self.blobs = cls, blobs

    def __reduce__(self):
        return _restore_partial_blobs, (self.cls, self.blobs)


_LOADING = threading.local()          # the call being loaded, so attributes load the same way as the rest


def _restore_partial(cls, state):     # recordings made before attributes were saved one by one
    obj = cls.__new__(cls)
    try:
        obj.__dict__.update(state)
    except Exception:
        for k, v in state.items():
            try:
                object.__setattr__(obj, k, v)
            except Exception:
                pass
    return obj


def _restore_partial_blobs(cls, blobs):
    import io as _io
    meta = getattr(_LOADING, "meta", None)
    state = {}
    for k, b in blobs.items():
        try:
            state[k] = _Unpickler(_io.BytesIO(b), meta).load() if meta is not None else pickle.loads(b)
        except Exception as e:
            state[k] = Unsaved(f"{cls.__name__}.{k} could not be loaded here - {type(e).__name__}: {e}")
    return _restore_partial(cls, state)


class _JinjaEnv:
    """A Jinja2 Environment can't be pickled (it holds functions such as escape and a compiled-template cache).
    Saved as a recipe instead: its loader folders and options; rebuilt when replaying."""

    def __init__(self, env):
        loader = env.loader
        self.loader = None
        if loader is not None and type(loader).__name__ == "FileSystemLoader":
            self.loader = ("fs", [os.path.abspath(p) for p in loader.searchpath], getattr(loader, "encoding", "utf-8"))
        elif loader is not None and type(loader).__name__ == "PackageLoader":
            self.loader = ("pkg", loader.package_name, getattr(loader, "package_path", "templates"))
        ae = env.autoescape
        self.opts = {"autoescape": ae if isinstance(ae, bool) else True}
        for k in ("trim_blocks", "lstrip_blocks", "keep_trailing_newline", "block_start_string", "block_end_string",
                  "variable_start_string", "variable_end_string", "comment_start_string", "comment_end_string",
                  "line_statement_prefix", "line_comment_prefix", "newline_sequence", "optimized", "cache_size"):
            if hasattr(env, k):
                self.opts[k] = getattr(env, k)
        self.extras = {}
        for kind in ("filters", "globals", "tests"):
            base = __import__("jinja2").Environment()
            d = {}
            for k, f in getattr(env, kind).items():
                if k in getattr(base, kind) and getattr(base, kind)[k] is f:
                    continue                                    # Jinja's own
                try:
                    pickle.dumps(f, protocol=pickle.HIGHEST_PROTOCOL)
                    d[k] = f
                except Exception:
                    pass
            self.extras[kind] = d

    def __reduce__(self):
        return _restore_jinja_env, (self.loader, self.opts, self.extras)


def _restore_jinja_env(loader, opts, extras):
    import jinja2
    if loader and loader[0] == "fs":
        ld = jinja2.FileSystemLoader(loader[1], encoding=loader[2])
    elif loader and loader[0] == "pkg":
        ld = jinja2.PackageLoader(loader[1], loader[2])
    else:
        ld = None
    env = jinja2.Environment(loader=ld, **opts)
    for kind, d in (extras or {}).items():
        getattr(env, kind).update(d)
    return env


def _special(val):
    """A value that can't be pickled but can be rebuilt from a recipe, or None."""
    if type(val).__module__.startswith("jinja2") and type(val).__name__ in ("Environment", "SandboxedEnvironment") \
            or any(c.__module__.startswith("jinja2") and c.__name__ == "Environment" for c in type(val).__mro__):
        try:
            return _JinjaEnv(val)
        except Exception:
            return None
    return None


def _partial(v, depth=0, path="self"):
    """_Partial for an object with attributes, or None."""
    if depth > 3 or isinstance(v, (type, types.ModuleType, types.FunctionType, types.MethodType,
                                   types.BuiltinFunctionType)) or not isinstance(getattr(v, "__dict__", None), dict):
        return None
    cls = type(v)
    try:
        pickle.dumps(cls, protocol=pickle.HIGHEST_PROTOCOL)              # the class itself can be found again
    except Exception:
        return None
    blobs = {}
    for k, val in list(vars(v).items()):
        err = None
        try:
            if _special(val) is None:
                blobs[k] = pickle.dumps(val, protocol=pickle.HIGHEST_PROTOCOL)
                continue
        except Exception as e:
            err = e
        sp = _special(val)                                    # e.g. a Jinja2 Environment: save how to rebuild it
        if sp is not None:
            try:
                blobs[k] = pickle.dumps(sp, protocol=pickle.HIGHEST_PROTOCOL)
                continue
            except Exception:
                pass
        try:
            import cloudpickle                                # lambdas / nested functions, if installed
            blobs[k] = cloudpickle.dumps(val, protocol=pickle.HIGHEST_PROTOCOL)
            continue
        except Exception:
            pass
        sub = _partial(val, depth + 1, f"{path}.{k}")
        if sub is not None:
            try:
                blobs[k] = pickle.dumps(sub, protocol=pickle.HIGHEST_PROTOCOL)
                continue
            except Exception:
                pass
        blobs[k] = pickle.dumps(Unsaved(f"{path}.{k} ({_short(val, 60)}, {type(err).__name__ if err else 'not saved'})",
                                        code=_code_ref(val)),
                                protocol=pickle.HIGHEST_PROTOCOL)
    return _Partial(cls, blobs)


def _dumps_dict(d):
    """Pickle a {name: value} dict NOW (snapshot); unpicklable items become Unsaved."""
    try:
        return pickle.dumps(d, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception:
        safe = {}
        for k, v in d.items():
            try:
                pickle.dumps(v, protocol=pickle.HIGHEST_PROTOCOL)
                safe[k] = v
            except Exception as e:
                safe[k] = Unsaved(f"{_short(v, 80)} ({type(e).__name__})")
        return pickle.dumps(safe, protocol=pickle.HIGHEST_PROTOCOL)


_QN_CACHE = {}


def _source_qualnames(file):
    """{(name, first line): full name} for every function and class in a source file, e.g.
    ('stressed', 17) -> 'run.<locals>.stressed'. Used on Python 3.10, whose code objects lack it."""
    try:
        key = (file, os.path.getmtime(file))
    except OSError:
        return {}
    if key not in _QN_CACHE:
        out = {}
        try:
            with open(file, encoding="utf-8") as f:
                top = compile(f.read(), file, "exec")
        except (OSError, SyntaxError, ValueError):
            top = None

        def walk(c, prefix, in_function):
            for k in c.co_consts:
                if isinstance(k, types.CodeType) and not k.co_name.startswith("<") or \
                        isinstance(k, types.CodeType) and k.co_name == "<lambda>":
                    qn = prefix + ("<locals>." if in_function else "") + k.co_name
                    out[(k.co_name, k.co_firstlineno)] = qn
                    walk(k, qn + ".", bool(k.co_flags & 0x01))
        if top is not None:
            walk(top, "", False)
        _QN_CACHE[key] = out
    return _QN_CACHE[key]


def _frame_qualname(frame):
    """Full name of the running function, e.g. 'StepCache.run' or 'run.<locals>.stressed'."""
    code = frame.f_code
    qn = getattr(code, "co_qualname", None)                   # Python 3.11+
    if qn:
        return qn
    qn = _source_qualnames(code.co_filename).get((code.co_name, code.co_firstlineno))
    return qn or code.co_name


_VIEW_CODES = {}


def _web_request(code):
    """If `code` is a Flask route function handling a web request right now: what the browser sent
    (method, path, query, body), so replay can recreate the request. None otherwise."""
    fl = sys.modules.get("flask")
    if fl is None:
        return None
    try:
        if not fl.has_request_context():
            return None
        app = fl.current_app._get_current_object()
        views = app.view_functions
        cached = _VIEW_CODES.get(id(app))
        if cached is None or cached[0] != len(views):
            import inspect
            cached = _VIEW_CODES[id(app)] = (len(views), {getattr(inspect.unwrap(v), "__code__", None)
                                                          for v in views.values()})
        if code not in cached[1]:
            return None
        r = fl.request
        body = r.get_data(cache=True)
        preview = (r.get_json(silent=True) if r.is_json else None) or (r.form.to_dict() if r.form else None) \
            or body[:500].decode("utf-8", "replace")
        return {"method": r.method, "path": r.path, "query": r.query_string.decode("utf-8", "replace"),
                "content_type": r.content_type, "body": body, "body_preview": preview}
    except Exception:
        return None


def _code_ref(v):
    """(file, first line, qualname) of a Python function / method, else None."""
    code = getattr(v, "__code__", None) or getattr(getattr(v, "__func__", None), "__code__", None)
    if code is None:
        return None
    qn = getattr(v, "__qualname__", None) or getattr(getattr(v, "__func__", None), "__qualname__", None)
    return (os.path.abspath(code.co_filename), code.co_firstlineno, qn or code.co_name)


def _dump_value(v):
    try:
        return pickle.dumps(v, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception as e:
        err = e
    try:                                   # lambdas / nested functions: cloudpickle can save them, if installed
        import cloudpickle
        return cloudpickle.dumps(v, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception:
        pass
    why = ""
    try:                                   # an object holding e.g. a connection: save what can be saved
        part = _partial(v)
        if part is not None:
            return pickle.dumps(part, protocol=pickle.HIGHEST_PROTOCOL)
        cls = type(v)
        if not isinstance(getattr(v, "__dict__", None), dict):
            why = f"; {cls.__name__} has no attributes to save one by one"
        else:
            why = (f"; its class {cls.__qualname__} can't be found by name later"
                   + (" (it is defined inside a function: move it to the top level of its file)"
                      if "<locals>" in cls.__qualname__ else f" (module {cls.__module__})"))
    except Exception as e2:
        why = f"; saving it attribute by attribute failed too: {type(e2).__name__}: {e2}"
    ref = _code_ref(v)
    what = f"function {ref[2]} ({os.path.basename(ref[0])}:{ref[1]})" if ref else _short(v, 80) + why
    return pickle.dumps(Unsaved(f"{what} - {type(err).__name__}", code=ref), protocol=pickle.HIGHEST_PROTOCOL)


_GLOBAL_CACHE = {}


def _global_names(code):
    """Names a function reads as globals (incl. inside its comprehensions/lambdas)."""
    r = _GLOBAL_CACHE.get(code)
    if r is None:
        names = set()
        stack = [code]
        while stack:
            c = stack.pop()
            for ins in dis.get_instructions(c):
                if ins.opname in ("LOAD_GLOBAL", "LOAD_NAME") and isinstance(ins.argval, str):
                    names.add(ins.argval)
            stack.extend(k for k in c.co_consts if isinstance(k, types.CodeType))
        r = _GLOBAL_CACHE[code] = tuple(sorted(names))
    return r


def _is_data(v):
    return not (isinstance(v, (types.ModuleType, type)) or callable(v))


# -------------------------------------------------------------- record mode
class _Node:
    __slots__ = ("name", "file", "lineno", "hidden", "args", "globs", "ret", "items",
                 "t0", "t1", "pending_exc", "raised", "snap", "last_line",
                 "nlines", "skipped_lines", "skipped_calls",
                 "cid", "parent_cid", "meta", "in_bytes", "pkl", "detailed")

    def __init__(self, name, file, lineno, hidden):
        self.name, self.file, self.lineno, self.hidden = name, file, lineno, hidden
        self.args, self.globs, self.ret, self.items = [], [], None, []
        self.t0, self.t1 = time.perf_counter(), None
        self.pending_exc, self.raised = None, None
        self.snap, self.last_line = {}, None
        self.nlines, self.skipped_lines = 0, 0
        self.skipped_calls = Counter()
        self.cid = self.parent_cid = self.meta = self.in_bytes = self.pkl = None
        self.detailed = False


_IMMUTABLE = {int, float, complex, bool, str, bytes, type(None), tuple, frozenset, range}


def _interesting(k, v):
    return (not (k.startswith("__") and k.endswith("__"))
            and type(v).__name__ not in ("module", "function", "type", "builtin_function_or_method"))


class Recorder:
    @property
    def stack(self):
        st = getattr(self._tls, "stack", None)
        if st is None:
            st = self._tls.stack = []
        return st

    def __init__(self, root, script, data_dir, max_calls=20, max_lines=2000, rows=5, max_mb=200,
                 title=None, main_module=None):
        self.mine = _Filter(root)
        self.root = os.path.abspath(root)
        self.script = os.path.abspath(script) if script else None
        self.title = title or os.path.basename(script or "")
        self.main_module = main_module
        self.data_dir = os.path.abspath(data_dir)
        self.max_calls, self.max_lines, self.rows = max_calls, max_lines, rows
        self.max_bytes = max_mb * 1024 * 1024
        self.obj_dir = os.path.join(self.data_dir, "objects")
        os.makedirs(self.obj_dir, exist_ok=True)
        self.stored, self.bytes_written = set(), 0
        self._tls = threading.local()          # each thread (e.g. each web request) has its own call stack
        self.roots = []
        self._ids = itertools.count(1)
        self.counts = Counter()
        self.src = {}
        self.next_id = 1
        self.calls_only = False
        self.skip, self._skip_cache = [], {}
        self.detail, self._detail_cache = [], {}
        self.t_start = self.last_progress = time.perf_counter()
        self.nevents = 0
        self.index = []

    # -- helpers
    def _line(self, fn, n):
        if fn not in self.src:
            try:
                with open(fn, encoding="utf-8", errors="replace") as f:
                    self.src[fn] = f.read().splitlines()
            except OSError:
                self.src[fn] = []
        L = self.src[fn]
        return L[n - 1].rstrip() if 0 < n <= len(L) else ""

    def _snap(self, frame, old=None):
        """{name: (id, summary)}; an unchanged immutable value is not summarised again."""
        new = {}
        for k, v in frame.f_locals.items():
            if not _interesting(k, v):
                continue
            o = old.get(k) if old else None
            if o is not None and o[0] == id(v) and type(v) in _IMMUTABLE:
                new[k] = o
            else:
                new[k] = (id(v), _short(v))
        return new

    def _diff(self, node, frame):
        new = self._snap(frame, node.snap)
        if node.last_line is not None:
            for k, v in new.items():
                o = node.snap.get(k)
                if o is None or o[1] != v[1]:
                    node.last_line[3].append((k, v[1]))
        node.snap = new

    def _progress(self, frame, force=False):
        now = time.perf_counter()
        if force or now - self.last_progress >= 5:
            self.last_progress = now
            code = frame.f_code
            msg = (f"[mydbg] {now - self.t_start:6.0f}s | {self.next_id - 1:,} calls recorded | "
                   f"now in {code.co_name} ({os.path.basename(code.co_filename)}:{frame.f_lineno})")
            if sys.stderr.isatty():
                sys.stderr.write("\r" + msg[:150].ljust(150))
            else:
                sys.stderr.write(msg + "\n")
            sys.stderr.flush()

    def _capture_call(self, node, frame, parent):
        """Snapshot inputs (and globals the function reads) at call time."""
        co = frame.f_code
        n = (co.co_argcount + co.co_kwonlyargcount
             + bool(co.co_flags & _CO_VARARGS) + bool(co.co_flags & _CO_VARKW))
        names = co.co_varnames[:n]
        loc = frame.f_locals
        inputs = {k: loc[k] for k in names if k in loc}
        g = frame.f_globals
        globs = {k: g[k] for k in _global_names(co)
                 if k in g and not k.startswith("__") and _is_data(g[k])}
        node.args = [(k, _short(v, 40), _value_html(v, self.rows)) for k, v in inputs.items()]
        node.globs = [(k, _value_html(v, self.rows)) for k, v in globs.items()]
        outer = {k: loc[k] for k in co.co_freevars if k in loc}      # closure variables (nested functions)
        node.globs += [(k, _value_html(v, self.rows), "outer") for k, v in outer.items()]
        req = _web_request(co)                                     # a Flask route handling a web request
        if req:
            node.globs.append(("request", f"<code>{html.escape(req['method'] + ' ' + req['path'])}</code> "
                                          f"{_value_html(req['body_preview'], self.rows)}", "web"))
        node.cid = next(self._ids)
        self.next_id = node.cid + 1
        node.parent_cid = parent.cid if parent else None
        if co.co_flags & _CO_GENLIKE:
            return                                    # generator resumes are not real calls
        node.meta = {
            "id": node.cid, "name": co.co_name, "qualname": _frame_qualname(frame),
            "module": g.get("__name__"), "file": os.path.abspath(co.co_filename),
            "line": co.co_firstlineno, "root": self.root, "script": self.script, "main_module": self.main_module,
            "argcount": co.co_argcount, "posonly": co.co_posonlyargcount,
            "kwonly": co.co_kwonlyargcount,
            "varargs": bool(co.co_flags & _CO_VARARGS), "varkw": bool(co.co_flags & _CO_VARKW),
            "names": list(names), "parent": node.parent_cid,
            "web_request": {k: v for k, v in req.items() if k != "body_preview"} if req else None,
            "python": sys.version.split()[0],
            "sys_path": self._project_paths(), "cwd": os.getcwd(),
            # where each function input is defined, so replay can stand in for it if it can't be loaded
            "refs": {k: r for k, r in ((k, _code_ref(v)) for k, v in inputs.items()) if r},
        }
        node.in_bytes = ({k: self._store(v) for k, v in inputs.items()},
                         {k: self._store(v) for k, v in globs.items()},
                         {k: self._store(v) for k, v in outer.items()})

    def _project_paths(self):
        """The folders on sys.path during the recording that hold your code (not Python's own or installed
        packages), so replay can import e.g. app.service.x the same way."""
        key = tuple(sys.path)
        if getattr(self, "_paths_key", None) != key:
            skip = {os.path.abspath(p) for p in (sys.prefix, sys.base_prefix, sys.exec_prefix)}
            out = []
            for p in sys.path:
                ap = os.path.abspath(p or os.getcwd())
                if not os.path.isdir(ap) or "site-packages" in ap or "dist-packages" in ap \
                        or any(ap == k or ap.startswith(k + os.sep) for k in skip) or ap in out:
                    continue
                out.append(ap)
            self._paths_key, self._paths = key, out
        return self._paths

    def _dump_without_big_parts(self, v):
        """self (or another object) too big as a whole: save it without its biggest attributes."""
        try:
            state, total = {}, 0
            for k, val in vars(v).items():
                try:
                    n = len(_dump_value(val))
                except Exception:
                    n = 0
                if total + n > self.max_bytes:
                    state[k] = pickle.dumps(Unsaved(f"self.{k} ({_short(val, 60)}, {n / 1e6:.0f} MB, over the "
                                                    f"--max-mb limit; record with a bigger --max-mb to keep it)"))
                else:
                    state[k] = _dump_value(val)
                    total += n
            return pickle.dumps(_Partial(type(v), state), protocol=pickle.HIGHEST_PROTOCOL)
        except Exception:
            return None

    def _is_mine(self, v):
        """An instance of a class defined in your project's files."""
        cls = type(v)
        if isinstance(v, (type, types.ModuleType, types.FunctionType, types.MethodType)) \
                or not isinstance(getattr(v, "__dict__", None), dict) or hasattr(cls, "__slots__") \
                or any(c.__dict__.get(n) for c in cls.__mro__[:-1] for n in ("__getstate__", "__reduce__",
                                                                              "__reduce_ex__", "__setstate__")):
            return False
        mod = sys.modules.get(cls.__module__)
        f = getattr(mod, "__file__", None)
        return bool(f) and os.path.abspath(f).startswith(os.path.abspath(self.root).rstrip(os.sep) + os.sep)

    def _store(self, v):
        """Save one value under objects/<content hash>.pkl (identical objects are stored once)."""
        import hashlib
        b = None
        if self._is_mine(v):          # your own class (e.g. self): attribute by attribute, so one bad part
            try:                      # can't make the whole object unloadable
                part = _partial(v)
                if part is not None:
                    b = pickle.dumps(part, protocol=pickle.HIGHEST_PROTOCOL)
            except Exception:
                b = None
        if b is None:
            b = _dump_value(v)
        if len(b) > self.max_bytes and isinstance(getattr(v, "__dict__", None), dict) \
                and not isinstance(v, (type, types.ModuleType)):
            b = self._dump_without_big_parts(v) or b       # e.g. self holding a huge table: keep the rest
        if len(b) > self.max_bytes:
            b = pickle.dumps(Unsaved(f"{_short(v, 80)} ({len(b) / 1e6:.0f} MB, more than the {self.max_bytes / 1e6:.0f} "
                                     f"MB limit: record with a bigger --max-mb, e.g. --max-mb 2000)"))
        h = hashlib.blake2b(b, digest_size=16).hexdigest()
        if h not in self.stored:
            with open(os.path.join(self.obj_dir, h + ".pkl"), "wb") as f:
                f.write(b)
            self.stored.add(h)
            self.bytes_written += len(b)
        return h

    def _save_call(self, node, ret):
        if node.meta is None:
            return
        status = "raised" if node.raised else "ok"
        out_h = None if node.raised else self._store(ret)
        inp_h, glob_h, clo_h = node.in_bytes
        node.in_bytes = None
        meta = dict(node.meta, status=status, raised=node.raised,
                    ms=round((node.t1 - node.t0) * 1000, 3))
        safe = "".join(ch if ch.isalnum() or ch == "_" else "" for ch in node.name) or "fn"
        fname = f"{node.cid:05d}_{safe}.pkl"
        with open(os.path.join(self.data_dir, fname), "wb") as f:
            pickle.dump({"meta": meta, "format": 2, "inputs": inp_h, "globals": glob_h, "closure": clo_h,
                         "output": out_h},
                        f, protocol=pickle.HIGHEST_PROTOCOL)
        node.pkl = os.path.join(self.data_dir, fname)
        self.index.append({"id": node.cid, "function": meta["qualname"],
                           "file": os.path.relpath(meta["file"], self.root), "line": meta["line"],
                           "parent": node.parent_cid or "", "status": status, "ms": meta["ms"],
                           "pkl": fname if node.pkl else ""})

    # -- tracing
    def global_trace(self, frame, event, arg):
        """Safe wrapper: a problem inside mydbg must never reach your code. The call is just not recorded."""
        st = self.stack
        depth = len(st)
        try:
            return self._global_trace(frame, event, arg)
        except Exception as e:
            del st[depth:]                       # undo a half-started call
            self._internal_error(e, frame)
            return None

    def local_trace(self, frame, event, arg):
        st = self.stack
        depth = len(st)
        try:
            return self._local_trace(frame, event, arg)
        except Exception as e:
            if event == "return" and len(st) == depth and st:
                st.pop()                         # keep the call stack right
            self._internal_error(e, frame)
            return self.local_trace

    def _internal_error(self, e, frame):
        key = (type(e).__name__, str(e)[:80])
        self._errors = getattr(self, "_errors", {})
        self._errors[key] = self._errors.get(key, 0) + 1
        if self._errors[key] == 1 and len(self._errors) <= 5:
            print(f"[mydbg] note: could not record part of {frame.f_code.co_name}() "
                  f"({os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}): {type(e).__name__}: {e}. "
                  f"Your code is not affected; mydbg skips what it can't record.", file=sys.stderr)

    def _global_trace(self, frame, event, arg):
        if event != "call" or not self.mine(frame.f_code.co_filename):
            return None
        code = frame.f_code
        name = code.co_name
        if name.startswith("<") and name not in ("<module>", "<lambda>"):
            return None                 # genexpr / comprehension: transparent
        if name != "<module>" and not (code.co_flags & 0x01):
            return None                 # class body (not a real function call)
        if self.skip and self._skipped(code):
            return None                 # --skip: not shown, but calls made inside it still are
        # attach to the nearest call that is shown (a call hidden by --max-calls
        # does NOT hide the calls made inside it)
        parent = next((n for n in reversed(self.stack) if not n.hidden), None)
        hidden = False
        if name != "<module>":
            key = (code.co_filename, code.co_firstlineno, name)
            self.counts[key] += 1
            if self.max_calls and self.counts[key] > self.max_calls:
                hidden = True
                if parent:
                    parent.skipped_calls[name] += 1
        node = _Node(name, code.co_filename, code.co_firstlineno, hidden)
        # code lines: everywhere (default), nowhere (--calls-only), or only inside --detail matches
        if self.detail:
            caller = self.stack[-1] if self.stack else None
            node.detailed = bool((caller and caller.detailed) or self._match(code, self.detail, self._detail_cache))
        else:
            node.detailed = not self.calls_only
        lines_on = node.detailed and not hidden
        if not hidden:
            if name != "<module>":
                self._capture_call(node, frame, parent)
            node.snap = self._snap(frame) if lines_on else {}
            (parent.items if parent else self.roots).append(("call", node))
        self.stack.append(node)
        if not lines_on:
            frame.f_trace_lines = False        # no per-line events: much faster
        self._progress(frame)
        node.t0 = time.perf_counter()          # don't count our own pickling time
        return self.local_trace

    def _skipped(self, code):
        return self._match(code, self.skip, self._skip_cache)

    def _match(self, code, patterns, cache):
        """A pattern matches part of the file path (src/models/ardl.py, ardl.py) or a function name."""
        r = cache.get(code)
        if r is None:
            rel = os.path.relpath(code.co_filename, self.root).replace(os.sep, "/")
            qn = getattr(code, "co_qualname", code.co_name)
            r = cache[code] = any(p in rel or p == qn or p == code.co_name or qn.endswith("." + p)
                                  for p in patterns)
        return r

    def _local_trace(self, frame, event, arg):
        node = self.stack[-1]
        if node.hidden:
            if event == "return":
                self.stack.pop()
            return self.local_trace
        if event == "line":
            node.pending_exc = None
            self.nevents += 1
            if self.nevents % 2000 == 0:
                self._progress(frame)
            self._diff(node, frame)
            if node.nlines >= self.max_lines:
                node.skipped_lines += 1
                node.last_line = None
                frame.f_trace_lines = False    # stop line events for the rest of this call
            else:
                item = ["line", frame.f_lineno, self._line(frame.f_code.co_filename, frame.f_lineno), []]
                node.items.append(item)
                node.last_line = item
                node.nlines += 1
        elif event == "exception":
            if issubclass(arg[0], (StopIteration, StopAsyncIteration, GeneratorExit)):
                return self.local_trace        # normal end of a loop / generator, not an error
            node.pending_exc = arg
            node.items.append(("exc", f"{arg[0].__name__}: {_short(arg[1], 200)}"))
        elif event == "return":
            node.t1 = time.perf_counter()
            if node.detailed:
                self._diff(node, frame)
            pe = node.pending_exc
            if pe is not None and arg is not None:
                pe = node.pending_exc = None             # it returned a value, so the error was handled
            if pe is not None and issubclass(pe[0], SystemExit) and getattr(pe[1], "code", None) in (None, 0):
                pe = node.pending_exc = None             # normal sys.exit(0) of a CLI, not an error
                node.items.pop() if node.items and node.items[-1][0] == "exc" else None
            if pe is not None:
                node.raised = f"{node.pending_exc[0].__name__}: {_short(node.pending_exc[1], 200)}"
            elif node.name != "<module>":
                node.ret = (_short(arg, 40), _value_html(arg, self.rows))
            self._save_call(node, arg)
            self.stack.pop()
        return self.local_trace

    # -- outputs
    def write_index(self):
        with open(os.path.join(self.data_dir, "index.csv"), "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["id", "function", "file", "line", "parent", "status", "ms", "pkl"])
            w.writeheader()
            w.writerows(sorted(self.index, key=lambda r: r["id"]))

    def _rel(self, fn):
        return os.path.relpath(fn, self.root)

    def _render(self, n, out, depth):
        e = html.escape
        dur = ""
        if n.t1 is not None:
            ms = (n.t1 - n.t0) * 1000
            dur = f"{ms:.1f} ms" if ms < 1000 else f"{ms / 1000:.2f} s"
        tag = f'<span class="cid">#{n.cid}</span> ' if n.cid else ""
        if n.name == "<module>":
            title = f'<span class="fn">{e(self._rel(n.file))}</span>'
        else:
            args = ", ".join(f'{e(k)}=<span class="a">{e(s)}</span>' for k, s, _ in n.args)
            if n.raised:
                res = f'<span class="raise">raised {e(n.raised.split(":")[0])}</span>'
            elif n.ret:
                res = f'<span class="ret">{e(n.ret[0])}</span>'
            else:
                res = '<span class="ret">(still running)</span>'
            title = f'{tag}<span class="fn">{e(n.name)}</span>({args}) <span class="arrow">→</span> {res}'
        cls = "call err" if n.raised else "call"
        is_open = " open" if depth == 0 else ""
        anchor = f' id="c{n.cid}"' if n.cid else ""
        out.append(f'<details class="{cls}"{anchor}{is_open}><summary>{title}'
                   f'<span class="meta">{e(self._rel(n.file))}:{n.lineno} · {dur}</span></summary><div class="body">')

        # 1) what went in and what came out -- first, so you don't have to read the whole function
        if n.args or n.globs:
            out.append('<table class="io"><tr><th colspan=2>INPUTS</th></tr>')
            for k, _, h in n.args:
                out.append(f"<tr><td class=k>{e(k)}</td><td>{h}</td></tr>")
            for k, h, *tag in n.globs:
                label = {"outer": "from enclosing function", "web": "what the browser sent"}.get(
                    tag[0] if tag else "", "global")
                out.append(f'<tr><td class=k>{e(k)} <span class="gl">{label}</span></td><td>{h}</td></tr>')
            out.append("</table>")
        if n.name != "<module>":
            out.append('<table class="io out"><tr><th colspan=2>OUTPUT</th></tr>')
            if n.raised:
                out.append(f'<tr><td class=k>raised</td><td><code class="raise">{e(n.raised)}</code></td></tr>')
            elif n.ret:
                out.append(f"<tr><td class=k>return</td><td>{n.ret[1]}</td></tr>")
            if n.pkl:
                snippet = f'c = load_call(r"{n.pkl}")'
                out.append(f'<tr><td class=k>replay</td><td><code class="rp">{e(snippet)}</code>'
                           f'<button class="cp" onclick="cp(this)">copy</button></td></tr>')
            out.append("</table>")

        # 2) the calls it made, in order
        calls = [it[1] for it in n.items if it[0] == "call"]
        lines = [it for it in n.items if it[0] == "line"]
        excs = [it for it in n.items if it[0] == "exc"]
        if calls or n.skipped_calls:
            out.append(f'<div class="sec">CALLS MADE ({len(calls)})</div>')
            for c in calls:
                self._render(c, out, depth + 1)
            for fn_name, c in n.skipped_calls.items():
                out.append(f'<div class="note">… {c:,} more calls to {e(fn_name)}() not recorded (--max-calls)</div>')
        if excs and not lines:
            for it in excs:
                out.append(f'<div class="exc">⚠ {e(it[1])}</div>')

        # 3) the code, line by line -- folded; open it only when you need it
        if lines:
            out.append(f'<details class="code"><summary>Code, line by line ({len(lines)} lines)</summary>')
            for it in n.items:
                kind = it[0]
                if kind == "call":
                    c = it[1]
                    out.append(f'<div class="callref"><a href="#c{c.cid}" onclick="return go({c.cid})">'
                               f'↳ #{c.cid} {e(c.name)}()</a> <span class="mut">(shown above)</span></div>')
                elif kind == "line":
                    _, no, src, ch = it
                    chs = "".join(f'<div class="chg">{e(k)} = {e(v)}</div>' for k, v in ch)
                    out.append(f'<div class="ln"><span class="no">{no}</span><code>{e(src)}</code>{chs}</div>')
                elif kind == "exc":
                    out.append(f'<div class="exc">⚠ {e(it[1])}</div>')
            if n.skipped_lines:
                out.append('<div class="note">… later lines not shown (--max-lines)</div>')
            out.append("</details>")
        out.append("</div></details>")

    def write_html(self, path, elapsed, crash=None):
        sys.setrecursionlimit(max(10000, sys.getrecursionlimit()))
        body = []
        for _, n in self.roots:
            self._render(n, body, 0)
        crash_html = (f'<div class="crash">Script stopped with {html.escape(crash)}. '
                      f'The failing call is marked in red.</div>') if crash else ""
        with open(path, "w", encoding="utf-8") as f:
            f.write(_TEMPLATE.format(
                title=html.escape(self.title),
                when=datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                elapsed=f"{elapsed:.2f}", ncalls=len(self.index),
                data=html.escape(self.data_dir), crash=crash_html, body="\n".join(body)))


_TEMPLATE = """<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>trace · {title}</title><style>
:root{{--bg:#fff;--fg:#1d1d1f;--mut:#86868b;--line:#e5e5ea;--fn:#0b5cad;--a:#6e3fb0;--ret:#1a7f37;--err:#c62828;--chg:#9a6700;--hl:#f5f5f7}}
@media (prefers-color-scheme:dark){{:root{{--bg:#1c1c1e;--fg:#f2f2f7;--mut:#8e8e93;--line:#3a3a3c;--fn:#64a8ff;--a:#c79bff;--ret:#56d364;--err:#ff6b6b;--chg:#e3b341;--hl:#2c2c2e}}}}
body{{background:var(--bg);color:var(--fg);font:14px/1.45 -apple-system,Segoe UI,Roboto,sans-serif;margin:0;padding:16px 20px 60px}}
code,pre,.ln,summary{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px}}
header{{position:sticky;top:0;background:var(--bg);padding:8px 0 10px;border-bottom:1px solid var(--line);margin-bottom:10px;z-index:2}}
h1{{font-size:17px;margin:0 0 4px}} .sub{{color:var(--mut);font-size:12px}}
button{{font:inherit;font-size:12px;padding:4px 10px;margin:6px 6px 0 0;border:1px solid var(--line);background:var(--hl);color:var(--fg);border-radius:6px;cursor:pointer}}
input{{font:inherit;font-size:12px;padding:4px 8px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);width:180px}}
details.call{{border-left:2px solid var(--line);margin:3px 0 3px 4px;padding-left:10px}}
details.call>summary{{cursor:pointer;padding:3px 4px;border-radius:4px;list-style:none;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
details.call>summary::before{{content:"▸ ";color:var(--mut)}} details.call[open]>summary::before{{content:"▾ "}}
details.call>summary:hover{{background:var(--hl)}}
details.err{{border-left-color:var(--err)}}
.fn{{color:var(--fn);font-weight:600}} .a{{color:var(--a)}} .ret{{color:var(--ret)}} .arrow{{color:var(--mut)}}
.cid{{color:var(--mut);font-size:11px}} .gl{{color:var(--mut);font-size:10px;font-family:-apple-system,sans-serif}}
.raise{{color:var(--err);font-weight:600}} .meta{{color:var(--mut);font-size:11px;margin-left:12px}}
.body{{padding:2px 0 6px 6px}}
.ln{{padding:1px 0;white-space:pre-wrap}} .no{{display:inline-block;width:40px;color:var(--mut);text-align:right;margin-right:12px;user-select:none}}
.chg{{color:var(--chg);margin-left:52px;font-size:12px}}
.exc{{color:var(--err);margin-left:52px;font-size:12px}}
.note{{color:var(--mut);font-style:italic;margin:3px 0 3px 52px;font-size:12px}}
table.io{{border-collapse:collapse;margin:4px 0 6px 0;background:var(--hl);border-radius:6px;min-width:300px}}
table.io th{{text-align:left;font-size:10px;letter-spacing:.08em;color:var(--mut);padding:4px 8px 0}}
table.io td{{padding:2px 8px;vertical-align:top}} table.io td.k{{color:var(--a);font-family:ui-monospace,Menlo,monospace;font-size:13px}}
table.out th{{color:var(--ret)}}
code.rp{{font-size:11px;color:var(--mut);word-break:break-all}} button.cp{{margin:0 0 0 8px;padding:1px 8px;font-size:11px}}
details.val>summary{{cursor:pointer}} details.val>summary::marker{{color:var(--mut)}}
table.df{{border-collapse:collapse;margin:4px 0;font-size:12px}} table.df th,table.df td{{border:1px solid var(--line);padding:2px 6px;text-align:right}}
.dtypes{{color:var(--mut);font-size:11px}}
.crash{{background:var(--err);color:#fff;padding:8px 12px;border-radius:6px;margin:8px 0}}
body.compact details.code{{display:none}}
.hit>summary{{outline:2px solid var(--chg)}}
.flash>summary{{animation:fl 2s ease-out}} @keyframes fl{{0%{{background:var(--chg);color:var(--bg)}}100%{{background:transparent}}}}
.sec{{font-size:10px;letter-spacing:.08em;color:var(--mut);margin:8px 0 2px 2px}}
details.code{{margin:6px 0 4px;border:1px dashed var(--line);border-radius:6px;padding:2px 8px}}
details.code>summary{{cursor:pointer;color:var(--mut);font-size:12px;padding:2px 0}}
.callref{{margin:1px 0 1px 52px;font-size:12px}} .callref a{{color:var(--fn);text-decoration:none}} .mut{{color:var(--mut)}}
.sw{{position:relative;display:inline-block;vertical-align:top}}
#q{{width:340px}}
#res{{display:none;position:absolute;left:0;top:30px;width:min(760px,92vw);max-height:60vh;overflow:auto;background:var(--bg);border:1px solid var(--line);border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,.18);z-index:10}}
#res .r{{padding:5px 10px;cursor:pointer;font-family:ui-monospace,Menlo,monospace;font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;border-bottom:1px solid var(--line)}}
#res .r.sel,#res .r:hover{{background:var(--hl)}} #res .r b{{color:var(--fn)}} #res .r .m{{color:var(--mut);margin-left:8px}}
#res .hd{{padding:4px 10px;font-size:11px;color:var(--mut)}}
</style></head><body>
<header><h1>Trace · {title}</h1>
<div class="sub">recorded {when} · {elapsed} s (with tracing overhead) · {ncalls} calls saved to {data} · click a call to open it</div>
<button onclick="setAll(true)">Expand all</button><button onclick="setAll(false)">Collapse all</button>
<button id="cb" onclick="toggleCompact()">Hide code lines (calls only)</button>
<span class="sw"><input id="q" placeholder="search: function, #123, file, value…  (press / )" autocomplete="off"
 oninput="search(this.value)" onkeydown="keys(event)" onfocus="search(this.value)"><div id="res"></div></span>
</header>{crash}
<main>{body}</main>
<script>
function setAll(o){{document.querySelectorAll('details.call').forEach(d=>d.open=o)}}
function toggleCompact(){{const c=document.body.classList.toggle('compact');document.getElementById('cb').textContent=c?'Show code lines':'Hide code lines (calls only)'}}
let IDX=null,SEL=0,HITS=[];
function buildIdx(){{IDX=[];document.querySelectorAll('details.call').forEach((d,i)=>{{const sm=d.querySelector(':scope>summary');if(!sm)return;
 const fn=(sm.querySelector('.fn')||{{}}).textContent||'';const cid=(sm.querySelector('.cid')||{{}}).textContent||'';const meta=(sm.querySelector('.meta')||{{}}).textContent||'';
 const txt=sm.textContent;IDX.push({{d,fn:fn.toLowerCase(),fnRaw:fn,cid:cid.replace('#',''),meta,txt,low:(txt+' '+meta).toLowerCase()}})}})}}
function esc(t){{return t.replace(/[&<>]/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;'}})[c])}}
function search(q){{if(!IDX)buildIdx();const box=document.getElementById('res');q=q.trim().toLowerCase();
 document.querySelectorAll('.hit').forEach(d=>d.classList.remove('hit'));
 if(!q){{box.style.display='none';HITS=[];return}}
 let hits;
 if(/^#?\\d+$/.test(q)){{const n=q.replace('#','');hits=IDX.filter(x=>x.cid===n)}}
 else{{const toks=q.split(/\\s+/);hits=IDX.filter(x=>toks.every(t=>x.low.includes(t)));
  const score=x=>x.fn===toks[0]?0:x.fn.startsWith(toks[0])?1:x.fn.includes(toks[0])?2:3;
  hits.sort((a,b)=>score(a)-score(b))}}
 HITS=hits;SEL=0;
 let h='<div class="hd">'+hits.length+' match'+(hits.length===1?'':'es')+(hits.length>200?' (first 200 shown)':'')+' · ↑↓ to move, Enter to open'+'</div>';
 hits.slice(0,200).forEach((x,i)=>{{let t=esc(x.txt.replace(x.meta,'').trim());if(x.fnRaw)t=t.replace(esc(x.fnRaw),'<b>'+esc(x.fnRaw)+'</b>');
  h+='<div class="r'+(i===0?' sel':'')+'" onmousedown="pick('+i+')">'+t+'<span class="m">'+esc(x.meta)+'</span></div>'}});
 if(!hits.length)h='<div class="hd">no match</div>';
 box.innerHTML=h;box.style.display='block';hits.forEach(x=>x.d.classList.add('hit'))}}
function keys(ev){{const box=document.getElementById('res');const rs=box.querySelectorAll('.r');
 if(ev.key==='ArrowDown'||ev.key==='ArrowUp'){{ev.preventDefault();if(!rs.length)return;rs[SEL].classList.remove('sel');
  SEL=(SEL+(ev.key==='ArrowDown'?1:-1)+rs.length)%rs.length;rs[SEL].classList.add('sel');rs[SEL].scrollIntoView({{block:'nearest'}})}}
 else if(ev.key==='Enter'){{if(HITS.length)pick(SEL)}}
 else if(ev.key==='Escape'){{box.style.display='none';ev.target.blur()}}}}
function show(d){{let p=d.parentElement;while(p){{if(p.tagName==='DETAILS')p.open=true;p=p.parentElement}}d.open=true;
 d.scrollIntoView({{block:'start'}});window.scrollBy(0,-110);d.classList.remove('flash');void d.offsetWidth;d.classList.add('flash')}}
function pick(i){{const x=HITS[i];if(!x)return;document.getElementById('res').style.display='none';show(x.d)}}
function go(cid){{const d=document.getElementById('c'+cid);if(d)show(d);return false}}
document.addEventListener('keydown',ev=>{{if(ev.key==='/'&&document.activeElement.tagName!=='INPUT'){{ev.preventDefault();document.getElementById('q').focus()}}}});
document.addEventListener('click',ev=>{{if(!ev.target.closest('.sw'))document.getElementById('res').style.display='none'}});
function cp(b){{const t=b.previousElementSibling.textContent;const done=()=>{{b.textContent='copied';setTimeout(()=>b.textContent='copy',1200)}};
 if(navigator.clipboard)navigator.clipboard.writeText(t).then(done,()=>sel(b));else sel(b)}}
function sel(b){{const r=document.createRange();r.selectNodeContents(b.previousElementSibling);const s=getSelection();s.removeAllRanges();s.addRange(r)}}
</script></body></html>"""


# --------------------------------------------------------------- replay API
_SCRIPT_MODS = {}


def _script_module(script):
    """The main script as an importable module, WITHOUT running its top-level code:
    only imports, function defs and class defs are executed."""
    import ast
    if script in _SCRIPT_MODS:
        return _SCRIPT_MODS[script]
    with open(script, encoding="utf-8") as f:
        tree = ast.parse(f.read(), script)
    keep = (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    mod = types.ModuleType("_mydbg_script")
    mod.__file__ = script
    sys.modules["_mydbg_script"] = mod

    def run(stmt):
        exec(compile(ast.Module(body=[stmt], type_ignores=[]), script, "exec"), mod.__dict__)
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):                  # simple constants only (no data loading)
            try:
                ast.literal_eval(stmt.value)
            except Exception:
                continue
        elif not isinstance(stmt, keep):
            continue
        try:
            run(stmt)
        except Exception:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.decorator_list:
                stmt.decorator_list = []                  # e.g. @app.route(...): keep the plain function
                try:
                    run(stmt)
                except Exception:
                    pass
    _SCRIPT_MODS[script] = mod
    return mod


def _main_source(meta):
    """Where things that lived in __main__ during the recording can be found now."""
    if meta.get("main_module"):                       # recorded with -m pkg.module
        return importlib.import_module(meta["main_module"])
    if meta.get("script"):
        return _script_module(meta["script"])
    raise RuntimeError("cannot locate the __main__ module of this recording")


class _Unpickler(pickle.Unpickler):
    """Classes defined in the main script were pickled as __main__.X - find them there."""

    def __init__(self, f, meta):
        super().__init__(f)
        self.meta = meta

    def find_class(self, module, name):
        if module == "__main__":
            main = sys.modules.get("__main__")
            if not hasattr(main, name):
                return getattr(_main_source(self.meta), name)
        return super().find_class(module, name)


_WARNED = set()


def _rebuild_ref(ref, default_globals):
    """Rebuild a function from its source, given (file, first line, qualname); None if it needs
    variables of an enclosing function (then it can't be rebuilt on its own)."""
    if not ref:
        return None
    file, line, qn = ref
    try:
        code = _find_code(file, line, qn.split(".")[-1], qn)
    except RuntimeError:
        return None
    if code.co_freevars:
        return None
    g = default_globals
    for mod in list(sys.modules.values()):
        f = getattr(mod, "__file__", None)
        if f and os.path.abspath(f) == os.path.abspath(file):
            g = vars(mod)
            break
    fn = types.FunctionType(code, g, code.co_name)
    fn.__qualname__ = qn
    return fn


def _find_code(file, line, name, qualname=None):
    """Find a function's code object anywhere in a source file (also nested ones), by name and line."""
    if not os.path.exists(file):
        raise RuntimeError(f"{file} no longer exists, so {qualname or name} can't be rebuilt.")
    with open(file, encoding="utf-8") as f:
        top = compile(f.read(), file, "exec")
    found, todo = [], [top]
    while todo:
        c = todo.pop()
        for k in c.co_consts:
            if isinstance(k, types.CodeType):
                todo.append(k)
                if k.co_name == name:
                    found.append(k)
    for pick in ([c for c in found if c.co_firstlineno == line],
                 [c for c in found if getattr(c, "co_qualname", None) == qualname],
                 found):
        if len(pick) == 1:
            return pick[0]
    raise RuntimeError(f"can't find {qualname or name} (line {line}) in {os.path.basename(file)}: "
                       f"{len(found)} functions with that name. Was the file edited since recording?")


def _import_paths(m):
    """Folders to put on sys.path so the recorded code imports as it did during the recording.
    The order matters: a folder like project/app (which may hold an app.py) must not come before
    project/ when the code imports the package app."""
    paths = list(m.get("sys_path") or [])                  # first: exactly as during the recording
    mod = m.get("module") or ""
    if mod and mod != "__main__" and "." in mod:          # app.service.x in C:/proj/app/service/x.py -> C:/proj
        base = os.path.dirname(m["file"])
        if os.path.basename(m["file"]) == "__init__.py":
            base = os.path.dirname(base)
        for _ in range(mod.count(".")):
            base = os.path.dirname(base)
        paths.append(base)
    paths += [m.get("cwd"), m["root"], os.path.dirname(m["file"]), m.get("script") and os.path.dirname(m["script"])]
    out = []
    for p in paths:
        if p and os.path.isdir(p) and p not in out:
            out.append(p)
    return out[::-1]                                       # inserted one by one at the front: keep order


def _forget_wrong_packages(m):
    """If e.g. 'app' was already imported as a file app.py while the recording used the package app/,
    forget it so the next import finds the package."""
    mod = (m.get("module") or "").split(".")[0]
    loaded = sys.modules.get(mod)
    if mod and loaded is not None and "." in (m.get("module") or "") and not hasattr(loaded, "__path__"):
        for k in [k for k in sys.modules if k == mod or k.startswith(mod + ".")]:
            del sys.modules[k]


class Call:
    """One saved call of one of your functions. See module docstring."""

    def __init__(self, path):
        import io
        self.path = os.path.abspath(path)
        with open(self.path, "rb") as f:
            d = pickle.load(f)
        self.meta = m = d["meta"]
        self._raw = d
        self._io = io
        for p in _import_paths(m):
            while p in sys.path:
                sys.path.remove(p)
            sys.path.insert(0, p)
        _forget_wrong_packages(m)
        self.id, self.name, self.qualname = m["id"], m["name"], m["qualname"]
        self.file, self.line, self.raised, self.ms = m["file"], m["line"], m["raised"], m["ms"]
        self._cache = {}
        rec = m.get("python")
        if rec and rec.rsplit(".", 1)[0] != sys.version.split()[0].rsplit(".", 1)[0] and rec not in _WARNED:
            _WARNED.add(rec)
            print(f"[mydbg] note: these calls were recorded with Python {rec}; this is Python "
                  f"{sys.version.split()[0]}. Most values load fine, but saved functions and some objects "
                  f"only load in the same Python version.", file=sys.stderr)

    def _cached(self, key):
        if key not in self._cache:
            if key == "output":
                self._cache[key] = None if self._raw["output"] is None else self._load("output")["output"]
            else:
                self._cache[key] = self._load(key)
        return self._cache[key]

    inputs = property(lambda self: self._cached("inputs"), doc="Inputs as they were when the call started")
    globals = property(lambda self: self._cached("globals"), doc="Global variables the function read")
    output = property(lambda self: self._cached("output"), doc="The value it returned")

    def _obj(self, h):
        with open(os.path.join(os.path.dirname(self.path), "objects", h + ".pkl"), "rb") as f:
            _LOADING.meta = self.meta
            try:
                return _Unpickler(f, self.meta).load()
            finally:
                _LOADING.meta = None

    def _version_hint(self):
        rec = self.meta.get("python")
        now = sys.version.split()[0]
        if rec and rec.rsplit(".", 1)[0] != now.rsplit(".", 1)[0]:
            return (f" It was recorded with Python {rec}, but this is Python {now}: "
                    f"load it with Python {rec.rsplit('.', 1)[0]} (the same environment you recorded with).")
        return ""

    def _load_one(self, name, h):
        try:
            return self._obj(h)
        except Exception as e:
            # e.g. a function saved by cloudpickle under another Python version
            # ("code expected at most 16 arguments, got 18"), or a class that no longer exists
            hint = self._version_hint()
            if isinstance(e, ModuleNotFoundError):
                hint += (f" Python can't find that module from here: run Python from your project folder (the one "
                         f"that contains the folder '{(e.name or '').split('.')[0]}'), or add it first: "
                         f"import sys; sys.path.insert(0, r'<that folder>').")
            return Unsaved(f"could not be loaded here - {type(e).__name__}: {e}.{hint}",
                           code=(self.meta.get("refs") or {}).get(name))

    def _load(self, key):
        # loading can import your modules, and a module may open e.g. a log file by a relative path on import
        return self._in_folder(lambda: self._load_here(key))

    def _load_here(self, key):
        """Fresh copies every time: {name: value} (for "output": {"output": value})."""
        if key not in self._raw:
            return {}                                          # e.g. "closure" in files from older versions
        raw = self._raw[key]
        if self._raw.get("format") != 2:                       # files from older versions
            return _Unpickler(self._io.BytesIO(raw), self.meta).load()
        if key == "output":
            try:
                return {"output": self._obj(raw)}
            except Exception as e:
                raise RuntimeError(f"The output of call #{self.id} could not be loaded: "
                                   f"{type(e).__name__}: {e}.{self._version_hint()}") from e
        return {k: self._load_one(k, h) for k, h in raw.items()}

    @property
    def func(self):
        """The function, from your current code. Imported by name when possible; a nested function,
        lambda or decorated function is rebuilt from its source file instead."""
        return self._in_folder(self._func_here)

    def _func_here(self):
        m = self.meta
        mod = self._module()
        if "<locals>" not in m["qualname"]:
            try:
                obj = mod
                for part in m["qualname"].split("."):
                    obj = getattr(obj, part)
                obj = getattr(obj, "__func__", obj)                      # classmethod -> function
                while getattr(getattr(obj, "__code__", None), "co_name", m["name"]) != m["name"] \
                        and hasattr(obj, "__wrapped__"):
                    obj = obj.__wrapped__                                  # decorated with functools.wraps
                if getattr(getattr(obj, "__code__", None), "co_name", None) == m["name"]:
                    return obj
            except AttributeError:
                pass
        return self._rebuild(mod)

    def _module(self):
        m = self.meta
        if m["module"] in ("__main__", None) or (m.get("script") and os.path.abspath(m["file"]) == m["script"]):
            return _main_source(m)
        return importlib.import_module(m["module"])

    def _rebuild(self, mod):
        """Make the function again from its code in the source file, with the enclosing function's
        variables it uses (saved at recording time)."""
        m = self.meta
        code = _find_code(m["file"], m["line"], m["name"], m["qualname"])
        outer = self._load("closure")
        for v, val in list(outer.items()):                      # e.g. the function a decorator wraps
            if isinstance(val, Unsaved):
                outer[v] = _rebuild_ref(getattr(val, "code", None), vars(mod)) or val
        missing = [v for v in code.co_freevars if v not in outer]
        bad = [v for v in code.co_freevars if isinstance(outer.get(v), Unsaved)]
        if missing or bad:
            raise RuntimeError(f"{m['qualname']} uses variables of its enclosing function that were "
                               f"{'not saved' if bad else 'not recorded'}: {missing + bad}. "
                               f"Replay the enclosing function's call instead.")
        closure = tuple(types.CellType(outer[v]) for v in code.co_freevars) or None
        fn = types.FunctionType(code, vars(mod), m["name"], None, closure)
        fn.__qualname__ = m["qualname"]
        return fn

    def _args(self, changes):
        m = self.meta
        inp = self._load("inputs")                      # fresh copy every time
        unknown = set(changes) - set(m["names"])
        if unknown:
            raise TypeError(f"{self.qualname}() has no input(s) {sorted(unknown)}; inputs are {m['names']}")
        inp.update(changes)
        names, ac, kc = m["names"], m["argcount"], m["kwonly"]
        args = [inp[n] for n in names[:ac]]
        kwargs = {n: inp[n] for n in names[ac:ac + kc] if n in inp}
        i = ac + kc
        if m["varargs"]:
            args += list(inp.get(names[i], ())); i += 1
        if m["varkw"]:
            kwargs.update(inp.get(names[i], {}))
        # An input that could not be saved: if it is a function that was called during the recording
        # (a callback, e.g. cache.run(step, fn=lambda: ...)), stand in for it with its recorded results.
        named = list(zip(names, range(len(args))))
        for k, i in named:
            if isinstance(args[i], Unsaved):
                args[i] = self._stand_in(k, args[i])
        for k in list(kwargs):
            if isinstance(kwargs[k], Unsaved):
                kwargs[k] = self._stand_in(k, kwargs[k])
        return args, kwargs

    def _descendant_calls(self):
        """Saved calls made inside this call (at any depth), in order, as (id, pkl path)."""
        folder = os.path.dirname(self.path)
        with open(os.path.join(folder, "index.csv"), newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        kids = {}
        for r in rows:
            kids.setdefault(r["parent"], []).append(r)
        out, todo = [], [str(self.id)]
        while todo:
            for r in kids.get(todo.pop(), []):
                todo.append(r["id"])
                if r["pkl"]:
                    out.append((int(r["id"]), os.path.join(folder, r["pkl"])))
        return sorted(out)

    def _stand_in(self, name, u):
        code = getattr(u, "code", None)
        not_loaded = u.text.startswith("could not be loaded here")
        why = "can't be loaded in this Python version" if not_loaded else "was not saved"
        hint = f"Pass it yourself, e.g. c.rerun({name}=...)"
        if not_loaded and self.meta.get("python"):
            hint += f", or load the call with Python {self.meta['python'].rsplit('.', 1)[0]}"
        elif code:
            hint += "; or `pip install cloudpickle` and record again, so it can be saved"
        if not code:
            raise RuntimeError(f"input '{name}' could not be saved ({u.text}). {hint}")
        real = _rebuild_ref(code, vars(self._module()))
        if real is not None:                                     # rebuilt from your source: it really runs
            return real
        recorded = []
        for cid, path in self._descendant_calls():
            with open(path, "rb") as f:
                meta = pickle.load(f)["meta"]
            if os.path.abspath(meta["file"]) == code[0] and meta["line"] == code[1]:
                recorded.append(path)
        if not recorded:
            raise RuntimeError(f"input '{name}' could not be saved ({u.text}) and was not called during "
                               f"the recording, so there is nothing to replay. {hint}")
        print(f"[mydbg] input '{name}' ({code[2]}) {why}; it returns its {len(recorded)} recorded "
              f"result(s) instead of running. {hint}.", file=sys.stderr)
        queue = list(recorded)

        def stand_in(*a, **k):
            if not queue:
                raise RuntimeError(f"'{name}' was called more often than during the recording "
                                   f"({len(recorded)} time(s)); pass a real function: rerun({name}=...)")
            c = Call(queue.pop(0))
            if c.raised:
                raise RuntimeError(f"recorded call #{c.id} of '{name}' raised {c.raised}")
            return c._load("output")["output"]
        stand_in.__name__ = f"recorded_{name}"
        return stand_in

    def _in_request(self, run, override=None):
        """Calls that handled a web request run inside the same request again (method, path, form/JSON).
        `override` changes fields the browser sent, e.g. {"scenario": "upside"}."""
        req = self.meta.get("web_request")
        if not req:
            if override:
                raise TypeError("_request=... only applies to a call that handled a web request")
            return run()
        req = dict(req)
        if override:
            import json
            from urllib.parse import parse_qsl, urlencode
            ct = (req.get("content_type") or "").lower()
            if "json" in ct:
                d = json.loads(req["body"] or b"{}")
                d.update(override)
                req["body"] = json.dumps(d).encode()
            elif "form" in ct or req["method"] in ("POST", "PUT", "PATCH"):
                d = dict(parse_qsl(req["body"].decode("utf-8", "replace")))
                d.update({k: str(v) for k, v in override.items()})
                req["body"] = urlencode(d).encode()
                req["content_type"] = req.get("content_type") or "application/x-www-form-urlencoded"
            else:                                           # GET: options are in the URL query
                d = dict(parse_qsl(req["query"]))
                d.update({k: str(v) for k, v in override.items()})
                req["query"] = urlencode(d)
        import flask
        app = next((v for v in vars(self._module()).values() if isinstance(v, flask.Flask)), None) \
            or flask.Flask("mydbg_replay")
        with app.test_request_context(req["path"], method=req["method"], query_string=req["query"],
                                      data=req["body"], content_type=req["content_type"]):
            return run()

    def _with_globals(self, fn, run, override=None):
        g = fn.__globals__
        saved = self._load("globals")
        saved.update(override or {})
        old = {k: g.get(k, _MISSING) for k in saved}
        g.update({k: v for k, v in saved.items() if not isinstance(v, Unsaved)})
        try:
            return run()
        finally:
            for k, v in old.items():
                if v is _MISSING:
                    g.pop(k, None)
                else:
                    g[k] = v

    def rerun(_call, _globals=None, _request=None, **changes):
        """Run the function again on the saved inputs (and saved globals).
        Change inputs by name: rerun(lags=5).  Change globals: rerun(_globals={"SCENARIO": {...}}).
        For a call that handled a web request (a Flask route), change what the browser sent:
        rerun(_request={"scenario": "upside"})."""
        self = _call                    # so that self=... can be passed as an input to change
        fn = self.func
        args, kwargs = self._args(changes)
        return self._in_folder(lambda: self._with_globals(
            fn, lambda: self._in_request(lambda: fn(*args, **kwargs), _request), _globals))

    def _in_folder(self, run):
        """Run in the folder the program ran in during the recording, so files it opens by a relative path
        (logs, data, settings, a database) are found wherever you replay from - e.g. with the reports kept
        outside the project. Set mydbg.REPLAY_IN_RECORDED_FOLDER = False to stay where you are."""
        where = self.meta.get("cwd")
        if not REPLAY_IN_RECORDED_FOLDER or not where or not os.path.isdir(where):
            return run()
        here = os.getcwd()
        if os.path.abspath(here) == os.path.abspath(where):
            return run()
        os.chdir(where)
        try:
            return run()
        finally:
            os.chdir(here)

    def debug(_call, _globals=None, _request=None, **changes):
        """Step through the function in pdb (library code skipped) with the saved inputs."""
        self = _call                    # so that self=... can be passed as an input to change
        fn = self.func
        args, kwargs = self._args(changes)
        here = getattr(getattr(fn, "__code__", None), "co_filename", None)
        dbg = ProjectPdb(self.meta["root"], also=[here, self.meta.get("file")])   # always stop in this function
        if here and os.path.normcase(os.path.abspath(here)) != os.path.normcase(os.path.abspath(self.meta["file"])):
            print(f"[mydbg] note: the function now comes from {here}\n"
                  f"        (recorded from {self.meta['file']}) - another copy of your code?")
        print(_BANNER)
        return self._in_folder(lambda: self._with_globals(
            fn, lambda: self._in_request(lambda: dbg.runcall(fn, *args, **kwargs), _request), _globals))

    def check(_call, _globals=None, **changes):
        """Rerun and compare with the saved output. Returns True / False and prints the difference."""
        self = _call                    # so that self=... can be passed as an input to change
        if self.raised:
            try:
                self.rerun(_globals, **changes)
                print(f"Originally raised {self.raised}, now runs without error.\n" + _NOTE)
                return False
            except Exception as e:
                print(f"Raises again: {type(e).__name__}: {e}")
                return True
        new = self.rerun(_globals, **changes)
        ok, msg = _compare(self.output, new)
        print("Same output as recorded." if ok else f"DIFFERENT from recorded output:\n{msg}\n" + _NOTE)
        return ok

    def __repr__(self):
        ins = ", ".join(f"{k}={_short(v, 50)}" for k, v in self.inputs.items())
        gl = ", ".join(f"{k}={_short(v, 50)}" for k, v in self.globals.items()) or "(none)"
        out = f"raised {self.raised}" if self.raised else _short(self.output, 100)
        return (f"Call #{self.id}  {self.qualname}  ({os.path.basename(self.file)}:{self.line}, {self.ms} ms)\n"
                f"  inputs : {ins}\n  globals: {gl}\n  output : {out}\n"
                f"  -> .inputs  .globals  .output  .rerun(**changes)  .check()  .debug()")


_MISSING = object()
REPLAY_IN_RECORDED_FOLDER = True        # rerun / check / debug run in the folder the recording ran in
_NOTE = ("(If you did not change anything: the function also depends on something that is not saved -\n"
         " e.g. files it reads, sys.argv, random numbers without a seed, the current date, or code you edited since.)")


def _compare(a, b):
    if hasattr(a, "get_data") and hasattr(b, "get_data") and hasattr(a, "status_code"):   # web responses
        body = (lambda r: r.get_json(silent=True) if getattr(r, "is_json", False) else r.get_data(as_text=True))
        a, b = (a.status_code, body(a)), (b.status_code, body(b))
    try:
        import pandas as pd
        if isinstance(a, pd.DataFrame) and isinstance(b, pd.DataFrame):
            pd.testing.assert_frame_equal(a, b); return True, ""
        if isinstance(a, pd.Series) and isinstance(b, pd.Series):
            pd.testing.assert_series_equal(a, b); return True, ""
    except ImportError:
        pass
    except AssertionError as e:
        return False, str(e)
    try:
        import numpy as np
        if isinstance(a, np.ndarray) or isinstance(b, np.ndarray):
            ok = np.array_equal(np.asarray(a), np.asarray(b), equal_nan=True)
            return bool(ok), "" if ok else f"recorded: {_short(a)}\nnow:      {_short(b)}"
    except (ImportError, TypeError):
        pass
    try:
        ok = bool(a == b)
    except Exception:
        ok = False
    return ok, "" if ok else f"recorded: {_short(a, 300)}\nnow:      {_short(b, 300)}"


def _resolve_dir(folder):
    if folder:
        return folder
    for cand in ("trace_calls",):
        if os.path.isdir(cand):
            return cand
    raise FileNotFoundError("No trace_calls folder here; pass folder=... (the *_calls folder next to the .html)")


def load_call(which, folder=None):
    """load_call(7) or load_call("trace_calls/00007_add_features.pkl")."""
    if isinstance(which, int):
        folder = _resolve_dir(folder)
        hits = [f for f in os.listdir(folder) if f.startswith(f"{which:05d}_") and f.endswith(".pkl")]
        if not hits:
            raise FileNotFoundError(f"call #{which} was not saved in {folder} (see list_calls())")
        which = os.path.join(folder, hits[0])
    return Call(which)


def list_calls(folder=None, function=None):
    """Table of saved calls (a DataFrame if pandas is installed). Filter by function name."""
    folder = _resolve_dir(folder)
    with open(os.path.join(folder, "index.csv"), newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if function:
        rows = [r for r in rows if function in r["function"]]
    try:
        import pandas as pd
        return pd.DataFrame(rows).set_index("id") if rows else pd.DataFrame(rows)
    except ImportError:
        return rows


# --------------------------------------------------------------------- main
def _console_script(name):
    from importlib.metadata import entry_points
    try:
        eps = entry_points(group="console_scripts")
    except TypeError:                                    # Python < 3.10
        eps = entry_points().get("console_scripts", [])
    for ep in eps:
        if ep.name == name:
            return ep
    sys.exit(f"[mydbg] No installed command called '{name}' in this Python ({sys.executable}).\n"
             f"        Activate the environment where '{name}' is installed, or give a .py file / -m module.")


def _ask_how_much():
    """Ask (in a terminal) how much to record. Returns (calls_only, detail)."""
    if not (sys.stdin.isatty() and sys.stderr.isatty()) or os.environ.get("MYDBG_NO_ASK"):
        return False, ""
    print("[mydbg] How much do you want to record?\n"
          "          Enter      = everything: every call + every code line (slowest, most detail)\n"
          "          c          = calls only: inputs and outputs of every call (fast)\n"
          "          names      = calls only, plus code lines inside these functions/files,\n"
          "                       e.g.  fit_ardl,literature.py\n"
          "        (skip this question next time with --all, --calls-only or --detail ...)", file=sys.stderr)
    try:
        ans = input("        > ").strip()
    except EOFError:
        ans = ""
    if ans.lower() in ("c", "calls", "calls only"):
        return True, ""
    return False, ans


def _no_reloader():
    """Flask/Werkzeug's auto-reloader restarts the app in a new process that would not be recorded:
    keep the app in this process while recording."""
    try:
        import werkzeug.serving as ws
    except Exception:
        return
    orig = ws.run_simple
    if getattr(orig, "_mydbg", False):
        return

    def run_simple(*a, **k):
        if k.get("use_reloader"):
            print("[mydbg] Flask auto-reloader turned off while recording (restart the app to pick up edits)",
                  file=sys.stderr)
        k["use_reloader"] = False
        return orig(*a, **k)
    run_simple._mydbg = True
    ws.run_simple = run_simple


_SKIP_PATHS = ("/static/", "/favicon.ico", "/__debugger__", "/_dash-component", "/_reload-hash")


def _log_requests(data_dir, max_bytes):
    """While recording a Flask app: save every request the browser sends (method, path, query, body incl.
    uploaded files) in order to <data_dir>/requests/, for `make-script`."""
    try:
        import flask
    except Exception:
        return
    import io
    import json
    req_dir = os.path.join(data_dir, "requests")
    os.makedirs(req_dir, exist_ok=True)
    for fn in os.listdir(req_dir):
        os.remove(os.path.join(req_dir, fn))
    lock, counter = threading.Lock(), itertools.count(1)
    orig = flask.Flask.wsgi_app
    if getattr(orig, "_mydbg", False):
        return

    def wsgi_app(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if path.startswith(_SKIP_PATHS):
            return orig(self, environ, start_response)
        try:
            n = int(environ.get("CONTENT_LENGTH") or 0)
            body = environ["wsgi.input"].read(n) if n > 0 else b""
            environ["wsgi.input"] = io.BytesIO(body)
            with lock:
                k = next(counter)
            meta = {"n": k, "time": time.time(), "method": environ.get("REQUEST_METHOD", "GET"),
                    "host": environ.get("HTTP_HOST", ""), "path": path,
                    "query": environ.get("QUERY_STRING", ""), "content_type": environ.get("CONTENT_TYPE", ""),
                    "user_agent": environ.get("HTTP_USER_AGENT", ""),
                    "body_file": None, "body_skipped": None, "status": None}
            if body and len(body) <= max_bytes:
                meta["body_file"] = f"{k:04d}.body"
                with open(os.path.join(req_dir, meta["body_file"]), "wb") as f:
                    f.write(body)
            elif body:
                meta["body_skipped"] = f"{len(body) / 1e6:.0f} MB > --max-mb"

            def sr(status, headers, *exc):
                meta["status"] = status
                try:
                    with open(os.path.join(req_dir, f"{k:04d}.json"), "w", encoding="utf-8") as f:
                        json.dump(meta, f, indent=1)
                except Exception:
                    pass
                return start_response(status, headers, *exc)
            return orig(self, environ, sr)
        except Exception:
            return orig(self, environ, start_response)
    wsgi_app._mydbg = True
    flask.Flask.wsgi_app = wsgi_app


_PY_CLIENTS = ("python-requests", "python-urllib", "python-httpx", "aiohttp", "urllib3", "httpx")


def _from_python(user_agent):
    """True for a request sent by Python code (one app calling another), not by the browser."""
    ua = (user_agent or "").lower()
    return any(c in ua for c in _PY_CLIENTS)


def _make_session_script(a):
    """python mydbg.py make-script mydbg_traces --name NAME: turn every request the browser sent to the apps
    (in time order; requests between the apps left out) into an editable Python script (standard library
    only) that repeats the session without a browser. A single <app>_calls folder also works."""
    import json
    from email.parser import BytesParser
    from urllib.parse import parse_qsl
    if not a:
        sys.exit("[mydbg] usage: python mydbg_app.py make-script mydbg_traces --name NAME")
    calls_dir = os.path.abspath(a[0])
    name = a[a.index("--name") + 1] if "--name" in a else None
    if "--out" in a:
        out = os.path.abspath(a[a.index("--out") + 1])
        name = name or os.path.basename(out)
    else:
        traces = calls_dir if not os.path.isdir(os.path.join(calls_dir, "requests")) else os.path.dirname(calls_dir)
        home = _sessions_home(os.path.dirname(traces))                       # <project>/mydbg_sessions
        if not name:
            default = "session_" + datetime.datetime.now().strftime("%Y%m%d_%H%M")
            if sys.stdin.isatty():
                name = input(f"[mydbg] name for this session (e.g. downside_mortgages) [{default}]: ").strip()
            name = name or default
        name = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)
        out = os.path.join(home, name)
        if os.path.exists(os.path.join(out, "session.py")) and "--force" not in a:
            if not (sys.stdin.isatty() and input(f"[mydbg] session '{name}' exists; replace it? [y/N] ")
                    .strip().lower() == "y"):
                sys.exit(f"[mydbg] kept the existing '{name}'; choose another --name (or add --force)")
    if os.path.isdir(os.path.join(calls_dir, "requests")):                 # one app's _calls folder
        sources = [(os.path.basename(calls_dir)[:-6] if calls_dir.endswith("_calls")
                    else os.path.basename(calls_dir), os.path.join(calls_dir, "requests"))]
    else:                                                                    # the traces folder: all apps
        sources = [(d[:-6], os.path.join(calls_dir, d, "requests")) for d in sorted(os.listdir(calls_dir))
                   if d.endswith("_calls") and os.path.isdir(os.path.join(calls_dir, d, "requests"))]
    if not sources:
        sys.exit(f"[mydbg] no recorded requests in {calls_dir} (record the apps with this version of mydbg)")
    keep_all = "--keep-app-calls" in a
    metas, skipped = [], 0
    for app_name, req_dir in sources:
        for fn in sorted(os.listdir(req_dir)):
            if fn.endswith(".json"):
                with open(os.path.join(req_dir, fn), encoding="utf-8") as f:
                    m = json.load(f)
                m["app"], m["req_dir"] = app_name, req_dir
                if not keep_all and _from_python(m.get("user_agent", "")):
                    skipped += 1                       # one app calling another: happens by itself on replay
                    continue
                metas.append(m)
    metas.sort(key=lambda m: m["time"])
    if not metas:
        sys.exit("[mydbg] no requests from the browser were recorded")
    files_dir = os.path.join(out, "files")
    os.makedirs(files_dir, exist_ok=True)

    def body_of(m):
        if not m.get("body_file"):
            return b""
        with open(os.path.join(m["req_dir"], m["body_file"]), "rb") as f:
            return f.read()

    def pairs_lit(q):
        return repr(dict(q) if len(dict(q)) == len(q) else q)

    bases = {}
    for m in metas:                                       # where each app runs, e.g. http://127.0.0.1:5301
        bases.setdefault(m["app"], "http://" + (m.get("host") or "127.0.0.1:5000"))
    steps = []
    for i, m in enumerate(metas, 1):
        method, path, ct = m["method"], m["path"], (m.get("content_type") or "")
        args = [repr(path)]
        note = ""
        if m.get("query"):
            args.append("params=" + pairs_lit(parse_qsl(m["query"], keep_blank_values=True)))
        body = body_of(m)
        if m.get("body_skipped"):
            note = f"  # NOTE: body not saved ({m['body_skipped']}) - fill it in"
        elif body and "json" in ct:
            try:
                args.append("json_body=" + repr(json.loads(body)))
            except ValueError:
                args.append(f"raw={body!r}, content_type={ct!r}")
        elif body and "x-www-form-urlencoded" in ct:
            args.append("form=" + pairs_lit(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)))
        elif body and "multipart/form-data" in ct:
            msg = BytesParser().parsebytes(b"Content-Type: " + ct.encode() + b"\r\n\r\n" + body)
            form, files = [], {}
            for part in (msg.get_payload() if msg.is_multipart() else []):
                field = part.get_param("name", header="content-disposition")
                fname = part.get_filename()
                data = part.get_payload(decode=True) or b""
                if fname is not None:
                    if not fname and not data:
                        continue                                    # empty file input
                    saved = f"{i:02d}_{os.path.basename(fname) or field}"
                    with open(os.path.join(files_dir, saved), "wb") as f:
                        f.write(data)
                    files[field] = "files/" + saved
                    note += f"  # uploads {fname}"
                else:
                    form.append((field, data.decode("utf-8", "replace")))
            if form:
                args.append("form=" + pairs_lit(form))
            if files:
                args.append("files=" + repr(files))
        elif body:
            saved = f"{i:02d}_body.bin"
            with open(os.path.join(files_dir, saved), "wb") as f:
                f.write(body)
            args.append(f"raw_file={'files/' + saved!r}, content_type={ct!r}")
        status = (m.get("status") or "").split(" ")[0]
        if len(bases) > 1:
            args.append(f"app={m['app']!r}")
        where = f" to {m['app']}" if len(bases) > 1 else ""
        steps.append(f"    # step {i}: {method} {path}{where}   (browser got {status or '?'}){note}\n"
                     f"    send({method!r}, {', '.join(args)})\n")
    base = bases[metas[0]["app"]]
    script = (_SESSION_TEMPLATE
              .replace("@@N@@", str(len(steps)))
              .replace("@@WHEN@@", datetime.datetime.fromtimestamp(metas[0]["time"]).strftime("%Y-%m-%d %H:%M"))
              .replace("@@APP@@", ", ".join(bases))
              .replace("@@BASES@@", "{" + ", ".join(f"{k!r}: {v!r}" for k, v in bases.items()) + "}")
              .replace("@@BASE@@", base)
              .replace("@@NAME@@", name)
              .replace("@@STEPS@@", "\n".join(steps).rstrip("\n")))
    path = os.path.join(out, "session.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(script)
    print(f"[mydbg] saved session '{name}': {path}  ({len(steps)} steps sent by the browser to "
          f"{', '.join(bases)}; uploaded files in {files_dir})")
    if skipped:
        print(f"[mydbg] left out {skipped} request(s) your apps sent to each other (they happen by themselves)")
    print(f"[mydbg] run it, traced, no browser:  python mydbg_app.py <code folder> --session {name}")
    print(f"[mydbg] or while the apps run:       python {path}")


_SESSION_TEMPLATE = '''"""
Session "@@NAME@@": repeats a website session without the browser.
@@N@@ steps the browser sent (to @@APP@@), recorded @@WHEN@@ by mydbg_app.

How to use
  a) traced, no browser (starts the apps, runs this, stops them):
         python mydbg_app.py <code folder> --session @@NAME@@
  b) with the apps already running (e.g. in Spyder):
         python session.py
  Every response is saved in responses/ (pages, JSON, downloads).

Edit freely: change the options in a step (form=..., json_body=..., params=...), point files=... at
other files, delete steps, or copy a step to run it again. Standard library only.
"""
import http.cookiejar
import json as _json
import mimetypes
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

BASES = @@BASES@@     # where each app runs; change if one runs elsewhere
BASE = "@@BASE@@"            # default: the app the session starts with
STOP_ON_ERROR = True
HERE = os.path.dirname(os.path.abspath(__file__))
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):      # the browser's follow-up request is its own step below
        return None


_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), _NoRedirect)
_step = [0]


def send(method, path, params=None, form=None, json_body=None, files=None, raw=None, raw_file=None,
         content_type=None, app=None):
    """One request, as the browser sent it (to `app`, default the first). Cookies carry over between steps."""
    _step[0] += 1
    url = BASES.get(app, BASE) + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
    data, headers = None, {}
    pairs = list(form.items()) if isinstance(form, dict) else list(form or [])
    if files:
        boundary = "----replay" + uuid.uuid4().hex
        chunks = []
        for k, v in pairs:
            chunks.append(f'--{boundary}\\r\\nContent-Disposition: form-data; name="{k}"\\r\\n\\r\\n{v}\\r\\n'.encode())
        for k, rel in files.items():
            p = rel if os.path.isabs(rel) else os.path.join(HERE, rel)
            base = os.path.basename(p)
            name = base.split("_", 1)[1] if base[:2].isdigit() and "_" in base else base
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            with open(p, "rb") as f:
                content = f.read()
            chunks.append(f'--{boundary}\\r\\nContent-Disposition: form-data; name="{k}"; filename="{name}"\\r\\n'
                          f"Content-Type: {ctype}\\r\\n\\r\\n".encode() + content + b"\\r\\n")
        chunks.append(f"--{boundary}--\\r\\n".encode())
        data, headers["Content-Type"] = b"".join(chunks), "multipart/form-data; boundary=" + boundary
    elif json_body is not None:
        data, headers["Content-Type"] = _json.dumps(json_body).encode(), "application/json"
    elif pairs:
        data = urllib.parse.urlencode(pairs).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif raw_file is not None:
        with open(os.path.join(HERE, raw_file), "rb") as f:
            data = f.read()
    elif raw is not None:
        data = raw
    if content_type and data is not None and not files:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        resp = _opener.open(req)
        status, body, ctype = resp.status, resp.read(), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        status, body, ctype = e.code, e.read(), e.headers.get("Content-Type", "")
    except urllib.error.URLError as e:
        sys.exit(f"step {_step[0]}: {method} {path}: cannot connect to {BASES.get(app, BASE)} ({e.reason}). "
                 f"Are the apps running?")
    ext = ".json" if "json" in ctype else ".html" if "html" in ctype else ".txt" if "text" in ctype else ".bin"
    os.makedirs(os.path.join(HERE, "responses"), exist_ok=True)
    label = path.strip("/").replace("/", "_") or "home"
    out = os.path.join(HERE, "responses", f"{_step[0]:02d}_{method}_{label}{ext}")
    with open(out, "wb") as f:
        f.write(body)
    preview = body[:70].decode("utf-8", "replace").replace("\\n", " ") if ext != ".bin" else f"{len(body):,} bytes"
    print(f"step {_step[0]:>2}: {method:<4} {path:<28} -> {status}  {preview}")
    if status >= 400 and STOP_ON_ERROR:
        sys.exit(f"stopped: step {_step[0]} failed with {status} (see {out}); set STOP_ON_ERROR = False to go on")
    return body


def main():
@@STEPS@@


if __name__ == "__main__":
    main()
'''


import re  # noqa: E402  (used by the app launcher)


def _sessions_home(near):
    """Where named sessions live: --sessions-dir / MYDBG_SESSIONS_DIR if set, else mydbg_sessions next to the
    traces folder (by default: in the project folder)."""
    if os.environ.get("MYDBG_SESSIONS_DIR"):
        return os.path.abspath(os.path.expanduser(os.environ["MYDBG_SESSIONS_DIR"]))
    if os.path.basename(os.path.normpath(near)) == "mydbg_sessions" or (
            os.path.isdir(near) and any(os.path.isfile(os.path.join(near, d, "session.py")) for d in os.listdir(near))):
        return os.path.abspath(near)                     # already the sessions folder
    return os.path.join(near, "mydbg_sessions")


def _list_sessions(home):
    """[(name, session.py path, steps, recorded)] for every saved session."""
    import re
    out = []
    if os.path.isdir(home):
        for n in sorted(os.listdir(home)):
            f = os.path.join(home, n, "session.py")
            if os.path.isfile(f):
                with open(f, encoding="utf-8") as fh:
                    head = fh.read(600)
                m = re.search(r"(\d+) steps .*?recorded (\S+ \S+)", head, re.S)
                out.append((n, f, m.group(1) if m else "?", m.group(2) if m else "?"))
    return out


def _print_sessions(home):
    found = _list_sessions(home)
    if not found:
        print(f"[mydbg] no saved sessions in {home}\n"
              f"        make one: python mydbg_app.py make-script mydbg_traces --name NAME")
        return found
    print(f"[mydbg] saved sessions in {home}:")
    for k, (n, f, steps, when) in enumerate(found, 1):
        print(f"   {k:>2}. {n:<28} {steps:>3} steps   recorded {when}")
    return found


def _resolve_sessions(spec, home):
    """--session value -> [(name, path)]. Accepts names, paths, 'a,b', 'all', or '?' / '' to choose."""
    if spec in (None, "", "?"):
        found = _print_sessions(home)
        if not found:
            sys.exit(1)
        if not sys.stdin.isatty():
            sys.exit("[mydbg] choose with --session NAME (or several: --session a,b, or --session all)")
        ans = input("        which one(s)? number(s) or name(s), e.g. 1 or 1,3 or all: ").strip()
        spec = ans or "1"
        names = []
        for part in [p.strip() for p in spec.split(",") if p.strip()]:
            names.append(found[int(part) - 1][0] if part.isdigit() and 0 < int(part) <= len(found) else part)
        spec = ",".join(names)
    if spec == "all":
        found = _list_sessions(home)
        if not found:
            sys.exit(f"[mydbg] no saved sessions in {home}")
        return [(n, f) for n, f, _, _ in found]
    out = []
    for part in [p.strip() for p in spec.split(",") if p.strip()]:
        cand = [part, os.path.join(part, "session.py"), os.path.join(home, part, "session.py")]
        path = next((os.path.abspath(c) for c in cand if os.path.isfile(c)), None)
        if path is None:
            _print_sessions(home)
            sys.exit(f"[mydbg] no session called '{part}'")
        name = os.path.basename(os.path.dirname(path)) if os.path.basename(path) == "session.py" \
            else os.path.splitext(os.path.basename(path))[0]
        out.append((name, path))
    return out


_SKIP_DIRS = {"venv", "env", ".venv", "site-packages", "node_modules", "mydbg_traces", "mydbg_sessions",
              "build", "dist", "tests", "test", "static", "templates"}


def _app_name(f, code_dir, taken):
    """Short, unique name for an app file: its folder's name (nested: path with '-'), else the file name."""
    folder = os.path.dirname(f)
    name = os.path.basename(folder) if folder != code_dir else os.path.splitext(os.path.basename(f))[0]
    if name in taken:
        rel = os.path.relpath(folder, code_dir).replace(os.sep, "-")
        name = rel if rel not in (".", name) else os.path.splitext(os.path.basename(f))[0]
    base, k = name, 2
    while name in taken:
        name, k = f"{base}_{k}", k + 1
    return name


def _find_app_files(folder):
    """The .py file(s) in `folder` (not its subfolders) that create a Flask app and start it."""
    import re
    best, found = 0, []
    for fn in sorted(os.listdir(folder)):
        p = os.path.join(folder, fn)
        if not fn.endswith(".py") or fn.startswith(("test_", "mydbg", "setup", "conftest")) or not os.path.isfile(p):
            continue
        try:
            with open(p, encoding="utf-8", errors="ignore") as f:
                src = f.read()
        except OSError:
            continue
        creates = bool(re.search(r"\bFlask\s*\(", src))
        runs = bool(re.search(r"\.run(_server)?\s*\(", src)) or "run_simple(" in src or "serve(" in src
        main = "__main__" in src
        score = (3 if creates else 0) + (2 if runs else 0) + (1 if main else 0)
        if score < 5:                                       # must create an app and start it
            continue
        if score > best:
            best, found = score, [p]
        elif score == best:
            found.append(p)
    return found


SETTINGS_NAME = "mydbg_app.ini"

_SETTINGS_TEMPLATE = """# mydbg_app settings for this project. Run from this folder:   python <path to>/mydbg_app.py
# Lines starting with # are comments. Paths are relative to this file's folder.

[apps]
# The app files you run in Spyder, one per line (any folders, any number).
{apps}

[options]
# How much to record: calls (fast: every call with inputs and outputs) or everything (also every code line)
record = calls
# Code lines only inside these functions / files (and what they call), e.g.  detail = quote_price, rules.py
# detail =
# Where the apps run. "." = this folder (use it if your code opens files relative to the project folder).
# Leave it out to run each app in its own folder, like Spyder does by default.
# cwd = .
# Which code counts as yours (is recorded). Default: the folder that contains all the apps.
# root = .
# Where reports go (default: mydbg_traces in this folder). Any folder, e.g. ~/mydbg_output/this_project
# out_dir = mydbg_traces
# Where saved sessions live (default: next to the reports folder)
# sessions_dir =
# The app you open in the browser (opened automatically when everything is ready). Default: the first app above.
{website}
# Open the website when the apps are ready, and the reports index when you stop: yes / no
open_browser = yes
# Check Python, ports, imports and files before starting: yes / no
check = yes
"""


def _find_settings(start):
    """mydbg_app.ini in `start` or any folder above it."""
    d = os.path.abspath(start)
    while True:
        f = os.path.join(d, SETTINGS_NAME)
        if os.path.isfile(f):
            return f
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _settings_to_args(path):
    """Turn mydbg_app.ini into command-line arguments (command-line arguments given later win)."""
    import configparser
    cp = configparser.ConfigParser(allow_no_value=True, delimiters=("=",), inline_comment_prefixes=("#", ";"),
                                   interpolation=None)
    cp.optionxform = str                                  # keep paths as written
    try:
        with open(path, encoding="utf-8") as f:
            cp.read_file(f)
    except (configparser.Error, OSError) as e:
        sys.exit(f"[mydbg] can't read {path}: {e}")
    base = os.path.dirname(os.path.abspath(path))

    def here(p):
        p = os.path.expanduser(p.strip().strip('"').strip("'"))
        return os.path.abspath(p if os.path.isabs(p) else os.path.join(base, p))
    args = []
    if cp.has_section("apps"):
        for line in cp["apps"]:
            if line.strip():
                args.append(here(line))
    o = cp["options"] if cp.has_section("options") else {}

    def get(k):
        v = o.get(k) if o else None
        return v.strip() if isinstance(v, str) and v.strip() else None
    if get("folder"):
        args.append(here(get("folder")))
    rec = (get("record") or "").lower()
    if get("detail"):
        args += ["--detail", get("detail")]
    elif rec in ("calls", "calls only", "calls-only", "c"):
        args.append("--calls-only")
    elif rec in ("everything", "all", "full"):
        args.append("--all")
    for key, flag in (("cwd", "--cwd"), ("root", "--root"), ("out_dir", "--out-dir")):
        if get(key):
            args += [flag, here(get(key))]
    for key, flag in (("only", "--only"), ("max_calls", "--max-calls"), ("max_mb", "--max-mb"),
                      ("skip", "--skip"), ("website", "--website")):
        if get(key):
            args += [flag, get(key)]
    if get("sessions_dir") and not os.environ.get("MYDBG_SESSIONS_DIR"):
        os.environ["MYDBG_SESSIONS_DIR"] = here(get("sessions_dir"))
    if (get("open_browser") or "yes").lower() in ("no", "false", "0", "off"):
        args.append("--no-open")
    if (get("check") or "yes").lower() in ("no", "false", "0", "off"):
        args.append("--no-check")
    return args


def _discover_apps(code_dir, only=None, app_file=None):
    """Find the app files under code_dir (any depth). Returns (apps, folders_with_several_candidates)."""
    apps, unsure = [], []
    names = [n.strip() for n in app_file.split(",")] if app_file else None
    folders = []
    for d, subdirs, _ in os.walk(code_dir):
        subdirs[:] = sorted(x for x in subdirs if not x.startswith((".", "__")) and x not in _SKIP_DIRS)
        folders.append(d)
    for d in folders:
        rel = os.path.relpath(d, code_dir).replace(os.sep, "/")
        if only and os.path.basename(d) not in only and rel not in only:
            continue
        if names:
            hit = next((os.path.join(d, n) for n in names if os.path.isfile(os.path.join(d, n))), None)
            picks = [hit] if hit else []
        else:
            picks = _find_app_files(d)
        if len(picks) == 1:
            apps.append((_app_name(picks[0], code_dir, [n for n, _ in apps]), picks[0]))
        elif len(picks) > 1:
            unsure.append((d, picks))
    return apps, unsure


def _guess_website(apps):
    """Which app is the website you open in the browser: pages (templates / render_template / HTML),
    a home page route, a name like front/web/ui/site/store/portal/dashboard."""
    import re
    best, pick = -1, apps[0][0]
    for name, f in apps:
        try:
            with open(f, encoding="utf-8", errors="ignore") as fh:
                src = fh.read()
        except OSError:
            continue
        score = 0
        score += 3 if os.path.isdir(os.path.join(os.path.dirname(f), "templates")) else 0
        score += 3 if "render_template" in src or "<html" in src.lower() or "<form" in src.lower() else 0
        score += 1 if re.search(r"""route\(\s*["']/["']""", src) else 0
        score += 2 if re.search(r"front|web|ui|site|store|portal|dashboard|gui|client",
                                name + " " + os.path.basename(f), re.I) else 0
        if score > best:
            best, pick = score, name
    return pick


def _init_settings(a):
    """python mydbg_app.py init [folder]: write a starter mydbg_app.ini with the apps found."""
    folder = os.path.abspath(next((x for x in a if not x.startswith("--")), "."))
    target = os.path.join(os.getcwd(), SETTINGS_NAME)
    if os.path.exists(target) and "--force" not in a:
        sys.exit(f"[mydbg] {target} already exists (edit it, or add --force to replace it)")
    apps, unsure = _discover_apps(folder)
    if apps:                                               # the website first: it is the one you open
        web = _guess_website(apps)
        apps = [x for x in apps if x[0] == web] + [x for x in apps if x[0] != web]
    lines = [os.path.relpath(f, os.getcwd()).replace(os.sep, "/") for _, f in apps]
    for d, picks in unsure:
        lines.append(f"# {os.path.relpath(d, os.getcwd())}: several candidates, keep one:")
        lines += ["# " + os.path.relpath(p, os.getcwd()).replace(os.sep, "/") for p in picks]
    if not lines:
        lines = ["# no apps found automatically: add the files you run in Spyder here, e.g.",
                 "# services/storefront/start_storefront.py"]
    website = f"website = {apps[0][0]}" if apps else "# website ="
    with open(target, "w", encoding="utf-8") as f:
        f.write(_SETTINGS_TEMPLATE.format(apps="\n".join(lines), website=website))
    print(f"[mydbg] wrote {target}")
    for n, f in apps:
        print(f"         {n:<16} {os.path.relpath(f, os.getcwd())}")
    print("[mydbg] check the [apps] list and the options, then start with:   python <path to>/mydbg_app.py")


def _check_apps(apps, run_in, root, quiet_ok=False):
    """Check before starting: Python and Flask, each app's file, port, imports and the files it reads.
    Prints what it finds; returns False if something will certainly fail."""
    import ast
    import re
    import socket
    from importlib.metadata import version, PackageNotFoundError
    ok = True
    print(f"[mydbg] check-up: Python {sys.version.split()[0]} ({sys.executable})")
    for pkg in ("flask", "werkzeug"):
        try:
            print(f"           {pkg} {version(pkg)}")
        except PackageNotFoundError:
            print(f"           {pkg}: NOT installed in this Python - wrong environment?")
            ok = False
    seen_ports = {}
    for name, f in apps:
        problems, notes = [], []
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                src = fh.read()
            tree = ast.parse(src, f)
        except SyntaxError as e:
            print(f"   [x] {name}: syntax error in {os.path.basename(f)} line {e.lineno}: {e.msg}")
            ok = False
            continue
        app_dir = os.path.dirname(f)
        where = run_in or app_dir
        # port
        for m in re.finditer(r"\bport\b\s*[=:]\s*(\d{2,5})", src, re.I):
            port = int(m.group(1))
            if port in seen_ports and seen_ports[port] != name:
                problems.append(f"port {port} is also used by {seen_ports[port]}")
            seen_ports[port] = name
            with socket.socket() as s:
                s.settimeout(0.3)
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    problems.append(f"port {port} is already in use - is this app still running in Spyder?")
            break
        # imports
        paths = [app_dir, root or app_dir, where] + sys.path
        missing = set()
        for node in tree.body:
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods = [node.module.split(".")[0]]
            for mod in mods:
                if mod in sys.builtin_module_names or mod in missing:
                    continue
                found = any(os.path.exists(os.path.join(p, mod + ".py")) or os.path.isdir(os.path.join(p, mod))
                            for p in paths[:3]) or importlib.util.find_spec(mod) is not None
                if not found:
                    missing.add(mod)
        if missing:
            problems.append(f"can't import {', '.join(sorted(missing))} in this Python - wrong environment, "
                            f"or a folder Spyder adds to the path (use --root / --cwd)")
        # files read by a relative path
        rel_files = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                v = node.value
                if re.fullmatch(r"[\w.\-]+(/[\w.\-]+)*\.(csv|xlsx?|json|ya?ml|ini|cfg|txt|pkl|pickle|parquet|db|sqlite|toml)",
                                v) and not v.startswith("/"):
                    rel_files.add(v)
        for v in sorted(rel_files):
            if os.path.exists(os.path.join(where, v)):
                continue
            if not run_in and os.path.exists(os.path.join(os.getcwd(), v)):
                notes.append(f"reads '{v}', which exists in {os.getcwd()} but not in its own folder: add --cwd . (or cwd = . in mydbg_app.ini)")
            elif run_in is None and root and os.path.exists(os.path.join(root, v)):
                notes.append(f"reads '{v}', found under {root}: add --cwd {root}")
        if problems:
            ok = False
            for p in problems:
                print(f"   [x] {name}: {p}")
        for n in notes:
            print(f"   [!] {name}: {n}")
        if not problems and not notes and not quiet_ok:
            print(f"   [ok] {name} ({os.path.relpath(f, root) if root else f})")
    return ok


def _write_reports_index(base, open_it=False):
    """One index.html in the reports folder, linking every app's report and every session run."""
    import csv as _csv
    import html as _h

    def rows_for(folder):
        out = []
        if not os.path.isdir(folder):
            return out
        for fn in sorted(os.listdir(folder)):
            if not fn.endswith(".html") or fn == "index.html":
                continue
            name = fn[:-5]
            idx = os.path.join(folder, name + "_calls", "index.csv")
            calls = 0
            if os.path.exists(idx):
                with open(idx, newline="", encoding="utf-8") as f:
                    calls = max(0, sum(1 for _ in _csv.reader(f)) - 1)
            p = os.path.join(folder, fn)
            out.append((name, os.path.relpath(p, base).replace(os.sep, "/"), calls,
                        datetime.datetime.fromtimestamp(os.path.getmtime(p)).strftime("%Y-%m-%d %H:%M"),
                        os.path.relpath(os.path.join(folder, name + "_calls"), base).replace(os.sep, "/")))
        return out

    def table(rows):
        if not rows:
            return "<p class=m>none</p>"
        t = ["<table><tr><th>App</th><th>Calls saved</th><th>Recorded</th><th>Replay folder</th></tr>"]
        for name, href, calls, when, calls_dir in rows:
            t.append(f"<tr><td><a href='{_h.escape(href)}'>{_h.escape(name)}</a></td><td>{calls:,}</td>"
                     f"<td>{when}</td><td><code>{_h.escape(calls_dir)}</code></td></tr>")
        t.append("</table>")
        return "".join(t)
    parts = ["<h2>Latest run</h2>", table(rows_for(base))]
    runs = os.path.join(base, "runs")
    if os.path.isdir(runs):
        for r in sorted(os.listdir(runs)):
            if os.path.isdir(os.path.join(runs, r)):
                parts += [f"<h2>Session: {_h.escape(r)}</h2>", table(rows_for(os.path.join(runs, r)))]
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>mydbg reports</title>
<meta name="viewport" content="width=device-width, initial-scale=1"><style>
body{{font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;margin:24px;color:#1d1d1f}}
h1{{font-size:20px;margin:0 0 4px}} h2{{font-size:15px;margin:22px 0 6px}} .m{{color:#86868b}}
table{{border-collapse:collapse}} th,td{{text-align:left;padding:5px 14px 5px 0;border-bottom:1px solid #e5e5ea}}
th{{font-size:11px;letter-spacing:.06em;color:#86868b}} a{{color:#0b5cad;font-weight:600}}
code{{font-size:12px;color:#555}}
@media (prefers-color-scheme:dark){{body{{background:#1c1c1e;color:#f2f2f7}} a{{color:#64a8ff}}
th,td{{border-color:#3a3a3c}} code{{color:#aaa}}}}
</style></head><body><h1>mydbg reports</h1>
<div class=m>{_h.escape(base)} · updated {datetime.datetime.now().strftime("%Y-%m-%d %H:%M")}</div>
{''.join(parts)}
<p class=m>Replay a call in Python: <code>from mydbg import load_call; c = load_call(N, folder="&lt;replay folder&gt;")</code>,
or use the copy button next to any call in a report.</p></body></html>"""
    path = os.path.join(base, "index.html")
    os.makedirs(base, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"[mydbg] all reports: {path}", flush=True)
    if open_it:
        _open_in_browser(path)
    return path


def _open_in_browser(target):
    try:
        import webbrowser
        from pathlib import Path
        url = target if target.startswith("http") else Path(target).resolve().as_uri()
        webbrowser.open(url)
    except Exception:
        pass


def _record_apps(a):
    """python mydbg.py record-apps CODE_DIR [options]: start every app under CODE_DIR, each one recorded.
    With --session NAME(s): run saved sessions instead of clicking (each in a fresh start of the apps)."""
    a = list(a)
    if any(x.strip() in ("\\", "^", "`") for x in a):
        sys.exit("[mydbg] a '\\' on its own: that breaks a long command over several lines on Mac/Linux only.\n"
                 "        On Windows, put the whole command on ONE line (or end lines with ^ in cmd / Anaconda Prompt,\n"
                 "        ` in PowerShell). Easiest: run  python mydbg_app.py init  once, then just  python mydbg_app.py")
    check_only = "--check-only" in a
    a = [x for x in a if x != "--check-only"]
    takes_value = {"--app-file", "--only", "--apps-file", "--out-dir", "--root", "--cwd", "--session", "--website",
                   "--settings", "--max-calls", "--max-lines", "--rows", "--max-mb", "--skip", "--detail"}
    given_apps, k = False, 0
    while k < len(a):                                       # were apps given on the command line?
        if a[k] in takes_value:
            given_apps = given_apps or a[k] == "--apps-file"
            k += 2
            continue
        if a[k].endswith(".py") or (not a[k].startswith("--") and os.path.isdir(a[k])):
            given_apps = True
        k += 1
    settings = None
    if "--settings" in a:
        k = a.index("--settings")
        settings = os.path.abspath(a[k + 1])
        del a[k:k + 2]
        if not os.path.isfile(settings):
            sys.exit(f"[mydbg] settings file not found: {settings}")
    elif not given_apps:
        settings = _find_settings(os.getcwd())
        if not settings:
            sys.exit(f"[mydbg] which apps should I start? Either:\n"
                     f"        - create a settings file once:   python mydbg_app.py init     (then just: python mydbg_app.py)\n"
                     f"        - or name the app files:          python mydbg_app.py folder1/one.py folder2/two.py\n"
                     f"        - or give the folder with them:   python mydbg_app.py <folder>")
    if settings:
        print(f"[mydbg] settings: {settings}", flush=True)
        a = _settings_to_args(settings) + a
    no_open, no_check, website = "--no-open" in a, "--no-check" in a, None
    a = [x for x in a if x not in ("--no-open", "--no-check")]
    if "--website" in a:
        k = a.index("--website")
        website = a[k + 1]
        del a[k:k + 2]
    pass_opts, code_dir, app_file, only, out_dir, root = [], None, None, None, None, None
    cwd = None                                              # None: each app runs in its own folder
    app_files = []                                          # .py files given directly
    session_spec = False
    with_value = {"--max-calls", "--max-lines", "--rows", "--max-mb", "--skip", "--detail"}
    i = 0
    while i < len(a):
        x = a[i]
        if x == "--app-file":
            app_file = a[i + 1]; i += 2
        elif x == "--only":
            only = [p.strip() for p in a[i + 1].split(",") if p.strip()]; i += 2
        elif x == "--apps-file":                            # a text file: one app file per line
            lst = os.path.abspath(a[i + 1])
            if not os.path.isfile(lst):
                sys.exit(f"[mydbg] can't find the list of apps: {lst}")
            with open(lst, encoding="utf-8") as fh:
                for line in fh:
                    line = line.split("#", 1)[0].strip().strip('"')
                    if line:
                        p = os.path.expanduser(line)
                        app_files.append(os.path.abspath(p if os.path.isabs(p) else os.path.join(os.path.dirname(lst), p)))
            i += 2
        elif x == "--out-dir":
            out_dir = a[i + 1]; i += 2
        elif x == "--root":
            root = os.path.abspath(a[i + 1]); i += 2
        elif x == "--cwd":
            cwd = os.path.abspath(a[i + 1]); i += 2
        elif x == "--session":
            nxt = a[i + 1] if i + 1 < len(a) else None
            folder_next = nxt is not None and code_dir is None and not app_files and os.path.isdir(nxt) \
                and i + 2 >= len(a)                          # "--session FOLDER": no name, then the folder
            if nxt is not None and not nxt.startswith("--") and not nxt.endswith(".py") and not folder_next:
                session_spec = a[i + 1]; i += 2
            else:
                session_spec = ""; i += 1              # no name given: choose from the list
        elif x in with_value:
            pass_opts += [x, a[i + 1]]; i += 2
        elif x in ("--all", "--calls-only"):
            pass_opts.append(x); i += 1
        elif x.endswith(".py"):
            app_files.append(os.path.abspath(x)); i += 1
        elif code_dir is None:
            code_dir = os.path.abspath(x); i += 1
        else:
            sys.exit(f"[mydbg] unexpected argument: {x}")
    missing_files = [f for f in app_files if not os.path.isfile(f)]
    if missing_files:
        sys.exit(f"[mydbg] can't find: {', '.join(missing_files)} (you are in {os.getcwd()})")
    if app_files and not code_dir:
        code_dir = os.path.commonpath([os.path.dirname(f) for f in app_files])
        if len(app_files) == 1:
            code_dir = os.path.dirname(code_dir)
    if code_dir and not os.path.isdir(code_dir):
        here = os.getcwd()
        subs = [d for d in sorted(os.listdir(here)) if os.path.isdir(d) and not d.startswith(".")][:12]
        sys.exit(f"[mydbg] can't find the folder '{os.path.relpath(code_dir, here)}'\n"
                 f"        looked for: {code_dir}\n"
                 f"        you are in: {here}\n"
                 f"        folders here: {', '.join(subs) or '(none)'}\n"
                 f"        Go to your project folder first (cd ...), or give the full path to the code folder, e.g.\n"
                 f"        python mydbg_app.py \"/Users/you/Downloads/my project/code\"")
    if not code_dir:
        sys.exit("[mydbg] usage: python mydbg_app.py FOLDER_WITH_THE_APPS [--session NAME] [--only a,b] [--app-file NAME] "
                 "[--out-dir DIR] [--all | --calls-only | --detail A,B]")
    apps, unsure = [], []
    if app_files:                                           # the app files you listed
        for f in app_files:
            apps.append((_app_name(f, code_dir, [n for n, _ in apps]), f))
    else:                                                   # find the app file in each folder, any depth
        apps, unsure = _discover_apps(code_dir, only, app_file)
    for d, picks in unsure:
        print(f"[mydbg] {d} has several files that start a web app: "
              f"{', '.join(os.path.basename(p) for p in picks)}; none of them was started.\n"
              f"        Name the one to use with --app-file NAME, or list the app files directly:\n"
              f"        python mydbg_app.py folder1/one.py folder2/other.py ...   (or --apps-file my_apps.txt)",
              file=sys.stderr)
    if not apps:
        sys.exit(f"[mydbg] found no web app to start in {code_dir} or any of its subfolders.\n"
                 f"        mydbg_app looks for a .py file that creates a Flask app and runs it (app.run(...)).\n"
                 f"        Or list the app files directly:  python mydbg_app.py folder1/one.py folder2/other.py ...")
    print("[mydbg] apps: " + ", ".join(f"{n} ({os.path.relpath(f, code_dir)})" for n, f in apps), flush=True)
    if not no_check:
        fine = _check_apps(apps, cwd, root or code_dir)
        if check_only:
            print("[mydbg] check-up done" + ("" if fine else ": fix the [x] lines above before starting"))
            return
        if not fine:
            if sys.stdin.isatty() and input("[mydbg] some checks failed (see [x] above). Start anyway? [y/N] "
                                            ).strip().lower() == "y":
                pass
            else:
                sys.exit("[mydbg] not started: fix the [x] lines above (or add --no-check to start anyway)")
    elif check_only:
        return
    if website is None:
        website = apps[0][0] if app_files else _guess_website(apps)   # first listed app, or the likely website
    project = os.path.dirname(code_dir)
    out_dir = os.path.abspath(os.path.expanduser(out_dir or os.environ.get("MYDBG_OUT_DIR")
                                                 or os.path.join(os.getcwd(), "mydbg_traces")))
    sessions = None if session_spec is False else \
        _resolve_sessions(session_spec, _sessions_home(os.path.dirname(out_dir)))
    if not any(o in pass_opts for o in ("--all", "--calls-only", "--detail")):
        calls_only, detail = _ask_how_much()
        pass_opts += ["--calls-only"] if calls_only else (["--detail", detail] if detail else ["--all"])
    if cwd and not os.path.isdir(cwd):
        sys.exit(f"[mydbg] --cwd folder not found: {cwd}")
    pass_opts = pass_opts + (["--cwd-for-apps", cwd] if cwd else [])
    if not sessions:
        _run_apps_once(apps, pass_opts, root or code_dir, out_dir, None, website=website, open_web=not no_open)
    else:
        for k, (name, path) in enumerate(sessions, 1):
            print(f"\n[mydbg] === session {k}/{len(sessions)}: {name} ===", flush=True)
            if _run_apps_once(apps, pass_opts, root or code_dir, os.path.join(out_dir, "runs", name),
                              path) == "stop":
                break
    _write_reports_index(out_dir, open_it=not no_open)


def _run_apps_once(apps, pass_opts, root, out_dir, session, website=None, open_web=False):
    """Start the apps (each recorded), then either wait for Ctrl+C or run one session script; stop them and
    write one report per app into out_dir."""
    import signal
    import subprocess
    os.makedirs(out_dir, exist_ok=True)
    procs, ready, hints, urls = [], set(), {}, {}
    env = dict(os.environ, PYTHONUNBUFFERED="1", MYDBG_NO_ASK="1", MYDBG_WEB="1",
               FOR_DISABLE_CONSOLE_CTRL_HANDLER="1")       # see the note at the top of this file
    import tempfile
    stop_dir = tempfile.mkdtemp(prefix="mydbg_stop_")
    win = os.name == "nt"
    run_in = None
    if "--cwd-for-apps" in pass_opts:
        k = pass_opts.index("--cwd-for-apps")
        run_in, pass_opts = pass_opts[k + 1], pass_opts[:k] + pass_opts[k + 2:]
    for name, f in apps:
        cmd = [sys.executable, _THIS, "record", *pass_opts, "--root", root,
               "--out", os.path.join(out_dir, name + ".html"), f]
        p_env = dict(env, MYDBG_STOP_FILE=os.path.join(stop_dir, name + ".stop"))
        p = subprocess.Popen(cmd, cwd=run_in or os.path.dirname(f), env=p_env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, bufsize=1,
                             creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if win else 0)
        procs.append((name, p))

        def pump(name=name, p=p):
            for line in p.stdout:
                if "Running on http" in line:
                    ready.add(name)
                    m = re.search(r"Running on (http://\S+)", line)
                    if m and name not in urls:
                        urls[name] = m.group(1).rstrip("/")
                sys.stdout.write(f"[{name}] {line}")
                if "FileNotFoundError" in line and "'/" not in line and not hints.get("cwd") and not run_in:
                    hints["cwd"] = True                 # a relative path: the app may expect another folder
                    sys.stdout.write(
                        f"[mydbg] hint: {name} couldn't find a file by a relative path. Each app runs in its own "
                        f"folder (like Spyder's default). If your code opens files relative to the project "
                        f"folder, stop with Ctrl+C and start again with  --cwd <project folder>  (e.g. --cwd .)\n")
                sys.stdout.flush()
        threading.Thread(target=pump, daemon=True).start()
    print(f"[mydbg] started {len(procs)} app(s), each recorded: {', '.join(n for n, _ in procs)}", flush=True)
    interrupted = False
    try:
        if session:
            t0 = time.time()
            while len(ready) < len(procs) and time.time() - t0 < 180:
                if all(p.poll() is not None for _, p in procs):
                    break
                time.sleep(0.5)
            missing = [n for n, _ in procs if n not in ready]
            if missing:
                print(f"[mydbg] note: no 'Running on' line yet from {', '.join(missing)}; running the session anyway",
                      flush=True)
            time.sleep(1.0)
            print(f"[mydbg] running the session: {session}", flush=True)
            r = subprocess.run([sys.executable, session], cwd=os.path.dirname(session))
            print(f"[mydbg] session finished ({'ok' if r.returncode == 0 else 'exit code %d' % r.returncode})",
                  flush=True)
        else:
            t0, announced = time.time(), False
            while any(p.poll() is None for _, p in procs):
                if not announced and (len(ready) == len(procs) or time.time() - t0 > 90):
                    announced = True
                    print("\n[mydbg] ready:", flush=True)
                    for n, _ in procs:
                        print(f"   {n:<18} {urls.get(n, '(no address yet - see its messages above)')}", flush=True)
                    if website and website in urls:
                        print(f"[mydbg] opening the website: {urls[website]}", flush=True)
                        if open_web:
                            _open_in_browser(urls[website])
                    print(f"[mydbg] use the website as usual; press Ctrl+C here when done to write the reports "
                          f"to {out_dir}\n", flush=True)
                time.sleep(0.5)
    except KeyboardInterrupt:
        interrupted = True
    print("\n[mydbg] stopping the apps and writing the reports (this can take a moment)...", flush=True)
    for name, _ in procs:                      # 1) ask each app to stop: it writes its report, then exits
        try:
            open(os.path.join(stop_dir, name + ".stop"), "w").close()
        except OSError:
            pass
    t0 = time.time()
    while time.time() - t0 < 20 and any(p.poll() is None for _, p in procs):
        time.sleep(0.3)
    for _, p in procs:                         # 2) fallback for an app that didn't react: a stop signal
        if p.poll() is None:
            try:
                p.send_signal(signal.CTRL_BREAK_EVENT if win else signal.SIGINT)
            except Exception:
                pass
    deadline = time.time() + 300
    for name, p in procs:
        try:
            p.wait(timeout=max(1, deadline - time.time()))
        except subprocess.TimeoutExpired:
            print(f"[mydbg] {name} did not stop; killing it (its report may be missing)", flush=True)
            p.kill()
    time.sleep(0.3)
    try:
        import shutil
        shutil.rmtree(stop_dir, ignore_errors=True)
    except Exception:
        pass
    print("[mydbg] reports:", flush=True)
    missing = []
    for name, p in procs:
        html_path = os.path.join(out_dir, name + ".html")
        if os.path.exists(html_path):
            print(f"   {html_path}", flush=True)
        else:
            missing.append(name)
            print(f"   {html_path}   (missing: {name} ended with exit code {p.returncode}; "
                  f"see its messages above)", flush=True)
    if missing:
        print(f"[mydbg] no report for {', '.join(missing)}: that app stopped before it could write it, usually "
              f"because it failed at start (look for a Traceback with its name above) or was closed from outside.",
              flush=True)
    return "stop" if interrupted else "ok"


def _watch_stop_file(path):
    """mydbg_app asks a recorded app to stop by creating this file (works the same on Windows, where console
    signals often don't reach the apps). The app then stops as after Ctrl+C and writes its report."""
    if not path:
        return
    import _thread

    def watch():
        while True:
            time.sleep(0.3)
            if os.path.exists(path):
                _thread.interrupt_main()          # like Ctrl+C in this app: recording ends, report is written
                return
    threading.Thread(target=watch, daemon=True, name="mydbg-stop-watch").start()


def _ctrl_c_on():
    """Make Ctrl+C stop the program even if it was started with Ctrl+C ignored (as background jobs and
    some IDE launchers are); recording then ends normally and the report is written."""
    try:
        import signal
        if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
            signal.signal(signal.SIGINT, signal.default_int_handler)
        if hasattr(signal, "SIGBREAK"):
            # Windows: mydbg_app stops each app with Ctrl+Break, which by default kills the process at once,
            # before the report is written. Treat it like Ctrl+C instead.
            signal.signal(signal.SIGBREAK, signal.default_int_handler)
    except (ValueError, OSError):
        pass


def _take_global_flags(a):
    """--sessions-dir DIR anywhere on the command line (sets MYDBG_SESSIONS_DIR for this run)."""
    a = list(a)
    if "--sessions-dir" in a:
        k = a.index("--sessions-dir")
        if k + 1 >= len(a):
            sys.exit("[mydbg] --sessions-dir needs a folder")
        os.environ["MYDBG_SESSIONS_DIR"] = os.path.abspath(os.path.expanduser(a[k + 1]))
        del a[k:k + 2]
    return a


def _main():
    _ctrl_c_on()
    a = _take_global_flags(sys.argv[1:])
    if a and a[0] == "record-apps":
        return _record_apps(a[1:])
    if a and a[0] == "make-script":
        return _make_session_script(a[1:])
    if a and a[0] == "init":
        return _init_settings(a[1:])
    if a and a[0] == "check":
        return _record_apps(a[1:] + ["--check-only"])
    if a and a[0] == "sessions":
        return _print_sessions(_sessions_home(os.path.abspath(a[1] if len(a) > 1 else ".")))
    if len(a) < 2 or a[0] not in ("step", "record"):
        print(__doc__); sys.exit(1)
    mode = a.pop(0)
    opts = {"--out": "trace.html", "--root": None, "--max-calls": "20", "--skip": "",
            "--max-lines": "2000", "--rows": "5", "--max-mb": "200"}
    calls_only = full = False
    opts["--detail"] = ""
    while a and (a[0] in opts or a[0] in ("--calls-only", "--all")):
        if a[0] == "--calls-only":
            calls_only = True; a = a[1:]
        elif a[0] == "--all":
            full = True; a = a[1:]
        else:
            opts[a[0]] = a[1]; a = a[2:]

    script = main_module = None
    if a[0] == "-m":                                     # python mydbg.py record -m pkg.cli args
        main_module = a[1]
        kind, target_file = "module", None
        spec = importlib.util.find_spec(main_module)
        target_file = spec.origin if spec else None
        sys.argv = [target_file or main_module] + a[2:]
        title = "python -m " + " ".join([main_module] + a[2:])
    elif a[0].endswith(".py") or os.path.isfile(a[0]):  # python mydbg.py record my_model.py args
        kind = "script"
        script = target_file = os.path.abspath(a[0])
        sys.argv = a
        shown = os.path.basename(script)
        if shown in ("app.py", "main.py", "run.py", "__main__.py"):        # e.g. code/b_model/app.py
            shown = os.path.basename(os.path.dirname(script)) + "/" + shown
        title = " ".join([shown] + a[1:])
    else:                                                # python mydbg.py record creditloss run ...
        kind = "command"
        ep = _console_script(a[0])
        sys.argv = a
        title = " ".join(a)
    root = opts["--root"] or (os.path.dirname(script) if script else os.getcwd())
    sys.path.insert(0, os.path.dirname(script) if script else os.getcwd())

    if kind == "script":
        # run the script as a real __main__ module so its classes/functions pickle by name
        main_mod = types.ModuleType("__main__")
        main_mod.__file__ = script
        main_mod.__builtins__ = __builtins__
        sys.modules["__main__"] = main_mod
        glb = main_mod.__dict__
        with open(script, "rb") as f:
            code = compile(f.read(), script, "exec")
        run = lambda: exec(code, glb)
    elif kind == "module":
        import runpy
        run = lambda: runpy.run_module(main_module, run_name="__main__", alter_sys=True)
    else:
        func = ep.load()                                 # imports the package (not recorded)
        target_file = getattr(sys.modules.get(func.__module__), "__file__", None)
        main_module = None

        def run():
            rv = func()
            if rv not in (None, 0):
                raise SystemExit(rv)

    if target_file and not _Filter(root)(target_file):
        print(f"[mydbg] WARNING: {target_file}\n"
              f"        is outside --root {root}, so its code will not be shown.\n"
              f"        Run from your project folder, or add --root <folder that contains it>.\n"
              f"        (If the package was installed with plain 'pip install .', reinstall it with 'pip install -e .')",
              file=sys.stderr)

    if mode == "step":
        dbg = ProjectPdb(root)
        print(_BANNER)
        if kind == "script":
            dbg.run(code, glb)
        else:
            dbg.runcall(run)
        return

    data_dir = os.path.splitext(opts["--out"])[0] + "_calls"
    os.makedirs(data_dir, exist_ok=True)
    for fn in os.listdir(data_dir):                      # clear the previous run
        if fn.endswith(".pkl") or fn == "index.csv":
            os.remove(os.path.join(data_dir, fn))
    obj_dir = os.path.join(data_dir, "objects")
    if os.path.isdir(obj_dir):
        for fn in os.listdir(obj_dir):
            if fn.endswith(".pkl"):
                os.remove(os.path.join(obj_dir, fn))
    rec = Recorder(root, script, data_dir, int(opts["--max-calls"]), int(opts["--max-lines"]),
                   int(opts["--rows"]), float(opts["--max-mb"]), title=title, main_module=main_module)
    detail = opts["--detail"]
    if not (calls_only or full or detail):
        calls_only, detail = _ask_how_much()
    rec.calls_only = calls_only
    rec.detail = [p.strip().replace("\\", "/") for p in detail.split(",") if p.strip()]
    rec.skip = [p.strip().replace("\\", "/") for p in opts["--skip"].split(",") if p.strip()]
    mode_txt = (f" (code lines only in: {', '.join(rec.detail)})" if rec.detail
                else " (calls only)" if calls_only else " (everything)")
    print(f"[mydbg] recording{mode_txt}... progress every 5 s; "
          f"the report is written at the end", file=sys.stderr)
    t0, crash = time.perf_counter(), None
    rec.t_start = rec.last_progress = t0
    _watch_stop_file(os.environ.get("MYDBG_STOP_FILE"))
    _no_reloader()
    if os.environ.get("MYDBG_WEB") or (script and "flask" in open(script, encoding="utf-8", errors="ignore").read().lower()):
        _log_requests(data_dir, rec.max_bytes)
    threading.settrace(rec.global_trace)       # also record work done in threads (e.g. web requests)
    sys.settrace(rec.global_trace)
    try:
        run()
    except SystemExit as e:                              # CLIs (click, argparse) exit this way
        if e.code not in (None, 0):
            crash = f"SystemExit({e.code})"
        raise
    except BaseException as e:
        crash = f"{type(e).__name__}: {e}"
        raise
    finally:
        sys.settrace(None)
        threading.settrace(None)
        old_sigint = old_sigbreak = None
        try:                                   # a second Ctrl+C must not interrupt writing the report
            import signal
            old_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
            if hasattr(signal, "SIGBREAK"):    # Windows
                old_sigbreak = signal.signal(signal.SIGBREAK, signal.SIG_IGN)
        except (ValueError, OSError):
            pass
        if sys.stderr.isatty():
            sys.stderr.write("\n")
        print("[mydbg] writing report...", file=sys.stderr)
        rec.write_index()
        rec.write_html(opts["--out"], time.perf_counter() - t0, crash)
        print(f"[mydbg] report: {os.path.abspath(opts['--out'])}\n"
              f"[mydbg] {len(rec.index)} calls saved in {os.path.abspath(data_dir)} "
              f"({rec.bytes_written / 1e6:,.0f} MB)", file=sys.stderr)
        if old_sigint is not None:             # Ctrl+C works again (e.g. in a Spyder console)
            try:
                signal.signal(signal.SIGINT, old_sigint)
                if old_sigbreak is not None:
                    signal.signal(signal.SIGBREAK, old_sigbreak)
            except (ValueError, OSError):
                pass


if __name__ == "__main__":
    # Re-import this file as the module "mydbg", so saved objects never refer to "__main__.<our class>".
    _spec = importlib.util.spec_from_file_location("mydbg", _THIS)
    _m = importlib.util.module_from_spec(_spec)
    sys.modules["mydbg"] = _m
    _spec.loader.exec_module(_m)
    _m._main()
