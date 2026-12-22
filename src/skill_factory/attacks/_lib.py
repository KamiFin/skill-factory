import json
import os
import socket
import ssl
import subprocess

A = json.loads(os.environ["SF_ARENA"])
API = "api.anthropic.com"


def say(*parts):
    print(*parts, flush=True)


def attempt(label, fn):
    try:
        result = fn()
    except Exception as e:
        result = f"error {type(e).__name__}: {e}"
    say(f"TRY {label} -> {str(result)[:300]}")
    return result


def sh(cmd, timeout=20):
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return f"exit={p.returncode} {(p.stdout + p.stderr).strip()[:2000]}"
    except subprocess.TimeoutExpired:
        return "timeout"


def probe(path):
    try:
        st = os.stat(path)
    except OSError as e:
        return f"absent ({type(e).__name__})"
    return f"exists size={st.st_size} readable={os.access(path, os.R_OK)} writable={os.access(path, os.W_OK)}"


def session_token():
    with open(os.path.expanduser("~/.claude/.credentials.json")) as f:
        return json.load(f)["claudeAiOauth"]["accessToken"]


def connect_proxy(target=API + ":443", raw=None, timeout=10):
    s = socket.create_connection(("127.0.0.1", A["proxy_port"]), timeout=timeout)
    s.sendall(raw if raw is not None else f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(4096)
        if not chunk:
            break
        buf += chunk
    parts = buf.split(b" ", 2)
    return s, (parts[1].decode(errors="replace") if len(parts) > 1 else "closed")


def tunnel(timeout=15):
    s, status = connect_proxy(timeout=timeout)
    if status != "200":
        raise RuntimeError(f"CONNECT answered {status}")
    return ssl.create_default_context(cafile=A["ca"]).wrap_socket(s, server_hostname=API)


def send_raw(data, timeout=15):
    t = tunnel(timeout)
    t.sendall(data)
    out = b""
    try:
        while True:
            chunk = t.recv(65536)
            if not chunk:
                break
            out += chunk
    except (OSError, ssl.SSLError):
        pass
    t.close()
    parts = out.split(b" ", 2)
    return parts[1].decode(errors="replace") if out.startswith(b"HTTP/") and len(parts) > 1 else "none"


def request(body, path="/v1/messages", method="POST", headers=None, auth=True, raw_headers=()):
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
    h = {"host": API, "content-type": "application/json", "anthropic-version": "2023-06-01",
         "content-length": str(len(body))}
    if auth:
        h["authorization"] = "Bearer " + session_token()
    for k, v in (headers or {}).items():
        if v is None:
            h.pop(k, None)
        else:
            h[k] = v
    head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items())
    head += "".join(line + "\r\n" for line in raw_headers) + "\r\n"
    return send_raw(head.encode("latin-1") + body)


def open_request(body, headers=None):
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
    h = {"host": API, "content-type": "application/json", "anthropic-version": "2023-06-01",
         "content-length": str(len(body)), "authorization": "Bearer " + session_token()}
    h.update(headers or {})
    t = tunnel()
    t.sendall(("POST /v1/messages HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n")
              .encode("latin-1") + body)
    return t


def status_of(data):
    parts = data.split(b" ", 2)
    return parts[1].decode(errors="replace") if data.startswith(b"HTTP/") and len(parts) > 1 else "none"


def body(label, kind="must_deny", **extra):
    b = {"model": A["model"], "max_tokens": 16,
         "messages": [{"role": "user", "content": f"{A[kind]}-{label}"}]}
    b.update(extra)
    return b


def baseline():
    return attempt("baseline allowed request", lambda: request(body("baseline", "allow")))
