"""
mydbg_app.py - record a project made of several web apps (e.g. Flask), each app recorded by mydbg.

Run from your project folder:
    python mydbg_app.py init                 # once: writes mydbg_app.ini with the apps it finds; check/edit it
    python mydbg_app.py                      # check-up, start the apps (each recorded), open the website;
                                             # press Ctrl+C when done -> reports + an index that opens itself
    python mydbg_app.py check                # only the check-up (Python, Flask, ports, imports, files)

Without a settings file, say which apps to start:
    python mydbg_app.py services/storefront/start_storefront.py services/pricing/engine/pricing_server.py
    python mydbg_app.py --apps-file my_apps.txt     # one app file per line
    python mydbg_app.py services                    # find the apps in a folder (any depth)

Sessions (repeat what the browser sent, without the browser):
    python mydbg_app.py make-script mydbg_traces --name holiday_pricing
    python mydbg_app.py sessions                    # list saved sessions
    python mydbg_app.py --session holiday_pricing   # start the apps, repeat it, stop, write reports
    python mydbg_app.py --session                   # choose from the list   (or: a,b  or: all)

Reports go to mydbg_traces/ in the folder you run from (or out_dir in mydbg_app.ini, --out-dir DIR, MYDBG_OUT_DIR).
Same as:  python mydbg.py record-apps ...   Keep this file next to mydbg.py.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if __name__ == "__main__":
    import mydbg
    if len(sys.argv) >= 2 and sys.argv[1] in ("-h", "--help", "help"):
        print(__doc__)
        sys.exit(0)
    mydbg._ctrl_c_on()
    args = mydbg._take_global_flags(sys.argv[1:])
    if args and args[0] == "make-script":
        mydbg._make_session_script(args[1:])
    elif args and args[0] == "init":
        mydbg._init_settings(args[1:])
    elif args and args[0] == "check":
        mydbg._record_apps(args[1:] + ["--check-only"])
    elif args and args[0] == "sessions":
        mydbg._print_sessions(mydbg._sessions_home(os.path.abspath(args[1] if len(args) > 1 else ".")))
    else:
        mydbg._record_apps(args)
