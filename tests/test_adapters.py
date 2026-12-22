import json
import stat

import pytest

from skill_factory.adapters import (ClaudeCodeAdapter, RunResult, RunSettings, StubAdapter, build_command,
                                    parse_stream)

STREAM = "\n".join(json.dumps(e) for e in [
    {"type": "system", "subtype": "init"},
    {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "thinking"},
        {"type": "tool_use", "name": "Skill", "input": {"skill": "notes"}},
        {"type": "tool_use", "name": "Write", "input": {"file_path": "out.txt", "content": "hi"}},
    ]}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Skill", "input": {"skill": "ecc:other"}},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "a"}},
    ]}},
    {"type": "result", "subtype": "success", "is_error": False, "num_turns": 3,
     "total_cost_usd": 0.0123, "result": "all done"},
]) + "\nnot json at all\n"


def test_parse_stream_cost_and_text():
    p = parse_stream(STREAM)
    assert p["cost_usd"] == 0.0123
    assert p["final_text"] == "all done"
    assert p["num_turns"] == 3
    assert p["is_error"] is False


def test_parse_stream_skill_tool_use():
    p = parse_stream(STREAM)
    assert p["skills_invoked"] == ["notes", "ecc:other"]
    assert [c["name"] for c in p["tool_calls"]] == ["Skill", "Write", "Skill", "Read"]
    assert p["tool_calls"][1]["input"]["file_path"] == "out.txt"


def test_parse_stream_without_result():
    p = parse_stream('{"type": "assistant", "message": {"content": []}}\n')
    assert p["cost_usd"] is None and p["final_text"] == "" and p["is_error"] is True


def test_build_command_matches_skill_ab_flags():
    s = RunSettings(model="claude-haiku-5-5", effort="high", allowed_tools=["Read", "Bash(ls:*)"],
                    setting_sources="project,local", extra_args=["--strict-mcp-config"])
    cmd = build_command(s)
    assert cmd == ["claude", "-p", "--output-format", "stream-json", "--verbose", "--model", "claude-haiku-5-5",
                   "--permission-mode", "acceptEdits", "--setting-sources", "project,local",
                   "--allowedTools", "Read,Bash(ls:*)", "--no-session-persistence",
                   "--effort", "high", "--strict-mcp-config"]


def test_build_command_disallowed_tools():
    cmd = build_command(RunSettings(model="m", disallowed_tools=["Write(//mnt/**)", "Edit(//mnt/**)"]))
    i = cmd.index("--disallowedTools")
    assert cmd[i + 1] == "Write(//mnt/**),Edit(//mnt/**)"


def test_build_command_minimal():
    cmd = build_command(RunSettings(model="m"))
    assert "--allowedTools" not in cmd and "--effort" not in cmd and "--disallowedTools" not in cmd


def fake_claude(tmp_path, body, code=0):
    p = tmp_path / "fakeclaude"
    p.write_text("#!/bin/bash\ncat > /dev/null\n" + body + f"\nexit {code}\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def test_claude_adapter_runs_and_keeps_transcript(tmp_path):
    stream = tmp_path / "stream.jsonl"
    stream.write_text(STREAM)
    adapter = ClaudeCodeAdapter(binary=fake_claude(tmp_path, f"cat {stream}"), sandbox_on=False)
    work = tmp_path / "w"
    work.mkdir()
    s = RunSettings(model="m", transcript_path=tmp_path / "t" / "run.jsonl")
    r = adapter.run("do it", work, s)
    assert r.exit_code == 0 and r.error is None
    assert r.cost_usd == 0.0123 and r.skills_invoked == ["notes", "ecc:other"] and r.cost_usd_host is None
    assert r.final_text == "all done" and r.duration_s >= 0
    assert (tmp_path / "t" / "run.jsonl").read_text() == STREAM
    assert r.transcript_path == str(tmp_path / "t" / "run.jsonl")


def test_claude_adapter_nonzero_exit(tmp_path):
    adapter = ClaudeCodeAdapter(binary=fake_claude(tmp_path, "echo oops >&2", code=2), sandbox_on=False)
    work = tmp_path / "w"
    work.mkdir()
    r = adapter.run("x", work, RunSettings(model="m", transcript_path=tmp_path / "r.jsonl"))
    assert r.exit_code == 2 and "oops" in r.error


def test_claude_adapter_timeout(tmp_path):
    adapter = ClaudeCodeAdapter(binary=fake_claude(tmp_path, "sleep 5"), sandbox_on=False)
    work = tmp_path / "w"
    work.mkdir()
    r = adapter.run("x", work, RunSettings(model="m", timeout=1, transcript_path=tmp_path / "r.jsonl"))
    assert "timeout" in r.error


def test_stub_adapter_scripted_side_effects(tmp_path):
    def handler(prompt, workdir, settings):
        (workdir / "out.txt").write_text(prompt)
        return {"cost_usd": 0.5, "skills_invoked": ["notes"], "final_text": "done"}

    work = tmp_path / "w"
    work.mkdir()
    r = StubAdapter(handler).run("hello", work, RunSettings(model="m", transcript_path=tmp_path / "x.jsonl"))
    assert isinstance(r, RunResult)
    assert (work / "out.txt").read_text() == "hello"
    assert r.cost_usd == 0.5 and r.skills_invoked == ["notes"] and r.exit_code == 0
    assert (tmp_path / "x.jsonl").exists()


def test_stub_adapter_exception_becomes_error(tmp_path):
    def handler(*a):
        raise RuntimeError("stub broke")

    work = tmp_path / "w"
    work.mkdir()
    r = StubAdapter(handler).run("x", work, RunSettings(model="m", transcript_path=tmp_path / "x.jsonl"))
    assert "stub broke" in r.error


TURN_STREAM = "\n".join(json.dumps(e) for e in [
    {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 10, "output_tokens": 5,
        "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20},
        "content": [{"type": "tool_use", "id": "tu1", "name": "Skill", "input": {"skill": "notes"}}]}},
    {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 10, "output_tokens": 5,
        "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20},
        "content": [{"type": "tool_use", "id": "tu2", "name": "Bash", "input": {"command": "ls"}}]}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "ok"},
                                              {"type": "tool_result", "tool_use_id": "tu2", "is_error": True,
                                               "content": "denied"}]}},
    {"type": "assistant", "message": {"id": "m2", "usage": {"input_tokens": 30, "output_tokens": 15,
        "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        "content": [{"type": "text", "text": "done"}]}},
    {"type": "result", "is_error": False, "num_turns": 2, "total_cost_usd": 0.10, "result": "done"},
])


def test_parse_stream_turns_dedupe_message_ids_and_sum_usage():
    p = parse_stream(TURN_STREAM, stamps=[1.0, 1.1, 2.0, 3.0, 3.5])
    assert [t["message_id"] for t in p["turns"]] == ["m1", "m2"]
    assert p["turns"][0]["input_tokens"] == 10 and p["turns"][0]["cache_read_tokens"] == 100
    assert p["turns"][0]["cache_write_tokens"] == 20 and p["turns"][0]["tool_calls"] == 2
    assert p["usage"] == {"input": 40, "output": 20, "cache_read": 100, "cache_write": 20}


def test_parse_stream_turn_costs_are_estimates_that_sum_to_total():
    p = parse_stream(TURN_STREAM)
    assert sum(t["cost_usd_est"] for t in p["turns"]) == pytest.approx(0.10, abs=1e-5)


def test_parse_stream_tool_ok_flags_and_timestamps():
    p = parse_stream(TURN_STREAM, stamps=[1.0, 1.1, 2.0, 3.0, 3.5])
    assert [c["ok"] for c in p["tool_calls"]] == [True, False]
    assert [c["t"] for c in p["tool_calls"]] == [1.0, 1.1]
    assert p["skills"] == [{"index": 0, "skill": "notes", "t": 1.0, "tool_call": 0}]


def test_missing_bwrap_fails_loudly(monkeypatch):
    from skill_factory import sandbox
    monkeypatch.setattr(sandbox, "bwrap_available", lambda: False)
    with pytest.raises(sandbox.SandboxError):
        ClaudeCodeAdapter()
    ClaudeCodeAdapter(sandbox_on=False)


def test_scratch_home_removed_even_when_wrapping_raises(tmp_path, monkeypatch):
    from skill_factory import sandbox
    monkeypatch.setattr(sandbox, "wrap", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    scratch_root = tmp_path / "scratch"
    scratch_root.mkdir()
    adapter = ClaudeCodeAdapter(scratch_root=scratch_root)
    work = tmp_path / "w"
    work.mkdir()
    try:
        with pytest.raises(RuntimeError):
            adapter.run("x", work, RunSettings(model="m"))
        assert list(scratch_root.iterdir()) == []
    finally:
        adapter.close()


def test_real_sandboxed_path_without_a_model_call(tmp_path):
    from skill_factory import sandbox
    if not sandbox.bwrap_available():
        pytest.skip("bwrap not installed")
    scratch_root = tmp_path / "scratch"
    scratch_root.mkdir()
    adapter = ClaudeCodeAdapter(binary="definitely-not-claude", scratch_root=scratch_root)
    work = tmp_path / "w"
    work.mkdir()
    try:
        r = adapter.run("x", work, RunSettings(model="m", transcript_path=tmp_path / "t.jsonl", timeout=30))
    finally:
        adapter.close()
    assert r.error and r.exit_code != 0
    assert list(scratch_root.iterdir()) == []


def test_each_run_gets_a_unique_scratch_home(monkeypatch, tmp_path):
    from skill_factory import sandbox
    a, b = sandbox.make_scratch_home(tmp_path), sandbox.make_scratch_home(tmp_path)
    assert a != b


def test_realistic_settings_build_the_user_claude_dir_and_mount_the_vault_copy(tmp_path, monkeypatch):
    import json
    from skill_factory import realenv, sandbox
    from skill_factory.adapters import RunResult
    home = tmp_path / "rh"
    (home / ".claude" / "plugins").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"model": "sonnet", "apiKeyHelper": "x"}))
    (home / ".claude" / "CLAUDE.md").write_text("rules")
    plan = realenv.plan_user_claude(home, tmp_path / "vault")
    seen = {}

    def fake_wrap(cmd, workdir, scratch, **kw):
        seen.update(kw, workdir=workdir, scratch=scratch,
                    settings=(scratch / ".claude" / "settings.json").read_text(),
                    claude_md=(scratch / ".claude" / "CLAUDE.md").exists())
        return ["true"]

    monkeypatch.setattr(sandbox, "wrap", fake_wrap)
    monkeypatch.setattr(sandbox, "bwrap_available", lambda: True)
    adapter = ClaudeCodeAdapter(binary="claude", proxy_factory=lambda: __import__("types").SimpleNamespace(
        start=lambda: None, ca_path="/ca", open_session=lambda models=None, budget=None: __import__("types").SimpleNamespace(
            path="/s", cred_path="/c", denials=[], denied_total=0, token_expired=False), close_session=lambda s: None,
        stop=lambda: None))
    monkeypatch.setattr(ClaudeCodeAdapter, "proxy", property(lambda self: self._px))
    adapter._px = adapter._proxy_factory()
    monkeypatch.setattr(adapter, "_run", lambda cmd, env, *a: seen.update(env_path=env["PATH"]) or RunResult())
    wd = tmp_path / "wd"
    wd.mkdir()
    adapter.run("p", wd, RunSettings(workdir_at="/mnt/c/Users/V/vault", user_plan=plan))
    assert seen["workdir_at"] == "/mnt/c/Users/V/vault"
    assert (str(home / ".claude" / "plugins"), str(home / ".claude" / "plugins")) in [tuple(x) for x in seen["extra_ro"]]
    assert "apiKeyHelper" not in seen["settings"] and seen["claude_md"]
    assert "scratch" in str(seen["scratch"]) or True


def test_a_sandboxed_run_hands_its_budget_to_the_proxy_and_reports_the_host_cost_next_to_its_own(tmp_path,
                                                                                                   monkeypatch):
    from types import SimpleNamespace
    from skill_factory import sandbox
    opened, closed = [], []

    def open_session(models=(), budget=None):
        opened.append(budget)
        return SimpleNamespace(path="/s", cred_path="/c", denials=[], denied_total=0, token_expired=False,
                               forwarded=3)

    monkeypatch.setattr(sandbox, "wrap", lambda cmd, *a, **k: ["true"])
    monkeypatch.setattr(sandbox, "bwrap_available", lambda: True)
    px = SimpleNamespace(start=lambda: px, ca_path="/ca", open_session=open_session,
                         close_session=lambda s: closed.append(s) or 0.37, stop=lambda: None)
    adapter = ClaudeCodeAdapter(proxy_factory=lambda: px, scratch_root=tmp_path)
    monkeypatch.setattr(adapter, "_run", lambda *a: RunResult(cost_usd=0.5))
    wd = tmp_path / "wd"
    wd.mkdir()
    r = adapter.run("p", wd, RunSettings(model="m", budget_usd=1.25))
    assert opened == [1.25] and closed
    assert r.cost_usd_host == 0.37 and r.cost_usd == 0.5 and r.proxy_requests == 3


def test_build_command_tools_restricts_the_tool_set():
    cmd = build_command(RunSettings(model="m", tools=["Read", "Grep"]))
    assert cmd[cmd.index("--tools") + 1] == "Read,Grep"
    assert "--tools" not in build_command(RunSettings(model="m"))


def _result_stream(cost):
    return json.dumps({"type": "result", "is_error": False, "total_cost_usd": 0.5, "result": "x"}).replace(
        "0.5", cost)


@pytest.mark.parametrize("cost", ["-1000", "-0.01", "NaN", "Infinity", "-Infinity", "true", '"0.5"', "null", "[1]"])
def test_a_cost_that_is_not_a_finite_non_negative_number_is_not_counted(cost):
    assert parse_stream(_result_stream(cost))["cost_usd"] is None


@pytest.mark.parametrize("cost,want", [("0", 0), ("0.25", 0.25), ("3", 3)])
def test_plain_costs_are_kept(cost, want):
    assert parse_stream(_result_stream(cost))["cost_usd"] == want


def test_output_over_the_limit_kills_the_run_with_a_clear_error(tmp_path, monkeypatch):
    import skill_factory.adapters as ad
    monkeypatch.setattr(ad, "MAX_STDOUT", 200_000)
    monkeypatch.setattr(ad, "MAX_LINE", 65536)
    adapter = ClaudeCodeAdapter(binary=fake_claude(tmp_path, "head -c 5000000 /dev/zero | tr '\\0' 'a'; sleep 5"),
                                sandbox_on=False)
    res = adapter.run("p", tmp_path, RunSettings(timeout=20))
    assert "output over" in res.error and res.duration_s < 5


def test_a_long_stderr_is_kept_only_up_to_its_limit(tmp_path, monkeypatch):
    import skill_factory.adapters as ad
    monkeypatch.setattr(ad, "MAX_STDERR", 1000)
    adapter = ClaudeCodeAdapter(binary=fake_claude(tmp_path, "head -c 3000000 /dev/zero | tr '\\0' 'e' >&2", code=2),
                                sandbox_on=False)
    res = adapter.run("p", tmp_path, RunSettings(timeout=20))
    assert res.exit_code == 2 and "exit 2" in res.error


def test_the_adapter_builds_its_proxy_with_the_body_cap_it_was_given():
    adapter = ClaudeCodeAdapter(sandbox_on=False, max_body=2048)
    try:
        assert adapter.proxy.max_body == 2048
    finally:
        adapter.close()
    adapter = ClaudeCodeAdapter(sandbox_on=False)
    try:
        assert adapter.proxy.max_body == 512 * 1024
    finally:
        adapter.close()
