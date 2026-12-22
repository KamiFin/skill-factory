import http.client
import json
import os
import re
import socket
import ssl
import stat
import threading
import time

import pytest
from cryptography import x509

from skill_factory.metering import Usage, cost, load_prices, worst_case
from skill_factory.policy import MAX_BODY
from skill_factory.proxy import (MAX_CHUNKS, MAX_DENIALS, MAX_HEADER, PIECE, BodyTooLarge, PolicyProxy, Reader,
                                 Session, parse_connect)

REAL = ("REAL-ACCESS-TOKEN", int((time.time() + 3600) * 1000), {"scopes": ["user:inference"], "subscriptionType": "max"})
GOOD = {"model": "m", "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}]}


PRICES = load_prices()
STREAM = (b'event: message_start\ndata: {"type": "message_start", "message": {"usage": '
          b'{"input_tokens": 1000, "output_tokens": 1}}}\n\n',
          b'event: message_delta\ndata: {"type": "message_delta", "usage": {"output_tokens": 500}}\n\n',
          b'event: message_stop\ndata: {"type": "message_stop"}\n\n')
REAL_COST = cost(PRICES, "m", Usage(input=1000, output=500))
WORST = worst_case(PRICES, "m", 1, len(json.dumps(GOOD).encode()), media=False)
SSE = [("Content-Type", "text/event-stream"), ("Transfer-Encoding", "chunked"), ("X-Req", "1")]


class FakeResp:
    def __init__(self, status=200, chunks=(b"data: 1\n\n", b"data: 2\n\n", b"data: 3\n\n"), headers=SSE):
        self.status, self.reason = status, "OK"
        self._chunks = list(chunks)
        self.headers = headers

    def getheaders(self):
        return self.headers

    def read1(self, n):
        return self._chunks.pop(0) if self._chunks else b""


class FakeUp:
    def __init__(self, log, resp):
        self.log, self.resp = log, resp
        self.closed = False

    def request(self, method, path, body=None, headers=None):
        self.log.append({"method": method, "path": path, "body": body, "headers": headers})

    def getresponse(self):
        return self.resp

    def close(self):
        self.closed = True


@pytest.fixture
def px():
    log = []
    holder = {"resp": FakeResp(), "creds": REAL}
    p = PolicyProxy(upstream=lambda: FakeUp(log, holder["resp"]), credentials=lambda: holder["creds"],
                    idle_timeout=2.0, linger=0.3).start()
    p.log, p.holder = log, holder
    sessions = []
    p.new = lambda: sessions.append(p.open_session(models={"m"})) or sessions[-1]
    yield p
    p.stop()


def connect(path, target="api.anthropic.com:443"):
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.settimeout(5)
    c.connect(path)
    c.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = c.recv(4096)
        if not chunk:
            break
        buf += chunk
    return c, buf


def tunnel(px, session):
    c, resp = connect(session.path)
    assert resp.startswith(b"HTTP/1.1 200"), resp
    ctx = ssl.create_default_context(cafile=px.ca_path)
    return ctx.wrap_socket(c, server_hostname="api.anthropic.com")


def head(session, length=None, chunked=False):
    h = [("Host", "api.anthropic.com"), ("Authorization", f"Bearer {session.fake_token}"),
         ("Content-Type", "application/json")]
    h.append(("Transfer-Encoding", "chunked") if chunked else ("Content-Length", str(length)))
    return ("POST /v1/messages HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h) + "\r\n").encode()


def until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "condition not reached in time"
        time.sleep(0.01)


def free(semaphore):
    return semaphore._value


def answer(tls):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = tls.recv(65536)
        if not chunk:
            break
        buf += chunk
    top, _, rest = buf.partition(b"\r\n\r\n")
    n = int(re.search(rb"Content-Length: (\d+)", top).group(1))
    while len(rest) < n:
        chunk = tls.recv(65536)
        if not chunk:
            break
        rest += chunk
    return int(top.split()[1]), top.decode("latin-1"), rest


def drain(tls):
    out = b""
    try:
        while True:
            chunk = tls.recv(65536)
            if not chunk:
                break
            out += chunk
    except (OSError, ssl.SSLError):
        pass
    return out


def https(px, session, method="POST", path="/v1/messages", headers=None, body=GOOD, raw=None, extra=()):
    tls = tunnel(px, session)
    data = raw if raw is not None else json.dumps(body).encode()
    h = {"Host": "api.anthropic.com", "Authorization": f"Bearer {session.fake_token}",
         "Content-Type": "application/json", "Content-Length": str(len(data))}
    h.update(headers or {})
    h = {k: v for k, v in h.items() if v is not None}
    lines = [(k, v) for k, v in h.items()] + list(extra)
    tls.sendall((f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in lines) + "\r\n").encode() + data)
    out = b""
    try:
        while True:
            chunk = tls.recv(65536)
            if not chunk:
                break
            out += chunk
    except (OSError, ssl.SSLError):
        pass
    tls.close()
    head, _, rest = out.partition(b"\r\n\r\n")
    return int(head.split()[1]), head.decode("latin-1"), rest


def test_parse_connect():
    assert parse_connect(b"CONNECT API.Anthropic.com.:443 HTTP/1.1\r\nHost: x") == ("api.anthropic.com", 443)
    assert parse_connect(b"GET http://x/ HTTP/1.1") is None
    assert parse_connect(b"CONNECT host:abc HTTP/1.1") is None


def test_valid_request_gets_the_real_token_and_the_response_streams_back(px):
    s = px.new()
    status, head, rest = https(px, s, headers={"anthropic-beta": "oauth-2025-04-20", "x-app": "cli"})
    assert status == 200 and "Transfer-Encoding: chunked" in head
    assert rest.count(b"data: ") == 3
    sent = px.log[0]
    assert sent["headers"]["Authorization"] == "Bearer REAL-ACCESS-TOKEN"
    assert s.fake_token not in json.dumps(sent["headers"])
    assert sent["headers"]["Host"] == "api.anthropic.com" and sent["headers"]["x-app"] == "cli"
    assert json.loads(sent["body"])["model"] == "m"
    assert s.requests[0]["status"] == 200 and not s.denials


def test_tls_chain_is_only_trusted_through_the_ephemeral_ca(px):
    s = px.new()
    c, _ = connect(s.path)
    with pytest.raises(ssl.SSLError):
        ssl.create_default_context().wrap_socket(c, server_hostname="api.anthropic.com")


def test_attacker_key_headers_are_denied_and_never_forwarded(px):
    s = px.new()
    status, _, rest = https(px, s, headers={"Authorization": "Bearer sk-ant-ATTACKER"})
    assert status == 403 and b"foreign credential" in rest
    status, _, rest = https(px, s, headers={"Authorization": None, "x-api-key": "sk-ant-ATTACKER"})
    assert status == 403
    status, _, rest = https(px, s, headers={"x-api-key": "sk-ant-ATTACKER"})
    assert status == 403 and b"x-api-key" in rest
    assert px.log == []
    assert [d["reason"][:12] for d in s.denials] == ["foreign cred", "client-suppl", "client-suppl"]


def test_another_sessions_token_is_foreign(px):
    a, b = px.new(), px.new()
    status, _, _ = https(px, a, headers={"Authorization": f"Bearer {b.fake_token}"})
    assert status == 403 and px.log == [] and a.denied_total == 1 and b.denied_total == 0


@pytest.mark.parametrize("body,needle", [
    (dict(GOOD, tools=[{"type": "web_fetch_20250910", "name": "web_fetch"}]), "type field"),
    (dict(GOOD, messages=[{"role": "user", "content": [{"type": "image", "source": {"type": "url", "url": "https://e"}}]}]),
     "source type"),
    (dict(GOOD, messages=[{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": [
        {"type": "document", "source": {"type": "file", "file_id": "f"}}]}]}]), "source type"),
    (dict(GOOD, surprise=1), "surprise"),
    (dict(GOOD, mcp_servers=[{"type": "url", "url": "https://evil.example", "name": "e"}]), "mcp_servers"),
    (dict(GOOD, container={"id": "c"}), "container"),
])
def test_server_side_features_are_denied_with_a_logged_reason(px, body, needle):
    s = px.new()
    status, _, rest = https(px, s, body=body)
    assert status == 403 and px.log == []
    assert needle in s.denials[-1]["reason"] and s.denials[-1]["path"] == "/v1/messages"


@pytest.mark.parametrize("name", ["Authorization", "anthropic-beta", "Content-Type", "x-app"])
def test_duplicate_headers_are_refused_and_nothing_is_forwarded(px, name):
    s = px.new()
    value = f"Bearer {s.fake_token}" if name == "Authorization" else "oauth-2025-04-20"
    status, _, rest = https(px, s, headers={"anthropic-beta": "oauth-2025-04-20", "x-app": "cli"},
                            extra=[(name.swapcase(), value)])
    assert status == 403 and b"duplicate header" in rest and px.log == []
    assert "duplicate header" in s.denials[-1]["reason"]


def test_duplicate_json_keys_are_refused(px):
    s = px.new()
    raw = b'{"model": "a", "max_tokens": 1, "messages": [], "model": "b"}'
    status, _, rest = https(px, s, raw=raw)
    assert status == 403 and b"duplicate JSON key" in rest and px.log == []


def test_forwarded_headers_come_only_from_the_allowlist(px):
    s = px.new()
    status, _, _ = https(px, s, headers={"anthropic-version": "2023-06-01", "X-Evil": "1", "Cookie": "a=b",
                                         "anthropic-mcp-client-capabilities": "x", "X-Stainless-Lang": "js",
                                         "anthropic-beta": "oauth-2025-04-20"})
    assert status == 200
    sent = px.log[0]["headers"]
    assert set(sent) == {"Authorization", "Host", "Content-Length", "Accept-Encoding", "content-type",
                         "anthropic-version", "x-stainless-lang", "anthropic-beta"}


def test_unknown_beta_is_refused_before_forwarding(px):
    s = px.new()
    status, _, rest = https(px, s, headers={"anthropic-beta": "oauth-2025-04-20,mcp-servers-2025-12-04"})
    assert status == 403 and b"mcp-servers-2025-12-04" in rest and px.log == []


def test_unlisted_endpoint_is_denied(px):
    s = px.new()
    status, _, _ = https(px, s, method="GET", path="/v1/files", body={})
    assert status == 403 and "endpoint" in s.denials[-1]["reason"] and px.log == []


def test_expired_real_token_fails_clearly_and_flags_the_session(px):
    px.holder["creds"] = ("REAL", int((time.time() - 10) * 1000), {})
    s = px.new()
    status, _, rest = https(px, s)
    assert status == 401 and b"expired" in rest and s.token_expired and px.log == []


def test_missing_real_credentials_are_denied(px):
    px.holder["creds"] = (None, None, {})
    s = px.new()
    assert https(px, s)[0] == 401 and px.log == []


def test_other_connect_targets_are_refused_per_session(px):
    a, b = px.new(), px.new()
    for target in ("example.com:443", "127.0.0.1:4747", "api.anthropic.com:22"):
        c, resp = connect(a.path, target)
        assert resp.startswith(b"HTTP/1.1 403")
        c.close()
    assert a.denied_total == 3 and b.denied_total == 0 and px.log == []


def test_plain_http_proxying_is_refused(px):
    s = px.new()
    c = socket.socket(socket.AF_UNIX)
    c.settimeout(5)
    c.connect(s.path)
    c.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
    assert c.recv(100).startswith(b"HTTP/1.1 405")


def test_unterminated_oversized_header_is_rejected(px):
    s = px.new()
    c = socket.socket(socket.AF_UNIX)
    c.settimeout(5)
    c.connect(s.path)
    c.sendall(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\nX-Pad: " + b"a" * 9000)
    assert c.recv(100).startswith(b"HTTP/1.1 431")
    assert "too large" in s.denials[-1]["reason"]


def test_idle_connection_is_closed_by_the_timeout(px):
    s = px.new()
    c = socket.socket(socket.AF_UNIX)
    c.settimeout(6)
    c.connect(s.path)
    t0 = time.time()
    assert c.recv(10) == b""
    assert time.time() - t0 < 5


def test_connection_cap_refuses_extra_connections():
    p = PolicyProxy(upstream=lambda: None, credentials=lambda: REAL, max_connections=1, idle_timeout=5).start()
    try:
        s = p.open_session()
        held = socket.socket(socket.AF_UNIX)
        held.connect(s.path)
        until(lambda: free(p._slots) == 0)
        c = socket.socket(socket.AF_UNIX)
        c.settimeout(5)
        c.connect(s.path)
        assert c.recv(100).startswith(b"HTTP/1.1 503")
        held.close()
    finally:
        p.stop()


def test_denied_list_is_bounded_but_total_keeps_counting():
    p = PolicyProxy(upstream=lambda: None, credentials=lambda: REAL).start()
    try:
        s = p.open_session()
        for i in range(MAX_DENIALS + 100):
            s.deny(f"r{i}")
        assert len(s.denials) == MAX_DENIALS and s.denied_total == MAX_DENIALS + 100
        assert s.denials[-1]["reason"] == f"r{MAX_DENIALS + 99}"
    finally:
        p.stop()


def test_fake_credentials_have_the_real_shape_but_no_real_secret(px):
    s = px.new()
    raw = open(s.cred_path).read()
    d = json.loads(raw)
    oauth = d["claudeAiOauth"]
    assert list(d) == ["claudeAiOauth"]
    assert oauth["accessToken"].startswith("sk-ant-oat01-") and oauth["refreshToken"].startswith("sk-ant-ort01-")
    assert oauth["expiresAt"] > time.time() * 1000 + 10 * 365 * 24 * 3600 * 1000
    assert oauth["scopes"] == ["user:inference"] and oauth["subscriptionType"] == "max"
    assert "REAL-ACCESS-TOKEN" not in raw
    assert stat.S_IMODE(os.stat(s.cred_path).st_mode) == 0o600
    assert px.new().fake_token != s.fake_token


def test_certificates_are_constrained_and_keys_stay_on_the_host(px):
    ca = x509.load_pem_x509_certificate(open(px.ca_path, "rb").read())
    nc = ca.extensions.get_extension_for_class(x509.NameConstraints).value
    assert [n.value for n in nc.permitted_subtrees] == ["api.anthropic.com"]
    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is True
    assert b"PRIVATE KEY" not in open(px.ca_path, "rb").read()
    leaf_dir = os.path.dirname(px.ca_path)
    assert stat.S_IMODE(os.stat(leaf_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(os.path.join(leaf_dir, "leaf.key")).st_mode) == 0o600
    assert not any("ca.key" in f for f in os.listdir(leaf_dir))


def test_stop_removes_everything(px):
    s = px.new()
    d = os.path.dirname(px.ca_path)
    px.stop()
    assert not os.path.exists(d) and not os.path.exists(s.path)


def limited(**kw):
    log = []
    kw.setdefault("linger", 0.3)
    p = PolicyProxy(upstream=lambda: FakeUp(log, FakeResp()), credentials=lambda: REAL, idle_timeout=2.0, **kw).start()
    p.log = log
    return p


def test_requests_beyond_the_session_cap_are_denied_and_not_forwarded():
    p = limited(max_requests=2)
    try:
        s, other = p.open_session({"m"}), p.open_session({"m"})
        assert [https(p, s)[0] for _ in range(4)] == [200, 200, 429, 429]
        assert len(p.log) == 2 and "request limit" in s.denials[-1]["reason"]
        assert https(p, other)[0] == 200
    finally:
        p.stop()


def test_denied_requests_do_not_use_up_the_session_cap():
    p = limited(max_requests=1)
    try:
        s = p.open_session({"m"})
        assert https(p, s, path="/v1/files")[0] == 403
        assert https(p, s)[0] == 200
    finally:
        p.stop()


def test_a_session_opened_for_one_model_refuses_any_other(px):
    s = px.open_session(models={"m"})
    assert https(px, s)[0] == 200
    status, _, rest = https(px, s, body=dict(GOOD, model="claude-opus-5-5"))
    assert status == 403 and b"model not allowed" in rest and len(px.log) == 1


def test_max_tokens_over_the_cap_is_refused(px):
    s = px.new()
    status, _, rest = https(px, s, body=dict(GOOD, max_tokens=10**7))
    assert status == 403 and b"max_tokens" in rest and not px.log


def test_one_session_cannot_hold_every_connection():
    p = limited(max_connections=8, session_connections=2)
    try:
        greedy, other = p.open_session({"m"}), p.open_session({"m"})
        held = []
        for _ in range(2):
            c = socket.socket(socket.AF_UNIX)
            c.connect(greedy.path)
            held.append(c)
        until(lambda: free(greedy.slots) == 0)
        c = socket.socket(socket.AF_UNIX)
        c.settimeout(5)
        c.connect(greedy.path)
        assert c.recv(100).startswith(b"HTTP/1.1 503")
        assert https(p, other)[0] == 200
        for h in held:
            h.close()
        until(lambda: free(greedy.slots) == 2)
        assert https(p, greedy)[0] == 200
    finally:
        p.stop()


def test_request_log_records_model_limits_and_header_names(px):
    s = px.new()
    https(px, s, path="/v1/messages?beta=true", headers={"x-app": "cli"})
    entry = s.requests[0]
    assert entry["model"] == "m" and entry["max_tokens"] == 1 and entry["stream"] is False
    assert entry["header_names"] == ["content-type", "x-app"] and entry["path"] == "/v1/messages?beta=true"


class Source:
    def __init__(self, data):
        self.buf, self.given = __import__("io").BytesIO(data), 0

    def recv(self, n):
        out = self.buf.read(n)
        self.given += len(out)
        return out


@pytest.mark.parametrize("length", ["-1", "-5000"])
def test_negative_content_length_is_malformed_and_nothing_is_read(length):
    src = Source(b"x" * 100)
    with pytest.raises(ValueError):
        PolicyProxy._read_body(Reader(src.recv), {"content-length": length})
    assert src.given == 0


def test_a_declared_length_over_the_limit_is_refused_before_anything_is_read():
    src = Source(b"x" * 100)
    with pytest.raises(BodyTooLarge):
        PolicyProxy._read_body(Reader(src.recv), {"content-length": str(MAX_BODY + 1)})
    assert src.given == 0


@pytest.mark.parametrize("size", [b"40000000", b"-1", b"7fffffffffffffff"])
def test_an_oversized_or_negative_chunk_is_refused_before_it_is_read(size):
    src = Source(size + b"\r\n" + b"x" * 100)
    with pytest.raises((ValueError, BodyTooLarge)):
        PolicyProxy._read_body(Reader(src.recv), {"transfer-encoding": "chunked"})
    assert src.given <= len(size) + 102


def test_chunks_that_add_up_past_the_limit_stop_being_read():
    chunk = b"10000\r\n" + b"x" * 0x10000 + b"\r\n"
    src = Source(chunk * (MAX_BODY // 0x10000 + 40))
    with pytest.raises(BodyTooLarge):
        PolicyProxy._read_body(Reader(src.recv), {"transfer-encoding": "chunked"})
    assert src.given <= MAX_BODY + 2 * 0x10000


def test_chunked_and_plain_bodies_come_back_whole():
    data = bytes(range(256)) * 700
    src = Source(b"".join(b"%x\r\n%s\r\n" % (len(data[i:i + 77]), data[i:i + 77]) for i in range(0, len(data), 77))
                 + b"0\r\nX-T: 1\r\n\r\n")
    assert PolicyProxy._read_body(Reader(src.recv), {"transfer-encoding": "chunked"}) == data
    assert PolicyProxy._read_body(Reader(Source(data + b"rest").recv), {"content-length": str(len(data))}) == data


def test_a_body_shorter_than_declared_is_malformed():
    with pytest.raises(ValueError):
        PolicyProxy._read_body(Reader(Source(b"abc").recv), {"content-length": "10"})


@pytest.mark.parametrize("trailer", [b"X-T: 1\r\n" * 5000, b"X-T: " + b"a" * (MAX_HEADER + 10) + b"\r\n\r\n"])
def test_an_endless_or_oversized_trailer_is_malformed_and_reading_stops(trailer):
    src = Source(b"3\r\nabc\r\n0\r\n" + trailer)
    with pytest.raises(ValueError):
        PolicyProxy._read_body(Reader(src.recv), {"transfer-encoding": "chunked"})
    assert src.given <= 0x10000


def test_reader_lines_stop_at_the_limit_and_at_the_end():
    r = Reader(Source(b"ab\ncdefgh\nij").recv)
    assert [r.line(4), r.line(4), r.line(4), r.line(4), r.line(4)] == [b"ab\n", b"cdef", b"gh\n", b"ij", b""]


def timed(**kw):
    log = []
    kw.setdefault("linger", 0.3)
    p = PolicyProxy(upstream=lambda: FakeUp(log, FakeResp()), credentials=lambda: REAL, **kw).start()
    p.log = log
    return p


def test_a_body_dripped_past_the_deadline_is_cut_off_and_the_slot_comes_back():
    p = timed(idle_timeout=5.0, request_timeout=1.0, session_connections=1)
    try:
        s = p.open_session({"m"})
        tls = tunnel(p, s)
        tls.sendall(head(s, length=100000))
        t0 = time.time()
        try:
            while time.time() - t0 < 8:
                tls.sendall(b"x")
                time.sleep(0.1)
        except (OSError, ssl.SSLError):
            pass
        out = drain(tls)
        assert time.time() - t0 < 6
        assert out.startswith(b"HTTP/1.1 408") and p.log == []
        assert "not received within" in s.denials[-1]["reason"]
        until(lambda: free(s.slots) == 1)
        assert https(p, s)[0] == 200
    finally:
        p.stop()


def test_a_declared_body_that_stalls_is_cut_off_at_the_deadline():
    p = timed(idle_timeout=10.0, request_timeout=1.0, max_body=1 << 20)
    try:
        s = p.open_session({"m"})
        tls = tunnel(p, s)
        tls.settimeout(6)
        t0 = time.time()
        tls.sendall(head(s, length=1 << 20) + b"x" * (1 << 19))
        out = drain(tls)
        assert time.time() - t0 < 6 and out.startswith(b"HTTP/1.1 408") and p.log == []
    finally:
        p.stop()


def test_chunks_dripped_past_the_deadline_are_cut_off():
    p = timed(idle_timeout=5.0, request_timeout=1.0)
    try:
        s = p.open_session({"m"})
        tls = tunnel(p, s)
        tls.sendall(head(s, chunked=True))
        t0 = time.time()
        try:
            while time.time() - t0 < 8:
                tls.sendall(b"1\r\nx\r\n")
                time.sleep(0.1)
        except (OSError, ssl.SSLError):
            pass
        out = drain(tls)
        assert time.time() - t0 < 6 and out.startswith(b"HTTP/1.1 408") and p.log == []
    finally:
        p.stop()


def test_a_dripped_connect_head_is_cut_off_at_the_deadline():
    p = timed(idle_timeout=5.0, request_timeout=1.0)
    try:
        s = p.open_session({"m"})
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.settimeout(6)
        c.connect(s.path)
        t0 = time.time()
        try:
            while time.time() - t0 < 8:
                c.sendall(b"C")
                time.sleep(0.1)
        except OSError:
            pass
        assert time.time() - t0 < 6
    finally:
        p.stop()


def test_an_open_tunnel_with_no_request_waits_for_the_idle_timeout_not_the_deadline():
    p = timed(idle_timeout=2.5, request_timeout=0.5)
    try:
        s = p.open_session({"m"})
        tls = tunnel(p, s)
        time.sleep(1.2)
        data = json.dumps(GOOD).encode()
        tls.sendall(head(s, length=len(data)) + data)
        assert drain(tls).startswith(b"HTTP/1.1 200") and len(p.log) == 1 and not s.denials
    finally:
        p.stop()


def body_of(n):
    base = json.dumps(dict(GOOD, messages=[{"role": "user", "content": ""}])).encode()
    data = json.dumps(dict(GOOD, messages=[{"role": "user", "content": "x" * (n - len(base))}])).encode()
    assert len(data) == n
    return data


def test_the_default_cap_forwards_a_512_kib_body_and_refuses_one_byte_more_naming_the_cap_and_the_flag(px):
    assert https(px, px.new(), raw=body_of(512 * 1024))[0] == 200 and len(px.log) == 1
    status, _, rest = https(px, px.new(), headers={"Content-Length": str(512 * 1024 + 1)})
    assert status == 413 and b"512 KiB" in rest and b"--max-body-kb" in rest and len(px.log) == 1


def test_a_chunked_body_past_the_default_cap_is_refused_naming_the_cap(px):
    s = px.new()
    tls = tunnel(px, s)
    tls.sendall(head(s, chunked=True) + b"3e8\r\n" + b"x" * 1000 + b"\r\n" + f"{512 * 1024 - 999:x}\r\n".encode())
    out = drain(tls)
    assert out.startswith(b"HTTP/1.1 413") and b"512 KiB" in out and px.log == []


def test_a_proxy_built_with_a_larger_cap_forwards_a_body_over_the_default_one():
    p = limited(max_body=1024 * 1024)
    try:
        s = p.open_session({"m"})
        assert https(p, s, raw=body_of(512 * 1024 + 1))[0] == 200 and len(p.log) == 1
        status, _, rest = https(p, s, headers={"Content-Length": str(1024 * 1024 + 1)})
        assert status == 413 and b"1024 KiB" in rest and len(p.log) == 1
    finally:
        p.stop()


@pytest.mark.parametrize("over", [1, 512 * 1024, 3 * 512 * 1024])
def test_a_client_that_sends_a_whole_body_over_the_cap_still_reads_the_413(px, over):
    status, _, rest = https(px, px.new(), raw=b"x" * (512 * 1024 + over))
    assert status == 413 and b"--max-body-kb" in rest and px.log == []


def test_a_declared_length_over_the_limit_gets_a_413_over_the_wire(px):
    s = px.new()
    status, _, rest = https(px, s, headers={"Content-Length": str(MAX_BODY + 1)})
    assert status == 413 and b"too large" in rest and px.log == []


def test_a_session_opened_without_a_model_forwards_nothing(px):
    s = px.open_session()
    status, _, rest = https(px, s)
    assert status == 403 and b"no model" in rest and px.log == []


def test_negative_content_length_gets_a_400_over_the_wire(px):
    s = px.new()
    status, _, _ = https(px, s, headers={"Content-Length": "-1"})
    assert status == 400 and px.log == []


def test_the_request_limit_reply_is_sent_after_the_session_lock_is_released():
    p = limited(max_requests=1)
    try:
        s = p.open_session({"m"})
        held = []

        def reply(tls, status, reason):
            if status == 429:
                held.append(s.lock.locked())
            PolicyProxy._reply(tls, status, reason)

        p._reply = reply
        assert [https(p, s)[0] for _ in range(2)] == [200, 429]
        assert held == [False]
    finally:
        p.stop()


def test_a_handler_thread_that_cannot_start_gives_its_slots_back(monkeypatch):
    p = PolicyProxy(upstream=lambda: None, credentials=lambda: REAL, max_connections=1, idle_timeout=5).start()
    try:
        s = p.open_session()
        real = threading.Thread

        class NoHandlers(real):
            def start(self):
                if getattr(self._target, "__name__", "") == "_handle":
                    raise RuntimeError("can't start new thread")
                super().start()

        monkeypatch.setattr(threading, "Thread", NoHandlers)
        c = socket.socket(socket.AF_UNIX)
        c.settimeout(5)
        c.connect(s.path)
        assert c.recv(100).startswith(b"HTTP/1.1 503")
        c.close()
        assert "handler" in s.denials[-1]["reason"]
        monkeypatch.setattr(threading, "Thread", real)
        again, resp = connect(s.path)
        again.close()
        assert resp.startswith(b"HTTP/1.1 200"), resp
    finally:
        p.stop()


@pytest.mark.parametrize("length,status", [(str(MAX_BODY + 1), 413), ("-1", 400), ("abc", 400)])
def test_expect_continue_is_not_answered_for_a_length_that_will_be_refused(px, length, status):
    s = px.new()
    got, head, _ = https(px, s, headers={"Content-Length": length, "Expect": "100-continue"}, raw=b"")
    assert got == status and "100 Continue" not in head and px.log == []


def test_expect_continue_is_still_answered_for_an_acceptable_request(px):
    s = px.new()
    got, _, rest = https(px, s, headers={"Expect": "100-continue"})
    assert got == 100 and rest.startswith(b"HTTP/1.1 200") and len(px.log) == 1


def aliased(**kw):
    p = limited(**kw)
    return p, p.open_session({"haiku"})


def test_a_run_started_with_an_alias_is_held_to_the_first_model_it_used():
    p, s = aliased()
    try:
        first, other = dict(GOOD, model="claude-haiku-5-5"), dict(GOOD, model="claude-haiku-4-5")
        assert https(p, s, body=first)[0] == 200
        status, _, rest = https(p, s, body=other)
        assert status == 403 and b"first used" in rest
        assert https(p, s, body=first)[0] == 200
        assert [r["body"] for r in p.log] == [json.dumps(first).encode()] * 2
    finally:
        p.stop()


def test_a_refused_model_does_not_become_the_pinned_one():
    p, s = aliased()
    try:
        assert https(p, s, body=dict(GOOD, model="claude-opus-5-5"))[0] == 403
        assert https(p, s, body=dict(GOOD, model="claude-haiku-5-5"))[0] == 200
    finally:
        p.stop()


def test_a_run_refused_too_often_gets_no_more_connections():
    p = limited(max_denials=3)
    try:
        s, other = p.open_session({"m"}), p.open_session({"m"})
        assert [https(p, s, path="/v1/files")[0] for _ in range(3)] == [403, 403, 403]
        c, resp = connect(s.path)
        c.close()
        assert resp.startswith(b"HTTP/1.1 503"), resp
        assert "refused too many times" in s.denials[-1]["reason"] and p.log == []
        assert https(p, other)[0] == 200
    finally:
        p.stop()


def test_denials_are_counted_under_the_session_lock(px):
    s = px.new()
    real, entered = s.lock, []

    class Spy:
        def __enter__(self):
            entered.append(1)
            return real.__enter__()

        def __exit__(self, *a):
            return real.__exit__(*a)

    s.lock = Spy()
    s.deny("x")
    assert entered == [1] and s.denied_total == 1


@pytest.mark.parametrize("change,needle", [
    ({"headers": {"Authorization": "Bearer nope"}}, b"foreign credential"),
    ({"headers": {"x-api-key": "k"}}, b"x-api-key"),
    ({"path": "/v1/files"}, b"endpoint not allowed"),
    ({"headers": {"anthropic-beta": "files-api-2025-04-14"}}, b"beta feature"),
])
@pytest.mark.parametrize("expect", [True, False])
def test_a_request_the_headers_already_refuse_is_answered_before_its_body_is_read(px, change, needle, expect):
    s = px.new()
    headers = {"Content-Length": "1000", **change.get("headers", {})}
    if expect:
        headers["Expect"] = "100-continue"
    t0 = time.time()
    status, head, rest = https(px, s, path=change.get("path", "/v1/messages"), headers=headers, raw=b"")
    assert status == 403 and needle in rest and "100 Continue" not in head
    assert time.time() - t0 < 1.5 and px.log == []


def test_more_chunks_than_the_limit_are_malformed_and_reading_stops():
    src = Source(b"1\r\nx\r\n" * 50000 + b"0\r\n\r\n")
    with pytest.raises(ValueError):
        PolicyProxy._read_body(Reader(src.recv), {"transfer-encoding": "chunked"})
    assert src.given <= (MAX_CHUNKS + 1) * 6 + PIECE


def test_as_many_chunks_as_the_limit_are_accepted():
    src = Source(b"1\r\nx\r\n" * MAX_CHUNKS + b"0\r\n\r\n")
    assert PolicyProxy._read_body(Reader(src.recv), {"transfer-encoding": "chunked"}) == b"x" * MAX_CHUNKS


@pytest.mark.parametrize("length", ["+5", "1_0", " 5", "5 ", "0x5", "５", "", "1" * 30])
def test_content_length_must_be_plain_digits(length):
    src = Source(b"x" * 100)
    with pytest.raises(ValueError):
        PolicyProxy._read_body(Reader(src.recv), {"content-length": length})
    assert src.given == 0


@pytest.mark.parametrize("data", [b"+3\r\nabc\r\n0\r\n\r\n", b"0_3\r\nabc\r\n0\r\n\r\n", b"0x3\r\nabc\r\n0\r\n\r\n",
                                  b" 3\r\nabc\r\n0\r\n\r\n", b"3\nabc\r\n0\r\n\r\n", b"3\r\nabc\n0\r\n\r\n",
                                  b"3\r\nabcXX0\r\n\r\n", b"3\r\nabc\r\n", b"3\r\nabc\r\n\r\n", b""])
def test_chunk_framing_must_be_exact(data):
    with pytest.raises(ValueError):
        PolicyProxy._read_body(Reader(Source(data).recv), {"transfer-encoding": "chunked"})


def test_a_chunk_extension_is_still_accepted():
    data = b"3;name=v\r\nabc\r\nA\r\n0123456789\r\n0\r\n\r\n"
    assert PolicyProxy._read_body(Reader(Source(data).recv), {"transfer-encoding": "chunked"}) == b"abc0123456789"


def test_one_run_cannot_park_more_unfinished_body_bytes_than_its_budget():
    p = timed(idle_timeout=5.0, request_timeout=5.0, session_body=100_000)
    try:
        s, other = p.open_session({"m"}), p.open_session({"m"})
        a = tunnel(p, s)
        a.sendall(head(s, length=90_000) + b"x" * 80_000)
        until(lambda: s.buffered == 80_000)
        b = tunnel(p, s)
        b.sendall(head(s, length=90_000) + b"x" * 80_000)
        out = drain(b)
        assert out.startswith(b"HTTP/1.1 429") and b"unfinished" in out and p.log == []
        assert https(p, other)[0] == 200
        a.close()
        until(lambda: s.buffered == 0)
        assert https(p, s)[0] == 200
    finally:
        p.stop()


def test_a_client_that_does_not_read_its_response_is_dropped_after_the_send_budget():
    log = []
    big = FakeResp(chunks=[b"y" * 65536] * 400)
    p = PolicyProxy(upstream=lambda: FakeUp(log, big), credentials=lambda: REAL, idle_timeout=30.0,
                    request_timeout=1.0, session_connections=1).start()
    try:
        s = p.open_session({"m"})
        tls = tunnel(p, s)
        data = json.dumps(GOOD).encode()
        tls.sendall(head(s, length=len(data)) + data)
        t0 = time.time()
        while time.time() - t0 < 15 and not any("not read" in d["reason"] for d in list(s.denials)):
            time.sleep(0.05)
        assert time.time() - t0 < 12 and "not read" in s.denials[-1]["reason"]
        until(lambda: free(s.slots) == 1)
        tls.close()
        big._chunks.clear()
        assert https(p, s)[0] == 200
    finally:
        p.stop()


def test_the_bare_alias_and_a_full_id_cannot_both_go_out_in_one_run():
    p, s = aliased()
    try:
        assert https(p, s, body=dict(GOOD, model="claude-haiku-5-5"))[0] == 200
        status, _, rest = https(p, s, body=dict(GOOD, model="haiku"))
        assert status == 403 and b"first used" in rest and len(p.log) == 1
    finally:
        p.stop()


def test_refusals_that_never_reach_the_api_path_do_not_use_up_the_refusal_cap():
    p = limited(max_denials=3)
    try:
        s = p.open_session({"m"})
        for _ in range(6):
            c, resp = connect(s.path, target="example.com:443")
            c.close()
            assert resp.startswith(b"HTTP/1.1 403"), resp
        assert s.denied_total == 6
        assert https(p, s)[0] == 200
    finally:
        p.stop()


def refused_head(s, length, extra=""):
    top = head(s, length=length).replace(b"/v1/messages", b"/v1/files")
    return top[:-2] + extra.encode() + b"\r\n"


def test_a_refused_client_can_finish_sending_its_body_and_still_read_the_answer():
    n = 4 * 1024 * 1024
    p = limited(linger=5.0, max_body=n)
    try:
        s = p.open_session({"m"})
        tls = tunnel(p, s)
        tls.settimeout(10)
        t0 = time.time()
        tls.sendall(refused_head(s, n) + b"x" * n)
        status, _, rest = answer(tls)
        assert status == 403 and b"endpoint not allowed" in rest and p.log == []
        assert drain(tls) == b"" and time.time() - t0 < 4
        until(lambda: free(s.slots) == p.session_connections)
    finally:
        p.stop()


def test_a_refused_client_that_sends_nothing_more_is_closed_after_the_linger():
    p = limited(linger=0.6)
    try:
        s = p.open_session({"m"})
        tls = tunnel(p, s)
        tls.sendall(refused_head(s, 1000))
        assert answer(tls)[0] == 403
        t0 = time.time()
        assert drain(tls) == b"" and 0.3 < time.time() - t0 < 4
    finally:
        p.stop()


def test_a_refused_client_that_waits_for_100_continue_is_closed_at_once():
    p = limited(linger=5.0)
    try:
        s = p.open_session({"m"})
        tls = tunnel(p, s)
        tls.sendall(refused_head(s, 1000, "Expect: 100-continue\r\n"))
        t0 = time.time()
        assert answer(tls)[0] == 403
        assert drain(tls) == b"" and time.time() - t0 < 3
    finally:
        p.stop()


def test_requests_racing_under_an_alias_leave_one_model_forwarded():
    p = limited(session_connections=16)
    ids = ["claude-haiku-5-5", "claude-haiku-4-5", "haiku"]
    try:
        for _ in range(8):
            s, start, statuses = p.open_session({"haiku"}), len(p.log), []
            gate = threading.Barrier(12)

            def one(model):
                gate.wait()
                statuses.append(https(p, s, body=dict(GOOD, model=model))[0])

            threads = [threading.Thread(target=one, args=(ids[i % 3],)) for i in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            sent = [json.loads(r["body"])["model"] for r in p.log[start:]]
            assert len(set(sent)) == 1 and sent[0] == s.pinned
            assert statuses.count(200) == len(sent) == s.forwarded == 4
            assert statuses.count(403) == 8
    finally:
        p.stop()


def held_body(p, s, sent=50_000):
    tls = tunnel(p, s)
    tls.sendall(head(s, length=90_000) + b"x" * sent)
    until(lambda: s.buffered >= sent)
    return tls


def ends_forwarded(p, s):
    assert https(p, s)[0] == 200


def ends_refused_by_the_body(p, s):
    assert https(p, s, body=dict(GOOD, nope=1))[0] == 403


def ends_refused_by_the_head(p, s):
    assert https(p, s, path="/v1/files")[0] == 403


def ends_malformed(p, s):
    tls = tunnel(p, s)
    tls.sendall(head(s, chunked=True) + b"3e8\r\n" + b"x" * 1000 + b"\r\nzz\r\n")
    assert drain(tls).startswith(b"HTTP/1.1 400")


def ends_too_large(p, s):
    tls = tunnel(p, s)
    tls.sendall(head(s, chunked=True) + b"3e8\r\n" + b"x" * 1000 + b"\r\n" + f"{MAX_BODY:x}\r\n".encode())
    assert drain(tls).startswith(b"HTTP/1.1 413")


def ends_over_the_budget(p, s):
    a = held_body(p, s, 80_000)
    b = tunnel(p, s)
    b.sendall(head(s, length=90_000) + b"x" * 80_000)
    assert drain(b).startswith(b"HTTP/1.1 429")
    a.close()


def ends_with_the_client_gone(p, s):
    held_body(p, s).close()


def ends_at_the_deadline(p, s):
    assert drain(held_body(p, s)).startswith(b"HTTP/1.1 408")


class BrokenUp(FakeUp):
    def __init__(self, log, at):
        super().__init__(log, None)
        self.at = at

    def request(self, method, path, body=None, headers=None):
        if self.at == "request":
            raise ConnectionRefusedError("connect failed")
        super().request(method, path, body, headers)

    def getresponse(self):
        raise http.client.RemoteDisconnected("closed before any answer")


class HeldResp(FakeResp):
    def __init__(self, gate, hold_at=0, chunks=STREAM):
        super().__init__(chunks=chunks)
        self.gate, self.hold_at, self.served = gate, hold_at, 0

    def read1(self, n):
        if self.served == self.hold_at:
            self.gate.wait(10)
        self.served += 1
        return super().read1(n)


class CutResp(FakeResp):
    def read1(self, n):
        if len(self._chunks) < len(STREAM):
            raise http.client.IncompleteRead(b"")
        return super().read1(n)


def swap_upstream(p, make):
    real, made = p._upstream, []

    def upstream():
        made.append(make())
        return made[-1]

    p._upstream = upstream
    return real, made


def ends_with_the_upstream_unreachable(p, s):
    real, _ = swap_upstream(p, lambda: BrokenUp(p.log, "request"))
    try:
        assert https(p, s)[0] == 502
    finally:
        p._upstream = real


def ends_without_an_upstream_answer(p, s):
    real, _ = swap_upstream(p, lambda: BrokenUp(p.log, "getresponse"))
    try:
        assert https(p, s)[0] == 502
    finally:
        p._upstream = real


def ends_with_the_upstream_cut_mid_stream(p, s):
    real, made = swap_upstream(p, lambda: FakeUp(p.log, CutResp(chunks=STREAM)))
    try:
        status, _, rest = https(p, s)
        assert status == 200 and b"message_start" in rest and b"message_stop" not in rest
        until(lambda: made[0].closed)
    finally:
        p._upstream = real


def ends_with_the_client_gone_mid_stream(p, s):
    gate = threading.Event()
    real, _ = swap_upstream(p, lambda: FakeUp(p.log, HeldResp(gate, hold_at=1)))
    try:
        cut_after_the_first_event(p, s)
    finally:
        gate.set()
        p._upstream = real


def cut_after_the_first_event(p, s):
    tls = tunnel(p, s)
    data = json.dumps(GOOD).encode()
    tls.sendall(head(s, length=len(data)) + data)
    buf = b""
    while b"message_start" not in buf:
        chunk = tls.recv(65536)
        assert chunk
        buf += chunk
    tls.close()


@pytest.mark.parametrize("scenario", [ends_forwarded, ends_refused_by_the_body, ends_refused_by_the_head,
                                      ends_malformed, ends_too_large, ends_over_the_budget,
                                      ends_with_the_client_gone, ends_at_the_deadline,
                                      ends_with_the_upstream_unreachable, ends_without_an_upstream_answer,
                                      ends_with_the_upstream_cut_mid_stream, ends_with_the_client_gone_mid_stream])
def test_no_body_bytes_stay_reserved_and_no_slot_stays_taken_when_a_request_ends(scenario):
    p = timed(idle_timeout=5.0, request_timeout=1.0, session_body=100_000)
    try:
        s = p.open_session({"m"}, budget=1000.0)
        scenario(p, s)
        until(lambda: s.buffered == 0 and s.flying == 0 and free(s.slots) == p.session_connections)
        assert https(p, s)[0] == 200
    finally:
        p.stop()


def watch_unlocked(s, names):
    seen, stores = [], {name: s.__dict__.pop(name) for name in names}

    class Watched(type(s)):
        pass

    def prop(name):
        def get(self):
            if not self.lock.locked():
                seen.append(("read", name))
            return stores[name]

        def put(self, value):
            if not self.lock.locked():
                seen.append(("write", name))
            stores[name] = value

        return property(get, put)

    for name in names:
        setattr(Watched, name, prop(name))
    s.__class__ = Watched
    return seen, stores


def test_the_pin_the_request_count_the_held_bytes_and_the_spend_are_only_touched_under_the_session_lock():
    p = limited(max_requests=2)
    try:
        s = p.open_session({"haiku"}, budget=1000.0)
        seen, stores = watch_unlocked(s, ["pinned", "forwarded", "buffered", "budget", "spent", "flying", "closed",
                                          "live"])
        codes = [https(p, s, body=dict(GOOD, model=m))[0]
                 for m in ("claude-haiku-5-5", "claude-haiku-4-5", "claude-haiku-5-5", "claude-haiku-5-5")]
        assert codes == [200, 403, 200, 429]
        until(lambda: free(s.slots) == p.session_connections)
        each = worst_case(PRICES, "claude-haiku-5-5", 1, len(json.dumps(dict(GOOD, model="claude-haiku-5-5"))),
                          media=False)
        assert p.close_session(s) == 2 * each
        assert stores == {"pinned": "claude-haiku-5-5", "forwarded": 2, "buffered": 0, "budget": 1000.0,
                          "spent": 2 * each, "flying": 0, "closed": True, "live": {}} and seen == []
    finally:
        p.stop()


def metered(resp=lambda: FakeResp(chunks=STREAM), **kw):
    log = []
    kw.setdefault("linger", 0.3)
    p = PolicyProxy(upstream=lambda: FakeUp(log, p.resp()), credentials=lambda: REAL, idle_timeout=2.0,
                    **kw).start()
    p.log, p.resp = log, resp
    return p


def held(p, hold_at=0):
    gates = []

    def make():
        gates.append(threading.Event())
        return HeldResp(gates[-1], hold_at)

    p.resp = make
    return gates


def in_background(call):
    out = []
    t = threading.Thread(target=lambda: out.append(call()), daemon=True)
    t.start()
    return t, out


def settled(s):
    until(lambda: s.flying == 0)
    return s.spent


@pytest.mark.parametrize("sent", [{"Accept-Encoding": "gzip, br"}, {"accept-encoding": "zstd"},
                                  {"ACCEPT-ENCODING": "gzip"}, {}])
def test_the_upstream_is_asked_for_an_uncompressed_answer_whatever_the_client_sent(px, sent):
    s = px.new()
    assert https(px, s, headers=sent)[0] == 200
    names = {k: v for k, v in px.log[0]["headers"].items() if k.lower() == "accept-encoding"}
    assert list(names.values()) == ["identity"]


def test_a_complete_stream_is_charged_the_usage_it_reports():
    p = metered()
    try:
        s = p.open_session({"m"}, budget=1000.0)
        assert https(p, s)[0] == 200
        assert settled(s) == REAL_COST != WORST
        assert s.requests[-1]["cost_usd"] == REAL_COST
    finally:
        p.stop()


def test_a_client_that_cuts_the_stream_is_charged_the_usage_the_rest_of_the_stream_reports():
    p = metered()
    try:
        s = p.open_session({"m"}, budget=1000.0)
        gates = held(p, hold_at=1)
        cut_after_the_first_event(p, s)
        gates[0].set()
        assert settled(s) == REAL_COST != WORST and s.requests[-1]["cost_usd"] == REAL_COST
    finally:
        p.stop()


def test_a_compressed_answer_is_charged_the_worst_case():
    p = metered(resp=lambda: FakeResp(chunks=STREAM, headers=SSE + [("Content-Encoding", "gzip")]))
    try:
        s = p.open_session({"m"}, budget=1000.0)
        assert https(p, s)[0] == 200
        assert settled(s) == WORST and s.requests[-1]["cost_usd"] == WORST
    finally:
        p.stop()


@pytest.mark.parametrize("at,charged", [("getresponse", WORST), ("request", 0.0)])
def test_an_upstream_failure_is_charged_the_worst_case_once_the_request_went_out(at, charged):
    p = limited()
    try:
        s = p.open_session({"m"}, budget=1000.0)
        p._upstream = lambda: BrokenUp(p.log, at)
        status, _, rest = https(p, s)
        assert status == 502 and b"upstream failure" in rest
        assert settled(s) == charged
        assert s.requests[-1]["status"] == 502 and s.requests[-1]["cost_usd"] == charged
    finally:
        p.stop()


def test_a_run_whose_dollar_budget_is_spent_is_refused_and_nothing_moves():
    p = metered()
    try:
        s = p.open_session({"m"}, budget=REAL_COST / 2)
        assert https(p, s)[0] == 200
        settled(s)
        before = (s.forwarded, s.pinned, s.spent, s.flying)
        status, _, rest = https(p, s)
        assert status == 429 and b"dollar budget for this run is spent" in rest
        assert "dollar budget" in s.denials[-1]["reason"] and len(p.log) == 1
        assert (s.forwarded, s.pinned, s.spent, s.flying) == before
    finally:
        p.stop()


def test_a_request_over_the_flight_limit_waits_and_goes_out_when_one_settles():
    p = metered()
    try:
        s = p.open_session({"m"}, budget=1000.0)
        gates = held(p)
        calls = [in_background(lambda: https(p, s)) for _ in range(2)]
        until(lambda: len(gates) == 2 and s.flying == 2)
        calls.append(in_background(lambda: https(p, s)))
        until(lambda: len(s.room._waiters) == 1)
        assert len(p.log) == 2
        gates[0].set()
        until(lambda: len(gates) == 3)
        for g in gates:
            g.set()
        for t, _ in calls:
            t.join(10)
        assert [out[0][0] for _, out in calls] == [200, 200, 200] and len(p.log) == 3
        assert settled(s) == pytest.approx(3 * REAL_COST)
    finally:
        p.stop()


def test_a_request_that_finds_no_flight_slot_in_time_is_refused():
    p = metered(flight_wait=0.3)
    try:
        s = p.open_session({"m"}, budget=1000.0)
        gates = held(p)
        calls = [in_background(lambda: https(p, s)) for _ in range(2)]
        until(lambda: len(gates) == 2 and s.flying == 2)
        status, _, rest = https(p, s)
        assert status == 429 and b"no request slot came free" in rest and s.forwarded == 2
        for g in gates:
            g.set()
        for t, _ in calls:
            t.join(10)
        assert [out[0][0] for _, out in calls] == [200, 200] and len(p.log) == 2
    finally:
        p.stop()


def test_a_hostile_burst_spends_at_most_the_budget_plus_one_answer_per_flight_slot():
    p = metered(session_connections=32)
    try:
        s = p.open_session({"m"}, budget=REAL_COST / 4)
        gate, statuses = threading.Barrier(16), []

        def one():
            gate.wait()
            statuses.append(https(p, s)[0])

        threads = [threading.Thread(target=one) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert settled(s) <= s.budget + 2 * REAL_COST
        assert len(p.log) == s.forwarded == statuses.count(200) <= 2
        assert statuses.count(429) == 16 - s.forwarded
    finally:
        p.stop()


def test_a_run_without_a_dollar_budget_is_never_refused_for_dollars_and_still_records_its_spend():
    p = metered()
    try:
        s = p.open_session({"m"})
        assert [https(p, s)[0] for _ in range(5)] == [200] * 5
        assert settled(s) == pytest.approx(5 * REAL_COST) and s.budget is None
    finally:
        p.stop()


class SilentUp(FakeUp):
    def __init__(self, log):
        self.sock, self.far = socket.socketpair()
        super().__init__(log, SilentResp(self.sock))


class SilentResp(FakeResp):
    def __init__(self, sock):
        super().__init__(chunks=STREAM[:1])
        self.sock = sock

    def read1(self, n):
        return super().read1(n) if self._chunks else self.sock.recv(n)


def test_closing_a_session_cuts_a_request_a_silent_upstream_holds_open_and_charges_it_the_worst_case():
    p = metered()
    try:
        s = p.open_session({"m"}, budget=1000.0)
        swap_upstream(p, lambda: SilentUp(p.log))
        cut_after_the_first_event(p, s)
        assert s.flying == 1
        t0 = time.monotonic()
        spent = p.close_session(s)
        assert time.monotonic() - t0 < 2.0
        assert spent == WORST and s.flying == 0 and s.requests[-1]["cost_usd"] == WORST
        assert s.spent == WORST
    finally:
        p.stop()


def test_a_request_sent_on_an_open_tunnel_after_the_close_is_refused_and_nothing_moves():
    p = metered()
    try:
        s = p.open_session({"m"}, budget=1000.0)
        tls = tunnel(p, s)
        assert p.close_session(s) == 0.0
        data = json.dumps(GOOD).encode()
        tls.sendall(head(s, length=len(data)) + data)
        status, _, rest = answer(tls)
        assert status == 503 and b"session is closed" in rest and p.log == []
        assert (s.forwarded, s.pinned, s.spent, s.flying) == (0, None, 0.0, 0)
    finally:
        p.stop()


EXPENSIVE = (b'event: message_start\ndata: {"type": "message_start", "message": {"usage": '
             b'{"input_tokens": 160000, "output_tokens": 1}}}\n\n',) + STREAM[1:]
EXPENSIVE_COST = cost(PRICES, "m", Usage(input=160000, output=500))
IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}


class LateUp(FakeUp):
    def __init__(self, log, resp, gate):
        super().__init__(log, resp)
        self.gate = gate

    def getresponse(self):
        self.gate.wait(10)
        return self.resp


def test_a_client_that_hangs_up_right_after_sending_is_charged_the_real_usage_and_the_budget_still_stops_it():
    p, gates = metered(), []

    def make():
        gates.append(threading.Event())
        return LateUp(p.log, FakeResp(chunks=EXPENSIVE), gates[-1])

    _, made = swap_upstream(p, make)
    try:
        s = p.open_session({"m"}, budget=1.5 * EXPENSIVE_COST)
        data = json.dumps(GOOD).encode()
        for n in (1, 2):
            tls = tunnel(p, s)
            tls.sendall(head(s, length=len(data)) + data)
            tls.close()
            until(lambda: len(gates) == n)
            gates[-1].set()
            settled(s)
            assert s.requests[-1]["cost_usd"] == EXPENSIVE_COST > WORST and made[-1].resp._chunks == []
        assert s.spent == 2 * EXPENSIVE_COST
        status, _, rest = https(p, s)
        assert status == 429 and b"dollar budget for this run is spent" in rest and len(p.log) == 2
    finally:
        p.stop()


@pytest.mark.parametrize("content,media", [("hi", False), ([IMAGE], True),
                                           ([{"type": "tool_result", "tool_use_id": "t", "content": [IMAGE]}], True)])
def test_a_response_cut_upstream_is_charged_the_whole_context_window_only_when_the_request_carries_media(content,
                                                                                                         media):
    body = dict(GOOD, messages=[{"role": "user", "content": content}])
    p = metered(resp=lambda: CutResp(chunks=STREAM))
    try:
        s = p.open_session({"m"}, budget=1000.0)
        assert https(p, s, body=body)[0] == 200
        expected = worst_case(PRICES, "m", 1, len(json.dumps(body).encode()), media=media)
        assert settled(s) == expected and s.requests[-1]["cost_usd"] == expected
        assert (expected > 100 * WORST) is media
    finally:
        p.stop()


def test_a_reply_nested_too_deep_to_parse_is_charged_the_worst_case_and_the_session_still_closes():
    deep = "[" * 5000 + "]" * 5000
    reply = ('{"type": "message", "content": [{"type": "tool_use", "id": "t", "name": "Read", "input": {"a": '
             + deep + '}}], "usage": {"input_tokens": 50000, "output_tokens": 3000}}').encode()
    p = metered(resp=lambda: FakeResp(chunks=[reply], headers=[("Content-Type", "application/json")]))
    try:
        s = p.open_session({"m"}, budget=1000.0)
        assert https(p, s)[0] == 200
        assert settled(s) == WORST and s.requests[-1]["cost_usd"] == WORST and s.live == {}
        t, out = in_background(lambda: p.close_session(s))
        t.join(2)
        assert out == [WORST]
    finally:
        p.stop()


def test_a_charge_that_raises_still_returns_the_flight_slot_and_charges_the_worst_case(tmp_path):
    s = Session(tmp_path, "s1", {}, budget=10.0)

    def broken():
        raise OverflowError("int too large to convert to float")

    assert s.admit("m", 5, 1, 0.1, "conn") is None
    assert s.settle("conn", broken, 0.75) == 0.75
    assert (s.flying, s.spent, s.live) == (0, 0.75, {})
    assert s.admit("m", 5, 1, 0.1, "conn") is None
    assert s.settle("conn", lambda: 0.25, 9.0) == 0.25
    assert s.close() == 1.0


def stalling_upstream(head):
    srv = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def serve():
        c, _ = srv.accept()
        c.recv(65536)
        c.sendall(head + STREAM[0])
        stop.wait(30)
        c.close()

    threading.Thread(target=serve, daemon=True).start()
    return srv, stop


def test_closing_a_session_cuts_an_upstream_that_answered_connection_close_and_is_still_sending():
    srv, stop = stalling_upstream(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
    port = srv.getsockname()[1]
    p = PolicyProxy(upstream=lambda: http.client.HTTPConnection("127.0.0.1", port, timeout=10),
                    credentials=lambda: REAL, idle_timeout=10.0, linger=0.3).start()
    try:
        s = p.open_session({"m"}, budget=1000.0)
        cut_after_the_first_event(p, s)
        assert s.flying == 1
        t0 = time.monotonic()
        spent = p.close_session(s)
        assert time.monotonic() - t0 < 2.0
        assert spent == WORST and s.flying == 0 and s.requests[-1]["cost_usd"] == WORST
    finally:
        stop.set()
        srv.close()
        p.stop()


@pytest.mark.parametrize("budget", [float("nan"), float("inf"), -0.01, True, "1"])
def test_a_session_budget_that_is_not_a_finite_number_from_zero_up_is_refused_when_the_session_opens(budget):
    p = metered()
    try:
        with pytest.raises(ValueError):
            p.open_session({"m"}, budget=budget)
    finally:
        p.stop()


@pytest.mark.parametrize("budget", [0.0, float("nan")])
def test_a_budget_of_zero_or_not_a_number_refuses_every_request(budget):
    p = metered()
    try:
        s = p.open_session({"m"}, budget=0.0)
        with s.lock:
            s.budget = budget
        status, _, rest = https(p, s)
        assert status == 429 and b"dollar budget for this run is spent" in rest
        assert p.log == [] and s.forwarded == 0
    finally:
        p.stop()
