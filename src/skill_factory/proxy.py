from __future__ import annotations

import collections
import functools
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import tempfile
import threading
import time
from pathlib import Path

from . import certs, sandbox
from .fsutil import write_private
from .policy import ENDPOINTS, MAX_BODY, check_head, check_request, forward_headers, request_meta

TARGET = ("api.anthropic.com", 443)
MAX_HEADER = 8192
MAX_HEADERS = 100
MAX_DENIALS = 200
MAX_CHUNKS = 4096
CHUNK_SIZE = re.compile(rb"[0-9a-fA-F]{1,16}")
HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "te", "trailer", "upgrade",
       "content-length", "host", "proxy-authorization", "proxy-authenticate"}
FAR_FUTURE_MS = 4_102_444_800_000
KEEP_FIELDS = ("scopes", "subscriptionType", "rateLimitTier")


PIECE = 65536


class HeadTooLarge(Exception):
    pass


class BodyTooLarge(Exception):
    pass


class SessionBodyLimit(Exception):
    pass


class Unread(Exception):
    pass


class Deadline:
    def __init__(self, sock, idle, limit, armed=False):
        self.sock, self.idle, self.limit = sock, idle, limit
        self.end = time.monotonic() + limit if armed else None

    def arm(self):
        if self.end is None:
            self.end = time.monotonic() + self.limit

    def wait(self):
        left = self.idle if self.end is None else min(self.idle, self.end - time.monotonic())
        if left <= 0:
            raise TimeoutError("request deadline passed")
        self.sock.settimeout(left)


class Reader:
    def __init__(self, recv, deadline=None):
        self._recv, self._deadline = recv, deadline
        self._buf, self._pos, self.seen = b"", 0, 0

    def check(self):
        if self._deadline is not None:
            self._deadline.wait()

    def _more(self):
        self.check()
        chunk = self._recv(PIECE)
        if not chunk:
            return False
        if self._deadline is not None:
            self._deadline.arm()
        self.seen += len(chunk)
        self._buf, self._pos = self._buf[self._pos:] + chunk, 0
        return True

    def line(self, limit):
        while True:
            i = self._buf.find(b"\n", self._pos, self._pos + limit)
            if i >= 0:
                end = i + 1
                break
            if len(self._buf) - self._pos >= limit:
                end = self._pos + limit
                break
            if not self._more():
                end = len(self._buf)
                break
        out, self._pos = self._buf[self._pos:end], end
        return out

    def piece(self, n):
        if self._pos >= len(self._buf) and not self._more():
            return b""
        end = min(len(self._buf), self._pos + n)
        out, self._pos = self._buf[self._pos:end], end
        return out

    def discard(self, n, sock, seconds):
        n -= len(self._buf) - self._pos
        self._buf, self._pos = b"", 0
        end = time.monotonic() + seconds
        try:
            while n > 0:
                left = end - time.monotonic()
                if left <= 0:
                    return
                sock.settimeout(left)
                chunk = self._recv(min(n, PIECE))
                if not chunk:
                    return
                n -= len(chunk)
        except OSError:
            return


def parse_connect(head: bytes):
    line = head.split(b"\r\n", 1)[0].decode("latin-1")
    parts = line.split()
    if len(parts) != 3 or parts[0] != "CONNECT" or ":" not in parts[1]:
        return None
    host, _, port = parts[1].rpartition(":")
    return (host.lower().rstrip("."), int(port)) if port.isdigit() else None


def read_real_credentials():
    try:
        d = json.loads(sandbox.credentials_path().read_text())["claudeAiOauth"]
        return d["accessToken"], d.get("expiresAt"), {k: d[k] for k in KEEP_FIELDS if k in d}
    except (OSError, ValueError, KeyError, TypeError):
        return None, None, {}


class Session:
    def __init__(self, directory: Path, sid: str, shape: dict, models=(), connections=16):
        self.id = sid
        self.models = frozenset(models or ())
        self.forwarded = 0
        self.pinned = None
        self.api_denied = 0
        self.buffered = 0
        self.slots = threading.BoundedSemaphore(connections)
        self.lock = threading.Lock()
        self.path = str(directory / f"s-{sid}.sock")
        self.fake_token = f"sk-ant-oat01-SFFAKE-{secrets.token_hex(16)}"
        self.fake_refresh = f"sk-ant-ort01-SFFAKE-{secrets.token_hex(16)}"
        self.denials = collections.deque(maxlen=MAX_DENIALS)
        self.requests = collections.deque(maxlen=MAX_DENIALS)
        self.denied_total = 0
        self.token_expired = False
        self.srv = None
        cred_dir = directory / f"c-{sid}"
        cred_dir.mkdir(mode=0o700)
        body = {"claudeAiOauth": {"accessToken": self.fake_token, "refreshToken": self.fake_refresh,
                                  "expiresAt": FAR_FUTURE_MS, **shape}}
        self.cred_path = str(write_private(cred_dir / ".credentials.json", json.dumps(body)))

    def deny(self, reason, method="", path="", target="", api=False):
        with self.lock:
            self.denied_total += 1
            self.api_denied += api
            self.denials.append({"epoch": time.time(), "reason": reason, "method": method, "path": path,
                                 "target": target})


class PolicyProxy:
    def __init__(self, upstream=None, credentials=None, endpoints=ENDPOINTS, max_connections=128,
                 idle_timeout=120.0, upstream_timeout=300.0, max_requests=500, session_connections=16,
                 request_timeout=60.0, max_denials=500, session_body=4 * MAX_BODY, linger=2.0):
        self.max_requests = max_requests
        self.linger = linger
        self.max_denials = max_denials
        self.session_body = session_body
        self.request_timeout = request_timeout
        self.session_connections = session_connections
        self._upstream = upstream or self._default_upstream
        self._credentials = credentials or read_real_credentials
        self.endpoints = endpoints
        self.idle_timeout = idle_timeout
        self.upstream_timeout = upstream_timeout
        self._slots = threading.BoundedSemaphore(max_connections)
        self._sessions = []
        self._lock = threading.Lock()
        self._dir = Path(tempfile.mkdtemp(prefix="sfproxy-"))
        os.chmod(self._dir, 0o700)
        self.ca_path = None
        self._ctx = None

    def start(self):
        paths = certs.generate(self._dir)
        self.ca_path = str(paths["ca"])
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(paths["leaf_cert"], paths["leaf_key"])
        ctx.set_alpn_protocols(["http/1.1"])
        self._ctx = ctx
        return self

    def _default_upstream(self):
        return http.client.HTTPSConnection(TARGET[0], TARGET[1], timeout=self.upstream_timeout,
                                           context=ssl.create_default_context())

    def open_session(self, models=()) -> Session:
        _, _, shape = self._credentials()
        s = Session(self._dir, secrets.token_hex(6), shape, models, self.session_connections)
        s.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.srv.bind(s.path)
        os.chmod(s.path, 0o600)
        s.srv.listen(16)
        with self._lock:
            self._sessions.append(s)
        threading.Thread(target=self._accept, args=(s,), daemon=True).start()
        return s

    def close_session(self, s: Session):
        if s.srv is not None:
            try:
                s.srv.close()
            except OSError:
                pass
            s.srv = None
        Path(s.path).unlink(missing_ok=True)
        shutil.rmtree(Path(s.cred_path).parent, ignore_errors=True)

    def stop(self):
        with self._lock:
            sessions, self._sessions = self._sessions, []
        for s in sessions:
            self.close_session(s)
        shutil.rmtree(self._dir, ignore_errors=True)

    def _accept(self, s):
        while True:
            try:
                conn, _ = s.srv.accept()
            except (OSError, AttributeError):
                return
            if s.api_denied >= self.max_denials:
                self._busy(conn, s, f"this run was refused too many times ({self.max_denials}), "
                                    "so it gets no more connections")
                continue
            if not s.slots.acquire(blocking=False):
                self._busy(conn, s, "too many concurrent connections from this run")
                continue
            if not self._slots.acquire(blocking=False):
                s.slots.release()
                self._busy(conn, s, "too many concurrent connections")
                continue
            try:
                threading.Thread(target=self._handle, args=(conn, s), daemon=True).start()
            except RuntimeError:
                self._slots.release()
                s.slots.release()
                self._busy(conn, s, "no handler thread could be started")

    @staticmethod
    def _busy(conn, s, reason):
        s.deny(reason)
        try:
            conn.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n\r\n")
        except OSError:
            pass
        finally:
            conn.close()

    def _handle(self, conn, s):
        try:
            deadline = Deadline(conn, self.idle_timeout, self.request_timeout, armed=True)
            buf = b""
            while b"\r\n\r\n" not in buf:
                if len(buf) >= MAX_HEADER:
                    s.deny("CONNECT header too large or unterminated")
                    conn.sendall(b"HTTP/1.1 431 Request Header Fields Too Large\r\nConnection: close\r\n\r\n")
                    return
                try:
                    deadline.wait()
                    chunk = conn.recv(4096)
                except TimeoutError:
                    if buf:
                        s.deny(f"CONNECT not received within {self.request_timeout:g} s")
                    return
                if not chunk:
                    return
                buf += chunk
            head = buf.partition(b"\r\n\r\n")[0]
            target = parse_connect(head)
            if target is None:
                s.deny("non-CONNECT request to the proxy", path=head[:80].decode("latin-1"))
                conn.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n")
                return
            if target != TARGET:
                s.deny(f"CONNECT target not allowed: {target[0]}:{target[1]}", "CONNECT",
                       target=f"{target[0]}:{target[1]}")
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                return
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            deadline.wait()
            tls = self._ctx.wrap_socket(conn, server_side=True)
            try:
                self._serve_tls(tls, s)
            finally:
                try:
                    tls.close()
                except OSError:
                    pass
        except (OSError, ssl.SSLError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
            self._slots.release()
            s.slots.release()

    @staticmethod
    def _read_head(r):
        lines, total = [], 0
        while True:
            line = r.line(MAX_HEADER + 1)
            if not line:
                return None
            total += len(line)
            if total > MAX_HEADER or len(lines) > MAX_HEADERS:
                raise HeadTooLarge()
            if line in (b"\r\n", b"\n"):
                return lines
            lines.append(line)

    @staticmethod
    def _declared(headers):
        if "chunked" in headers.get("transfer-encoding", "").lower():
            return None
        raw = headers.get("content-length")
        if raw is None:
            return 0
        if not (raw.isascii() and raw.isdigit() and len(raw) <= 20):
            raise ValueError("content-length is not a plain number")
        n = int(raw)
        if n > MAX_BODY:
            raise BodyTooLarge()
        return n

    @staticmethod
    def _read_body(r, headers, reserve=None):
        out = bytearray()

        def take(n):
            if len(out) + n > MAX_BODY:
                raise BodyTooLarge()
            while n:
                piece = r.piece(min(n, PIECE))
                if not piece:
                    raise ValueError("body ended before its declared length")
                if reserve is not None:
                    reserve(len(piece))
                out.extend(piece)
                n -= len(piece)

        if "chunked" in headers.get("transfer-encoding", "").lower():
            for _ in range(MAX_CHUNKS + 1):
                r.check()
                line = r.line(64)
                size = line[:-2].split(b";")[0] if line.endswith(b"\r\n") else b""
                if not CHUNK_SIZE.fullmatch(size):
                    raise ValueError("malformed chunk size")
                size = int(size, 16)
                if size == 0:
                    seen = 0
                    for _ in range(MAX_HEADERS + 1):
                        line = r.line(MAX_HEADER + 1)
                        seen += len(line)
                        if line == b"\r\n":
                            return bytes(out)
                        if not line or seen > MAX_HEADER:
                            break
                    raise ValueError("trailer too large or unfinished")
                take(size)
                if r.line(2) != b"\r\n":
                    raise ValueError("chunk not followed by CRLF")
            raise ValueError("too many chunks")
        take(PolicyProxy._declared(headers))
        return bytes(out)

    def _serve_tls(self, tls, s):
        held = [0]

        def reserve(n):
            with s.lock:
                if s.buffered + n > self.session_body:
                    raise SessionBodyLimit()
                s.buffered += n
            held[0] += n

        try:
            self._serve(tls, s, reserve)
        finally:
            with s.lock:
                s.buffered -= held[0]

    def _early(self, method, path, headers, pairs, s):
        if "x-api-key" in headers:
            return "client-supplied x-api-key is not allowed"
        headers_ok, headers_reason, _ = forward_headers(pairs)
        if not headers_ok:
            return headers_reason
        if headers.get("authorization") != f"Bearer {s.fake_token}":
            return "foreign credential: the request does not carry this run's token"
        return check_head(method, path, headers, self.endpoints)[1]

    def _unsent(self, headers):
        if headers.get("expect", "").lower() == "100-continue":
            return 0
        try:
            n = self._declared(headers)
        except (ValueError, BodyTooLarge):
            return 0
        return MAX_BODY if n is None else n

    def _send(self, tls, data, left):
        view = memoryview(data)
        while view:
            if left[0] <= 0:
                raise Unread()
            tls.settimeout(min(self.idle_timeout, left[0]))
            t0 = time.monotonic()
            try:
                n = tls.send(view)
            except TimeoutError:
                raise Unread() from None
            finally:
                left[0] -= time.monotonic() - t0
            view = view[n:]

    def _serve(self, tls, s, reserve):
        r = Reader(tls.recv, Deadline(tls, self.idle_timeout, self.request_timeout))
        method = path = ""
        deny = functools.partial(s.deny, api=True)
        try:
            lines = self._read_head(r)
            if not lines:
                return
            try:
                method, path, _ = lines[0].decode("latin-1").split()
            except ValueError:
                deny("malformed request line")
                self._reply(tls, 400, "malformed request line")
                return
            pairs = [tuple(x.strip() for x in ln.decode("latin-1").split(":", 1)) for ln in lines[1:] if b":" in ln]
            headers = {k.lower(): v for k, v in pairs}
            early = self._early(method, path, headers, pairs, s)
            if early:
                tls.settimeout(self.idle_timeout)
                deny(early, method, path, "api.anthropic.com:443")
                self._reply(tls, 403, early)
                r.discard(self._unsent(headers), tls, self.linger)
                return
            self._declared(headers)
            if headers.get("expect", "").lower() == "100-continue":
                tls.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
            body = self._read_body(r, headers, reserve)
        except SessionBodyLimit:
            tls.settimeout(self.idle_timeout)
            reason = "too much unfinished request data for this run"
            deny(reason, method, path)
            self._reply(tls, 429, reason)
            r.discard(MAX_BODY, tls, self.linger)
            return
        except HeadTooLarge:
            deny("request header too large")
            self._reply(tls, 431, "request header too large")
            return
        except BodyTooLarge:
            deny("request body too large", method, path)
            self._reply(tls, 413, "request body too large")
            return
        except TimeoutError:
            if r.seen:
                tls.settimeout(self.idle_timeout)
                reason = f"request not received within {self.request_timeout:g} s"
                deny(reason, method, path)
                self._reply(tls, 408, reason)
            return
        except ValueError:
            deny("malformed request body", method, path)
            self._reply(tls, 400, "malformed request body")
            return
        tls.settimeout(self.idle_timeout)

        def refuse(reason, status=403):
            deny(reason, method, path, "api.anthropic.com:443")
            self._reply(tls, status, reason)

        fwd = forward_headers(pairs)[2]
        ok, reason = check_request(method, path, headers, body, self.endpoints, models=s.models)
        if not ok:
            return refuse(reason)
        token, expires, _ = self._credentials()
        if not token:
            return refuse("no real credentials available on the host", 401)
        if expires and expires / 1000 <= time.time():
            s.token_expired = True
            return refuse("real access token expired; refresh the login with a normal claude session", 401)
        meta = request_meta(body)
        model = meta["model"]
        with s.lock:
            pinned = s.pinned
            other = pinned not in (None, model)
            over = not other and s.forwarded >= self.max_requests
            if not other and not over:
                s.forwarded += 1
                s.pinned = model
        if other:
            return refuse(f"model differs from the one this run first used under its alias ({pinned})")
        if over:
            return refuse(f"request limit for this run reached ({self.max_requests})", 429)
        out_headers = dict(fwd)
        out_headers["Authorization"] = f"Bearer {token}"
        out_headers["Host"] = TARGET[0]
        out_headers["Content-Length"] = str(len(body))
        seen = {"method": method, "path": path, **meta, "header_names": sorted(fwd)}
        up = self._upstream()
        try:
            up.request(method, path, body=body, headers=out_headers)
            resp = up.getresponse()
        except (OSError, http.client.HTTPException):
            s.requests.append({**seen, "status": 502, "epoch": time.time()})
            self._reply(tls, 502, "upstream failure")
            return
        try:
            s.requests.append({**seen, "status": resp.status, "epoch": time.time()})
            head = [f"HTTP/1.1 {resp.status} {resp.reason}"]
            head += [f"{k}: {v}" for k, v in resp.getheaders() if k.lower() not in HOP]
            bodyless = method == "HEAD" or resp.status in (204, 304) or resp.status < 200
            head += ["Content-Length: 0" if bodyless else "Transfer-Encoding: chunked", "Connection: close"]
            left = [self.request_timeout]
            self._send(tls, ("\r\n".join(head) + "\r\n\r\n").encode("latin-1"), left)
            if not bodyless:
                while True:
                    chunk = resp.read1(65536)
                    if not chunk:
                        break
                    self._send(tls, f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n", left)
                self._send(tls, b"0\r\n\r\n", left)
        except Unread:
            deny(f"response not read within {self.request_timeout:g} s", method, path, "api.anthropic.com:443")
        finally:
            try:
                up.close()
            except OSError:
                pass

    @staticmethod
    def _reply(tls, status, reason):
        body = json.dumps({"type": "error", "error": {"type": "permission_error",
                                                       "message": f"skillfactory proxy denied: {reason}"}}).encode()
        head = (f"HTTP/1.1 {status} Denied\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n").encode()
        try:
            tls.sendall(head + body)
        except OSError:
            pass
