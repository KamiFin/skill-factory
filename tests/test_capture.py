import json

from skill_factory.adapters import StubAdapter
from skill_factory.report import write_outputs
from skill_factory.results_schema import validate_results
from skill_factory.runner import run_suite
from skill_factory.schema import parse_suite

SKILL = ".claude/skills/notes/SKILL.md"


def handler(prompt, workdir, settings):
    (workdir / "out.txt").write_text("x")
    skill = [{"index": 0, "skill": "notes", "t": 1e-6, "tool_call": 0}] if (workdir / SKILL).exists() else []
    calls = [{"id": "a", "name": "Skill", "input": {"skill": "notes"}, "ok": True, "t": 1e-6, "turn": 0},
             {"id": "b", "name": "Write", "input": {"file_path": "out.txt", "content": "x" * 500}, "ok": False,
              "t": 2e-6, "turn": 1}] if skill else \
        [{"id": "b", "name": "Write", "input": {"file_path": "out.txt"}, "ok": True, "t": 2e-6, "turn": 0}]
    return {
        "cost_usd": 0.02, "tool_calls": calls, "skills": skill, "skills_invoked": [s["skill"] for s in skill],
        "turns": [{"index": 0, "message_id": "m1", "t": 0.4, "input_tokens": 10, "output_tokens": 5,
                   "cache_read_tokens": 100, "cache_write_tokens": 20, "cost_usd_est": 0.01, "tool_calls": 1},
                  {"index": 1, "message_id": "m2", "t": 1.4, "input_tokens": 12, "output_tokens": 6,
                   "cache_read_tokens": 110, "cache_write_tokens": 0, "cost_usd_est": 0.01, "tool_calls": 1}],
        "usage": {"input": 22, "output": 11, "cache_read": 210, "cache_write": 20},
    }


def do_run(base, suite_dir, tmp_path, **kw):
    suite = parse_suite(base, suite_dir)
    return suite, run_suite(suite, StubAdapter(handler), tmp_path / "home", run_id="r1", **kw)


def run_of(res, arm):
    return next(r for r in res["runs"] if r["arm"] == arm)


def test_results_validate_against_schema(base, suite_dir, tmp_path):
    _, res = do_run(base, suite_dir, tmp_path, runs=2)
    assert validate_results(json.loads(json.dumps(res))) == []


def test_event_list_complete_for_skill_arm(base, suite_dir, tmp_path):
    _, res = do_run(base, suite_dir, tmp_path)
    ev = run_of(res, "new")["events"]
    assert [e["type"] for e in ev] == ["fixture_built", "skill_installed", "run_started", "tool_call",
                                       "skill_invoked", "tool_call", "run_finished", "graded"]
    assert [e["seq"] for e in ev] == list(range(len(ev)))
    assert all(e["ts"].endswith("+00:00") and isinstance(e["t"], float) for e in ev)
    installed = next(e for e in ev if e["type"] == "skill_installed")
    assert installed["installed"] is True and len(installed["sha"]) == 40
    call = [e for e in ev if e["type"] == "tool_call"]
    assert [(c["name"], c["ok"]) for c in call] == [("Skill", True), ("Write", False)]
    skill_ev = next(e for e in ev if e["type"] == "skill_invoked")
    assert skill_ev["skill"] == "notes" and skill_ev["order"] == 0 and skill_ev["tool_call"] == 0
    assert next(e for e in ev if e["type"] == "graded")["passed"] is True


def test_event_list_for_none_arm(base, suite_dir, tmp_path):
    _, res = do_run(base, suite_dir, tmp_path)
    ev = run_of(res, "none")["events"]
    assert [e["type"] for e in ev] == ["fixture_built", "skill_installed", "run_started", "tool_call",
                                       "run_finished", "graded"]
    assert next(e for e in ev if e["type"] == "skill_installed")["installed"] is False


def test_run_record_fields(base, suite_dir, tmp_path):
    _, res = do_run(base, suite_dir, tmp_path)
    r = run_of(res, "new")
    assert r["prompt"] == "write the file"
    assert len(r["skill_sha"]) == 40 and run_of(res, "none")["skill_sha"] is None
    assert r["agent"]["adapter"] == "StubAdapter" and r["agent"]["agent"] == "stub"
    assert r["agent"]["model"] == "claude-haiku-5-5" and r["agent"]["effort"] == "high"
    assert set(r["phases"]) == {"fixture_build_s", "skill_install_s", "run_s", "grade_s", "total_s"}
    assert r["phases"]["total_s"] >= r["phases"]["run_s"]
    assert [s["skill"] for s in r["skills"]] == ["notes"]
    assert [(c["name"], c["ok"]) for c in r["tool_calls"]] == [("Skill", True), ("Write", False)]
    assert len(r["tool_calls"][1]["input_summary"]) <= 203
    assert r["turns"][0]["cache_read_tokens"] == 100 and r["turns"][0]["cost_usd_est"] == 0.01
    assert r["tokens"] == {"input": 22, "output": 11, "cache_read": 210, "cache_write": 20}
    assert r["graders"][0]["reason"]


def test_arm_sources_and_agent_in_results(base, suite_dir, tmp_path):
    _, res = do_run(base, suite_dir, tmp_path)
    assert res["arm_sources"]["none"] is None and res["arm_sources"]["new"]["kind"] == "file"
    assert res["agent"]["adapter"] == "StubAdapter" and res["schema_version"] == 5


def test_errored_run_still_has_lifecycle_events_and_phases(base, suite_dir, tmp_path):
    def boom(*a):
        raise RuntimeError("x")

    suite = parse_suite(base, suite_dir)
    res = run_suite(suite, StubAdapter(boom), tmp_path / "home", run_id="r1")
    r = res["runs"][0]
    assert r["status"] == "error" and r["phases"]["total_s"] >= 0
    assert [e["type"] for e in r["events"]][-1] == "graded"


def test_results_json_written_is_plain_json(base, suite_dir, tmp_path):
    suite, res = do_run(base, suite_dir, tmp_path)
    out = write_outputs(suite, res)
    loaded = json.loads((out / "results.json").read_text())
    assert validate_results(loaded) == []


def test_validator_flags_a_broken_record(base, suite_dir, tmp_path):
    _, res = do_run(base, suite_dir, tmp_path)
    res["runs"][0]["events"].pop(0)
    res["runs"][1].pop("prompt")
    problems = validate_results(res)
    assert len(problems) >= 2


def test_a_schema_5_record_without_the_host_cost_keys_is_reported(base, suite_dir, tmp_path):
    _, res = do_run(base, suite_dir, tmp_path)
    assert res["schema_version"] == 5 and validate_results(json.loads(json.dumps(res))) == []
    res.pop("max_run_usd")
    res["runs"][0].pop("cost_usd_host")
    res["runs"][1].pop("budget_usd")
    problems = validate_results(res)
    assert "missing top-level key max_run_usd" in problems
    assert any("cost_usd_host" in p for p in problems) and any("budget_usd" in p for p in problems)


def test_events_are_sorted_by_time_and_flag_unknown_times(base, suite_dir, tmp_path):
    def no_times(prompt, workdir, settings):
        (workdir / "out.txt").write_text("x")
        return {"tool_calls": [{"id": "a", "name": "Read", "input": {}, "ok": True},
                               {"id": "b", "name": "Write", "input": {}, "ok": True}],
                "skills_invoked": ["notes"]}

    suite = parse_suite(base, suite_dir)
    res = run_suite(suite, StubAdapter(no_times), tmp_path / "home", run_id="r1", arms=["new"])
    ev = res["runs"][0]["events"]
    types = [e["type"] for e in ev]
    assert types.index("run_started") < types.index("tool_call") < types.index("run_finished")
    assert types.index("skill_invoked") < types.index("run_finished")
    unknown = [e for e in ev if e["type"] in ("tool_call", "skill_invoked")]
    assert unknown and all(e["t"] is None and e["ts"] is None and e["t_known"] is False for e in unknown)
    known = [e for e in ev if e["t_known"]]
    assert [e["t"] for e in known] == sorted(e["t"] for e in known)
    assert validate_results(json.loads(json.dumps(res))) == []


def test_events_follow_the_adapter_timestamps_not_insertion_order(base, suite_dir, tmp_path):
    def reversed_times(prompt, workdir, settings):
        (workdir / "out.txt").write_text("x")
        return {"tool_calls": [{"id": "a", "name": "Read", "input": {}, "ok": True, "t": 4e-6},
                               {"id": "b", "name": "Write", "input": {}, "ok": True, "t": 1e-6}]}

    suite = parse_suite(base, suite_dir)
    res = run_suite(suite, StubAdapter(reversed_times), tmp_path / "home", run_id="r1", arms=["none"])
    calls = [e for e in res["runs"][0]["events"] if e["type"] == "tool_call"]
    assert [c["name"] for c in calls] == ["Write", "Read"]
    assert [e["seq"] for e in res["runs"][0]["events"]] == list(range(len(res["runs"][0]["events"])))


def test_failed_run_ends_with_run_failed_and_validates(base, suite_dir, tmp_path):
    base["arms"]["new"] = {"file": "missing_skill.md"}
    suite = parse_suite(base, suite_dir)
    res = run_suite(suite, StubAdapter(handler), tmp_path / "home", run_id="r1", arms=["new"])
    r = res["runs"][0]
    types = [e["type"] for e in r["events"]]
    assert r["status"] == "error" and types == ["fixture_built", "run_failed"]
    assert validate_results(json.loads(json.dumps(res))) == []


def test_validator_checks_errored_runs_too(base, suite_dir, tmp_path):
    def boom(*a):
        raise RuntimeError("x")

    res = run_suite(parse_suite(base, suite_dir), StubAdapter(boom), tmp_path / "home", run_id="r1")
    assert validate_results(res) == []
    res["runs"][0]["events"] = [e for e in res["runs"][0]["events"] if e["type"] != "run_started"]
    assert any("lifecycle" in p for p in validate_results(res))
    res["runs"][1]["events"] = res["runs"][1]["events"][:-1]
    assert any("end with" in p for p in validate_results(res))


def test_outputs_are_private(base, suite_dir, tmp_path):
    import os
    import stat
    suite, res = do_run(base, suite_dir, tmp_path)
    out = write_outputs(suite, res)
    mode = lambda p: stat.S_IMODE(os.stat(p).st_mode)
    assert mode(out) == 0o700 and mode(out / "transcripts") == 0o700
    assert mode(out.parent) == 0o700 and mode(out / "results.json") == 0o600
    assert mode(out / "skill_quality.json") == 0o600
    assert all(mode(t) == 0o600 for t in (out / "transcripts").iterdir())


def denying_handler(prompt, workdir, settings):
    import time as _t
    out = handler(prompt, workdir, settings)
    out["denials"] = [{"epoch": _t.time(), "reason": "tool type not allowed: web_fetch_20250910",
                       "method": "POST", "path": "/v1/messages", "target": "api.anthropic.com:443"}]
    out["denied_total"] = 7
    out["proxy_requests"] = 5
    return out


def test_policy_denials_become_events_and_a_run_field(base, suite_dir, tmp_path):
    suite = parse_suite(base, suite_dir)
    res = run_suite(suite, StubAdapter(denying_handler), tmp_path / "home", run_id="r1")
    assert validate_results(json.loads(json.dumps(res))) == []
    r = run_of(res, "new")
    assert r["denied_total"] == 7 and r["denials"][0]["reason"].startswith("tool type")
    assert r["proxy_requests"] == 5 and run_of(res, "none")["proxy_requests"] == 5
    d = [e for e in r["events"] if e["type"] == "policy_denied"]
    assert len(d) == 1 and d[0]["path"] == "/v1/messages" and d[0]["t_known"] is True
    types = [e["type"] for e in r["events"]]
    assert types.index("run_started") < types.index("policy_denied") < types.index("run_finished")


def test_runs_without_denials_have_an_empty_field(base, suite_dir, tmp_path):
    _, res = do_run(base, suite_dir, tmp_path)
    r = run_of(res, "new")
    assert r["denials"] == [] and r["denied_total"] == 0
    assert r["proxy_requests"] is None


def test_checkpoint_is_called_after_every_finished_run_with_a_partial_valid_results(base, suite_dir, tmp_path):
    suite = parse_suite(base, suite_dir)
    seen = []
    res = run_suite(suite, StubAdapter(handler), tmp_path / "home", run_id="r1", runs=2,
                    checkpoint=lambda r: seen.append(json.loads(json.dumps(r))))
    total = len(res["runs"])
    assert len(seen) == total
    assert [len(s["runs"]) for s in seen] == list(range(1, total + 1))
    assert all(s["partial"] is True and validate_results(s) == [] for s in seen[:-1])
    assert res["partial"] is False


KILL_SCRIPT = """
import os, sys
from pathlib import Path
sys.path.insert(0, {tests!r})
from skill_factory.adapters import StubAdapter
from skill_factory.report import write_outputs
from skill_factory.runner import run_suite
from skill_factory.schema import parse_suite
from conftest import BASE

count = [0]

def handler(prompt, workdir, settings):
    count[0] += 1
    if count[0] == 4:
        os._exit(9)
    return {{"cost_usd": 0.01}}

suite = parse_suite(BASE, Path({suite_dir!r}))
run_suite(suite, StubAdapter(handler), Path({home!r}), run_id="k1", runs=3,
          checkpoint=lambda r: write_outputs(suite, r))
"""


def test_a_killed_suite_keeps_every_completed_run_and_is_marked_partial(base, suite_dir, tmp_path):
    import subprocess
    import sys
    from pathlib import Path
    tests_dir = str(Path(__file__).parent)
    script = KILL_SCRIPT.format(tests=tests_dir, suite_dir=str(suite_dir), home=str(tmp_path / "khome"))
    p = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert p.returncode == 9, p.stderr[-500:]
    out = tmp_path / "khome" / "results" / "k1"
    data = json.loads((out / "results.json").read_text())
    assert data["partial"] is True and len(data["runs"]) == 3
    assert validate_results(data) == []
    assert (out / "skill_quality.json").exists()
