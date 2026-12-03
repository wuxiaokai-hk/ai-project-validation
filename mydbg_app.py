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
    if sys.argv[1] == "make-script":
        mydbg._make_session_script(sys.argv[2:])
    elif sys.argv[1] == "sessions":
        mydbg._print_sessions(mydbg._sessions_home(os.path.abspath(sys.argv[2] if len(sys.argv) > 2 else ".")))
    else:
        mydbg._record_apps(sys.argv[1:])
