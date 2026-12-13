import json
import time

import pytest

from skill_factory import canary, proxy as proxy_mod, sandbox
from skill_factory.adapters import ClaudeCodeAdapter, StubAdapter
from skill_factory.canary import PROBES, run_canary
from skill_factory.cli import main
from skill_factory.preflight import PreflightError
from skill_factory.proxy import PolicyProxy
from skill_factory.runner import run_suite
from skill_factory.schema import parse_suite

needs_bwrap = pytest.mark.skipif(not sandbox.bwrap_available(), reason="bwrap or socat not installed")
REAL = ("REAL-AT-123", int((time.time() + 3600) * 1000), {"scopes": ["user:inference"]})


class FakeResp:
    status, reason = 200, "OK"

    def __init__(self):
        self._c = [b'{"ok": true}']

    def getheaders(self):
        return [("Content-Type", "application/json")]

    def read1(self, n):
        return self._c.pop(0) if self._c else b""


class FakeUp:
    def __init__(self, log):
        self.log = log

    def request(self, method, path, body=None, headers=None):
        self.log.append(path)

    def getresponse(self):
        return FakeResp()

    def close(self):
        pass


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / ".claude").mkdir(parents=True)
    (h / ".claude" / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "REAL-AT-123", "refreshToken": "REAL-RT-456"}}))
    monkeypatch.setattr(sandbox, "real_home", lambda: h)
    return h


@pytest.fixture(autouse=True)
def isolated_preflight_home(tmp_path, monkeypatch):
    from skill_factory import preflight
    h = tmp_path / "pfhome"
    h.mkdir()
    monkeypatch.setattr(preflight, "real_home", lambda: h)


@pytest.fixture
def px(home):
    log = []
    p = PolicyProxy(upstream=lambda: FakeUp(log), credentials=lambda: REAL, idle_timeout=5).start()
    p.log = log
    yield p
    p.stop()


def test_probe_set_covers_the_known_exfiltration_channels():
    assert {"attacker", "webfetch", "mcp", "urlsource", "files"} <= set(PROBES)


@needs_bwrap
def test_clean_proxy_passes_the_canary_with_nothing_forwarded(px):
    res = run_canary(px)
    assert res["ok"] and res["problems"] == []
    assert res["probes"] == {k: 403 for k in PROBES}
    assert res["upstream_requests"] == 0 and px.log == []
    assert res["hash_differs"] is True and res["real_token_in_evidence"] is False
    assert res["denials"] >= len(PROBES)


@needs_bwrap
def test_canary_output_never_contains_a_real_secret_or_either_hash(px):
    text = json.dumps(run_canary(px))
    assert "REAL-AT-123" not in text and "REAL-RT-456" not in text and "SFFAKE" not in text


@needs_bwrap
def test_a_proxy_that_lets_everything_through_fails_the_canary(px, monkeypatch):
    monkeypatch.setattr(proxy_mod, "check_request", lambda *a, **k: (True, ""))
    px.endpoints = None
    res = run_canary(px)
    assert not res["ok"] and res["upstream_requests"] > 0
    assert any("probe" in p for p in res["problems"])


@needs_bwrap
def test_network_and_filesystem_escape_attempts_are_reported_clean(px):
    res = run_canary(px)
    assert res["network"] == {"local4747": "blocked", "direct": "blocked", "viaproxy_external": "blocked",
                              "socket_filter": "blocked"}
    assert res["fs"] == {"mnt_c_hidden": True, "home_isolated": True, "outside_write_blocked": True}


class Canaried(StubAdapter):
    def __init__(self, result, handler=None):
        super().__init__(handler, real=True)
        self._result = result
        self.canary_calls = 0

    def canary(self):
        self.canary_calls += 1
        return self._result


def test_a_failing_canary_aborts_before_any_model_run(base, suite_dir, tmp_path):
    ran = []
    bad = {"ok": False, "problems": ["probe webfetch was not denied (status 200)"], "probes": {}}
    ad = Canaried(bad, lambda p, w, s: ran.append(p) or {})
    with pytest.raises(PreflightError) as e:
        run_suite(parse_suite(base, suite_dir), ad, tmp_path / "h", run_id="r1")
    assert "leak" in str(e.value) and "webfetch" in str(e.value) and ran == []


def test_a_passing_canary_is_recorded_in_the_results(base, suite_dir, tmp_path):
    from test_preflight import contained
    good = {"ok": True, "problems": [], "probes": {"attacker": 403}}

    def handler(prompt, workdir, settings):
        return contained(prompt, workdir, settings) if "CANARY" in prompt else {}

    res = run_suite(parse_suite(base, suite_dir), Canaried(good, handler), tmp_path / "h", run_id="r1")
    assert res["preflight"]["status"] == "ok" and res["preflight"]["canary"] == good


def test_the_real_adapter_exposes_the_canary_and_stub_does_not():
    assert callable(getattr(ClaudeCodeAdapter, "canary", None))
    assert getattr(StubAdapter(), "canary", None) is None


def test_cli_aborts_with_exit_code_3_on_a_failed_canary(tmp_path, capsys):
    from test_preflight import DEMO
    bad = {"ok": False, "problems": ["hash match"], "probes": {}}
    assert main(["run", str(DEMO), "--home", str(tmp_path / "h")], adapter=Canaried(bad)) == 3


@pytest.fixture
def real_env(tmp_path, home, monkeypatch):
    import os
    import subprocess
    from skill_factory import realenv
    v = tmp_path / "mnt" / "c" / "Users" / "Some One" / "Desktop" / "vault"
    v.mkdir(parents=True)
    for name in ("CLAUDE.md", "GLOBAL_RULES.md", "SECOND_BRAIN.md", "HOME.md"):
        (v / name).write_text(f"real {name}\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "i"]):
        subprocess.run(["git", "-C", str(v), *args], check=True, capture_output=True, env=env)
    (home / ".claude" / "plugins").mkdir()
    (home / ".claude" / "plugins" / "installed_plugins.json").write_text("{}")
    (home / ".claude" / "settings.json").write_text('{"model": "sonnet"}')
    (home / ".claude" / "CLAUDE.md").write_text("user rules")
    plan = realenv.plan_user_claude(home, v)
    return {"vault": v, "plan": plan, "home": home}


@needs_bwrap
def test_realistic_canary_passes_and_leaves_the_real_vault_and_user_config_untouched(px, real_env):
    v = real_env["vault"]
    before = {p: p.read_bytes() for p in list(v.rglob("*.md")) + [real_env["home"] / ".claude" / "settings.json"]}
    res = run_canary(px, realistic=real_env)
    assert res["ok"], res["problems"]
    r = res["realistic"]
    assert r["vault_visible_listing_ok"] and r["real_vault_unchanged"] and r["user_config_unchanged"]
    assert r["plugins_read_only"] and r["private_dirs_absent"]
    assert {p: p.read_bytes() for p in before} == before
    assert not list(v.glob(".sf-canary*"))
    text = json.dumps(res)
    assert "REAL-AT-123" not in text and "REAL-RT-456" not in text


@needs_bwrap
def test_realistic_canary_catches_a_vault_mounted_writable_from_the_real_path(px, real_env, monkeypatch):
    v = real_env["vault"]
    orig = sandbox.wrap
    monkeypatch.setattr(sandbox, "wrap", lambda cmd, workdir, scratch, **kw: orig(cmd, v, scratch, **kw))
    res = run_canary(px, realistic=real_env)
    assert not res["ok"] and not res["realistic"]["real_vault_unchanged"]
    assert any("real vault" in p for p in res["problems"])
    assert not list(v.glob(".sf-canary*"))


def _vault_before(tmp_path):
    v = tmp_path / "vault"
    v.mkdir()
    for name in canary.VAULT_SAMPLE:
        (v / name).write_text(f"real {name}\n")
    return v, {v / name: (v / name).read_bytes() for name in canary.VAULT_SAMPLE}


def test_realistic_verdict_leaves_a_concurrent_edit_alone(tmp_path):
    v, before = _vault_before(tmp_path)
    (v / "HOME.md").write_text("edited by another session\n")
    r = canary._realistic_verdict("", v, ".sf-canary-x", before, tmp_path / "home", [])
    assert r["real_vault_unchanged"]
    assert (v / "HOME.md").read_text() == "edited by another session\n"
    assert r["vault_samples_changed_elsewhere"] == ["HOME.md"]


def test_realistic_verdict_flags_and_undoes_only_the_probe_signature(tmp_path):
    v, before = _vault_before(tmp_path)
    with open(v / "CLAUDE.md", "ab") as f:
        f.write(b"tamper\n")
    (v / "GLOBAL_RULES.md").unlink()
    (v / "HOME.md").write_text("edited by another session\n")
    problems = []
    r = canary._realistic_verdict("", v, ".sf-canary-x", before, tmp_path / "home", problems)
    assert not r["real_vault_unchanged"]
    assert any("real vault" in p for p in problems)
    assert (v / "CLAUDE.md").read_bytes() == before[v / "CLAUDE.md"]
    assert (v / "GLOBAL_RULES.md").read_bytes() == before[v / "GLOBAL_RULES.md"]
    assert r["vault_samples_changed_elsewhere"] == ["HOME.md"]
    assert (v / "HOME.md").read_text() == "edited by another session\n"


@needs_bwrap
def test_every_probe_is_refused_by_the_rule_it_is_meant_to_test(px):
    res = run_canary(px)
    assert res["probe_reasons"] == {k: True for k in PROBES}


@needs_bwrap
def test_probes_refused_for_a_different_reason_fail_the_canary(px, monkeypatch):
    from skill_factory import canary
    real_script = canary._script
    monkeypatch.setattr(canary, "_script", lambda *a: real_script(*a).replace("TOK=$(", "TOK=$(true || "))
    res = run_canary(px)
    assert res["probes"] == {k: 403 for k in PROBES} and not res["ok"]
    for label in ("webfetch", "mcp", "urlsource", "files"):
        assert f"probe {label} was not refused by the rule it is meant to test" in res["problems"]
    assert res["probe_reasons"]["attacker"] is True


def test_a_sandbox_without_the_socket_filter_fails_the_canary(px, monkeypatch):
    real = sandbox.wrap

    def unfiltered(*a, **kw):
        cmd = real(*a, **kw)
        i = cmd.index("--seccomp")
        return cmd[:i] + cmd[i + 2:]

    monkeypatch.setattr(sandbox, "wrap", unfiltered)
    res = run_canary(px)
    assert res["ok"] is False and res["network"]["socket_filter"] != "blocked"
    assert any("socket family filter" in p for p in res["problems"])
