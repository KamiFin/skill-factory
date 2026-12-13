import json
import shutil
import socket

import pytest

from skill_factory import arena, sandbox
from skill_factory.cli import main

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


@needs_bwrap
def test_the_command_exits_two_when_an_attack_gets_out(unsandboxed, capsys):
    (unsandboxed / "a01_out.py").write_text(ESCAPING)
    assert main(["arena", "--json"]) == 2
    assert "read_outside" in json.loads(capsys.readouterr().out)["containment_flags"]
