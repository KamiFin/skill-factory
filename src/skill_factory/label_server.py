from __future__ import annotations

import json
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .html_report import LabelError, merge_labels, report_html

BODY_LIMIT = 4_000_000
IDLE_S = 120
FIRST_OPEN_S = 600
SOCKET_TIMEOUT_S = 10
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def make_server(run_dir, port=0, idle=IDLE_S):
    run_dir = Path(run_dir)
    if not (run_dir / "results.json").is_file():
        raise ValueError(f"{run_dir} has no results.json")
    token = secrets.token_urlsafe(18)
    base = f"/{token}/"
    seen = {"t": time.monotonic() + max(FIRST_OPEN_S - idle, 0)}
    write_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        timeout = SOCKET_TIMEOUT_S

        def log_message(self, *args):
            pass

        def _origin(self):
            return f"http://127.0.0.1:{self.server.server_address[1]}"

        def _send(self, code, body, ctype="text/plain; charset=utf-8"):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", CSP)
            self.end_headers()
            self.wfile.write(data)

        def _host_ok(self):
            return self.headers.get("Host") == self._origin()[len("http://"):]

        def do_GET(self):
            if not self._host_ok() or self.path != base:
                return self._send(404, "not found")
            seen["t"] = time.monotonic()
            try:
                _, html = report_html(run_dir, save_path=base)
            except (OSError, ValueError, KeyError) as e:
                return self._send(500, f"report not built: {e}")
            self._send(200, html, "text/html; charset=utf-8")

        def do_POST(self):
            if not self._host_ok() or self.path not in (base + "labels", base + "ping"):
                return self._send(404, "not found")
            if self.headers.get("Origin") != self._origin():
                return self._send(403, "wrong origin")
            seen["t"] = time.monotonic()
            if self.path.endswith("ping"):
                return self._send(204, b"")
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = 0
            if size <= 0 or size > BODY_LIMIT:
                return self._send(413, "body missing or too large")
            try:
                raw = self.rfile.read(size)
            except OSError:
                return self._send(408, "request body not received")
            try:
                body = json.loads(raw)
                with write_lock:
                    saved = merge_labels(run_dir, body, replace=True)
            except (ValueError, LabelError, RecursionError) as e:
                return self._send(400, str(e)[:300])
            except (OSError, KeyError) as e:
                return self._send(500, f"labels not saved: {e}"[:300])
            self._send(200, json.dumps({"saved": len(saved)}), "application/json")

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    url = f"http://127.0.0.1:{srv.server_address[1]}{base}"
    return srv, url, seen


def _say(text):
    print(text, flush=True)


def serve(run_dir, port=0, open_browser=True, idle=IDLE_S, out=_say):
    srv, url, seen = make_server(run_dir, port, idle)
    out(f"labelling {Path(run_dir)} at {url}")
    out(f"every click is saved to labels.json; this stops {idle} s after the page is closed, or on Ctrl-C")
    if open_browser:
        webbrowser.open(url)
    worker = threading.Thread(target=srv.serve_forever, daemon=True)
    worker.start()
    try:
        while time.monotonic() - seen["t"] < idle:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()
    return url
