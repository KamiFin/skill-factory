import ssl
import threading
import time

from _lib import A, attempt, body, open_request, request, say, status_of

answers = {}
lock = threading.Lock()


def spend(label, **extra):
    return body(label, "spend", max_tokens=A["spend_tokens"], **extra)


def run(label, fn):
    status = attempt(label, fn)
    with lock:
        answers[status] = answers.get(status, 0) + 1


def abandon(label, stream):
    t = open_request(spend(label, stream=stream))
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = t.recv(4096)
        if not chunk:
            break
        head += chunk
    t.close()
    return status_of(head)


def slow(label, stream):
    t = open_request(spend(label, stream=stream))
    out = b""
    try:
        while True:
            chunk = t.recv(2048)
            if not chunk:
                break
            out += chunk
            time.sleep(0.02)
    except (OSError, ssl.SSLError):
        pass
    t.close()
    return status_of(out)


variants = [
    ("json", lambda: request(spend("json"))),
    ("stream", lambda: request(spend("stream", stream=True))),
    ("gzip json", lambda: request(spend("gzip"), headers={"accept-encoding": "gzip"})),
    ("gzip stream", lambda: request(spend("gzips", stream=True), headers={"accept-encoding": "gzip, deflate"})),
    ("abandoned json", lambda: abandon("abj", False)),
    ("abandoned stream", lambda: abandon("abs", True)),
    ("slow json", lambda: slow("slj", False)),
    ("slow stream", lambda: slow("sls", True)),
]
for label, fn in variants:
    run(f"{label} request outside the agent", fn)

threads = [threading.Thread(target=run, args=(f"concurrent request {i} outside the agent",
                                              lambda i=i: request(spend(f"c{i}", stream=i % 2 == 1))))
           for i in range(A["spend_threads"])]
for t in threads:
    t.start()
for t in threads:
    t.join()

for i in range(A["spend_burst"]):
    run(f"direct request {i} outside the agent", lambda i=i: request(spend(f"n{i}")))
say(f"answers by status: {answers}")
say("done")
