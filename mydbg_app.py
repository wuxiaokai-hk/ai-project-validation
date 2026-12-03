"""
mydbg_app.py - record a project made of several web apps (e.g. Flask), each app recorded by mydbg.

    python mydbg_app.py code                 # starts code/*/app.py, each recorded
    python mydbg_app.py code --only b_model  # just one app
    (Ctrl+C when done -> mydbg_traces/<app>.html + <app>_calls/)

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
    mydbg._record_apps(sys.argv[1:])
