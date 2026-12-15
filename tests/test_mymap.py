"""Tests for mymap: the static structure map, the trace marks, and the HTML page."""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MYMAP = os.path.join(ROOT, "mymap.py")

FILES = {
    "pkg/__init__.py": "",
    "pkg/data.py": '''"""Load and clean input data."""
import os
import pandas as pd
DATA_DIR = os.getenv("DATA_DIR", "data")
def load(path):
    """Read raw csv."""
    return clean(pd.read_csv(path))
def clean(df):
    return df.dropna()
def unused_helper():
    pass
''',
    "pkg/model.py": '''"""Forecast model."""
from .data import load
class Forecaster:
    def __init__(self, h=4):
        self.h = h
    def fit(self, path):
        return self._prep(load(path))
    def _prep(self, df):
        return df
    def save(self, df):
        df.to_csv("out/forecast.csv")
''',
    "app.py": '''from flask import Flask
from pkg.model import Forecaster
app = Flask(__name__)
@app.route("/run")
def run():
    m = Forecaster()
    df = m.fit("in.csv")
    m.save(df)
    return "ok"
if __name__ == "__main__":
    run()
''',
}


def _project(tmp_path):
    for rel, src in FILES.items():
        p = tmp_path / "proj" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src)
    return tmp_path / "proj"


def _run(*args):
    r = subprocess.run([sys.executable, MYMAP, *map(str, args)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r


def test_map_finds_entries_calls_io_and_config(tmp_path):
    proj = _project(tmp_path)
    _run(proj)
    js = json.loads((proj / "_mymap" / "structure.json").read_text())
    f = js["functions"]
    entries = [e[0] for e in js["entries"]]
    assert "app.run" in entries and "app:__main__" in entries
    # calls through an object made in the function, a relative import, and self.method
    assert f["app.run"]["calls"] == ["pkg.model.Forecaster.__init__", "pkg.model.Forecaster.fit",
                                     "pkg.model.Forecaster.save"]
    assert f["pkg.model.Forecaster.fit"]["calls"] == ["pkg.data.load", "pkg.model.Forecaster._prep"]
    assert f["pkg.data.load"]["calls"] == ["pkg.data.clean"]
    # file output is found, and an internal method called "save" is not mistaken for one
    assert any("out/forecast.csv" in w for w in f["pkg.model.Forecaster.save"]["writes"])
    assert f["app.run"]["writes"] == []
    assert "DATA_DIR" in js["modules"]["pkg.data"]["env"]
    assert js["possibly_unused"] == ["pkg.data.unused_helper"]
    assert js["modules"]["pkg.model"]["depends_on"] == ["pkg.data"]


def test_trace_marks_what_ran(tmp_path):
    proj = _project(tmp_path)
    trace = tmp_path / "index.csv"            # the shape of mydbg's trace_calls/index.csv
    trace.write_text("id,function,file,line,parent,status,ms,pkl\n"
                     "1,run,app.py,5,,ok,1,00001_run.pkl\n"
                     "2,Forecaster.fit,pkg/model.py,6,1,ok,1,00002_fit.pkl\n"
                     "3,load,pkg/data.py,5,2,ok,1,00003_load.pkl\n"
                     "4,load,pkg/data.py,5,2,ok,1,00004_load.pkl\n")
    _run(proj, "--trace", trace)
    f = json.loads((proj / "_mymap" / "structure.json").read_text())["functions"]
    assert f["pkg.data.load"]["ran"] == 2
    assert f["pkg.model.Forecaster.fit"]["ran"] == 1
    assert f["pkg.model.Forecaster.save"]["ran"] == 0
    md = (proj / "_mymap" / "STRUCTURE.md").read_text()
    assert "## 9. Not run in this trace" in md and "`pkg.model.Forecaster.save`" in md


def test_html_page_is_self_contained(tmp_path):
    proj = _project(tmp_path)
    _run(proj)
    page = (proj / "_mymap" / "structure.html").read_text()
    assert "<script src" not in page and "http://" not in page.replace("http://www.w3.org", "")
    assert '"pkg.model.Forecaster.fit"' in page


def test_map_of_this_repo_runs(tmp_path):
    _run(ROOT, "-o", tmp_path / "out", "--exclude", "tests")
    js = json.loads((tmp_path / "out" / "structure.json").read_text())
    assert "mydbg.Recorder.__init__" in js["functions"]["mydbg._main"]["calls"]
    # `if __name__ == "__main__"` reaches _main() even though mydbg calls it through an alias (_m._main())
    md = (tmp_path / "out" / "STRUCTURE.md").read_text()
    tree = md.split("**mydbg:__main__**", 1)[1].split("**", 1)[0]
    assert "mydbg._main" in tree


APPS = {
    "services/storefront/helpers.py": "def fmt(x):\n    return f'${x:.2f}'\n",
    "services/storefront/start_storefront.py": '''import requests
from flask import Flask
from helpers import fmt
PRICING = "http://localhost:5001"
app = Flask(__name__)
@app.route("/item/<sku>")
def item(sku):
    return fmt(requests.get("http://localhost:5001/price/" + sku).json()["price"])
@app.route("/checkout", methods=["POST"])
def checkout():
    return fmt(requests.post(f"{PRICING}/quote", json={}).json()["total"])
if __name__ == "__main__":
    app.run(port=5000)
''',
    "services/pricing/engine/rules.py": "def discount(p, season):\n    return p * 0.8\n",
    "services/pricing/engine/pricing_server.py": '''from flask import Flask, jsonify
import rules
app = Flask(__name__)
@app.route("/price/<sku>")
def price(sku):
    return jsonify(price=rules.discount(10.0, "holiday"))
@app.route("/quote", methods=["POST"])
def quote():
    return jsonify(total=rules.discount(30.0, "normal"))
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001)
''',
}


def test_several_apps_spyder_imports_and_http_between_apps(tmp_path):
    for rel, src in APPS.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src)
    apps = tmp_path / "apps.txt"
    apps.write_text("services/storefront/start_storefront.py\n"
                    "services/pricing/engine/pricing_server.py   # pricing\n")
    _run("--apps-file", apps, "-o", tmp_path / "out")
    js = json.loads((tmp_path / "out" / "structure.json").read_text())
    f = js["functions"]
    # each app imports its neighbours by short name, as when run from its own folder (Spyder)
    assert "storefront.helpers.fmt" in f["storefront.start_storefront.item"]["calls"]
    assert f["pricing.engine.pricing_server.price"]["calls"] == ["pricing.engine.rules.discount"]
    # HTTP calls from one app reach the route of the other: literal URL and f"{BASE}/path"
    assert "pricing.engine.pricing_server.price" in f["storefront.start_storefront.item"]["calls"]
    assert "pricing.engine.pricing_server.quote" in f["storefront.start_storefront.checkout"]["calls"]
    # the apps you named are listed first, with their ports, and lead to their routes
    assert js["entries"][0] == ["storefront.start_storefront:__main__",
                                "app storefront/start_storefront.py (port 5000)"]
    md = (tmp_path / "out" / "STRUCTURE.md").read_text()
    tree = md.split("**storefront.start_storefront:__main__**", 1)[1].split("**", 1)[0]
    assert "pricing.engine.rules.discount" in tree
    # mydbg_app's report folder: every app's index.csv; each call is placed by its file, not its name alone
    for app, rows in {"storefront": "1,item,storefront/start_storefront.py\n2,fmt,storefront/helpers.py\n",
                      "pricing-engine": "1,price,pricing/engine/pricing_server.py\n"
                                        "2,discount,pricing/engine/rules.py\n3,discount,pricing/engine/rules.py\n"}.items():
        d = tmp_path / "mydbg_traces" / f"{app}_calls"
        d.mkdir(parents=True)
        (d / "index.csv").write_text("id,function,file\n" + rows)
    _run("--apps-file", apps, "-o", tmp_path / "out2", "--trace", tmp_path / "mydbg_traces")
    f = json.loads((tmp_path / "out2" / "structure.json").read_text())["functions"]
    assert f["pricing.engine.rules.discount"]["ran"] == 2
    assert f["storefront.start_storefront.item"]["ran"] == 1
    assert f["storefront.start_storefront.checkout"]["ran"] == 0
