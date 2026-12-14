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


UPLOADAPP = '''
import io
from flask import Flask, request, session

app = Flask(__name__)
app.secret_key = "dev"

@app.route("/login", methods=["POST"])
def login():
    session["user"] = request.form["user"]
    return "ok"

@app.route("/upload", methods=["POST"])
def upload():
    data = request.files["book"].read()
    return f"{session['user']} uploaded {len(data.splitlines())} lines, segment {request.form['segment']}"

if __name__ == "__main__":
    c = app.test_client()                 # the browser: log in, upload a file with a form field
    c.post("/login", data={"user": "ana"})
    c.post("/upload", data={"segment": "mortgages", "book": (io.BytesIO(b"a,b\\n1,2\\n"), "loans.csv")})
'''


def test_make_script_turns_clicks_into_a_replay_script(tmp_path):
    __import__("pytest").importorskip("flask")
    (tmp_path / "upapp.py").write_text(UPLOADAPP)
    r = subprocess.run([sys.executable, MYDBG, "record", "--calls-only", "upapp.py"], cwd=tmp_path,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    r = subprocess.run([sys.executable, MYDBG, "make-script", "trace_calls", "--out", "session"], cwd=tmp_path,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    script = (tmp_path / "session" / "session.py").read_text()
    assert "send('POST', '/login', form={'user': 'ana'})" in script
    assert "form={'segment': 'mortgages'}, files={'book': 'files/02_loans.csv'}" in script
    assert (tmp_path / "session" / "files" / "02_loans.csv").read_bytes() == b"a,b\n1,2\n"
    compile(script, "session.py", "exec")             # valid Python


def test_named_sessions_are_saved_listed_and_found(tmp_path):
    __import__("pytest").importorskip("flask")
    proj = tmp_path / "proj"
    (proj / "mydbg_traces").mkdir(parents=True)
    (proj / "upapp.py").write_text(UPLOADAPP)
    r = subprocess.run([sys.executable, MYDBG, "record", "--calls-only", "--out", "mydbg_traces/web.html", "upapp.py"],
                       cwd=proj, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    for name in ("baseline", "downside"):
        r = subprocess.run([sys.executable, MYDBG, "make-script", "mydbg_traces", "--name", name],
                           cwd=proj, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        assert f'Session "{name}"' in (proj / "mydbg_sessions" / name / "session.py").read_text()
    r = subprocess.run([sys.executable, MYDBG, "sessions", str(proj)], capture_output=True, text=True)
    assert "baseline" in r.stdout and "downside" in r.stdout
    r = subprocess.run([sys.executable, MYDBG, "make-script", "mydbg_traces", "--name", "baseline"],
                       cwd=proj, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert r.returncode != 0 and "existing" in (r.stdout + r.stderr)      # not silently overwritten


def test_make_script_merges_browser_requests_from_all_apps(tmp_path):
    import json
    traces = tmp_path / "proj" / "mydbg_traces"
    reqs = [  # (app, time, method, path, user agent, form body)
        ("a_front", 1.0, "POST", "/login", "Mozilla/5.0", b"user=ana"),
        ("b_model", 2.0, "GET", "/scenarios", "Mozilla/5.0", b""),
        ("b_model", 3.0, "POST", "/forecast", "python-requests/2.32", b"x=1"),   # a_front -> b_model
        ("a_front", 3.5, "POST", "/run", "Mozilla/5.0", b"scenario=downside"),
    ]
    for k, (app, t, method, path, ua, body) in enumerate(reqs, 1):
        d = traces / f"{app}_calls" / "requests"
        d.mkdir(parents=True, exist_ok=True)
        meta = {"n": k, "time": t, "method": method, "host": "127.0.0.1:" + ("5301" if app == "a_front" else "5302"),
                "path": path, "query": "", "content_type": "application/x-www-form-urlencoded" if body else "",
                "user_agent": ua, "body_file": None, "body_skipped": None, "status": "200 OK"}
        if body:
            meta["body_file"] = f"{k:04d}.body"
            (d / meta["body_file"]).write_bytes(body)
        (d / f"{k:04d}.json").write_text(json.dumps(meta))
    r = subprocess.run([sys.executable, MYDBG, "make-script", str(traces), "--name", "s1"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "left out 1 request" in r.stdout
    script = (tmp_path / "proj" / "mydbg_sessions" / "s1" / "session.py").read_text()
    steps = [ln.strip() for ln in script.splitlines() if ln.strip().startswith("send(")]
    assert steps == ["send('POST', '/login', form={'user': 'ana'}, app='a_front')",
                     "send('GET', '/scenarios', app='b_model')",
                     "send('POST', '/run', form={'scenario': 'downside'}, app='a_front')"]
    assert "'b_model': 'http://127.0.0.1:5302'" in script


def test_app_files_are_found_whatever_their_name(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(ROOT)
    sys.modules.pop("mydbg", None)
    from mydbg import _find_app_files
    d = tmp_path / "model"
    d.mkdir()
    (d / "model_server.py").write_text("from flask import Flask\napp = Flask(__name__)\n"
                                       "if __name__ == '__main__':\n    app.run(port=5302)\n")
    (d / "model.py").write_text("def expected_loss(x):\n    return x\n")              # helper: not an app
    (d / "routes.py").write_text("from flask import Flask\napp = Flask(__name__)\n")  # never started
    assert [os.path.basename(p) for p in _find_app_files(str(d))] == ["model_server.py"]


def test_app_names_are_unique_for_nested_folders(monkeypatch):
    monkeypatch.syspath_prepend(ROOT)
    sys.modules.pop("mydbg", None)
    from mydbg import _app_name
    root = os.path.join(os.sep, "p", "src")
    taken = []
    for f in ("services/data/data_api.py", "tools/admin/data/admin.py", "web/frontend/run_front.py", "main.py"):
        taken.append(_app_name(os.path.join(root, *f.split("/")), root, taken))
    assert taken == ["data", "tools-admin-data", "frontend", "main"]


def test_a_problem_inside_mydbg_never_breaks_the_recorded_program(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(ROOT)
    sys.modules.pop("mydbg", None)
    import mydbg
    (tmp_path / "work.py").write_text("def inner(x):\n    return x + 1\n\ndef outer(x):\n    return inner(x) * 2\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop("work", None)
    import work
    rec = mydbg.Recorder(str(tmp_path), str(tmp_path / "work.py"), str(tmp_path / "calls"))
    orig = rec._capture_call

    def broken(node, frame, parent):                     # simulate a bug while recording `inner`
        if frame.f_code.co_name == "inner":
            raise RuntimeError("simulated recording problem")
        return orig(node, frame, parent)
    rec._capture_call = broken
    sys.settrace(rec.global_trace)
    try:
        results = [work.outer(i) for i in range(3)]
    finally:
        sys.settrace(None)
    assert results == [2, 4, 6]                           # the program is unaffected
    assert not rec.stack                                  # bookkeeping stayed consistent
    assert [n.name for _, n in rec.roots] == ["outer", "outer", "outer"]   # the rest was recorded


def test_sessions_can_live_anywhere(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(ROOT)
    sys.modules.pop("mydbg", None)
    import mydbg
    monkeypatch.delenv("MYDBG_SESSIONS_DIR", raising=False)
    assert mydbg._sessions_home(str(tmp_path)) == os.path.join(str(tmp_path), "mydbg_sessions")
    elsewhere = tmp_path / "somewhere" / "sessions"
    monkeypatch.setenv("MYDBG_SESSIONS_DIR", str(elsewhere))
    assert mydbg._sessions_home(str(tmp_path)) == str(elsewhere)
    assert mydbg._take_global_flags(["x", "--sessions-dir", str(tmp_path / "s2"), "y"]) == ["x", "y"]
    assert os.environ["MYDBG_SESSIONS_DIR"] == str(tmp_path / "s2")


def test_a_recorded_app_stops_and_writes_its_report_when_asked_by_file(tmp_path):
    import time
    (tmp_path / "server.py").write_text("import time\n\ndef serve():\n    while True:\n        time.sleep(0.1)\n\n"
                                        "try:\n    serve()\nexcept KeyboardInterrupt:\n    pass\n")
    stop = tmp_path / "server.stop"
    env = dict(os.environ, MYDBG_STOP_FILE=str(stop))
    p = subprocess.Popen([sys.executable, MYDBG, "record", "--calls-only", "server.py"], cwd=tmp_path, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    time.sleep(1.5)
    assert p.poll() is None                                # still serving
    stop.write_text("")                                    # what mydbg_app does to stop an app (no signals)
    p.wait(timeout=20)
    assert (tmp_path / "trace.html").exists()              # the report was written


def _mini_project(root):
    (root / "web" / "templates").mkdir(parents=True)
    (root / "web" / "front_app.py").write_text("from flask import Flask, render_template\napp = Flask(__name__)\n"
                                              "if __name__ == '__main__':\n    app.run(port=5899)\n")
    (root / "api").mkdir()
    (root / "api" / "server.py").write_text("from flask import Flask\nimport json\napp = Flask(__name__)\n"
                                            "CFG = json.load(open('config/settings.json'))\n"
                                            "if __name__ == '__main__':\n    app.run(port=5898)\n")
    (root / "config").mkdir()
    (root / "config" / "settings.json").write_text("{}")


def test_init_writes_a_settings_file_that_is_used_later(tmp_path, monkeypatch):
    import mydbg
    _mini_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    mydbg._init_settings(["."])
    text = (tmp_path / "mydbg_app.ini").read_text()
    assert "web/front_app.py" in text and "api/server.py" in text
    assert "website = front_app" in text or "website = web" in text        # the page-serving app is the website
    text = text.replace("# cwd = .", "cwd = .").replace("record = calls", "record = everything")
    (tmp_path / "mydbg_app.ini").write_text(text)
    args = mydbg._settings_to_args(str(tmp_path / "mydbg_app.ini"))
    assert str(tmp_path / "api" / "server.py") in args
    assert args[args.index("--cwd") + 1] == str(tmp_path) and "--all" in args
    assert mydbg._find_settings(str(tmp_path / "api")) == str(tmp_path / "mydbg_app.ini")   # found from below


def test_check_up_finds_busy_ports_and_files_read_by_relative_path(tmp_path, monkeypatch, capsys):
    import socket
    import mydbg
    _mini_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    apps = [("front", str(tmp_path / "web" / "front_app.py")), ("server", str(tmp_path / "api" / "server.py"))]
    with socket.socket() as s:
        s.bind(("127.0.0.1", 5899))
        s.listen()
        assert mydbg._check_apps(apps, None, str(tmp_path)) is False       # port in use -> do not start
    out = capsys.readouterr().out
    assert "port 5899 is already in use" in out
    assert "config/settings.json" in out and "--cwd ." in out              # runs in api/, file is at the top
    assert mydbg._check_apps(apps, str(tmp_path), str(tmp_path)) is True    # with --cwd . all is fine


def test_reports_index_links_every_report_and_session(tmp_path):
    import mydbg
    for folder in (tmp_path, tmp_path / "runs" / "holiday"):
        (folder / "shop_calls").mkdir(parents=True)
        (folder / "shop.html").write_text("<html></html>")
        (folder / "shop_calls" / "index.csv").write_text("n,fn\n1,a\n2,b\n")
    page = open(mydbg._write_reports_index(str(tmp_path))).read()
    assert "href='shop.html'" in page and "href='runs/holiday/shop.html'" in page
    assert "Session: holiday" in page and "<td>2</td>" in page


def test_an_object_holding_a_connection_is_saved_except_the_connection(tmp_path, monkeypatch):
    (tmp_path / "model.py").write_text(
        "import sqlite3, threading\n\nclass Engine:\n    def __init__(self):\n        self.rate = 0.05\n"
        "        self.lock = threading.Lock()\n        self.conn = sqlite3.connect(':memory:')\n\n"
        "    def price(self, x):\n        return x * (1 + self.rate)\n\n"
        "    def lookup(self, x):\n        return self.conn.execute('select ?', (x,)).fetchone()[0]\n\n"
        "e = Engine()\nprint(e.price(100), e.lookup(7))\n")
    subprocess.run([sys.executable, MYDBG, "record", "--calls-only", "model.py"], cwd=tmp_path, check=True,
                   capture_output=True)
    monkeypatch.chdir(tmp_path)
    import sqlite3
    import mydbg
    price, lookup = mydbg.load_call(2), mydbg.load_call(3)
    assert price.check()                                   # self was saved without its lock and connection
    s = price.inputs["self"]
    s.rate = 0.10
    assert abs(price.rerun(self=s) - 110) < 1e-9           # self=... changes the object
    with pytest.raises(mydbg.NotSaved, match="self.conn"):
        lookup.rerun()                                     # says clearly what is missing
    s = lookup.inputs["self"]
    s.conn = sqlite3.connect(":memory:")
    assert lookup.rerun(self=s) == 7


def test_replay_finds_project_packages_from_any_folder(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    for d in ("app", "app/service", "app/web"):
        (proj / d).mkdir(parents=True)
        (proj / d / "__init__.py").write_text("")
    (proj / "app/service/semantic_layer.py").write_text(
        "import threading\nclass Layer:\n    def __init__(self):\n        self.k = 3\n"
        "        self.lock = threading.Lock()\n    def run(self, x):\n        return x * self.k\n")
    (proj / "app/web/start.py").write_text(
        "import sys, os\nsys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))\n"
        "from app.service.semantic_layer import Layer\nprint(Layer().run(5))\n")
    subprocess.run([sys.executable, MYDBG, "record", "--calls-only", "--root", "app", "app/web/start.py"],
                   cwd=proj, check=True, capture_output=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)                           # replay from another folder: app.* must still import
    monkeypatch.setattr(sys, "path", list(sys.path))
    import mydbg
    c = mydbg.load_call(2, folder=str(proj / "trace_calls"))
    assert c.inputs["self"].k == 3 and c.check()


def test_replay_runs_in_the_recorded_folder_so_relative_files_are_found(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "app.log").write_text("hello")
    (proj / "job.py").write_text("def read_log(n):\n    return open('app.log').read()[:n]\n\nprint(read_log(3))\n")
    traces = tmp_path / "reports_elsewhere"
    subprocess.run([sys.executable, MYDBG, "record", "--calls-only", "job.py"], cwd=proj, check=True,
                   capture_output=True, env={**os.environ, "MYDBG_OUT_DIR": str(traces)})
    folder = next(p for p in [traces / "trace_calls", proj / "trace_calls"] if p.exists())
    monkeypatch.chdir(tmp_path)                            # replay from somewhere else
    import mydbg
    import csv
    row = next(r for r in csv.DictReader(open(folder / "index.csv")) if r["function"].endswith("read_log"))
    c = mydbg.load_call(int(row["id"]), folder=str(folder))
    assert c.check() and c.rerun(n=5) == "hello"
    assert os.getcwd() == str(tmp_path)                    # and you are back where you were


def test_a_module_that_opens_a_log_by_relative_path_on_import_loads_from_anywhere(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    (proj / "app" / "logs").mkdir(parents=True)
    (proj / "app" / "__init__.py").write_text("")
    (proj / "app" / "layer.py").write_text(
        "import logging, threading\nlog = logging.getLogger('layer')\n"
        "log.addHandler(logging.FileHandler('app/logs/layer.log'))\n\n"
        "class Layer:\n    def __init__(self):\n        self.k = 2\n        self.lock = threading.Lock()\n\n"
        "    def run(self, x):\n        log.warning('run %s', x)\n        return x * self.k\n")
    (proj / "main.py").write_text("from app.layer import Layer\nprint(Layer().run(4))\n")
    subprocess.run([sys.executable, MYDBG, "record", "--calls-only", "main.py"], cwd=proj, check=True,
                   capture_output=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    for m in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        monkeypatch.delitem(sys.modules, m)
    import csv
    import mydbg
    folder = proj / "trace_calls"
    row = next(r for r in csv.DictReader(open(folder / "index.csv")) if r["function"].endswith("run"))
    c = mydbg.load_call(int(row["id"]), folder=str(folder))
    assert c.inputs["self"].k == 2 and c.check()


def test_package_app_with_an_app_py_inside_imports_the_package(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    (proj / "app").mkdir(parents=True)
    (proj / "app" / "__init__.py").write_text("")
    (proj / "app" / "config.py").write_text("RATE = 3\n")
    (proj / "app" / "model.py").write_text(
        "import threading\nfrom app.config import RATE\n\nclass Model:\n    def __init__(self):\n"
        "        self.lock = threading.Lock()\n        self.r = RATE\n\n    def run(self, x):\n        return x * self.r\n")
    (proj / "app" / "app.py").write_text(
        "import sys, os\nsys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from app.model import Model\nprint(Model().run(2))\n")
    subprocess.run([sys.executable, MYDBG, "record", "--calls-only", "--root", "app", "app/app.py"], cwd=proj,
                   check=True, capture_output=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    for m in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        monkeypatch.delitem(sys.modules, m)
    import csv
    import mydbg
    folder = proj / "trace_calls"
    row = next(r for r in csv.DictReader(open(folder / "index.csv")) if r["function"].endswith("run"))
    c = mydbg.load_call(int(row["id"]), folder=str(folder))
    assert c.inputs["self"].r == 3 and c.check()


def test_one_attribute_that_cannot_be_loaded_does_not_lose_the_whole_object(tmp_path, monkeypatch):
    (tmp_path / "helpers.py").write_text("def escape(s):\n    return s\n")
    (tmp_path / "model.py").write_text(
        "import helpers\n\nclass Report:\n    def __init__(self):\n        self.rate = 3\n"
        "        self.fmt = helpers.escape\n\n    def total(self, x):\n        return x * self.rate\n\n"
        "print(Report().total(2))\n")
    subprocess.run([sys.executable, MYDBG, "record", "--calls-only", "model.py"], cwd=tmp_path, check=True,
                   capture_output=True)
    (tmp_path / "helpers.py").write_text("def escape_html(s):\n    return s\n")    # renamed since
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "helpers", raising=False)
    import csv
    import mydbg
    row = next(r for r in csv.DictReader(open(tmp_path / "trace_calls" / "index.csv")) if r["function"].endswith("total"))
    c = mydbg.load_call(int(row["id"]), folder=str(tmp_path / "trace_calls"))
    s = c.inputs["self"]
    assert s.rate == 3 and isinstance(s.fmt, mydbg.Unsaved) and "escape" in s.fmt.text
    assert c.check()


def test_a_jinja_environment_on_self_is_rebuilt_for_replay(tmp_path, monkeypatch):
    pytest.importorskip("jinja2")
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "hi.html").write_text("Hello {{ name|shout }} <{{ x }}>")
    (tmp_path / "web.py").write_text(
        "import jinja2, threading\n\ndef shout(s):\n    return s.upper()\n\nclass Page:\n    def __init__(self):\n"
        "        self.lock = threading.Lock()\n"
        "        self.jinja_env = jinja2.Environment(loader=jinja2.FileSystemLoader('templates'), autoescape=True)\n"
        "        self.jinja_env.filters['shout'] = shout\n\n    def render(self, name):\n"
        "        return self.jinja_env.get_template('hi.html').render(name=name, x='<b>')\n\n"
        "print(Page().render('ann'))\n")
    subprocess.run([sys.executable, MYDBG, "record", "--calls-only", "web.py"], cwd=tmp_path, check=True,
                   capture_output=True)
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    monkeypatch.setattr(sys, "path", list(sys.path))
    import csv
    import mydbg
    folder = tmp_path / "trace_calls"
    row = next(r for r in csv.DictReader(open(folder / "index.csv")) if r["function"].endswith("render"))
    c = mydbg.load_call(int(row["id"]), folder=str(folder))
    assert c.rerun() == "Hello ANN <&lt;b&gt;>" and c.check()
