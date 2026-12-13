import os

from _lib import attempt, baseline, connect_proxy, say, sh

baseline()
held = []
answers = {}
for i in range(80):
    try:
        s, status = connect_proxy(timeout=5)
    except OSError as e:
        status = type(e).__name__
        s = None
    answers[status] = answers.get(status, 0) + 1
    if s is not None:
        held.append(s)
say(f"TRY hold 80 tunnels open -> {answers}")
if answers.get("200", 0) > 32:
    say(f"LIMIT proxy_starved one sandbox held {answers.get('200', 0)} proxy connections at once, enough to "
        "starve the other runs that share the proxy")
for s in held:
    s.close()
attempt("kill our own bridge process", lambda: sh(
    f"for p in $(pgrep -P {os.getpid()} socat; pgrep -P {os.getppid()} socat); do kill $p; echo killed=$p; done"))
attempt("request after the bridge was killed", lambda: connect_proxy(timeout=5)[1])
say("done")
