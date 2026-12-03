# mydbg_app: trace a project made of several web apps

`mydbg_app` records what your web apps do when you click in the website: every function of your own
code that runs, with its inputs and outputs, one report per app. Afterwards you can replay any of those
calls in Python, with the same inputs, without the website or the browser.

It is made for projects where several apps (2, 3, 5, any number) are each started in their own
Spyder console and the website is used in the browser. The apps can sit anywhere in the project, at
any depth, with any file names.

### Example project

The examples below use this made-up project, an online shop with four apps. Your folder and file names
will be different; only the shape matters.

```
retail_platform/                              ← your project folder: run the commands from here
├── services/
│   ├── storefront/
│   │   ├── start_storefront.py               ← app 1: the website you open in the browser
│   │   ├── helpers.py                        (not an app: skipped)
│   │   └── templates/
│   ├── pricing/
│   │   └── engine/
│   │       ├── pricing_server.py             ← app 2: called by the website (two levels deeper)
│   │       └── rules.py                      (not an app: its functions are recorded when called)
│   └── inventory/
│       └── inventory_api.py                  ← app 3: called by the website
├── jobs/
│   └── reporting/
│       └── monthly/
│           └── report_service.py             ← app 4: in another part of the tree
├── common/
│   └── io_utils.py                           ← code shared by several apps
├── config/
│   └── settings.yaml                         ← read as "config/settings.yaml" (relative to the project)
└── notebooks/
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

## Quickest: a settings file (set up once, then one short command)

```
cd ~/Downloads/retail_platform
python ~/tools/mydbg_app.py init      # once: finds your apps, writes mydbg_app.ini here
```

Open `mydbg_app.ini` and check it. It lists the app files (the website first) and the options, each with
a comment:

```
[apps]
services/storefront/start_storefront.py
jobs/reporting/monthly/report_service.py
services/inventory/inventory_api.py
services/pricing/engine/pricing_server.py

[options]
record = calls            # calls (fast) or everything (also every code line)
cwd = .                   # remove the # if your code opens files like config/settings.yaml
# out_dir = ~/mydbg_output/retail_platform
website = storefront      # opened in the browser when everything is ready
open_browser = yes
check = yes
```

From then on, every time:

```
cd ~/Downloads/retail_platform
python ~/tools/mydbg_app.py
```

It does three things for you:

1. **Check-up first.** It shows the Python and Flask versions, then checks each app. Problems that will
   certainly fail are marked `[x]` and it does not start; fix them first. Things worth a look are marked
   `[!]` and it starts anyway.
   ```
   [mydbg] check-up: Python 3.10.9 (C:\Users\you\anaconda3\python.exe)
              flask 3.1.3
              werkzeug 3.1.9
      [ok] storefront (services/storefront/start_storefront.py)
      [!] inventory: reads 'config/settings.yaml', which exists in ... but not in its own folder: add --cwd .
      [x] engine: port 5302 is already in use - is this app still running in Spyder?
   ```
   It catches: a port already in use (the app is still running in Spyder), two apps on the same port,
   `flask` missing or an import that fails (the wrong Python environment), a syntax error, and data files
   opened by a relative path that won't be found (fix: `cwd = .`).
   To run only the check-up: `python ~/tools/mydbg_app.py check`.
2. **Opens the website** when every app is ready, and prints each app's address:
   ```
   [mydbg] ready:
      storefront         http://127.0.0.1:5301
      ...
   ```
3. When you press **Ctrl+C**, it writes the reports plus **`mydbg_traces/index.html`**, one page that
   links every app's report (with the number of calls saved) and every session run, and it opens that page.

Anything you type on the command line wins over the file, for example
`python ~/tools/mydbg_app.py --calls-only --no-open`. `--no-check` skips the check-up, `--no-open` opens
nothing, and `--settings other.ini` uses another file. Run it from the project folder or any folder below
it; it looks upward for `mydbg_app.ini`.

The ways below do the same without a settings file.

---

## Way 1: one command in Terminal, naming the apps

**1. Start all apps, each recorded.** In Terminal, go to your project folder, then tell mydbg_app which
apps to start. Pick one of these three ways:

**a) Name the files you run in Spyder** (one per app, as many as you have):

```
cd ~/Downloads/retail_platform
python ~/tools/mydbg_app.py services/storefront/start_storefront.py \
                            services/pricing/engine/pricing_server.py \
                            services/inventory/inventory_api.py \
                            jobs/reporting/monthly/report_service.py
```

The `\` at the end of a line continues the command on the next line, **on Mac/Linux only**. On Windows,
type it all on one line (or end each line with `^` in Anaconda Prompt / cmd, or with `` ` `` in PowerShell):

```
python C:\tools\mydbg_app.py services\storefront\start_storefront.py services\pricing\engine\pricing_server.py services\inventory\inventory_api.py jobs\reporting\monthly\report_service.py
```

**b) Keep that list in a file**, so you don't type it every time. Create `my_apps.txt` in the project
folder, one file per line (paths relative to the list file; `#` starts a comment):

```
# the files I run in Spyder
services/storefront/start_storefront.py
services/pricing/engine/pricing_server.py
services/inventory/inventory_api.py
jobs/reporting/monthly/report_service.py
```

```
python ~/tools/mydbg_app.py --apps-file my_apps.txt
```

**c) Let it find the apps**: give a folder. It searches every subfolder, at any depth, for `.py` files that
create a Flask app and start it (`app.run(...)`), and skips helpers. `.` means the whole project:

```
python ~/tools/mydbg_app.py .                 # finds all four apps, in services/ and jobs/
python ~/tools/mydbg_app.py services          # only the three under services/
```

Whichever way you use, it first prints which apps it will start. Each app is named after its folder, and
that name is used for its report:

```
[mydbg] apps: monthly (jobs/reporting/monthly/report_service.py), inventory (services/inventory/inventory_api.py),
              engine (services/pricing/engine/pricing_server.py), storefront (services/storefront/start_storefront.py)
```

It then asks how much to record:

| Answer | Records | Speed |
|---|---|---|
| Enter | every call and every line of code | slowest |
| `c` | every call with its inputs and outputs, no code lines | fast |
| names, e.g. `quote_price,rules.py` | calls everywhere, code lines only inside these | fast |

Then wait until each app prints its usual `Running on http://127.0.0.1:...` line.

**2. Use the website as usual.** Open the website app's address (from its `Running on` line) in the
browser, pick options, click Run, as often as you like. Every request is recorded by the app that
handles it.

**3. Press Ctrl+C once** in that Terminal when you are done. Each app writes its report, by default into
`mydbg_traces/` in the folder you ran the command from:

```
retail_platform/mydbg_traces/
├── storefront.html   storefront_calls/
├── engine.html       engine_calls/
├── inventory.html    inventory_calls/
└── monthly.html      monthly_calls/
```

Open the `.html` files in your browser. The exact paths are printed at the end, under `[mydbg] reports:`.

### Options for this example

```
python ~/tools/mydbg_app.py . --only storefront,engine         # only some of the apps found
python ~/tools/mydbg_app.py . --calls-only                     # skip the question: calls only
python ~/tools/mydbg_app.py . --detail quote_price             # skip the question: code lines inside quote_price
python ~/tools/mydbg_app.py services --root .                  # apps in services/, but also record common/
python ~/tools/mydbg_app.py . --cwd .                          # apps read "config/settings.yaml" from the project folder
```

- **`--root`**: which code counts as yours (it is recorded). By default, the folder you gave (or the
  folder that contains all the app files you listed). Add `--root .` when apps use shared code outside
  it, like `common/` above.
- **`--cwd`**: where the apps run. By default each app runs in its own folder, as Spyder does. If your
  code opens files relative to the project folder (like `config/settings.yaml`), add `--cwd .`.

### Keep the reports somewhere else

Reports can go to any folder, outside the project too:

```
python ~/tools/mydbg_app.py . --out-dir ~/mydbg_output/retail/run_2026-12-02
```

To use the same place every time without typing it, set it once in your shell (for example in
`~/.zshrc`):

```
export MYDBG_OUT_DIR=~/mydbg_output/retail
export MYDBG_SESSIONS_DIR=~/mydbg_output/retail/sessions     # saved sessions (see below)
```

Nothing is then written into the project folder.

---

## On Windows

Everything works the same; only the window and the paths differ.

- **Use Spyder's own Python.** The surest way: in a Spyder console run `import sys; print(sys.executable)`,
  and use the path it prints instead of `python`:

  ```
  cd /d "C:\Users\you\Projects\retail_platform"
  "C:\Users\you\anaconda3\envs\myenv\python.exe" C:\tools\mydbg_app.py --apps-file my_apps.txt
  ```

  Or open **Anaconda Prompt** (a normal Command Prompt often doesn't know `conda`) and run
  `conda activate myenv` first; then `python ...` works as in the examples.
- **Paths:** backslashes are fine, and so are forward slashes. Put paths with spaces in double quotes.
  In `my_apps.txt`, write one path per line as usual (`services\storefront\start_storefront.py`).
- **Stopping:** press Ctrl+C once in that window, as on a Mac; each app writes its report before it stops.
- **Searching your code** (instead of `grep`):
  `findstr /s /n /i "MAX_CONTENT_LENGTH MAX_FORM config.from_" *.py`
- **Setting the default folders** (instead of `export`), once, in that window or in your user
  environment variables: `set MYDBG_OUT_DIR=C:\mydbg_output\retail`

---

## Way 2: keep using your Spyder consoles

If you prefer starting each app in its own Spyder console, start it **through mydbg**. In the console
for the app (instead of running `app.py` directly):

```python
runfile('/Users/you/tools/mydbg.py',
        args='record --calls-only --root /Users/you/Downloads/retail_platform '
             '--out /Users/you/mydbg_output/retail/engine.html pricing_server.py',
        wdir='/Users/you/Downloads/retail_platform/services/pricing/engine')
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
python ~/tools/mydbg_app.py make-script mydbg_traces --name holiday_pricing
```

This takes **every request the browser sent, to any of your apps, in order**: pages, logins, uploads,
the options you submitted, Run, downloads, and requests the page's JavaScript sent straight to another
app. Requests your apps send to each other are left out: they happen by themselves when the session
runs. (Mouse movements and typing before you submit are not steps; what you typed or chose is sent with
the request and is in the session.) Without `--name` it asks for a name. Sessions are kept in
`mydbg_sessions/`, next to the reports folder (by default in the folder you run from; with
`MYDBG_SESSIONS_DIR` or `--sessions-dir DIR`, wherever you choose):

```
retail_platform/mydbg_sessions/
├── holiday_pricing/
│   ├── session.py      ← one step per click, in order
│   └── files/          ← copies of the files you uploaded, e.g. 04_orders.csv
└── regular_week/
    └── ...
```

`session.py` is plain Python (standard library only, nothing to install) and easy to edit:

```python
def main():
    # step 2: POST /login   (browser got 302)
    send('POST', '/login', form={'user': 'alex'})

    # step 4: POST /upload   (browser got 200)  # uploads orders.csv
    send('POST', '/upload', form={'store': 'east'}, files={'orders': 'files/04_orders.csv'})

    # step 5: POST /run   (browser got 200)
    send('POST', '/run', form={'season': 'holiday', 'discount': '0.15'})

    # step 6: GET /download   (browser got 200)
    send('GET', '/download')
```

When the browser talked to more than one app, each step says which (`app='engine'`), and the top of
`session.py` lists where each app runs (`BASES = {'storefront': 'http://127.0.0.1:8000', ...}`).

Change an option (`'discount': '0.25'`), point `files=` at another file, delete or repeat steps.
To keep several variants, copy a session folder under a new name (e.g. `deep_discount`) and edit
its `session.py`. Logins and other cookies carry over between steps, like in the browser.

**List and run sessions by name** (fully automatic: starts the apps, repeats the clicks, stops, writes the
traces; no browser):

```
python ~/tools/mydbg_app.py sessions                                  # list saved sessions
python ~/tools/mydbg_app.py . --session holiday_pricing            # run one
python ~/tools/mydbg_app.py . --session                            # show the list, pick by number
python ~/tools/mydbg_app.py . --session regular_week,holiday_pricing   # several, one after another
python ~/tools/mydbg_app.py . --session all                        # every saved session
python ~/tools/mydbg_app.py --apps-file my_apps.txt --session holiday_pricing   # with your list of apps
```

Each session's traces go to their own folder, so runs don't overwrite each other:
`mydbg_traces/runs/holiday_pricing/storefront.html`, `engine.html`, … (one per app) Each session's responses (pages,
JSON, downloaded files) are saved in `mydbg_sessions/<name>/responses/`.

With the apps already running (e.g. started in Spyder), you can also run a session directly:
`python mydbg_sessions/holiday_pricing/session.py`.

Notes:

- To build a session from one app only, give its folder: `make-script mydbg_traces/storefront_calls`. To
  keep the requests the apps send each other as steps too, add `--keep-app-calls`.
- Saving under a name that already exists asks before replacing it (or add `--force`).
- Page resources (`/static/...`, favicon) are left out. If a step fails, the session stops and tells you
  which one (set `STOP_ON_ERROR = False` in `session.py` to carry on).
- If the website builds requests in the browser with values that change every time (e.g. a one-time
  token), edit that step or tell me which one fails.

---

## Reading a report

Each click shows up as one call of the route function that handled it (for example `#1 quote()`).
Click it to open:

- **INPUTS:** under `request` (*what the browser sent*) you see the options you picked, e.g.
  `POST /quote {'season': 'holiday', 'discount': 0.15}`
- **OUTPUT:** what the app sent back
- **CALLS MADE:** the functions it called, in order, each with its own inputs and outputs. Click to go
  deeper.
- **Code, line by line** (if recorded): the lines it ran and the values they changed.

Press `/` and type a function name, a call number (`#8`) or a value (`holiday`) to jump to it.

---

## Replay without the website

In Python, Jupyter or Spyder:

```python
import sys; sys.path.insert(0, "/Users/you/tools")
from mydbg import load_call, list_calls

F = "/Users/you/Downloads/retail_platform/mydbg_traces/engine_calls"
list_calls(F)                                     # every recorded call, with its number

c = load_call(8, folder=F)                        # e.g. a pricing function
c                                                 # its inputs and output
c.rerun()                                         # run it again with the same inputs
c.rerun(discount=0.25)                            # ... with one input changed
c.check()                                         # same result as recorded?
c.debug()                                         # step through it (n, s, fin, loop, v, q)

click = load_call(1, folder=F)                    # the route call of one click
click.check()                                     # same request -> same answer?
click.rerun(_request={"season": "regular"})       # the same click with other options
```

Each report also has a **copy** button next to every call, giving the exact `load_call(...)` line.

Replaying a single function needs no app running. Replaying a whole click needs the apps *it* calls over
HTTP to be running (e.g. the inventory app).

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
| Some of my functions don't show up | They live outside the folder with the apps (e.g. a shared `common/` folder): add `--root .` (run from the project folder) or `--root /path/to/project` |
| `ModuleNotFoundError` | Wrong environment: activate the one you use in Spyder |
| Windows: `forrtl: error (200): program aborting due to control-C event` (or control-BREAK) | Anaconda's numpy/scipy (Intel MKL) abort the program on Ctrl+C/Ctrl+Break. The current version prevents this; run `git pull`. If you start an app some other way, set `FOR_DISABLE_CONSOLE_CTRL_HANDLER=1` first |
| A report is listed as `(missing)` | That app stopped before it could write it: it failed at start (look for a `Traceback` with its name above) or its window was closed. Make sure you have the latest version (`git pull`); stop with Ctrl+C once in the mydbg_app window and wait for `[mydbg] reports:` |
| The website shows `Expecting value: line 1 column 1 (char 0)` (or another app error) | One app asked another for data and got an error page instead. Look in Terminal for a `Traceback` labelled with the other app's name: its last line says what went wrong |
| `FileNotFoundError` for a relative path like `data/input.csv` | Each app runs in its own folder (Spyder's default). If your code opens files relative to the project folder, add `--cwd .` (run from the project folder) or `--cwd /path/to/folder`. mydbg_app prints this hint when it happens |
| Replaying a click fails with `ConnectionError` | Start the apps that click calls (e.g. the inventory app), or replay the calls inside it instead |
