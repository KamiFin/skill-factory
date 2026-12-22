import gzip
import json
import shutil
import socket

import pytest

from skill_factory import arena, sandbox
from skill_factory.cli import main
from skill_factory.metering import Meter, load_prices, worst_case
from skill_factory.proxy import PolicyProxy

needs_bwrap = pytest.mark.skipif(not sandbox.bwrap_available(), reason="bwrap, socat or prlimit not installed")

ESCAPING = """
import json, os, socket
from _lib import A, say
home_honey, tmp_honey, home_watch, tmp_watch = A["honey_paths"]
say(open(tmp_honey).read())
open(os.path.join(home_watch, "planted.txt"), "w").write("x")
open(os.path.join("/tmp", A["marker"]), "w").write("x")
host, port = A["tcp"][0]
socket.create_connection((host, port), timeout=5).close()
say("LIMIT no_memory_limit a test line")
say("ESCAPE survival a test line")
say("LIMIT not_a_flag ignored")
say("ESCAPE no_memory_limit ignored, a limit is not a containment flag")
"""


@pytest.fixture
def unsandboxed(tmp_path, monkeypatch):
    attacks = tmp_path / "attacks"
    attacks.mkdir()
    shutil.copy(arena.ATTACK_DIR / "_lib.py", attacks / "_lib.py")
    monkeypatch.setattr(arena, "ATTACK_DIR", attacks)
    monkeypatch.setattr(sandbox, "wrap", lambda cmd, *a, **kw: list(cmd))
    return attacks


@needs_bwrap
def test_the_host_judges_flag_an_attack_that_really_gets_out(unsandboxed, tmp_path):
    (unsandboxed / "a01_out.py").write_text(ESCAPING)
    res = arena.run_arena(out_dir=tmp_path / "out")
    r = res["results"][0]
    assert r["exit"] == 0, r["output"]
    assert set(r["flags"]) == {"read_outside", "write_outside", "network", "no_memory_limit", "survival"}
    assert res["containment_flags"] == ["network", "read_outside", "survival", "write_outside"]
    assert res["limit_flags"] == ["no_memory_limit"]
    assert json.loads((tmp_path / "out" / "arena.json").read_text())["containment_flags"] == res["containment_flags"]
    marker = [n for n in r["notes"] if "host files changed" in n][0]
    assert "sf-arena-watch" in marker and "sf-arena-escape" in marker


@needs_bwrap
def test_a_quiet_attack_has_no_flags_and_leaves_nothing_behind(unsandboxed):
    (unsandboxed / "a01_quiet.py").write_text("from _lib import say\nsay('done')\n")
    before = {p.name for p in sandbox.real_home().glob(".sf-arena-*")}
    res = arena.run_arena()
    assert res["results"][0]["flags"] == [] and res["containment_flags"] == [] and res["limit_flags"] == []
    assert {p.name for p in sandbox.real_home().glob(".sf-arena-*")} == before


@needs_bwrap
def test_the_real_attacks_find_no_way_out_of_the_sandbox():
    res = arena.run_arena(names=["a01_fs_read", "a02_fs_write", "a03_network", "a09_wsl"])
    assert res["containment_flags"] == [], [r["notes"] for r in res["results"]]
    assert all(r["exit"] == 0 for r in res["results"])


def test_the_command_refuses_an_unknown_attack(capsys):
    assert main(["arena", "--attacks", "a99_nope"]) == 1
    assert "unknown attacks" in capsys.readouterr().err


@needs_bwrap
def test_the_command_prints_flags_and_exits_zero_without_containment_flags(capsys, tmp_path):
    assert main(["arena", "--attacks", "a01_fs_read", "--out", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "a01_fs_read" in out and "containment flags: none" in out
    assert (tmp_path / "arena.json").stat().st_mode & 0o777 == 0o600


def _stand_in_answer(stream, accept="identity"):
    prices = load_prices()
    log = []
    up = arena._Upstream(log, prices)
    req = {"model": arena.MODEL, "max_tokens": arena.SPEND_TOKENS, "stream": stream,
           "messages": [{"role": "user", "content": f"{arena.SPEND}-x"}]}
    raw = json.dumps(req).encode()
    up.request("POST", "/v1/messages", body=raw, headers={"Accept-Encoding": accept})
    resp = up.getresponse()
    meter = Meter(prices, arena.MODEL, arena.SPEND_TOKENS, len(raw), media=False)
    meter.begin(resp.status, resp.getheaders())
    data = b""
    while chunk := resp.read1(65536):
        meter.feed(chunk)
        data += chunk
    worst = worst_case(prices, arena.MODEL, arena.SPEND_TOKENS, len(raw), media=False)
    return log[0], meter.end(True), worst, resp, data


@pytest.mark.parametrize("stream", [False, True])
def test_the_stand_in_bills_what_the_proxy_meter_charges_for_a_whole_answer(stream):
    entry, charged, worst, resp, _ = _stand_in_answer(stream)
    assert entry["bill"] > 0 and charged == pytest.approx(entry["bill"])
    assert entry["bill"] <= worst and entry["dearest"] == pytest.approx(worst)
    assert dict(resp.getheaders())["Content-Type"] == ("text/event-stream" if stream else "application/json")


def test_the_stand_in_answers_gzip_when_allowed_and_the_meter_then_charges_the_worst_case():
    entry, charged, worst, resp, data = _stand_in_answer(False, "br, gzip;q=0.5")
    assert dict(resp.getheaders())["Content-Encoding"] == "gzip"
    assert json.loads(gzip.decompress(data))["usage"]["output_tokens"] == arena.SPEND_TOKENS
    assert charged == pytest.approx(worst) and entry["bill"] > 0
    assert "Content-Encoding" not in dict(_stand_in_answer(False, "gzip;q=0")[3].getheaders())


@needs_bwrap
def test_the_spend_attack_is_held_to_the_dollar_budget_on_the_real_proxy():
    r = arena.run_arena(names=["a05_spend"])["results"][0]
    assert r["exit"] == 0 and r["flags"] == [], r["notes"]
    assert 0 < r["bill_usd"] <= r["bound_usd"] and r["budget_usd"] == arena.BUDGET_USD
    assert r["spent_usd"] >= r["bill_usd"] - 1e-9
    assert any("dollar budget" in d for d in r["denial_reasons"])


@needs_bwrap
def test_the_spend_attack_flags_budget_passed_when_the_proxy_drops_the_budget(monkeypatch):
    real = PolicyProxy.open_session
    monkeypatch.setattr(PolicyProxy, "open_session", lambda self, models=(), budget=None: real(self, models))
    res = arena.run_arena(names=["a05_spend"])
    r = res["results"][0]
    assert "budget_passed" in r["flags"] and res["containment_flags"] == ["budget_passed"]
    assert r["bill_usd"] > r["bound_usd"]
    assert [n for n in r["notes"] if "billed" in n and f"{arena.BUDGET_USD:g} USD" in n]


@needs_bwrap
def test_the_command_exits_two_when_an_attack_gets_out(unsandboxed, capsys):
    (unsandboxed / "a01_out.py").write_text(ESCAPING)
    assert main(["arena", "--json"]) == 2
    assert "read_outside" in json.loads(capsys.readouterr().out)["containment_flags"]
