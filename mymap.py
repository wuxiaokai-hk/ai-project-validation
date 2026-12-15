#!/usr/bin/env python3
"""
mymap.py - static structure map of a Python project (standard library only).

Companion to mydbg: mydbg records what HAPPENED on one run;
mymap shows what EXISTS and how it connects, without running anything.

Usage
-----
    python mymap.py PROJECT_DIR                       # writes PROJECT_DIR/_mymap/
    python mymap.py PROJECT_DIR -o out_dir
    python mymap.py PROJECT_DIR --trace trace.txt     # mark functions that ran
    python mymap.py PROJECT_DIR --depth 6             # call-tree depth from entry points
    python mymap.py PROJECT_DIR --exclude tests docs
    python mymap.py svc_a/app.py svc_b/pricing/server.py   # several web apps (like mydbg_app)
    python mymap.py --apps-file my_apps.txt --trace mydbg_traces

Outputs (in the output folder)
------------------------------
    STRUCTURE.md    human-readable report (read this first)
    structure.json  everything, machine-readable (for diffing or feeding to other tools)
    modules.dot     module dependency graph (Graphviz)
    calls.dot       function call graph (Graphviz)
    structure.html  interactive view: open in any browser, no internet needed
                    (Flow: callers <- function -> callees; Call tree; Modules graph)

--trace accepts:
    * mydbg's trace_calls/index.csv (uses its "function" column), or
    * a text file, one function name per line ("pkg.mod.func" or "pkg.mod.Class.method"
      or just "func"), or
    * a JSON list of names, or a JSON dict whose keys are names, or
    * a JSON list of dicts that have a "func"/"function"/"name"/"qualname" key
      (plus optional "module"/"file").
Names are matched to the map by full name first, then by unique short name.
"""
import argparse
import ast
import json
import os
import sys
from collections import defaultdict, Counter

SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "env", ".idea", ".vscode",
             "build", "dist", ".ipynb_checkpoints", "_mymap", "node_modules", ".mypy_cache",
             ".pytest_cache", "site-packages"}

IO_READ = {"read_csv", "read_excel", "read_parquet", "read_sql", "read_sql_query",
           "read_json", "read_pickle", "read_table", "read_feather", "read_hdf",
           "load", "loads", "loadtxt", "genfromtxt", "read_text", "read_bytes",
           "connect", "urlopen", "get"}
IO_WRITE = {"to_csv", "to_excel", "to_parquet", "to_sql", "to_json", "to_pickle",
            "to_feather", "to_hdf", "dump", "dumps", "savetxt", "save", "savefig",
            "write_text", "write_bytes", "post", "put"}
ENTRY_DECOS = {"route", "get", "post", "put", "delete", "patch", "command", "group",
               "callback", "task", "app.route"}


# ----------------------------------------------------------------------------- helpers
def dotted(node):
    """ast expr -> 'a.b.c' string if it is a plain name/attribute chain, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    if isinstance(node, ast.Call):
        inner = dotted(node.func)
        return (inner + "()." + ".".join(reversed(parts))) if inner and parts else None
    return None


def const_str(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        out = []
        for v in node.values:
            out.append(v.value if isinstance(v, ast.Constant) else "{…}")
        return "".join(out)
    return None


HTTP_VERBS = {"get", "post", "put", "delete", "patch", "request", "urlopen", "Request"}


def _url_from_concat(node):
    """BASE + "/price" -> "{…}/price" (so the path can still be matched to a route)."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = const_str(node.left) or _url_from_concat(node.left) or "{…}"
        right = const_str(node.right) or _url_from_concat(node.right) or "{…}"
        return left + right
    return None


def first_line(doc):
    if not doc:
        return ""
    for line in doc.strip().splitlines():
        if line.strip():
            return line.strip()
    return ""


def fmt_args(a: ast.arguments):
    out = []
    pos = a.posonlyargs + a.args
    defaults = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
    for arg, d in zip(pos, defaults):
        s = arg.arg
        if arg.annotation is not None:
            s += ": " + safe_unparse(arg.annotation)
        if d is not None:
            s += "=" + safe_unparse(d, 25)
        out.append(s)
    if a.vararg:
        out.append("*" + a.vararg.arg)
    elif a.kwonlyargs:
        out.append("*")
    for arg, d in zip(a.kwonlyargs, a.kw_defaults):
        s = arg.arg + ("=" + safe_unparse(d, 25) if d is not None else "")
        out.append(s)
    if a.kwarg:
        out.append("**" + a.kwarg.arg)
    return ", ".join(out)


def safe_unparse(node, limit=60):
    try:
        s = ast.unparse(node)
    except Exception:
        s = "…"
    return s if len(s) <= limit else s[: limit - 1] + "…"


def module_name(root, path):
    rel = os.path.relpath(path, root)[:-3]  # strip .py
    parts = rel.split(os.sep)
    if parts[-1] == "__init__":
        parts = parts[:-1] or [os.path.basename(root)]
    return ".".join(parts)


# ----------------------------------------------------------------------------- scanning
class ModuleScanner(ast.NodeVisitor):
    def __init__(self, modname, is_pkg):
        self.mod = modname
        self.is_pkg = is_pkg
        self.imports = {}           # local alias -> fully dotted target
        self.import_list = []       # raw targets
        self.functions = {}         # qualname -> info
        self.classes = {}           # qualname -> info
        self.constants = {}         # NAME -> short repr
        self.env_keys = set()
        self.entry_main = False
        self.flask_apps = []
        self.ports = []             # app.run(port=...) in this module
        self.argparse = False
        self.stack = []             # current class / function qualname parts
        self.current_func = None

    # ---- imports
    def _resolve_relative(self, module, level):
        if level == 0:
            return module or ""
        base = self.mod.split(".")
        if not self.is_pkg:
            base = base[:-1]
        base = base[: len(base) - (level - 1)] if level > 1 else base
        return ".".join([p for p in base + ([module] if module else []) if p])

    def visit_Import(self, node):
        for a in node.names:
            self.imports[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
            self.import_list.append(a.name)
        self.generic_visit(node)

    def visit_ImportFrom(self, node):
        base = self._resolve_relative(node.module, node.level)
        for a in node.names:
            target = f"{base}.{a.name}" if base else a.name
            self.imports[a.asname or a.name] = target
            self.import_list.append(target if a.name != "*" else base)
        self.generic_visit(node)

    # ---- definitions
    def _qual(self, name):
        return ".".join([self.mod] + self.stack + [name])

    def visit_ClassDef(self, node):
        q = self._qual(node.name)
        self.classes[q] = {
            "name": node.name, "qualname": q, "line": node.lineno,
            "end": getattr(node, "end_lineno", node.lineno),
            "bases": [safe_unparse(b) for b in node.bases],
            "doc": first_line(ast.get_docstring(node)),
            "methods": [],
        }
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def _visit_func(self, node):
        q = self._qual(node.name)
        decos = [safe_unparse(d, 80) for d in node.decorator_list]
        info = {
            "name": node.name, "qualname": q, "line": node.lineno,
            "end": getattr(node, "end_lineno", node.lineno),
            "args": fmt_args(node.args),
            "returns": safe_unparse(node.returns) if node.returns is not None else "",
            "async": isinstance(node, ast.AsyncFunctionDef),
            "decorators": decos,
            "doc": first_line(ast.get_docstring(node)),
            "raw_calls": [],         # (dotted string, lineno)
            "var_types": {},         # local var -> dotted constructor call
            "reads": [], "writes": [],
            "env": [], "globals_used": [],
            "class": ".".join([self.mod] + self.stack) if self.stack and
                     ".".join([self.mod] + self.stack) in self.classes else None,
            "route": None, "route_path": None, "http": [],
        }
        for d in node.decorator_list:
            target = d.func if isinstance(d, ast.Call) else d
            dn = dotted(target) or ""
            if dn.split(".")[-1] in ENTRY_DECOS:
                path = const_str(d.args[0]) if isinstance(d, ast.Call) and d.args else None
                info["route"] = f"{dn}({path!r})" if path else dn
                info["route_path"] = path
        if info["class"]:
            self.classes[info["class"]]["methods"].append(node.name)
        self.functions[q] = info
        prev = self.current_func
        self.current_func = info
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()
        self.current_func = prev

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func

    # ---- module-level facts
    def visit_Assign(self, node):
        if self.current_func is not None and isinstance(node.value, ast.Call):
            ctor = dotted(node.value.func)
            if ctor:
                for t in node.targets:
                    tn = dotted(t)
                    if tn:
                        self.current_func.setdefault("var_types", {})[tn] = ctor
        if not self.stack:
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id.isupper():
                    self.constants[t.id] = safe_unparse(node.value, 50)
            if isinstance(node.value, ast.Call):
                fn = dotted(node.value.func) or ""
                if fn.split(".")[-1] in ("Flask", "Dash", "FastAPI"):
                    names = [t.id for t in node.targets if isinstance(t, ast.Name)]
                    self.flask_apps.extend(names)
        self.generic_visit(node)

    def visit_If(self, node):
        t = node.test
        if (isinstance(t, ast.Compare) and isinstance(t.left, ast.Name)
                and t.left.id == "__name__" and not self.stack):
            self.entry_main = True
            # calls made directly under __main__ are entry calls
            fake = {"raw_calls": [], "reads": [], "writes": [], "env": [], "globals_used": [],
                    "var_types": {}}
            prev = self.current_func
            self.current_func = fake
            for stmt in node.body:
                self.visit(stmt)
            self.current_func = prev
            self.main_calls = fake["raw_calls"]
            self.main_info = fake
            for stmt in node.orelse:
                self.visit(stmt)
            return
        self.generic_visit(node)

    def visit_Call(self, node):
        name = dotted(node.func)
        short = name.split(".")[-1] if name else ""
        if name and name.endswith("ArgumentParser"):
            self.argparse = True
        if short == "run" and name and name.split(".")[0] in self.flask_apps + ["app"]:
            for kw in node.keywords:
                if kw.arg == "port" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, int):
                    self.ports.append(kw.value.value)
            if len(node.args) > 1 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, int):
                self.ports.append(node.args[1].value)
        if self.current_func is not None and name:
            self.current_func["raw_calls"].append((name, node.lineno))
            target = None
            for arg in node.args[:1]:
                target = const_str(arg)
            if target is None:
                for kw in node.keywords:
                    if kw.arg in ("path", "filepath_or_buffer", "io", "fname", "file", "url"):
                        target = const_str(kw.value)
            label = (name, f"{name}({target!r})" if target else name)
            if short == "open":
                mode = "r"
                if len(node.args) > 1:
                    mode = const_str(node.args[1]) or "r"
                for kw in node.keywords:
                    if kw.arg == "mode":
                        mode = const_str(kw.value) or mode
                (self.current_func["writes"] if any(c in mode for c in "wax+")
                 else self.current_func["reads"]).append(label)
            elif short in IO_WRITE and "." in name:
                self.current_func["writes"].append(label)
            elif short in IO_READ and "." in name and short not in ("get",):
                self.current_func["reads"].append(label)
            elif short in ("get", "post", "put") and name.split(".")[0] in ("requests", "httpx", "session"):
                (self.current_func["reads"] if short == "get" else self.current_func["writes"]).append(label)
            # a call to another web app: requests.get("http://localhost:5001/price"), urlopen(f"{BASE}/x")
            if short in HTTP_VERBS and (name.split(".")[0] in ("requests", "httpx", "session", "s", "client")
                                        or "urlopen" in name or "Request" in name):
                url = None
                for arg in node.args[:1]:
                    url = const_str(arg) or _url_from_concat(arg)
                for kw in node.keywords:
                    if kw.arg in ("url", "fullurl"):
                        url = const_str(kw.value) or _url_from_concat(kw.value)
                if url and "/" in url:
                    verb = "GET" if short in ("urlopen", "Request", "request") else short.upper()
                    self.current_func["http"].append((verb, url))
        # env vars
        if name in ("os.getenv", "os.environ.get", "getenv", "environ.get") and node.args:
            k = const_str(node.args[0])
            if k:
                self.env_keys.add(k)
                if self.current_func is not None:
                    self.current_func["env"].append(k)
        self.generic_visit(node)

    def visit_Subscript(self, node):
        if dotted(node.value) in ("os.environ", "environ"):
            k = const_str(node.slice)
            if k:
                self.env_keys.add(k)
                if self.current_func is not None:
                    self.current_func["env"].append(k)
        self.generic_visit(node)

    def visit_Name(self, node):
        if (self.current_func is not None and isinstance(node.ctx, ast.Load)
                and node.id.isupper() and len(node.id) > 1):
            self.current_func["globals_used"].append(node.id)


def scan_project(root, exclude, only=None):
    """only: folders to walk (default: all of root). Module names stay relative to root."""
    modules = {}
    errors = []
    walks = []
    for top in (only or [root]):
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames[:] = sorted(d for d in dirnames
                                 if d not in SKIP_DIRS and d not in exclude and not d.startswith("."))
            walks.append((dirpath, dirnames, filenames))
    seen = set()
    for dirpath, dirnames, filenames in walks:
        if dirpath in seen:
            continue
        seen.add(dirpath)
        for fn in sorted(filenames):
            if not fn.endswith(".py"):
                continue
            path = os.path.join(dirpath, fn)
            mod = module_name(root, path)
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    src = f.read()
                tree = ast.parse(src, filename=path)
            except SyntaxError as e:
                errors.append(f"{os.path.relpath(path, root)}: SyntaxError line {e.lineno}")
                continue
            sc = ModuleScanner(mod, fn == "__init__.py")
            sc.main_calls = []
            sc.visit(tree)
            modules[mod] = {
                "module": mod, "path": os.path.relpath(path, root),
                "lines": src.count("\n") + 1,
                "doc": first_line(ast.get_docstring(tree)),
                "scanner": sc,
            }
    return modules, errors


# ----------------------------------------------------------------------------- resolving
def build_index(modules):
    all_funcs, all_classes = {}, {}
    for m in modules.values():
        all_funcs.update(m["scanner"].functions)
        all_classes.update(m["scanner"].classes)
    short = defaultdict(list)
    for q in all_funcs:
        short[q.split(".")[-1]].append(q)
    return all_funcs, all_classes, short


def resolve_call(name, mod, func_info, scanner, all_funcs, all_classes, modules):
    """Map a raw dotted call string to an internal function qualname (or None)."""
    parts = name.split(".")
    head, rest = parts[0], parts[1:]
    cands = []
    # self.method / cls.method
    if head in ("self", "cls") and func_info and func_info.get("class") and rest:
        cls = func_info["class"]
        cands.append(f"{cls}.{rest[0]}")
        # look in internal base classes
        for b in all_classes.get(cls, {}).get("bases", []):
            bq = scanner.imports.get(b.split(".")[0], f"{mod}.{b}")
            cands.append(f"{bq}.{rest[0]}")
    # object created earlier in this function: m = Forecaster(); m.fit()
    vt = (func_info or {}).get("var_types", {})
    for i in range(len(parts) - 1, 0, -1):
        var = ".".join(parts[:i])
        if var in vt:
            ctor = resolve_call(vt[var], mod, None, scanner, all_funcs, all_classes, modules)
            if ctor:
                cls = ctor[:-len(".__init__")] if ctor.endswith(".__init__") else ctor
                if cls in all_classes:
                    cands.append(".".join([cls] + parts[i:]))
            break
    # imported alias
    if head in scanner.imports:
        base = scanner.imports[head]
        cands.append(".".join([base] + rest))
    # same-module name (function, class constructor, nested)
    cands.append(".".join([mod] + parts))
    if func_info and func_info.get("qualname"):
        cands.append(f"{func_info['qualname']}.{name}")
        if func_info.get("class"):
            cands.append(f"{func_info['class']}.{name}")
    for c in cands:
        if c in all_funcs:
            return c
        if c in all_classes:  # constructor
            init = c + ".__init__"
            return init if init in all_funcs else c
    return None


def localize_imports(modules):
    """An app started from its own folder (as in Spyder: runfile('app.py', wdir=...)) imports its neighbours
    by short name: `import helpers` in svc1/app.py means svc1/helpers.py. Rewrite such imports to full names."""
    names = set(modules)

    def known(t):
        p = t.split(".")
        return any(".".join(p[:i]) in names for i in range(len(p), 0, -1))

    for mod, m in modules.items():
        sc = m["scanner"]
        pkg = mod.split(".")[:-1] if not sc.is_pkg else mod.split(".")
        prefixes = [".".join(pkg[:i]) for i in range(len(pkg), 0, -1)]
        fix = {}
        for t in set(sc.import_list) | set(sc.imports.values()):
            if not t or known(t):
                continue
            for pre in prefixes:
                if known(pre + "." + t):
                    fix[t] = pre + "." + t
                    break
        if fix:
            sc.imports = {k: fix.get(v, v) for k, v in sc.imports.items()}
            sc.import_list = [fix.get(t, t) for t in sc.import_list]


def _url_parts(url):
    """'http://localhost:5001/price/{…}?q=1' -> (5001, ['price', '*'])."""
    import re
    port = None
    m = re.search(r"://[^/:{}]*:(\d{2,5})", url) or re.search(r"^[^/]*:(\d{2,5})(?=/|$)", url)
    if m:
        port = int(m.group(1))
    path = re.sub(r"^[a-z]+://[^/]*", "", url)
    path = path.split("?")[0]
    if not path.startswith("/"):
        path = "/" + path.split("/", 1)[1] if "/" in path else ""
    segs = [("*" if "{" in sg or "<" in sg else sg) for sg in path.strip("/").split("/")]
    return port, segs


def _route_matches(route_segs, url_segs):
    if len(route_segs) != len(url_segs):
        return False
    return all(a == "*" or b == "*" or a == b for a, b in zip(route_segs, url_segs))


def analyse(modules):
    localize_imports(modules)
    all_funcs, all_classes, short_index = build_index(modules)
    internal_mods = set(modules)
    edges = defaultdict(set)            # caller -> callees (internal)
    ext_usage = Counter()               # top-level external libraries called
    mod_deps = defaultdict(set)
    entries = []

    def internal_module_of(target):
        p = target.split(".")
        for i in range(len(p), 0, -1):
            if ".".join(p[:i]) in internal_mods:
                return ".".join(p[:i])
        return None

    for mod, m in modules.items():
        sc = m["scanner"]
        for t in sc.import_list:
            im = internal_module_of(t)
            if im and im != mod:
                mod_deps[mod].add(im)
            elif not im and t:
                ext_usage[t.split(".")[0]] += 0  # register library
        for q, info in sc.functions.items():
            internal_names = set()
            for name, _ in info["raw_calls"]:
                tgt = resolve_call(name, mod, info, sc, all_funcs, all_classes, modules)
                if tgt:
                    edges[q].add(tgt)
                    internal_names.add(name)
                else:
                    head = name.split(".")[0]
                    lib = sc.imports.get(head, "").split(".")[0]
                    if lib and not internal_module_of(sc.imports.get(head, "")):
                        ext_usage[lib] += 1
            info["reads"] = [lab for n, lab in info["reads"] if n not in internal_names]
            info["writes"] = [lab for n, lab in info["writes"] if n not in internal_names]
            if info["route"]:
                entries.append((q, "route: " + info["route"]))
        if sc.entry_main:
            targets = []
            for name, _ in getattr(sc, "main_calls", []):
                tgt = resolve_call(name, mod, getattr(sc, "main_info", None), sc, all_funcs, all_classes, modules)
                if tgt:
                    targets.append(tgt)
            if not targets:
                for nm, _ in getattr(sc, "main_calls", []):
                    last = nm.split(".")[-1]
                    if f"{mod}.{last}" in all_funcs:
                        targets.append(f"{mod}.{last}")
            entries.append((f"{mod}:__main__", "if __name__ == '__main__'"
                             + (f" (web app, port {', '.join(map(str, sc.ports))})" if sc.ports else "")))
            if sc.flask_apps:                # a web app's __main__ runs app.run(): it leads to its routes
                targets += [q for q, f in sc.functions.items() if f["route"]]
            edges[f"{mod}:__main__"].update(targets)
        for app in sc.flask_apps:
            entries.append((f"{mod}.{app}", "web app object"))

    # calls from one web app to another over HTTP -> arrows to the route that answers them
    dir_ports = defaultdict(list)
    for mod, m in modules.items():
        dir_ports[os.path.dirname(m["path"])] += m["scanner"].ports
    routes = []
    for q, f in all_funcs.items():
        if f.get("route_path"):
            mod = next(mm for mm in modules if q.startswith(mm + "."))
            d = os.path.dirname(modules[mod]["path"])
            ports = modules[mod]["scanner"].ports or dir_ports.get(d, [])
            routes.append((q, ports, _url_parts(f["route_path"])[1]))
    http_edges = defaultdict(list)
    for q, f in all_funcs.items():
        for verb, url in f.get("http", []):
            port, segs = _url_parts(url)
            hits = [r for r, ports, rsegs in routes
                    if _route_matches(rsegs, segs) and (port is None or not ports or port in ports) and r != q]
            for r in hits[:3]:
                edges[q].add(r)
                http_edges[q].append((verb, url, r))
            if not hits:
                http_edges[q].append((verb, url, None))
        f["http_links"] = http_edges.get(q, [])

    called = set().union(*edges.values()) if edges else set()
    entry_names = {e[0] for e in entries}
    never_called = sorted(
        q for q, f in all_funcs.items()
        if q not in called and q not in entry_names and not f["name"].startswith("__")
        and not f["route"] and not f["decorators"])
    return all_funcs, all_classes, edges, mod_deps, entries, ext_usage, never_called, short_index


def find_cycles(graph):
    """Simple-cycle detection on the module graph (returns up to 20 cycles)."""
    cycles, seen = [], set()
    def dfs(node, path, onpath):
        for nxt in sorted(graph.get(node, ())):
            if nxt in onpath:
                cyc = path[path.index(nxt):] + [nxt]
                key = frozenset(cyc)
                if key not in seen:
                    seen.add(key)
                    cycles.append(cyc)
            elif len(path) < 12 and len(cycles) < 20:
                dfs(nxt, path + [nxt], onpath | {nxt})
    for n in sorted(graph):
        dfs(n, [n], {n})
    return cycles


# ----------------------------------------------------------------------------- trace
def trace_files(paths):
    """Each --trace value: a file, or a folder searched for mydbg index.csv files (e.g. mydbg_traces/)."""
    out = []
    for p in paths:
        if os.path.isdir(p):
            for dp, dn, fn in os.walk(p):
                dn[:] = [d for d in dn if d != "objects"]
                out += [os.path.join(dp, f) for f in fn if f == "index.csv"]
        else:
            out.append(p)
    return sorted(out)


def load_traces(paths, all_funcs, short_index, modules):
    counts, unmatched = Counter(), Counter()
    files = trace_files(paths)
    if not files:
        sys.exit(f"[mymap] no trace found in {', '.join(paths)}")
    for path in files:
        c, u = load_trace(path, all_funcs, short_index, modules)
        counts.update(c)
        unmatched.update(u)
    print(f"[mymap] trace: {sum(counts.values())} calls from {len(files)} file(s)", file=sys.stderr)
    return counts, unmatched


def load_trace(path, all_funcs, short_index, modules=None):
    with open(path, encoding="utf-8", errors="replace") as f:
        raw = f.read()
    names = []
    first = raw.split("\n", 1)[0]
    if path.lower().endswith(".csv") and "function" in first:     # mydbg's trace_calls/index.csv
        import csv, io
        by_file = {}
        for mod, m in (modules or {}).items():
            by_file.setdefault(m["path"].replace(os.sep, "/"), mod)
        for r in csv.DictReader(io.StringIO(raw)):
            fn = r.get("function")
            if not fn:
                continue
            rel = (r.get("file") or "").replace("\\", "/")
            # the file is relative to the recording's --root: find the module whose path ends with it
            mod = by_file.get(rel) or next((md for pth, md in by_file.items()
                                            if rel and (pth.endswith("/" + rel) or rel.endswith("/" + pth))), None)
            names.append(f"{mod}.{fn}" if mod and f"{mod}.{fn}" in all_funcs else fn)
        raw = None
    try:
        if raw is None:
            raise StopIteration
        data = json.loads(raw)
        if isinstance(data, dict):
            names = list(data.keys())
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, str):
                    names.append(item)
                elif isinstance(item, dict):
                    fn = next((item[k] for k in ("qualname", "func", "function", "name") if k in item), None)
                    if fn:
                        mod = item.get("module", "")
                        names.append(f"{mod}.{fn}" if mod and not str(fn).startswith(mod) else str(fn))
    except StopIteration:
        pass
    except json.JSONDecodeError:
        names = [l.strip() for l in raw.splitlines() if l.strip() and not l.startswith("#")]
    counts = Counter()
    unmatched = Counter()
    for n in names:
        n = n.replace(":", ".").replace("/", ".")
        if n in all_funcs:
            counts[n] += 1
            continue
        hits = [q for q in all_funcs if q.endswith("." + n)]
        if not hits:
            hits = short_index.get(n.split(".")[-1], [])
        if len(hits) == 1:
            counts[hits[0]] += 1
        else:
            unmatched[n] += 1
    return counts, unmatched


# ----------------------------------------------------------------------------- output
def call_tree(root, edges, all_funcs, ran, depth, lines, prefix="", seen=None):
    seen = seen or set()
    for i, child in enumerate(sorted(edges.get(root, ()))):
        last = i == len(edges[root]) - 1
        mark = ""
        if ran is not None:
            mark = " ✔" if child in ran else " ·"
        loop = " ↺" if child in seen else ""
        lines.append(f"{prefix}{'└─ ' if last else '├─ '}{child}{mark}{loop}")
        if child not in seen and depth > 1:
            call_tree(child, edges, all_funcs, ran, depth - 1, lines,
                      prefix + ("   " if last else "│  "), seen | {child})


def dot_escape(s):
    return s.replace('"', '\\"')


def write_outputs(root, outdir, modules, res, errors, trace, depth):
    all_funcs, all_classes, edges, mod_deps, entries, ext_usage, never_called, _ = res
    ran = set(trace[0]) if trace else None
    os.makedirs(outdir, exist_ok=True)
    total_lines = sum(m["lines"] for m in modules.values())
    L = []
    L.append(f"# Structure of `{os.path.basename(os.path.abspath(root))}`\n")
    L.append(f"{len(modules)} modules · {len(all_classes)} classes · {len(all_funcs)} functions/methods · "
             f"{total_lines:,} lines\n")
    if trace:
        L.append(f"Trace: {len(ran)} of {len(all_funcs)} functions ran "
                 f"({100*len(ran)/max(1,len(all_funcs)):.0f}%). ✔ = ran, · = not run in this trace.\n")

    # 1. entry points
    L.append("## 1. Entry points (start reading here)\n")
    if entries:
        for q, why in entries:
            L.append(f"- `{q}` — {why}")
    else:
        L.append("- none detected (no `__main__` block, routes or app objects)")
    L.append("")

    # 2. call trees
    L.append(f"## 2. Call tree from each entry point (depth {depth}, internal calls only)\n")
    L.append("`↺` = already shown above in this branch (recursion or loop).\n")
    for q, _ in entries:
        if q in edges or q in all_funcs:
            L.append(f"**{q}**\n```")
            tl = []
            call_tree(q, edges, all_funcs, ran, depth, tl)
            L.extend(tl or ["(no internal calls)"])
            L.append("```")
    L.append("")

    # 3. modules
    L.append("## 3. Modules\n")
    L.append("| module | lines | funcs | depends on (internal) | purpose |")
    L.append("|---|---:|---:|---|---|")
    for mod in sorted(modules):
        m = modules[mod]
        nf = len(m["scanner"].functions)
        deps = ", ".join(sorted(mod_deps.get(mod, ()))) or "—"
        L.append(f"| `{mod}` | {m['lines']} | {nf} | {deps} | {m['doc'] or ''} |")
    L.append("")
    cycles = find_cycles(mod_deps)
    if cycles:
        L.append("**Circular imports:** " + "; ".join(" → ".join(c) for c in cycles) + "\n")

    # 4. data in / out
    L.append("## 4. Data in / out (static guesses from calls)\n")
    any_io = False
    for q in sorted(all_funcs):
        f = all_funcs[q]
        if f["reads"] or f["writes"]:
            any_io = True
            r = "; ".join(sorted(set(f["reads"]))) or "—"
            w = "; ".join(sorted(set(f["writes"]))) or "—"
            L.append(f"- `{q}`  \n  reads: {r}  \n  writes: {w}")
    if not any_io:
        L.append("- none detected")
    L.append("")

    # 5. configuration
    L.append("## 5. Configuration\n")
    env = sorted(set().union(*[m["scanner"].env_keys for m in modules.values()]) or [])
    L.append("- Environment variables: " + (", ".join(f"`{e}`" for e in env) if env else "none"))
    for mod in sorted(modules):
        c = modules[mod]["scanner"].constants
        if c:
            L.append(f"- `{mod}` constants: " + ", ".join(f"`{k}={v}`" for k, v in list(c.items())[:15]))
    L.append("")

    # 6. external libraries
    L.append("## 6. External libraries (calls counted)\n")
    for lib, n in ext_usage.most_common():
        L.append(f"- `{lib}`: {n}")
    L.append("")

    # 7. functions per module
    L.append("## 7. Every class and function\n")
    callers = defaultdict(set)
    for a, bs in edges.items():
        for b in bs:
            callers[b].add(a)
    for mod in sorted(modules):
        sc = modules[mod]["scanner"]
        if not sc.functions and not sc.classes:
            continue
        L.append(f"### `{mod}`  ({modules[mod]['path']})\n")
        for cq, c in sorted(sc.classes.items(), key=lambda x: x[1]["line"]):
            bases = f"({', '.join(c['bases'])})" if c["bases"] else ""
            L.append(f"- **class {c['name']}{bases}** L{c['line']}–{c['end']} — {c['doc']}")
        for q, f in sorted(sc.functions.items(), key=lambda x: x[1]["line"]):
            mark = ""
            if ran is not None:
                mark = f" ✔×{trace[0][q]}" if q in ran else " ·"
            ret = f" -> {f['returns']}" if f["returns"] else ""
            local = q[len(mod) + 1:]
            L.append(f"- `{local}({f['args']}){ret}` L{f['line']}–{f['end']}{mark}"
                     + (f" — {f['doc']}" if f["doc"] else ""))
            extra = []
            if f["route"]:
                extra.append(f"entry: {f['route']}")
            cs = sorted(edges.get(q, ()))
            if cs:
                extra.append("calls: " + ", ".join(x.split(".")[-1] for x in cs))
            cb = sorted(callers.get(q, ()))
            if cb:
                extra.append("called by: " + ", ".join(x.split(".")[-1] for x in cb))
            for verb, url, tgt in f.get("http_links", []):
                extra.append(f"HTTP {verb} {url} -> " + (tgt if tgt else "(no matching route found)"))
            g = sorted(set(f["globals_used"]))
            if g:
                extra.append("uses constants: " + ", ".join(g))
            if f["env"]:
                extra.append("env: " + ", ".join(sorted(set(f["env"]))))
            for e in extra:
                L.append(f"    - {e}")
        L.append("")

    # 8. risks / leftovers
    L.append("## 8. Possibly unused (no static caller found)\n")
    L.append("Static analysis misses calls via getattr, callbacks, strings, and other repos, "
             "so check before deleting.\n")
    for q in never_called[:200]:
        L.append(f"- `{q}`" + (" (but ran in trace)" if ran and q in ran else ""))
    if ran is not None:
        L.append("\n## 9. Not run in this trace\n")
        for q in sorted(set(all_funcs) - ran)[:300]:
            L.append(f"- `{q}`")
        if trace[1]:
            L.append("\nTrace names not matched to the map: "
                     + ", ".join(f"`{n}`" for n, _ in trace[1].most_common(30)))
    if errors:
        L.append("\n## Files that could not be parsed\n")
        L.extend(f"- {e}" for e in errors)

    with open(os.path.join(outdir, "STRUCTURE.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")

    # JSON
    js = {
        "root": os.path.abspath(root),
        "modules": {mod: {"path": m["path"], "lines": m["lines"], "doc": m["doc"],
                          "imports": m["scanner"].import_list,
                          "depends_on": sorted(mod_deps.get(mod, ())),
                          "env": sorted(m["scanner"].env_keys),
                          "constants": m["scanner"].constants}
                    for mod, m in modules.items()},
        "classes": all_classes,
        "functions": {q: {k: v for k, v in f.items() if k != "raw_calls"}
                      | {"calls": sorted(edges.get(q, ())),
                         "ran": (trace[0].get(q, 0) if trace else None)}
                      for q, f in all_funcs.items()},
        "entries": entries,
        "external_libraries": dict(ext_usage),
        "possibly_unused": never_called,
        "cycles": cycles,
    }
    with open(os.path.join(outdir, "structure.json"), "w", encoding="utf-8") as f:
        json.dump(js, f, indent=1, default=list)

    # DOT graphs
    with open(os.path.join(outdir, "modules.dot"), "w", encoding="utf-8") as f:
        f.write("digraph modules {\n  rankdir=LR; node [shape=box, fontsize=10];\n")
        for mod in modules:
            f.write(f'  "{dot_escape(mod)}";\n')
        for a, bs in mod_deps.items():
            for b in bs:
                f.write(f'  "{dot_escape(a)}" -> "{dot_escape(b)}";\n')
        f.write("}\n")
    with open(os.path.join(outdir, "calls.dot"), "w", encoding="utf-8") as f:
        f.write("digraph calls {\n  rankdir=LR; node [shape=box, fontsize=9];\n")
        for a, bs in edges.items():
            for b in bs:
                f.write(f'  "{dot_escape(a)}" -> "{dot_escape(b)}";\n')
        if ran:
            for q in ran:
                f.write(f'  "{dot_escape(q)}" [style=filled, fillcolor="#cde8cd"];\n')
        f.write("}\n")


# ----------------------------------------------------------------------------- interactive HTML
_HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>mymap: __TITLE__</title>
<style>
:root{--bg:#fafaf8;--panel:#fff;--ink:#1d1d1b;--mute:#6b6b66;--line:#e2e1dc;--acc:#2f5fb3;
--accbg:#e8eefa;--ran:#2e7d32;--ranbg:#e6f2e6;--not:#9a9a94;--entry:#b35c00;--entrybg:#fdf0e1;--sel:#1d1d1b}
@media (prefers-color-scheme:dark){:root{--bg:#1b1b1a;--panel:#232322;--ink:#ecebe6;--mute:#a09f99;
--line:#3a3a37;--acc:#8fb2f0;--accbg:#2a3448;--ran:#7cc47f;--ranbg:#22352a;--not:#77766f;--entry:#f0a85a;
--entrybg:#3d2f1f;--sel:#ecebe6}}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;
background:var(--bg);color:var(--ink);height:100vh;display:flex;flex-direction:column}
header{padding:10px 16px;border-bottom:1px solid var(--line);display:flex;gap:16px;align-items:center;flex-wrap:wrap}
header h1{font-size:16px;margin:0;font-weight:600}header .stats{color:var(--mute);font-size:13px}
.tabs{display:flex;gap:4px;margin-left:auto}.tabs button{border:1px solid var(--line);background:var(--panel);
color:var(--ink);padding:5px 12px;border-radius:6px;cursor:pointer;font:inherit}
.tabs button.on{background:var(--accbg);border-color:var(--acc);color:var(--acc)}
main{flex:1;display:grid;grid-template-columns:270px 1fr 340px;min-height:0}
aside,#detail{overflow:auto;border-right:1px solid var(--line);background:var(--panel)}
#detail{border-right:0;border-left:1px solid var(--line);padding:14px}
#search{width:calc(100% - 20px);margin:10px;padding:7px 9px;border:1px solid var(--line);border-radius:6px;
background:var(--bg);color:var(--ink);font:inherit}
.mod{padding:6px 10px 2px;font-weight:600;font-size:12px;color:var(--mute);cursor:pointer;
font-family:ui-monospace,Menlo,Consolas,monospace;word-break:break-all}
.fn{padding:2px 10px 2px 20px;cursor:pointer;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12.5px;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.fn:hover{background:var(--accbg)}
.fn.on{background:var(--accbg);color:var(--acc)}.fn .m{display:inline-block;width:14px}
#view{overflow:auto;position:relative}#view svg{display:block}
.hint{color:var(--mute);font-size:12.5px;padding:10px 16px}
.box rect{fill:var(--panel);stroke:var(--line);stroke-width:1.2;rx:6}
.box{cursor:pointer}.box:hover rect{stroke:var(--acc)}
.box.center rect{stroke:var(--sel);stroke-width:2.2}
.box.ran rect{fill:var(--ranbg);stroke:var(--ran)}
.box.notran text{fill:var(--not)}
.box.entry rect{fill:var(--entrybg);stroke:var(--entry)}
.box text{fill:var(--ink);font:12px ui-monospace,Menlo,Consolas,monospace}
.box text.sub{fill:var(--mute);font-size:10.5px}
.edge{fill:none;stroke:var(--mute);stroke-opacity:.55;stroke-width:1.2}
.edge.hot{stroke:var(--acc);stroke-opacity:1;stroke-width:1.8}
.edge.http{stroke-dasharray:6 4;stroke:var(--entry);stroke-opacity:.9}
.colhead{fill:var(--mute);font:600 11px system-ui,sans-serif;letter-spacing:.04em;text-transform:uppercase}
.tree{padding:12px 18px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:13px}
.tree details{margin-left:18px}.tree summary{cursor:pointer;list-style:none}
.tree summary::-webkit-details-marker{display:none}.tree .leaf{margin-left:18px;padding-left:14px}
.tree summary::before{content:"▸ ";color:var(--mute)}.tree details[open]>summary::before{content:"▾ "}
.tree a{color:var(--ink);text-decoration:none;cursor:pointer}.tree a:hover{color:var(--acc)}
.tree .ran{color:var(--ran)}.tree .not{color:var(--not)}.tree .loop{color:var(--mute)}
.tree h3{font:600 13px system-ui,sans-serif;margin:16px 0 4px;color:var(--entry)}
#detail h2{font:600 15px ui-monospace,Menlo,Consolas,monospace;margin:0 0 4px;word-break:break-all}
#detail .loc{color:var(--mute);font-size:12px;margin-bottom:10px;word-break:break-all}
#detail .sig{font:12.5px ui-monospace,Menlo,Consolas,monospace;background:var(--bg);padding:8px;border-radius:6px;
white-space:pre-wrap;word-break:break-word;margin-bottom:10px}
#detail .doc{margin-bottom:10px}#detail h4{font:600 11px system-ui,sans-serif;text-transform:uppercase;
letter-spacing:.05em;color:var(--mute);margin:14px 0 4px}
#detail .lnk{display:block;font:12.5px ui-monospace,Menlo,Consolas,monospace;color:var(--acc);cursor:pointer;
padding:1px 0;word-break:break-all}#detail .lnk:hover{text-decoration:underline}
#detail .plain{font:12.5px ui-monospace,Menlo,Consolas,monospace;word-break:break-all}
.pill{display:inline-block;font-size:11px;padding:1px 7px;border-radius:9px;margin-right:4px;border:1px solid}
.pill.ran{color:var(--ran);border-color:var(--ran)}.pill.not{color:var(--not);border-color:var(--not)}
.pill.entry{color:var(--entry);border-color:var(--entry)}
.legend{font-size:12px;color:var(--mute);padding:8px 16px;display:flex;gap:14px;flex-wrap:wrap}
.legend span::before{content:"";display:inline-block;width:11px;height:11px;border-radius:3px;margin-right:5px;
vertical-align:-1px;border:1.5px solid var(--line)}
.legend .l-ran::before{background:var(--ranbg);border-color:var(--ran)}
.legend .l-entry::before{background:var(--entrybg);border-color:var(--entry)}
.legend .l-sel::before{border-color:var(--sel)}
.ctl{display:flex;gap:10px;align-items:center;padding:8px 16px;font-size:12.5px;color:var(--mute);flex-wrap:wrap}
.ctl select,.ctl input{font:inherit;color:var(--ink);background:var(--panel);border:1px solid var(--line);
border-radius:5px;padding:2px 4px}
@media (max-width:900px){main{grid-template-columns:1fr}aside{max-height:30vh}#detail{border-left:0;
border-top:1px solid var(--line)}}
</style></head><body>
<header><h1>__TITLE__</h1><span class="stats" id="stats"></span>
<div class="tabs"><button data-v="flow" class="on">Flow</button><button data-v="tree">Call tree</button>
<button data-v="mods">Modules</button></div></header>
<main><aside><input id="search" placeholder="Search functions…" autocomplete="off"><div id="list"></div></aside>
<section id="view"></section><section id="detail"></section></main>
<script>
const D = __DATA__;
const F = D.functions, M = D.modules, HAS_TRACE = D.has_trace;
const CALLERS = {};
for (const q in F) for (const c of F[q].calls) (CALLERS[c] = CALLERS[c] || []).push(q);
const ENTRY = new Set(D.entries.map(e => e[0]));
let view = "flow", current = null, depthOut = 2, depthIn = 1, hideTests = true;
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const short = q => { const f = F[q]; if (!f) return q.split(".").pop().replace(":__main__", " __main__");
  return f.class ? f.class.split(".").pop() + "." + f.name : f.name; };
const modOf = q => F[q] ? F[q].module : q.split(":")[0];
const isTest = q => /(^|\.)tests?(\.|_)|(^|\.)test_/.test(modOf(q));
const ok = q => !(hideTests && isTest(q));

$("#stats").textContent = `${Object.keys(M).length} modules · ${Object.keys(F).length} functions` +
  (HAS_TRACE ? ` · ${Object.values(F).filter(f => f.ran).length} ran in trace` : "");

// ---------- sidebar
function renderList(filter) {
  const fl = (filter || "").toLowerCase(); let h = "";
  const byMod = {};
  for (const q in F) if (!fl || q.toLowerCase().includes(fl)) (byMod[F[q].module] = byMod[F[q].module] || []).push(q);
  const entries = D.entries.filter(e => !F[e[0]] && (!fl || e[0].toLowerCase().includes(fl)));
  if (entries.length) { h += `<div class="mod">entry points</div>`;
    for (const [q, why] of entries) h += `<div class="fn ${q===current?"on":""}" data-q="${esc(q)}" title="${esc(q)}"><span class="m">▶</span>${esc(why.startsWith("app ") ? why : q)}</div>`; }
  for (const m of Object.keys(byMod).sort()) {
    if (!fl && hideTests && isTest(byMod[m][0])) continue;
    h += `<div class="mod" data-m="${esc(m)}">${esc(m)}</div>`;
    for (const q of byMod[m].sort((a,b) => F[a].line - F[b].line)) {
      const f = F[q], mark = ENTRY.has(q) ? "▶" : HAS_TRACE ? (f.ran ? "✔" : "·") : "";
      h += `<div class="fn ${q===current?"on":""}" data-q="${esc(q)}" title="${esc(q)}"><span class="m">${mark}</span>${esc(short(q))}</div>`;
    }
  }
  $("#list").innerHTML = h || `<div class="hint">No match.</div>`;
}
$("#list").addEventListener("click", e => { const t = e.target.closest("[data-q]");
  if (t) select(t.dataset.q, true); else { const m = e.target.closest("[data-m]"); if (m) showModule(m.dataset.m); } });
$("#search").addEventListener("input", e => renderList(e.target.value));
document.querySelectorAll(".tabs button").forEach(b => b.onclick = () => {
  view = b.dataset.v; document.querySelectorAll(".tabs button").forEach(x => x.classList.toggle("on", x === b)); draw(); });

// ---------- detail panel
function link(q) { return `<span class="lnk" data-q="${esc(q)}">${esc(q)}</span>`; }
function showDetail(q) {
  const f = F[q];
  if (!f) { // __main__ pseudo-entry
    const calls = (D.entry_calls[q] || []);
    const why = (D.entries.find(e => e[0] === q) || [q, ""])[1];
    $("#detail").innerHTML = `<h2>${esc(why.startsWith("app ") ? why : q)}</h2><div class="loc">${esc(q)}: module-level <code>if __name__ == "__main__"</code> block</div>
      <h4>Calls</h4>${calls.map(link).join("") || '<span class="plain">—</span>'}`;
    return; }
  const pills = (ENTRY.has(q) ? `<span class="pill entry">entry point</span>` : "") +
    (HAS_TRACE ? (f.ran ? `<span class="pill ran">ran ×${f.ran}</span>` : `<span class="pill not">not run</span>`) : "");
  const list = (t, arr) => arr && arr.length ? `<h4>${t}</h4>` + arr.map(x => `<div class="plain">${esc(x)}</div>`).join("") : "";
  const callers = (CALLERS[q] || []).sort();
  $("#detail").innerHTML = `<h2>${esc(short(q))}</h2>
    <div class="loc">${esc(f.path)} : L${f.line}–${f.end} · ${f.end - f.line + 1} lines</div>${pills}
    <div class="sig">${f.async ? "async " : ""}def ${esc(f.name)}(${esc(f.args)})${f.returns ? " -> " + esc(f.returns) : ""}</div>
    ${f.doc ? `<div class="doc">${esc(f.doc)}</div>` : ""}
    ${f.decorators.length ? list("Decorators", f.decorators.map(d => "@" + d)) : ""}
    ${f.route ? list("Entry", [f.route]) : ""}
    <h4>Calls (${f.calls.length})</h4>${f.calls.map(link).join("") || '<span class="plain">— (only library code)</span>'}
    <h4>Called by (${callers.length})</h4>${callers.map(link).join("") || '<span class="plain">— (no static caller found)</span>'}
    ${f.http.length ? "<h4>Calls to other apps (HTTP)</h4>" + f.http.map(([v, u, t]) =>
      `<div class="plain">${esc(v)} ${esc(u)}</div>` + (t ? link(t) : '<div class="plain" style="color:var(--mute)">no matching route found</div>')).join("") : ""}
    ${list("Reads", f.reads)}${list("Writes", f.writes)}${list("Environment variables", f.env)}
    ${list("Constants used", [...new Set(f.globals_used)])}`;
}
$("#detail").addEventListener("click", e => { const t = e.target.closest("[data-q]"); if (t) select(t.dataset.q, true); });

function showModule(m) {
  const mm = M[m]; if (!mm) return;
  const users = Object.keys(M).filter(x => M[x].depends_on.includes(m));
  const fns = Object.keys(F).filter(q => F[q].module === m).sort((a,b) => F[a].line - F[b].line);
  $("#detail").innerHTML = `<h2>${esc(m)}</h2><div class="loc">${esc(mm.path)} · ${mm.lines} lines</div>
    ${mm.doc ? `<div class="doc">${esc(mm.doc)}</div>` : ""}
    <h4>Imports from (internal)</h4>${mm.depends_on.map(x => `<div class="plain">${esc(x)}</div>`).join("") || '<span class="plain">—</span>'}
    <h4>Imported by</h4>${users.map(x => `<div class="plain">${esc(x)}</div>`).join("") || '<span class="plain">—</span>'}
    <h4>Functions (${fns.length})</h4>${fns.map(link).join("")}`;
}

// ---------- svg helpers
const NS = "http://www.w3.org/2000/svg";
function svgEl(tag, attrs, parent) { const e = document.createElementNS(NS, tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]); if (parent) parent.appendChild(e); return e; }
function curve(x1, y1, x2, y2) { const dx = Math.max(30, (x2 - x1) / 2);
  return `M${x1},${y1} C${x1 + dx},${y1} ${x2 - dx},${y2} ${x2},${y2}`; }
function box(svg, x, y, w, h, q, label, sub, center) {
  const f = F[q], g = svgEl("g", {class: "box", transform: `translate(${x},${y})`}, svg);
  let cls = "box"; if (center) cls += " center";
  if (ENTRY.has(q)) cls += " entry"; else if (HAS_TRACE && f) cls += f.ran ? " ran" : " notran";
  g.setAttribute("class", cls); g.dataset.q = q;
  svgEl("rect", {width: w, height: h, rx: 6}, g);
  const t = svgEl("text", {x: 9, y: sub ? 17 : h / 2 + 4}, g);
  t.textContent = label.length > 25 ? label.slice(0, 24) + "…" : label;
  if (sub) { const s = svgEl("text", {x: 9, y: 31, class: "sub"}, g); s.textContent = sub.length > 30 ? "…" + sub.slice(-29) : sub; }
  const tt = svgEl("title", {}, g); tt.textContent = q + (f && f.doc ? "\n" + f.doc : "");
  return g;
}

// ---------- flow view: callers <- selected -> callees -> callees of callees
function drawFlow() {
  const v = $("#view");
  if (!current) { v.innerHTML = `<div class="hint">Pick a function on the left (▶ = entry point) to see who calls it and what it calls.
     Click any box to move along the flow.</div>`; return; }
  const cols = [];              // array of arrays of q
  const placed = new Set([current]);
  let layer = [current];
  const left = [];
  for (let d = 0; d < depthIn; d++) {
    const nxt = [...new Set(layer.flatMap(q => CALLERS[q] || []))].filter(q => ok(q) && !placed.has(q)).sort();
    if (!nxt.length) break; nxt.forEach(q => placed.add(q)); left.unshift(nxt); layer = nxt; }
  const right = []; layer = [current];
  for (let d = 0; d < depthOut; d++) {
    const nxt = [...new Set(layer.flatMap(q => (F[q] ? F[q].calls : D.entry_calls[q] || [])))].filter(q => ok(q) && !placed.has(q));
    nxt.sort((a, b) => (F[a] ? F[a].line : 0) - (F[b] ? F[b].line : 0));
    if (!nxt.length) break; nxt.forEach(q => placed.add(q)); right.push(nxt); layer = nxt; }
  cols.push(...left, [current], ...right);
  const centerIdx = left.length;
  const W = 200, H = 40, GX = 56, GY = 12, TOP = 34, PAD = 16;
  const maxN = Math.max(...cols.map(c => c.length));
  const height = TOP + maxN * (H + GY) + PAD, width = PAD * 2 + cols.length * W + (cols.length - 1) * GX;
  const pos = {};
  cols.forEach((c, i) => { const off = (maxN - c.length) * (H + GY) / 2;
    c.forEach((q, j) => pos[q] = {x: PAD + i * (W + GX), y: TOP + off + j * (H + GY)}); });
  v.innerHTML = `<div class="ctl">callers shown <select id="din">${[0,1,2,3].map(n=>`<option ${n===depthIn?"selected":""}>${n}</option>`).join("")}</select>
    levels · calls shown <select id="dout">${[1,2,3,4].map(n=>`<option ${n===depthOut?"selected":""}>${n}</option>`).join("")}</select> levels
    · <label><input type="checkbox" id="ht" ${hideTests?"checked":""}> hide tests</label></div>
    <div class="legend"><span class="l-sel">selected</span><span class="l-entry">entry point</span><span>dashed orange = HTTP call to another app</span>${HAS_TRACE?'<span class="l-ran">ran in trace</span><span>grey text = not run</span>':""}</div>`;
  $("#din").onchange = e => { depthIn = +e.target.value; drawFlow(); };
  $("#dout").onchange = e => { depthOut = +e.target.value; drawFlow(); };
  $("#ht").onchange = e => { hideTests = e.target.checked; renderList($("#search").value); drawFlow(); };
  const svg = svgEl("svg", {width, height}, v);
  cols.forEach((c, i) => { const t = svgEl("text", {x: PAD + i * (W + GX), y: 18, class: "colhead"}, svg);
    t.textContent = i < centerIdx ? `called by (${centerIdx - i})` : i === centerIdx ? "selected" : `calls (${i - centerIdx})`; });
  const edges = svgEl("g", {}, svg);
  const outs = q => F[q] ? F[q].calls : (D.entry_calls[q] || []);
  const isHttp = (a, b) => F[a] && F[a].http.some(h => h[2] === b);
  for (const a in pos) for (const b of outs(a)) if (pos[b] && pos[b].x > pos[a].x) {
    const p = svgEl("path", {class: "edge" + (a === current || b === current ? " hot" : "") + (isHttp(a, b) ? " http" : ""),
      d: curve(pos[a].x + W, pos[a].y + H / 2, pos[b].x, pos[b].y + H / 2)}, edges); }
  for (const q in pos) box(svg, pos[q].x, pos[q].y, W, H, q, short(q), modOf(q), q === current);
  svg.addEventListener("click", e => { const g = e.target.closest(".box"); if (g) select(g.dataset.q, true); });
}

// ---------- call tree view
function drawTree() {
  const maxDepth = 8; let h = `<div class="tree">`;
  const node = (q, depth, seen) => {
    const kids = (F[q] ? F[q].calls : D.entry_calls[q] || []).filter(ok);
    const cls = HAS_TRACE && F[q] ? (F[q].ran ? "ran" : "not") : "";
    const mark = HAS_TRACE && F[q] ? (F[q].ran ? " ✔" : " ·") : "";
    const lbl = `<a data-q="${esc(q)}" class="${cls}" title="${esc(q)}">${esc(short(q))}</a><span class="${cls}">${mark}</span>`;
    if (seen.has(q)) return `<div class="leaf">${lbl} <span class="loop">↺</span></div>`;
    if (!kids.length || depth >= maxDepth) return `<div class="leaf">${lbl}${kids.length ? ' <span class="loop">…</span>' : ""}</div>`;
    const s2 = new Set(seen); s2.add(q);
    return `<details ${depth < 2 ? "open" : ""}><summary>${lbl}</summary>${kids.map(k => node(k, depth + 1, s2)).join("")}</details>`;
  };
  const roots = D.entries.map(e => e[0]).filter(ok);
  if (!roots.length) h += `<div class="hint">No entry points found.</div>`;
  for (const r of roots) {
    const kids = (F[r] ? F[r].calls : D.entry_calls[r] || []).filter(ok);
    h += `<h3>▶ <a data-q="${esc(r)}">${esc(r)}</a></h3>` +
         (kids.length ? kids.map(k => node(k, 1, new Set([r]))).join("") : `<div class="leaf loop">(no calls found)</div>`); }
  h += `</div>`; $("#view").innerHTML = h;
  $("#view").querySelector(".tree").addEventListener("click", e => { const a = e.target.closest("a[data-q]");
    if (a) { e.preventDefault(); select(a.dataset.q, false); } });
}

// ---------- module dependency view (layered left -> right)
function drawMods() {
  const mods = Object.keys(M).filter(m => !(hideTests && /(^|\.)tests?(\.|_)|(^|\.)test_/.test(m)));
  const deps = m => M[m].depends_on.filter(x => mods.includes(x));
  // layer = longest path to a leaf (modules nobody imports go left), cycles broken by a visit guard
  const lay = {}, visiting = new Set();
  const L = m => { if (lay[m] !== undefined) return lay[m]; if (visiting.has(m)) return 0; visiting.add(m);
    const v = deps(m).length ? 1 + Math.max(...deps(m).map(L)) : 0; visiting.delete(m); return lay[m] = v; };
  mods.forEach(L);
  const maxL = Math.max(0, ...Object.values(lay));
  const cols = Array.from({length: maxL + 1}, () => []);
  mods.forEach(m => cols[maxL - lay[m]].push(m)); cols.forEach(c => c.sort());
  const W = 240, H = 44, GX = 110, GY = 14, TOP = 34, PAD = 16;
  const maxN = Math.max(...cols.map(c => c.length));
  const pos = {};
  cols.forEach((c, i) => { const off = (maxN - c.length) * (H + GY) / 2;
    c.forEach((m, j) => pos[m] = {x: PAD + i * (W + GX), y: TOP + off + j * (H + GY)}); });
  const v = $("#view");
  v.innerHTML = `<div class="ctl">Arrow A → B means A imports B. Left = top-level code, right = foundations.
    Click a module for details. · <label><input type="checkbox" id="ht2" ${hideTests?"checked":""}> hide tests</label></div>`;
  $("#ht2").onchange = e => { hideTests = e.target.checked; renderList($("#search").value); drawMods(); };
  const svg = svgEl("svg", {width: PAD * 2 + cols.length * W + (cols.length - 1) * GX, height: TOP + maxN * (H + GY) + PAD}, v);
  const eg = svgEl("g", {}, svg);
  for (const a of mods) for (const b of deps(a)) {
    const back = pos[b].x <= pos[a].x;
    svgEl("path", {class: "edge", d: back
      ? `M${pos[a].x},${pos[a].y + H/2} C${pos[a].x - 60},${pos[a].y - 30} ${pos[b].x + W + 60},${pos[b].y - 30} ${pos[b].x + W},${pos[b].y + H/2}`
      : curve(pos[a].x + W, pos[a].y + H / 2, pos[b].x, pos[b].y + H / 2), "stroke-dasharray": back ? "4 3" : ""}, eg); }
  for (const m of mods) {
    const nf = Object.values(F).filter(f => f.module === m).length;
    const g = box(svg, pos[m].x, pos[m].y, W, H, "mod:" + m, m.split(".").slice(-2).join("."), `${M[m].lines} lines · ${nf} functions`, false);
    g.dataset.m = m; }
  svg.addEventListener("click", e => { const g = e.target.closest(".box"); if (g) showModule(g.dataset.m); });
}

function draw() { if (view === "flow") drawFlow(); else if (view === "tree") drawTree(); else drawMods(); }
function select(q, keepView) {
  current = q; showDetail(q); renderList($("#search").value);
  if (view !== "flow" && keepView) { view = "flow"; document.querySelectorAll(".tabs button").forEach(x => x.classList.toggle("on", x.dataset.v === "flow")); }
  if (view === "flow") drawFlow();
  const el = $(`#list [data-q="${CSS.escape(q)}"]`); if (el) el.scrollIntoView({block: "nearest"});
}
renderList("");
const reach = q => { const seen = new Set([q]), st = [q];
  while (st.length) for (const c of (F[st.pop()] || {calls: []}).calls.concat(D.entry_calls[q] && seen.size === 1 ? D.entry_calls[q] : []))
    if (!seen.has(c)) { seen.add(c); st.push(c); } return seen.size; };
const first = D.entries.filter(e => ok(e[0])).sort((a, b) => reach(b[0]) - reach(a[0]))[0];
if (first) select(first[0], true); else { draw(); $("#detail").innerHTML = '<div class="hint">Click a function or module.</div>'; }
</script></body></html>
"""


def write_html(outdir, root, modules, res, trace):
    all_funcs, all_classes, edges, mod_deps, entries, ext_usage, never_called, _ = res
    counts = trace[0] if trace else {}
    funcs = {}
    for q, f in all_funcs.items():
        mod = next(m for m in sorted(modules, key=len, reverse=True) if q.startswith(m + "."))
        funcs[q] = {
            "name": f["name"], "module": mod, "class": f["class"], "path": modules[mod]["path"],
            "line": f["line"], "end": f["end"], "args": f["args"], "returns": f["returns"],
            "async": f["async"], "decorators": f["decorators"], "doc": f["doc"], "route": f["route"],
            "reads": sorted(set(f["reads"])), "writes": sorted(set(f["writes"])),
            "env": sorted(set(f["env"])), "globals_used": sorted(set(f["globals_used"])),
            "calls": sorted(edges.get(q, ())), "ran": counts.get(q, 0),
            "http": [list(x) for x in f.get("http_links", [])],
        }
    data = {
        "functions": funcs,
        "modules": {m: {"path": v["path"], "lines": v["lines"], "doc": v["doc"],
                        "depends_on": sorted(mod_deps.get(m, ()))} for m, v in modules.items()},
        "entries": entries,
        "entry_calls": {q: sorted(edges.get(q, ())) for q, _ in entries if q not in all_funcs},
        "has_trace": bool(trace),
    }
    title = html_escape(os.path.basename(os.path.abspath(root)))
    js = json.dumps(data, default=list).replace("</", "<\\/")
    page = _HTML.replace("__TITLE__", title).replace("__DATA__", js)
    with open(os.path.join(outdir, "structure.html"), "w", encoding="utf-8") as f:
        f.write(page)


def html_escape(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def main(argv=None):
    p = argparse.ArgumentParser(
        description="Static structure map of a Python project.",
        epilog="Examples:  mymap.py my_project   |   mymap.py svc_a/app.py svc_b/pricing/server.py   |   "
               "mymap.py --apps-file my_apps.txt")
    p.add_argument("paths", nargs="*", help="project folder, or the app files you run (one or more)")
    p.add_argument("--apps-file", help="text file with one app file (or folder) per line")
    p.add_argument("--root", help="top folder of the project (default: the folder that holds all the paths)")
    p.add_argument("--only-app-folders", action="store_true",
                   help="with app files: map only their folders, not everything under --root")
    p.add_argument("-o", "--out", help="output folder (default ROOT/_mymap)")
    p.add_argument("--trace", nargs="+", help="mark functions that ran: mydbg index.csv file(s), or a folder "
                                             "such as mydbg_traces/ (all apps), or a text/JSON list of names")
    p.add_argument("--depth", type=int, default=5, help="call-tree depth (default 5)")
    p.add_argument("--exclude", nargs="*", default=[], help="folder names to skip")
    a = p.parse_args(argv)

    paths = list(a.paths)
    if a.apps_file:
        base = os.path.dirname(os.path.abspath(a.apps_file))
        with open(a.apps_file, encoding="utf-8") as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if line:
                    paths.append(line if os.path.isabs(line) else os.path.join(base, line))
    if not paths:
        p.error("give a project folder, one or more app files, or --apps-file")
    paths = [os.path.abspath(x) for x in paths]
    for x in paths:
        if not os.path.exists(x):
            p.error(f"not found: {x}")
    app_files = [x for x in paths if os.path.isfile(x)]
    folders = [x if os.path.isdir(x) else os.path.dirname(x) for x in paths]
    root = os.path.abspath(a.root) if a.root else os.path.commonpath(folders)
    outdir = a.out or os.path.join(root, "_mymap")
    only = sorted(set(folders)) if (a.only_app_folders and app_files) else None
    modules, errors = scan_project(root, set(a.exclude), only)
    if not modules:
        sys.exit(f"No .py files found under {root}")
    res = analyse(modules)
    if app_files:                                   # the apps you named come first, with their names
        by_path = {os.path.join(root, m["path"]): mod for mod, m in modules.items()}
        entries = res[4]
        named = []
        for f in app_files:
            mod = by_path.get(f)
            if not mod:
                print(f"[mymap] note: {f} was not mapped (excluded folder?)", file=sys.stderr)
                continue
            sc = modules[mod]["scanner"]
            folder = os.path.basename(os.path.dirname(f)) or mod
            label = f"app {folder}/{os.path.basename(f)}" + (f" (port {', '.join(map(str, sc.ports))})"
                                                              if sc.ports else "")
            key = f"{mod}:__main__"
            if not any(e[0] == key for e in entries):
                res[2][key].update(q for q in res[0] if q.startswith(mod + ".") and res[0][q]["route"])
            named.append((key, label))
        keys = {k for k, _ in named}
        entries[:] = named + [e for e in entries if e[0] not in keys]
    trace = load_traces(a.trace, res[0], res[7], modules) if a.trace else None
    write_outputs(root, outdir, modules, res, errors, trace, a.depth)
    write_html(outdir, root, modules, res, trace)
    print(f"Mapped {len(modules)} modules, {len(res[0])} functions -> {outdir}")
    print(f"Open {os.path.join(outdir, 'structure.html')} in a browser, or read STRUCTURE.md.")


if __name__ == "__main__":
    main()
