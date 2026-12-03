# mydbg_app: trace a project made of several web apps

`mydbg_app` records what your web apps do when you click in the website: every function of your own
code that runs, with its inputs and outputs, one report per app. Afterwards you can replay any of those
calls in Python, with the same inputs, without the website or the browser.

It is made for projects where several apps (2, 3, 5, any number) are each started in their own
Spyder console and the website is used in the browser. The apps can sit anywhere in the project, at
any depth, with any file names, for example:

```
my_project/
├── src/
│   ├── web/frontend/run_front.py        ← the website you open in the browser
│   ├── services/model/model_server.py   ← apps the website calls
│   ├── services/data/data_api.py
│   └── tools/report/server.py
└── ...
```

It works with Flask apps (`app = Flask(__name__)` ... `app.run(...)`). It can also turn your clicks into a
script that repeats them (uploads, options, Run, downloads) without the browser.

---

## Before you start

- Put `mydbg.py` and `mydbg_app.py` **in the same folder**, anywhere (for example `~/tools/`).
- Use the **same Python environment** you use in Spyder (for example `conda activate myenv`).
- **Stop the apps** if they are already running in Spyder. Each app needs its port; a copy that is
  already running blocks the recorded one.

---

## Way 1: one command in Terminal (recommended)

**1. Start all apps, each recorded.** In Terminal, go to your project folder, then tell mydbg_app which
apps to start. Pick one of these three ways:

**a) Name the files you run in Spyder** (one per app, as many as you have):

```
cd ~/Downloads/my_project
python ~/tools/mydbg_app.py src/web/frontend/run_front.py src/services/model/model_server.py src/services/data/data_api.py
```

**b) Keep that list in a file**, so you don't type it every time. Create `my_apps.txt` in the project
folder, one file per line (paths relative to the list file; `#` starts a comment):

```
# the files I run in Spyder
src/web/frontend/run_front.py
src/services/model/model_server.py
src/services/data/data_api.py
```

```
python ~/tools/mydbg_app.py --apps-file my_apps.txt
```

**c) Let it find the apps**: give the folder that contains them. It searches every subfolder, at any
depth, for `.py` files that create a Flask app and start it (`app.run(...)`), and skips helpers:

```
python ~/tools/mydbg_app.py src
```

Whichever way you use, it first prints which apps it will start, for example
`[mydbg] apps: frontend (web/frontend/run_front.py), model (services/model/model_server.py), ...`.
Each app is named after its folder; that name is used for its report.

It then asks how much to record:

| Answer | Records | Speed |
|---|---|---|
| Enter | every call and every line of code | slowest |
| `c` | every call with its inputs and outputs, no code lines | fast |
| names, e.g. `forecast,model.py` | calls everywhere, code lines only inside these | fast |

Then wait until each app prints its usual `Running on http://127.0.0.1:...` line.

**2. Use the website as usual.** Open it in the browser, pick options, click Run, as often as you like.
Every click is recorded by the app that handles it.

**3. Press Ctrl+C once** in that Terminal when you are done. Each app writes its report:

```
my_project/mydbg_traces/
├── frontend.html   frontend_calls/
├── model.html      model_calls/
└── ...             (one pair per app)
```

Open the `.html` files in your browser.

Useful options (they work with any of the three ways):

```
python ~/tools/mydbg_app.py src --only frontend,model           # only some of the apps found
python ~/tools/mydbg_app.py --apps-file my_apps.txt --calls-only   # skip the question: calls only
python ~/tools/mydbg_app.py src --detail forecast                # skip the question: detail inside forecast
python ~/tools/mydbg_app.py src --out-dir ~/traces/run1          # where the reports go
python ~/tools/mydbg_app.py src --root .                         # your code also lives outside src/
python ~/tools/mydbg_app.py src --cwd .                          # run the apps in the project folder (see below)
```

---

## Way 2: keep using your Spyder consoles

If you prefer starting each app in its own Spyder console, start it **through mydbg**. In the console
for the app (instead of running `app.py` directly):

```python
runfile('/Users/you/tools/mydbg.py',
        args='record --calls-only --root /Users/you/Downloads/my_project/src '
             '--out /Users/you/Downloads/my_project/mydbg_traces/model.html model_server.py',
        wdir='/Users/you/Downloads/my_project/src/services/model')
```

Do the same in the console of each app you want to record, changing the folder, the file name and the report name. Use the website,
then **interrupt each console** (the red stop square, or Ctrl+C in the console): each one writes its
report and the console stays usable.

You only need to record the apps you want to see; the others can run normally.

---

## Repeat a session without the browser (uploads, options, Run, downloads)

Once you have clicked through the website one time with `mydbg_app` running (Way 1), save what the
browser sent as a **named session**:

```
python ~/tools/mydbg_app.py make-script mydbg_traces --name downside_mortgages
```

This takes **every request the browser sent, to any of your apps, in order**: pages, logins, uploads,
the options you submitted, Run, downloads, and requests the page's JavaScript sent straight to another
app. Requests your apps send to each other are left out: they happen by themselves when the session
runs. (Mouse movements and typing before you submit are not steps; what you typed or chose is sent with
the request and is in the session.) Without `--name` it asks for a name. Sessions are kept in
`mydbg_sessions/`, in your project folder:

```
my_project/mydbg_sessions/
├── downside_mortgages/
│   ├── session.py      ← one step per click, in order
│   └── files/          ← copies of the files you uploaded, e.g. 05_loans.csv
└── baseline_all/
    └── ...
```

`session.py` is plain Python (standard library only, nothing to install) and easy to edit:

```python
def main():
    # step 2: POST /login   (browser got 302)
    send('POST', '/login', form={'user': 'xiaokai'})

    # step 4: POST /upload   (browser got 200)  # uploads loans.csv
    send('POST', '/upload', form={'segment': 'mortgages'}, files={'book': 'files/05_loans.csv'})

    # step 5: POST /run   (browser got 200)
    send('POST', '/run', form={'scenario': 'downside', 'lgd': '0.45'})

    # step 6: GET /download   (browser got 200)
    send('GET', '/download')
```

When the browser talked to more than one app, each step says which (`app='model'`), and the top of
`session.py` lists where each app runs (`BASES = {'frontend': 'http://127.0.0.1:5301', ...}`).

Change an option (`'scenario': 'upside'`), point `files=` at another file, delete or repeat steps.
To keep several variants, copy a session folder under a new name (e.g. `upside_mortgages`) and edit
its `session.py`. Logins and other cookies carry over between steps, like in the browser.

**List and run sessions by name** (fully automatic: starts the apps, repeats the clicks, stops, writes the
traces; no browser):

```
python ~/tools/mydbg_app.py sessions                                  # list saved sessions
python ~/tools/mydbg_app.py src --session downside_mortgages         # run one
python ~/tools/mydbg_app.py src --session                            # show the list, pick by number
python ~/tools/mydbg_app.py src --session baseline_all,downside_mortgages   # several, one after another
python ~/tools/mydbg_app.py src --session all                        # every saved session
python ~/tools/mydbg_app.py --apps-file my_apps.txt --session downside_mortgages   # with your list of apps
```

Each session's traces go to their own folder, so runs don't overwrite each other:
`mydbg_traces/runs/downside_mortgages/frontend.html`, `model.html`, … (one per app) Each session's responses (pages,
JSON, downloaded files) are saved in `mydbg_sessions/<name>/responses/`.

With the apps already running (e.g. started in Spyder), you can also run a session directly:
`python mydbg_sessions/downside_mortgages/session.py`.

Notes:

- To build a session from one app only, give its folder: `make-script mydbg_traces/frontend_calls`. To
  keep the requests the apps send each other as steps too, add `--keep-app-calls`.
- Saving under a name that already exists asks before replacing it (or add `--force`).
- Page resources (`/static/...`, favicon) are left out. If a step fails, the session stops and tells you
  which one (set `STOP_ON_ERROR = False` in `session.py` to carry on).
- If the website builds requests in the browser with values that change every time (e.g. a one-time
  token), edit that step or tell me which one fails.

---

## Reading a report

Each click shows up as one call of the route function that handled it (for example `#1 forecast()`).
Click it to open:

- **INPUTS:** under `request` (*what the browser sent*) you see the options you picked, e.g.
  `POST /forecast {'scenario': 'downside', 'lgd': 0.45}`
- **OUTPUT:** what the app sent back
- **CALLS MADE:** the functions it called, in order, each with its own inputs and outputs. Click to go
  deeper.
- **Code, line by line** (if recorded): the lines it ran and the values they changed.

Press `/` and type a function name, a call number (`#8`) or a value (`downside`) to jump to it.

---

## Replay without the website

In Python, Jupyter or Spyder:

```python
import sys; sys.path.insert(0, "/Users/you/tools")
from mydbg import load_call, list_calls

F = "/Users/you/Downloads/my_project/mydbg_traces/model_calls"
list_calls(F)                                     # every recorded call, with its number

c = load_call(8, folder=F)                        # e.g. a model function
c                                                 # its inputs and output
c.rerun()                                         # run it again with the same inputs
c.rerun(lgd=0.6)                                  # ... with one input changed
c.check()                                         # same result as recorded?
c.debug()                                         # step through it (n, s, fin, loop, v, q)

click = load_call(1, folder=F)                    # the route call of one click
click.check()                                     # same request -> same answer?
click.rerun(_request={"scenario": "upside"})      # the same click with other options
```

Each report also has a **copy** button next to every call, giving the exact `load_call(...)` line.

Replaying a model function needs no app running. Replaying a whole click needs the apps *it* calls over
HTTP to be running (e.g. the data app).

---

## Good to know

- **Recording slows the apps down.** Use calls-only (`c`) unless you need the code lines.
- **The first 20 calls of each function** are recorded in full; later ones are only counted. Change with
  `--max-calls 50` (or `0` for all).
- **Flask's auto-reloader is off while recording**, so code edits need a restart of `mydbg_app`.
- **Nothing in your project is changed.** The traces are written to `mydbg_traces/` (delete it any time).
- **Saved calls contain your data.** Keep `mydbg_traces/` out of git and don't share it if the data is
  sensitive.

## If something goes wrong

| Problem | Fix |
|---|---|
| `Address already in use` | The app is still running elsewhere (Spyder): stop it, start again |
| `can't find the folder '…'` or `can't find: …` | Run the command from your project folder, so the paths you give are right (or give full paths). The message shows where it looked |
| An app is missing from the `apps:` line | Its file wasn't recognised, or its folder has several app files: name it with `--app-file NAME`, or list the app files directly |
| Some of my functions don't show up | They live outside the folder with the apps (e.g. a shared `utils/` folder): add `--root` with the folder that contains all your code, e.g. `--root ~/Downloads/my_project` |
| `ModuleNotFoundError` | Wrong environment: activate the one you use in Spyder |
| The website shows `Expecting value: line 1 column 1 (char 0)` (or another app error) | One app asked another for data and got an error page instead. Look in Terminal for a `Traceback` labelled with the other app's name: its last line says what went wrong |
| `FileNotFoundError` for a relative path like `data/input.csv` | Each app runs in its own folder (Spyder's default). If your code opens files relative to the project folder, add `--cwd .` (run from the project folder) or `--cwd /path/to/folder`. mydbg_app prints this hint when it happens |
| Replaying a click fails with `ConnectionError` | Start the apps that click calls (e.g. the data app), or replay the model calls inside it instead |
