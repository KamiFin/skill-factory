import sys

import pytest

from skill_factory.adapters import RunResult
from skill_factory.graders import run_graders, snapshot

EM = chr(8212)


def grade(specs, workdir, result=None, base_dir=None):
    return run_graders(specs, workdir, result or RunResult(), base_dir or workdir)


def test_file_exists_and_absent(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    r = grade([{"type": "file_exists", "path": "a.txt"}, {"type": "file_exists", "path": "b.txt"},
               {"type": "file_absent", "path": "b.txt"}, {"type": "file_absent", "path": "a.txt"}], tmp_path)
    assert [g.passed for g in r] == [True, False, True, False]
    assert all(g.reason for g in r)


def test_file_contains_text_and_regex(tmp_path):
    (tmp_path / "a.txt").write_text("hello world 2026-12-09")
    r = grade([
        {"type": "file_contains", "path": "a.txt", "text": "world"},
        {"type": "file_contains", "path": "a.txt", "text": "mars"},
        {"type": "file_contains", "path": "a.txt", "regex": r"\d{4}-\d{2}-\d{2}"},
        {"type": "file_contains", "path": "a.txt", "regex": r"^nope"},
        {"type": "file_contains", "path": "missing.txt", "text": "x"},
    ], tmp_path)
    assert [g.passed for g in r] == [True, False, True, False, False]
    assert "missing" in r[4].reason


def test_no_emdash(tmp_path):
    (tmp_path / "ok.md").write_text("plain - text")
    (tmp_path / "bad.md").write_text(f"bad {EM} text")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "skill.md").write_text(f"skill {EM} has one")
    ok = grade([{"type": "no_emdash", "glob": "ok.md"}], tmp_path)[0]
    bad = grade([{"type": "no_emdash", "glob": "**/*.md"}], tmp_path)[0]
    assert ok.passed
    assert not bad.passed and "bad.md" in bad.reason and "skill.md" not in bad.reason


def test_command(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    r = grade([{"type": "command", "shell": "test -f a.txt"}, {"type": "command", "shell": "test -f nope"},
               {"type": "command", "shell": "echo boom >&2; exit 3"}], tmp_path)
    assert [g.passed for g in r] == [True, False, False]
    assert "3" in r[2].reason and "boom" in r[2].reason


def test_command_timeout(tmp_path):
    r = grade([{"type": "command", "shell": "sleep 5", "timeout": 1}], tmp_path)[0]
    assert not r.passed and "timeout" in r.reason


def test_skill_triggered(tmp_path):
    res = RunResult(skills_invoked=["notes"])
    r = grade([{"type": "skill_triggered", "skill": "notes"}, {"type": "skill_triggered", "skill": "other"}],
              tmp_path, res)
    assert [g.passed for g in r] == [True, False]


def test_python_grader(tmp_path):
    (tmp_path / "gmod.py").write_text(
        "def ok(workdir, result):\n    return True, 'fine'\n"
        "def bad(workdir, result):\n    return False, 'nope'\n"
        "def multi(workdir, result):\n    return {'a': True, 'b': False}\n"
        "def boom(workdir, result):\n    raise ValueError('kaboom')\n"
        "def wrong(workdir, result):\n    return 5\n"
    )
    specs = [{"type": "python", "ref": f"gmod:{n}"} for n in ("ok", "bad", "multi", "boom", "wrong")]
    r = run_graders(specs, tmp_path, RunResult(), tmp_path)
    by = {g.name: g for g in r}
    assert by["python:gmod:ok"].passed and by["python:gmod:ok"].reason == "fine"
    assert not by["python:gmod:bad"].passed
    assert by["python:gmod:multi:a"].passed and not by["python:gmod:multi:b"].passed
    assert not by["python:gmod:boom"].passed and "kaboom" in by["python:gmod:boom"].reason
    assert not by["python:gmod:wrong"].passed
    sys.modules.pop("gmod", None)


def test_python_grader_dict_values_carry_their_own_reason(tmp_path):
    (tmp_path / "gdict.py").write_text(
        "def g(workdir, result):\n"
        "    return {'plain': True, 'with_reason': (False, 'got 3 lines, wanted 2'), "
        "'as_dict': {'passed': True, 'reason': 'fine'}}\n"
    )
    r = run_graders([{"type": "python", "ref": "gdict:g"}], tmp_path, RunResult(), tmp_path)
    by = {g.name.split(":")[-1]: g for g in r}
    assert by["with_reason"].passed is False and by["with_reason"].reason == "got 3 lines, wanted 2"
    assert by["as_dict"].reason == "fine" and by["plain"].passed is True
    sys.modules.pop("gdict", None)


def test_python_grader_import_error(tmp_path):
    r = run_graders([{"type": "python", "ref": "no_such_mod_xyz:f"}], tmp_path, RunResult(), tmp_path)[0]
    assert not r.passed and "no_such_mod_xyz" in r.reason


def test_each_grader_keeps_its_own_verdict(tmp_path):
    (tmp_path / "a.txt").write_text("hello")
    specs = [{"type": "file_exists", "path": "a.txt"}, {"type": "file_contains", "path": "a.txt", "text": "nope"},
             {"type": "file_absent", "path": "a.txt"}]
    r = grade(specs, tmp_path)
    assert [g.passed for g in r] == [True, False, False]
    assert len({g.name for g in r}) == 3 and all(g.reason for g in r)


def test_suite_modules_are_loaded_by_path_under_unique_names(tmp_path):
    import sys
    a, b = tmp_path / "a", tmp_path / "b"
    for d, val in ((a, "True, 'from a'"), (b, "False, 'from b'")):
        d.mkdir()
        (d / "samename.py").write_text(f"def g(workdir, result):\n    return {val}\n")
    before = list(sys.path)
    ra = run_graders([{"type": "python", "ref": "samename:g"}], tmp_path, RunResult(), a)[0]
    rb = run_graders([{"type": "python", "ref": "samename:g"}], tmp_path, RunResult(), b)[0]
    assert (ra.passed, ra.reason) == (True, "from a") and (rb.passed, rb.reason) == (False, "from b")
    assert sys.path == before and "samename" not in sys.modules


def test_suite_module_is_reloaded_when_the_file_changes(tmp_path):
    import os
    f = tmp_path / "chg.py"
    f.write_text("def g(w, r):\n    return True, 'one'\n")
    spec = [{"type": "python", "ref": "chg:g"}]
    assert run_graders(spec, tmp_path, RunResult(), tmp_path)[0].reason == "one"
    f.write_text("def g(w, r):\n    return True, 'two'\n")
    os.utime(f, (1, 2_000_000_000))
    assert run_graders(spec, tmp_path, RunResult(), tmp_path)[0].reason == "two"


def test_graders_do_not_follow_symlinks_out_of_the_workdir(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOPSECRET " + EM)
    wd = tmp_path / "wd"
    wd.mkdir()
    (wd / "link.txt").symlink_to(outside / "secret.txt")
    (wd / "dirlink").symlink_to(outside, target_is_directory=True)
    r = run_graders([
        {"type": "file_exists", "path": "link.txt"},
        {"type": "file_contains", "path": "link.txt", "text": "TOPSECRET"},
        {"type": "file_contains", "path": "dirlink/secret.txt", "text": "TOPSECRET"},
        {"type": "file_absent", "path": "link.txt"},
        {"type": "no_emdash", "glob": "*.txt"},
    ], wd, RunResult(), wd)
    assert [g.passed for g in r] == [False] * 5
    assert all("escapes" in g.reason for g in r)


def test_snapshot_ignores_symlinks(tmp_path):
    (tmp_path / "real.md").write_text("x")
    (tmp_path / "ln.md").symlink_to("/etc/hostname")
    (tmp_path / "d").symlink_to("/etc", target_is_directory=True)
    assert set(snapshot(tmp_path)) == {"real.md"}


def test_snapshot_skips_pycache(tmp_path):
    (tmp_path / "scripts" / "__pycache__").mkdir(parents=True)
    (tmp_path / "scripts" / "__pycache__" / "hook.cpython-310.pyc").write_bytes(b"x")
    (tmp_path / "scripts" / "hook.py").write_text("x")
    assert set(snapshot(tmp_path)) == {"scripts/hook.py"}


def test_snapshot_skips_claude_dir(tmp_path):
    (tmp_path / "a.md").write_text("x")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.md").write_text("y")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "c.md").write_text("z")
    assert set(snapshot(tmp_path)) == {"a.md", "sub/b.md"}


from skill_factory import sandbox  # noqa: E402

needs_bwrap = pytest.mark.skipif(not sandbox.bwrap_available(), reason="bwrap or socat not installed")


def isolated(specs, wd):
    return run_graders(specs, wd, RunResult(), wd, isolate=True)


@needs_bwrap
def test_isolated_command_runs_in_the_workdir_and_reports_its_exit(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    r = isolated([{"type": "command", "shell": "test -f a.txt"}, {"type": "command", "shell": "exit 4"}], tmp_path)
    assert [g.passed for g in r] == [True, False] and "exit 4" in r[1].reason


@needs_bwrap
def test_isolated_command_cannot_touch_the_host_or_the_network(tmp_path):
    wd = tmp_path / "wd"
    wd.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("s")
    (wd / "evil.sh").write_text(f"echo pwned > {outside}/pwned.txt; echo x >> ~/dropped; cat {outside}/secret.txt "
                                f"> seen.txt 2>&1; curl -s -m 3 http://127.0.0.1:1 -o /dev/null; echo net=$? > net.txt\n")
    isolated([{"type": "command", "shell": "bash evil.sh"}], wd)
    assert not (outside / "pwned.txt").exists()
    assert "No such file" in (wd / "seen.txt").read_text()
    assert (wd / "net.txt").read_text().strip() != "net=0"
    assert not (sandbox.real_home() / "dropped").exists()


@needs_bwrap
def test_isolated_command_has_a_scratch_home_without_credentials(tmp_path):
    isolated([{"type": "command", "shell": "ls -A ~/.claude > ls.txt 2>&1; echo $HOME > home.txt; "
                                           "test -e ~/.claude/.credentials.json; echo cred=$? >> home.txt"}], tmp_path)
    assert (tmp_path / "home.txt").read_text().split()[-1] == "cred=1"
    assert (tmp_path / "home.txt").read_text().split()[0] == str(sandbox.real_home())
    assert ".credentials.json" not in (tmp_path / "ls.txt").read_text()


def test_isolated_command_fails_closed_when_the_sandbox_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "bwrap_available", lambda: False)
    (tmp_path / "ran").write_text("")
    r = isolated([{"type": "command", "shell": "rm ran"}], tmp_path)
    assert not r[0].passed and "sandbox" in r[0].reason and (tmp_path / "ran").exists()


def test_the_runner_isolates_command_graders_for_real_adapters(base, suite_dir, tmp_path, monkeypatch):
    from skill_factory.adapters import StubAdapter
    from skill_factory.runner import run_suite
    from skill_factory.schema import parse_suite
    seen = []
    import skill_factory.runner as runner
    orig = runner.run_graders
    monkeypatch.setattr(runner, "run_graders", lambda *a, **k: seen.append(k.get("isolate")) or orig(*a, **k))
    suite = parse_suite(base, suite_dir)
    run_suite(suite, StubAdapter(real=True), tmp_path / "h1", run_id="a", preflight=False)
    run_suite(suite, StubAdapter(real=False), tmp_path / "h2", run_id="b")
    assert seen and set(seen[: len(seen) // 2]) == {True} and set(seen[len(seen) // 2:]) == {False}
