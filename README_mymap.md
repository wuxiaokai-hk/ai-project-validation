# mymap: see the structure of a Python project before you read it

`mydbg` shows what a project **did** on one run. `mymap` shows what the project **is**: every module,
class and function, who calls whom, where the program starts, what files it reads and writes, and which
settings it depends on. It reads the source code only (nothing is run), needs only the Python standard
library, and works on projects of any size.

Use them together: map the project first, record one run with mydbg, then put the two on one page to see
which parts of the code actually ran.

![The Flow view of mymap, on mydbg itself](docs/mymap_flow.png)

## Quick start

```bash
python mymap.py path/to/project              # -> path/to/project/_mymap/
```

Open `_mymap/structure.html` in a browser. No internet connection and no packages needed: the page is one
self-contained file you can also email or keep next to the code.

## What you get

| File | What it is |
|---|---|
| `structure.html` | Interactive view, three tabs (below). Start here |
| `STRUCTURE.md` | The same information as a text report: entry points, call trees, modules, data in/out, configuration, every function, possibly unused code |
| `structure.json` | Everything, machine-readable: diff two versions of the code, or feed it to other tools |
| `modules.dot`, `calls.dot` | Graphviz graphs, if you have Graphviz (`dot -Tsvg calls.dot -o calls.svg`) |

### The three views in `structure.html`

- **Flow**: pick a function on the left. You see who calls it, the function itself, and what it calls,
  two levels deep. Click any box to make it the centre and walk along the program. Change how many levels
  are shown at the top.
- **Call tree**: from every entry point (`if __name__ == "__main__"`, Flask routes, app objects), the tree
  of calls, folded and unfolded by click. `↺` marks a call already shown higher up the same branch
  (recursion or a loop between functions).
- **Modules**: which file imports which, from the top-level code on the left to the foundations on the
  right. A dashed arrow points backwards: a circular import.

Clicking a function shows its signature, docstring, file and lines, what it calls, what calls it, the
files it reads and writes, the environment variables and the constants it uses.

## With a mydbg recording: what actually ran

```bash
cd examples/loan_model
python ../../mydbg.py record --calls-only model.py
python ../../mymap.py . --trace trace_calls/index.csv
```

Functions that ran are green (with how many times in the details), functions that did not run are grey.
This is the quickest way to see which branches, fallbacks and helpers your data never reached, and which
part of a large project you can leave for later. `STRUCTURE.md` gets the same marks (✔ / ·) and a list of
functions that did not run.

`--trace` also accepts a plain text file with one function name per line (`pkg.mod.func`,
`pkg.mod.Class.method` or just `func`), or a JSON list of names.

## Options

```
python mymap.py PROJECT [-o OUT_DIR] [--trace FILE] [--depth N] [--exclude DIR [DIR ...]]
```

| Option | Default | |
|---|---|---|
| `-o OUT_DIR` | `PROJECT/_mymap` | where the files go |
| `--trace FILE` | none | mark functions that ran (mydbg `index.csv`, text or JSON) |
| `--depth N` | 5 | depth of the call trees in `STRUCTURE.md` (the HTML page folds any depth) |
| `--exclude DIR ...` | none | folder names to skip, e.g. `--exclude tests docs` |

Folders such as `.git`, `venv`, `.venv`, `__pycache__`, `build` and `site-packages` are always skipped.

## How it works, and its limits

mymap parses each `.py` file with Python's `ast` module and resolves calls by name: functions in the same
file, imported names (`from .data import load`), `self.method()` (also through your own base classes), and
objects created in the same function (`m = Forecaster(); m.fit()`). Only calls into your own code become
arrows; calls into pandas, numpy and other libraries are counted per library.

A static map cannot see everything. It misses calls made through `getattr`, strings, dictionaries of
functions, callbacks passed around, and objects whose class is decided at run time. "Possibly unused"
means "no caller found by reading the code", not "safe to delete". A mydbg recording fills exactly these
gaps, which is why the two work best together.

Reading files: `read_csv`, `to_excel`, `open(..., "w")` and the like are listed with their file name when
it is written in the code as text. A path built at run time shows as the call only.
