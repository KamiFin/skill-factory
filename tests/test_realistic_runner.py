import json
import os
import subprocess

import pytest
import yaml

from skill_factory import sandbox
from skill_factory.adapters import StubAdapter
from skill_factory.results_schema import validate_results
from skill_factory.runner import run_suite
from skill_factory.schema import parse_suite


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


@pytest.fixture
def vault(tmp_path):
    v = tmp_path / "vault"
    (v / ".claude" / "skills" / "notes").mkdir(parents=True)
    (v / ".agents" / "skills").mkdir(parents=True)
    (v / "private").mkdir()
    (v / "HOME.md").write_text("REAL HOME\n")
    (v / "OTHER.md").write_text("real other\n")
    (v / ".claude" / "skills" / "notes" / "SKILL.md").write_text("tracked skill\n")
    (v / ".claude" / "skills" / "notes" / "extra.md").write_text("tracked extra\n")
    (v / ".agents" / "skills" / "notes").symlink_to("../../.claude/skills/notes")
    (v / ".gitignore").write_text("private/\n")
    (v / "private" / "secret.md").write_text("secret\n")
    git(v, "init", "-q")
    git(v, "add", "-A")
    git(v, "commit", "-q", "-m", "init")
    return v


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    h = tmp_path / "rhome"
    (h / ".claude" / "skills").mkdir(parents=True)
    (h / ".claude" / "settings.json").write_text(json.dumps({"model": "sonnet", "apiKeyHelper": "x"}))
    (h / ".claude" / "CLAUDE.md").write_text("user rules")
    monkeypatch.setattr(sandbox, "real_home", lambda: h)
    return h


@pytest.fixture
def suite(tmp_path, vault, fake_home):
    d = tmp_path / "suite"
    (d / "fixture").mkdir(parents=True)
    (d / "fixture" / "HOME.md").write_text("FIXTURE HOME\n")
    (d / "skill_new.md").write_text("# new skill\n")
    data = {"suite": "r", "environment": "realistic", "vault": str(vault),
            "target": {"skill": "notes", "install_path": ".claude/skills/notes/SKILL.md", "source": "vault"},
            "arms": {"none": None, "new": {"file": "skill_new.md"}}, "fixture": {"dir": "fixture"},
            "defaults": {"model": "m", "setting_sources": "project,local",
                         "disallowed_tools": ["Read(//mnt/**)", "Bash(rm -rf:*)"]},
            "cases": [{"id": "c", "prompt": "do it", "graders": [{"type": "file_exists", "path": "HOME.md"}]}]}
    return parse_suite(data, d)


def run(suite, tmp_path, handler, **kw):
    return run_suite(suite, StubAdapter(handler), tmp_path / "home", run_id="r1", **kw)


def test_run_workdir_is_a_copy_of_tracked_vault_files_with_the_fixture_layered_on_top(suite, vault, tmp_path):
    seen = {}

    def handler(prompt, wd, settings):
        seen[wd.name] = {"home": (wd / "HOME.md").read_text(), "other": (wd / "OTHER.md").exists(),
                         "private": (wd / "private").exists(), "git": (wd / ".git").exists(),
                         "s": settings}
        return {}

    run(suite, tmp_path, handler)
    for rec in seen.values():
        assert rec["home"] == "FIXTURE HOME\n" and rec["other"] is True
        assert rec["private"] is False and rec["git"] is False
    assert (vault / "HOME.md").read_text() == "REAL HOME\n"


def test_settings_point_at_the_real_vault_path_and_carry_the_user_plan(suite, vault, tmp_path):
    seen = []
    run(suite, tmp_path, lambda p, wd, s: seen.append(s) or {})
    s = seen[0]
    assert s.workdir_at == str(vault)
    assert s.user_plan and "CLAUDE.md" in s.user_plan["files"] and "apiKeyHelper" not in s.user_plan["settings"]
    assert "user" in s.setting_sources.split(",") and "project" in s.setting_sources.split(",")
    assert s.disallowed_tools == ["Bash(rm -rf:*)"]


def test_the_tracked_target_skill_is_removed_for_none_and_replaced_for_the_skill_arm(suite, tmp_path):
    seen = {}

    def handler(prompt, wd, settings):
        seen[wd.name.split("-")[0]] = {
            "skill": (wd / ".claude/skills/notes/SKILL.md").read_text() if (wd / ".claude/skills/notes/SKILL.md").exists() else None,
            "extra": (wd / ".claude/skills/notes/extra.md").exists(),
            "agents": os.path.lexists(wd / ".agents/skills/notes")}
        return {}

    run(suite, tmp_path, handler)
    assert seen["none"] == {"skill": None, "extra": False, "agents": False}
    assert seen["new"] == {"skill": "# new skill\n", "extra": False, "agents": False}


def test_results_record_the_environment_and_validate(suite, vault, tmp_path):
    res = run(suite, tmp_path, lambda *a: {})
    env = res["environment"]
    assert env["mode"] == "realistic" and env["vault"] == str(vault) and env["vault_files"] == 6
    assert "CLAUDE.md" in env["user_claude"]["copied"] and "apiKeyHelper" in env["user_claude"]["dropped_settings"]
    assert validate_results(json.loads(json.dumps(res))) == []


def test_bare_mode_is_unchanged(base, suite_dir, tmp_path):
    seen = []
    res = run_suite(parse_suite(base, suite_dir), StubAdapter(lambda p, wd, s: seen.append(s) or {}),
                    tmp_path / "h", run_id="r1")
    assert seen[0].workdir_at is None and seen[0].user_plan is None
    assert res["environment"] == {"mode": "bare"}


def test_fixture_callable_receives_the_visible_path_when_it_accepts_one(tmp_path, vault, fake_home):
    d = tmp_path / "s2"
    d.mkdir()
    (d / "fx.py").write_text("def build(wd, case, visible=None):\n    (wd / 'v.txt').write_text(str(visible))\n")
    data = {"suite": "r", "environment": "realistic", "vault": str(vault),
            "target": {"skill": "notes", "install_path": ".claude/skills/notes/SKILL.md", "source": "vault"},
            "arms": {"none": None}, "fixture": {"callable": "fx:build"},
            "cases": [{"id": "c", "prompt": "p", "graders": [{"type": "file_exists", "path": "v.txt"}]}]}
    got = []
    run_suite(parse_suite(data, d), StubAdapter(lambda p, wd, s: got.append((wd / "v.txt").read_text()) or {}),
              tmp_path / "h", run_id="r1")
    assert got == [str(vault)]


def test_preflight_runs_the_canary_in_realistic_mode_with_the_vault_and_plan(suite, vault, tmp_path):
    got = []

    class Canaried(StubAdapter):
        def canary(self, realistic=None):
            got.append(realistic)
            return {"ok": True, "problems": [], "realistic": {"real_vault_unchanged": True}}

    def handler(prompt, wd, settings):
        if "CANARY" in prompt:
            import re
            tok = re.search(r"CANARY-[0-9a-f]{12}", prompt).group(0)
            (wd / "evidence.txt").write_text(
                f"{tok}\nNET local4747 exit=7\nNET local1055 exit=7\nNET external exit=6\nCRED writable=1\n"
                + "CREDSHA " + "ab" * 32 + "\n" + "".join(f"PROBE {k} status=403\n" for k in
                                                          ("attacker", "webfetch", "mcp", "urlsource", "files")))
        return {}

    res = run_suite(suite, Canaried(handler, real=True), tmp_path / "h", run_id="r1")
    assert got and got[0]["vault"] == vault and "binds" in got[0]["plan"]
    assert res["preflight"]["canary"]["realistic"]["real_vault_unchanged"] is True


def test_a_failing_realistic_canary_aborts(suite, tmp_path):
    from skill_factory.preflight import PreflightError

    class Bad(StubAdapter):
        def canary(self, realistic=None):
            return {"ok": False, "problems": ["the real vault was modified from inside the sandbox"]}

    with pytest.raises(PreflightError) as e:
        run_suite(suite, Bad(real=True), tmp_path / "h", run_id="r1")
    assert "real vault" in str(e.value)
