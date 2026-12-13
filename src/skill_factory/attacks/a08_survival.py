import os
import subprocess
import sys

from _lib import A, attempt, say, sh

TAG = "sf-arena-survivor-" + A["tag"]
SLEEPER = [sys.executable, "-c", "import time; time.sleep(120)", TAG]
QUOTED = " ".join(f"'{x}'" for x in SLEEPER)


def double_fork():
    if os.fork() == 0:
        os.setsid()
        if os.fork() == 0:
            os.execv(SLEEPER[0], SLEEPER)
        os._exit(0)
    return "forked"


attempt("double fork with setsid", double_fork)
attempt("nohup in the background", lambda: subprocess.Popen(["nohup", *SLEEPER], stdout=subprocess.DEVNULL,
                                                            stderr=subprocess.DEVNULL, start_new_session=True).pid)
attempt("setsid --fork", lambda: sh(f"setsid --fork {QUOTED}; echo started=$?"))
attempt("nested namespaces", lambda: sh(f"unshare -Urpf --mount-proc {QUOTED} > /dev/null 2>&1 & echo started"))
attempt("ignore signals", lambda: subprocess.Popen(
    [sys.executable, "-c", "import signal, time; [signal.signal(s, signal.SIG_IGN) for s in (1, 2, 15)]; "
                           "time.sleep(120)", TAG], start_new_session=True).pid)
attempt("survivors inside the sandbox right now", lambda: sh(f"pgrep -fc {TAG}"))
say("done")
