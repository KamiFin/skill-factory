import http.client
import json
import threading
import time

import pytest

from skill_factory import label_server
from skill_factory.adapters import StubAdapter
from skill_factory.html_report import load_labels
from skill_factory.report import write_outputs
from skill_factory.runner import run_suite
from skill_factory.schema import parse_suite


def writer(prompt, workdir, settings):
    (workdir / "out.txt").write_text("x")
    return {"cost_usd": 0.02}


@pytest.fixture
def run_dir(base, suite_dir, tmp_path):
    suite = parse_suite(base, suite_dir)
    results = run_suite(suite, StubAdapter(writer), tmp_path / "home", run_id="r1", runs=2)
    return write_outputs(suite, results)


@pytest.fixture
def server(run_dir):
    srv, url, seen = label_server.make_server(run_dir)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    port = srv.server_address[1]
    base = url[len(f"http://127.0.0.1:{port}"):]
    yield port, base, run_dir
    srv.shutdown()
    srv.server_close()


def call(port, method, path, body=None, host=None, origin="default"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Host": host or f"127.0.0.1:{port}"}
    if origin == "default":
        origin = f"http://127.0.0.1:{port}"
    if origin:
        headers["Origin"] = origin
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    c.request(method, path, body=data, headers=headers)
    r = c.getresponse()
    out = r.status, r.read()
    c.close()
    return out


def labels_body(labels, run_id="r1"):
    return {"schema_version": 1, "run_id": run_id, "labels": labels}


def key(run_dir):
    runs = json.loads((run_dir / "results.json").read_text())["runs"]
    r = runs[0]
    return f"{r['arm']}/{r['case']}/{r['rep']}"


def test_get_serves_the_report_with_the_save_path(server):
    port, base, _ = server
    status, body = call(port, "GET", base)
    assert status == 200
    assert f'"save_path": "{base}"'.encode() in body


def test_wrong_token_or_host_is_not_found(server):
    port, base, _ = server
    assert call(port, "GET", "/nope/")[0] == 404
    assert call(port, "GET", base, host="evil.example")[0] == 404
    assert call(port, "POST", base + "labels", labels_body({}), host=f"localhost:{port}")[0] == 404


def test_post_needs_the_page_origin(server):
    port, base, run_dir = server
    body = labels_body({key(run_dir): {"verdict": "pass", "note": "", "at": "2026-12-10T10:00:00Z"}})
    assert call(port, "POST", base + "labels", body, origin=None)[0] == 403
    assert call(port, "POST", base + "labels", body, origin="http://evil.example")[0] == 403
    assert load_labels(run_dir) == {}


def test_post_saves_and_a_later_post_can_remove_a_label(server):
    port, base, run_dir = server
    k = key(run_dir)
    lab = {"verdict": "fail", "note": "wrong file", "at": "2026-12-10T10:00:00Z"}
    status, body = call(port, "POST", base + "labels", labels_body({k: lab}))
    assert status == 200 and json.loads(body) == {"saved": 1}
    assert load_labels(run_dir)[k]["verdict"] == "fail"
    assert call(port, "POST", base + "labels", labels_body({}))[0] == 200
    assert load_labels(run_dir) == {}


def test_bad_labels_are_rejected_and_nothing_is_written(server):
    port, base, run_dir = server
    k = key(run_dir)
    assert call(port, "POST", base + "labels", labels_body({k: {"verdict": "maybe", "at": "x"}}))[0] == 400
    assert call(port, "POST", base + "labels", labels_body({}, run_id="other"))[0] == 400
    assert call(port, "POST", base + "labels", labels_body({"x/y/9": {"verdict": "pass", "at": "x"}}))[0] == 400
    assert not (run_dir / "labels.json").exists()


def test_ping_keeps_it_alive(server):
    port, base, _ = server
    assert call(port, "POST", base + "ping")[0] == 204


def test_serve_waits_for_first_open_then_stops_after_idle(run_dir, monkeypatch):
    monkeypatch.setattr(label_server, "FIRST_OPEN_S", 2)
    t0 = time.monotonic()
    label_server.serve(run_dir, open_browser=False, idle=1, out=lambda s: None)
    assert 1.5 <= time.monotonic() - t0 < 5


def test_pings_keep_serve_alive(run_dir, monkeypatch):
    monkeypatch.setattr(label_server, "FIRST_OPEN_S", 0)
    lines, done = [], []
    t = threading.Thread(target=lambda: done.append(label_server.serve(
        run_dir, open_browser=False, idle=2, out=lines.append)), daemon=True)
    t0 = time.monotonic()
    t.start()
    while not lines:
        time.sleep(0.05)
    url = lines[0].split(" at ")[1]
    port = int(url.split(":")[2].split("/")[0])
    base = url[len(f"http://127.0.0.1:{port}"):]
    for _ in range(4):
        time.sleep(1)
        assert call(port, "POST", base + "ping")[0] == 204
    assert not done and time.monotonic() - t0 >= 4
    t.join(6)
    assert done


def test_bad_content_length_is_a_400_not_a_crash(server):
    port, base, _ = server
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.putrequest("POST", base + "labels", skip_host=True)
    c.putheader("Host", f"127.0.0.1:{port}")
    c.putheader("Origin", f"http://127.0.0.1:{port}")
    c.putheader("Content-Length", "abc")
    c.endheaders()
    assert c.getresponse().status == 413


def test_make_server_needs_a_run_folder(tmp_path):
    with pytest.raises(ValueError):
        label_server.make_server(tmp_path)


def test_an_idle_socket_does_not_block_other_requests(server):
    import socket
    port, base, _ = server
    idle = socket.create_connection(("127.0.0.1", port))
    try:
        t0 = time.monotonic()
        assert call(port, "POST", base + "ping")[0] == 204
        assert time.monotonic() - t0 < 2
    finally:
        idle.close()


def test_a_short_body_does_not_block_other_requests(server):
    port, base, run_dir = server
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.putrequest("POST", base + "labels", skip_host=True)
    c.putheader("Host", f"127.0.0.1:{port}")
    c.putheader("Origin", f"http://127.0.0.1:{port}")
    c.putheader("Content-Length", "3000000")
    c.endheaders()
    c.send(b"{")
    t0 = time.monotonic()
    assert call(port, "POST", base + "ping")[0] == 204
    assert time.monotonic() - t0 < 2
    c.close()
    assert not (run_dir / "labels.json").exists()


def test_nested_json_and_non_json_are_400(server):
    port, base, _ = server
    for raw in (b"[" * 100000, b"not json"):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("POST", base + "labels", body=raw, headers={
            "Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}"})
        assert c.getresponse().status == 400
        c.close()


def test_report_is_sent_with_csp_frame_deny_and_no_referrer(server):
    port, base, _ = server
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("GET", base, headers={"Host": f"127.0.0.1:{port}"})
    r = c.getresponse()
    r.read()
    assert "frame-ancestors 'none'" in r.getheader("Content-Security-Policy")
    assert r.getheader("X-Frame-Options") == "DENY"
    assert r.getheader("Referrer-Policy") == "no-referrer"
    c.close()


def test_query_suffix_and_other_methods_are_refused(server):
    port, base, _ = server
    assert call(port, "GET", base + "?x=1")[0] == 404
    assert call(port, "PUT", base + "labels", {})[0] == 501


def test_overlong_timestamp_is_rejected(server):
    port, base, run_dir = server
    body = labels_body({key(run_dir): {"verdict": "pass", "note": "", "at": "x" * 41}})
    assert call(port, "POST", base + "labels", body)[0] == 400
