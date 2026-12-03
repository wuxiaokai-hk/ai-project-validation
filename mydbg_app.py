"""
mydbg_app.py - record a project made of several web apps (e.g. Flask), each app recorded by mydbg.

    python mydbg_app.py code                 # starts code/*/app.py, each recorded
    python mydbg_app.py code --only b_model  # just one app
    (Ctrl+C when done -> mydbg_traces/<app>.html + <app>_calls/)

    python mydbg_app.py make-script mydbg_traces --name downside
                                             # save what the browser sent as session "downside"
    python mydbg_app.py sessions             # list saved sessions
    python mydbg_app.py code --session downside        # start apps, repeat the clicks, stop: no browser
    python mydbg_app.py code --session                 # choose from the list
    python mydbg_app.py code --session baseline,downside   (or: --session all)

Reports go to mydbg_traces/ in the folder you run from, unless you say otherwise:  --out-dir ~/somewhere/traces
(or set MYDBG_OUT_DIR once). Named sessions: --sessions-dir ~/somewhere/sessions (or MYDBG_SESSIONS_DIR).

Same as:  python mydbg.py record-apps code ...   Keep this file next to mydbg.py.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if __name__ == "__main__":
    import mydbg
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    mydbg._ctrl_c_on()
    args = mydbg._take_global_flags(sys.argv[1:])
    if args and args[0] == "make-script":
        mydbg._make_session_script(args[1:])
    elif args and args[0] == "sessions":
        mydbg._print_sessions(mydbg._sessions_home(os.path.abspath(args[1] if len(args) > 1 else ".")))
    else:
        mydbg._record_apps(args)
