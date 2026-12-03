"""End-to-end tests: record the example project, replay calls, fix the planted bug, check what changed."""
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MYDBG = os.path.join(ROOT, "mydbg.py")
EXAMPLE = os.path.join(ROOT, "examples", "loan_model")


@pytest.fixture()
def project(tmp_path, monkeypatch):
    """A fresh copy of the example project, recorded once as the baseline."""
    dst = tmp_path / "loan_model"
    shutil.copytree(EXAMPLE, dst, ignore=shutil.ignore_patterns("trace*", "baseline*", "__pycache__"))
    r = subprocess.run([sys.executable, MYDBG, "record", "--out", "baseline.html", "model.py"],
                       cwd=dst, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    monkeypatch.chdir(dst)
    monkeypatch.syspath_prepend(str(dst))
    monkeypatch.syspath_prepend(ROOT)
    for m in ("model", "helpers", "mydbg"):
        sys.modules.pop(m, None)
    return dst


def test_record_writes_report_and_calls(project):
    html = (project / "baseline.html").read_text(encoding="utf-8")
    assert "monthly_payment" in html and "expected_loss" in html
    index = (project / "baseline_calls" / "index.csv").read_text().splitlines()
    assert len(index) == 1 + 10          # header + portfolio_report + 3 loans x 3 helpers


def test_library_code_is_not_recorded(project):
    index = (project / "baseline_calls" / "index.csv").read_text()
    assert "site-packages" not in index and "mydbg" not in index


def test_replay_reproduces_and_exposes_the_bug(project):
    from mydbg import load_call
    c = load_call(2, folder="baseline_calls")              # first monthly_payment call
    assert c.inputs == {"balance": 250_000, "annual_rate": 0.055, "years": 25}
    assert c.check()                                         # the recorded result reproduces
    # A 25-year C$250k mortgage at 5.5% costs about C$1,535 a month, not C$13,750:
    assert c.output > 10_000
    # Rerunning with the monthly rate gives the right payment, so the rate is the problem:
    assert round(c.rerun(annual_rate=0.055 / 12), 2) == 1535.22


def test_fix_changes_only_the_buggy_function(project, capsys):
    src = (project / "model.py").read_text()
    (project / "model.py").write_text(src.replace("r = annual_rate ", "r = annual_rate / 12 "))
    sys.modules.pop("model", None)
    from mydbg import load_call
    assert not load_call(2, folder="baseline_calls").check()          # payment changed: the fix
    assert round(load_call(2, folder="baseline_calls").rerun(), 2) == 1535.22
    for n in (3, 4, 6, 7, 9, 10):                                     # helpers: unchanged
        assert load_call(n, folder="baseline_calls").check()


def test_crash_still_writes_report(tmp_path):
    (tmp_path / "bad.py").write_text("def f(x):\n    return 1 / x\n\nf(0)\n")
    r = subprocess.run([sys.executable, MYDBG, "record", "bad.py"], cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode != 0
    html = (tmp_path / "trace.html").read_text(encoding="utf-8")
    assert "ZeroDivisionError" in html


PIPE = '''
class StepCache:
    def run(self, step, fn):
        return fn()

def evaluate(x, lgd):
    return x * lgd

def main():
    data = 100.0
    return StepCache().run("evaluate", lambda: evaluate(data, 0.45))

main()
'''


def _record(tmp_path, env=None):
    (tmp_path / "pipe.py").write_text(PIPE)
    r = subprocess.run([sys.executable, MYDBG, "record", "pipe.py"], cwd=tmp_path,
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr


def test_unsaved_callback_is_replayed_from_its_recorded_result(tmp_path, monkeypatch):
    # Simulate an environment without cloudpickle: the lambda input cannot be saved.
    (tmp_path / "cloudpickle.py").write_text("raise ImportError('not installed')\n")
    env = dict(os.environ, PYTHONPATH=str(tmp_path))
    _record(tmp_path, env)
    monkeypatch.syspath_prepend(ROOT)
    sys.modules.pop("mydbg", None)
    from mydbg import Unsaved, load_call
    c = load_call(2, folder=str(tmp_path / "trace_calls"))      # StepCache.run(step, fn)
    assert isinstance(c.inputs["fn"], Unsaved)
    assert c.rerun() == 45.0                # stand-in returns the lambda's recorded result
    assert c.check()
    assert c.rerun(fn=lambda: 1.0) == 1.0   # or pass your own function


def test_report_shows_output_before_code_and_has_search(tmp_path):
    _record(tmp_path)
    html = (tmp_path / "trace.html").read_text(encoding="utf-8")
    block = html[html.index('id="c2"'):]
    assert block.index("OUTPUT") < block.index("CALLS MADE") < block.index("Code, line by line")
    assert 'id="q"' in html and "function search(" in html


LOOPY = '''
def helper(x):
    y = x * 2
    return y + 1

def model(n):
    total = 0
    for i in range(n):
        total += helper(i)
        total -= 1
    after_loop = total * 10
    return after_loop

model(5)
'''


def _debug(tmp_path, commands):
    """Record LOOPY, then run load_call(1).debug() with these debugger commands; return the output."""
    (tmp_path / "loopy.py").write_text(LOOPY)
    r = subprocess.run([sys.executable, MYDBG, "record", "loopy.py"], cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    code = "import sys; sys.path.insert(0, %r)\nfrom mydbg import load_call\nload_call(1).debug()\n" % ROOT
    r = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, input="\n".join(commands) + "\n",
                       capture_output=True, text=True)
    return r.stdout


def test_debugger_loop_finishes_the_loop(tmp_path):
    out = _debug(tmp_path, ["n", "n", "loop", "p total", "q"])
    assert "finishing the for loop on line 8" in out
    assert "after_loop = total * 10" in out and "(Pdb) 20" in out


def test_debugger_fin_finishes_the_function(tmp_path):
    out = _debug(tmp_path, ["n", "n", "s", "fin", "q"])
    assert "finished helper() -> 1" in out and "-> total -= 1" in out


def test_debugger_n_count_to_and_watch(tmp_path):
    assert "-> total -= 1" in _debug(tmp_path, ["n 3", "q"])
    assert "(Pdb) 20" in _debug(tmp_path, ["to 11", "p total", "q"])
    out = _debug(tmp_path, ["n", "watch total", "c", "q"])
    assert "watch: total changed" in out and "now 1" in out


def test_detail_records_code_lines_only_where_asked(tmp_path):
    (tmp_path / "loopy.py").write_text(LOOPY)
    for args, expect in ((["--calls-only"], 0), (["--detail", "helper"], 5), (["--all"], 7)):
        r = subprocess.run([sys.executable, MYDBG, "record", *args, "loopy.py"], cwd=tmp_path,
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        html = (tmp_path / "trace.html").read_text(encoding="utf-8")
        assert html.count("Code, line by line") == expect, args


NESTED = '''
import functools

def traced(fn):
    @functools.wraps(fn)
    def wrapper(*a, **k):
        return fn(*a, **k)
    return wrapper

@traced
def evaluate(x, lgd):
    return x * lgd

def run(x, lgd, shock):
    def stressed(level):                    # nested, uses outer variables
        return evaluate(x, lgd) * (1 + shock) * level
    class Local:
        def double(self, v):
            return 2 * v
    a = (lambda: evaluate(x, lgd))()
    return a, stressed(2.0), Local().double(a)

run(100.0, 0.5, 0.1)
'''


def test_nested_lambda_and_decorated_functions_replay(tmp_path, monkeypatch):
    (tmp_path / "nested.py").write_text(NESTED)
    r = subprocess.run([sys.executable, MYDBG, "record", "--all", "nested.py"], cwd=tmp_path,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    monkeypatch.syspath_prepend(ROOT)
    sys.modules.pop("mydbg", None)
    from mydbg import Unsaved, list_calls, load_call
    calls = list_calls(str(tmp_path / "trace_calls"))
    names = set(calls["function"]) if hasattr(calls, "columns") else {r["function"] for r in calls}
    assert {"run.<locals>.stressed", "run.<locals>.<lambda>", "run.<locals>.Local.double",
            "evaluate"} <= names
    ids = calls.index if hasattr(calls, "columns") else [r["id"] for r in calls]
    for cid in ids:
        c = load_call(int(cid), folder=str(tmp_path / "trace_calls"))
        if c.name in ("traced",):
            continue                                       # returns a new function object each time
        if any(isinstance(v, Unsaved) and not v.code for v in c.inputs.values()):
            continue                                       # e.g. an instance of a local class, no cloudpickle
        assert c.check(), c.qualname
    stressed = [load_call(int(i), folder=str(tmp_path / "trace_calls")) for i in ids]
    stressed = next(c for c in stressed if c.name == "stressed")
    assert stressed.rerun(level=1.0) == 55.00000000000001 or abs(stressed.rerun(level=1.0) - 55.0) < 1e-9


THREADED = '''
import threading

def work(x):
    return x * 3

def worker(out):
    out.append(work(7))

out = []
t = threading.Thread(target=worker, args=(out,))
t.start(); t.join()
'''


def test_work_done_in_threads_is_recorded(tmp_path):
    (tmp_path / "threaded.py").write_text(THREADED)
    r = subprocess.run([sys.executable, MYDBG, "record", "--all", "threaded.py"], cwd=tmp_path,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    index = (tmp_path / "trace_calls" / "index.csv").read_text()
    assert "worker" in index and "work" in index


WEBAPP = '''
from flask import Flask, request, jsonify

app = Flask(__name__)

def expected_loss(ead, pd_, lgd):
    return ead * pd_ * lgd

@app.route("/run", methods=["POST"])
def run():
    lgd = float(request.form["lgd"])
    return jsonify({"el": expected_loss(1000.0, 0.02, lgd)})

if __name__ == "__main__":
    client = app.test_client()          # what the browser would send when you click Run
    client.post("/run", data={"lgd": "0.5"})
'''


def test_web_route_replays_with_the_recorded_request(tmp_path, monkeypatch):
    pytest = __import__("pytest")
    pytest.importorskip("flask")
    (tmp_path / "webapp.py").write_text(WEBAPP)
    r = subprocess.run([sys.executable, MYDBG, "record", "--all", "webapp.py"], cwd=tmp_path,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    html = (tmp_path / "trace.html").read_text(encoding="utf-8")
    assert "what the browser sent" in html
    monkeypatch.syspath_prepend(ROOT)
    sys.modules.pop("mydbg", None)
    from mydbg import list_calls, load_call
    calls = list_calls(str(tmp_path / "trace_calls"))
    rid = int(calls.index[calls["function"] == "run"][0]) if hasattr(calls, "columns") else \
        int(next(r["id"] for r in calls if r["function"] == "run"))
    c = load_call(rid, folder=str(tmp_path / "trace_calls"))
    assert c.meta["web_request"]["path"] == "/run"
    assert c.check()                                        # same request, same response
    assert c.rerun(_request={"lgd": "0.25"}).get_json() == {"el": 5.0}
