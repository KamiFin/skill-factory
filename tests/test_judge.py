import json
from pathlib import Path

import pytest

from skill_factory import judge
from skill_factory.adapters import StubAdapter
from skill_factory.cli import main
from skill_factory.html_report import LabelError, load_labels, merge_labels, transcript_steps
from skill_factory.report import write_outputs
from skill_factory.runner import run_suite
from skill_factory.schema import SchemaError, parse_suite

AT = "2026-12-09T11:00:00.000Z"
GOOD = {"outcome_reason": "step 2 wrote the file", "outcome": "pass", "efficiency_reason": "two calls", "wasteful": False}


def writer(prompt, workdir, settings):
    (workdir / "out.txt").write_text("x")
    return {"cost_usd": 0.02}


def transcript(skill=True):
    lines = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "working in new-write-0"}]}}]
    if skill:
        lines += [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "s1", "name": "Skill",
                                                           "input": {"skill": "notes"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "s1",
                                                      "content": "SKILL BODY"}]}},
        ]
    lines += [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "w1", "name": "Write",
                                                       "input": {"file_path": "out.txt"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "w1", "content": "ok"}]}},
        {"type": "result", "result": "done", "is_error": False},
    ]
    return "\n".join(json.dumps(x) for x in lines) + "\n"


@pytest.fixture
def run_dir(base, suite_dir, tmp_path):
    suite = parse_suite(base, suite_dir)
    results = run_suite(suite, StubAdapter(writer), tmp_path / "home", run_id="r1", runs=2)
    out = write_outputs(suite, results)
    for r in results["runs"]:
        (out / "transcripts" / Path(r["transcript"]).name).write_text(transcript(skill=r["arm"] == "new"))
    return out


def rec_of(run_dir, key):
    arm, case, rep = key.split("/")
    runs = json.loads((run_dir / "results.json").read_text())["runs"]
    return next(r for r in runs if (r["arm"], r["case"], str(r["rep"])) == (arm, case, rep))


def answering(answers=None, seen=None):
    def handler(prompt, workdir, settings):
        if seen is not None:
            seen.append((prompt, settings))
        n = len(seen) if seen is not None else 1
        text = (answers or {}).get(n, json.dumps(GOOD))
        return {"final_text": text, "cost_usd": 0.001}
    return StubAdapter(handler)


def label(run_dir, labels):
    merge_labels(run_dir, {"schema_version": 1, "run_id": "r1", "labels": labels})


def test_transcript_steps_hides_a_tool_and_its_result(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(transcript())
    steps = transcript_steps(p, hide_tools=("Skill",))
    assert [s["kind"] for s in steps] == ["text", "tool_use", "tool_result", "result"]
    assert all("SKILL BODY" not in s["text"] for s in steps)
    assert len(transcript_steps(p)) == 6


def test_prompt_is_blind_and_carries_task_rubric_date_and_counts(run_dir):
    rec = rec_of(run_dir, "new/write/0")
    rec["tool_calls"] = [{"name": "Skill", "ok": True}, {"name": "Write", "ok": False}]
    p = judge.build_prompt(rec, run_dir / "transcripts" / Path(rec["transcript"]).name,
                           rubric="out.txt must exist", general="no extra files", nonce="abc")
    assert "write the file" in p and "out.txt must exist" in p and "no extra files" in p
    assert "1 tool calls, 1 of them failed" in p
    assert rec["started_at"][:10] in p
    assert "<run-abc>" in p and "</run-abc>" in p
    assert "Skill" not in p and "SKILL BODY" not in p
    assert "new-write-0" not in p and "working in run" in p
    assert "graders" not in p and "passed" not in p


def test_prompt_without_a_rubric_says_so(run_dir):
    rec = rec_of(run_dir, "none/write/0")
    assert "No rubric was written" in judge.build_prompt(rec, run_dir / "transcripts" / "missing.jsonl")


def test_long_evidence_is_cut_in_the_middle(run_dir, tmp_path):
    rec = rec_of(run_dir, "none/write/0")
    p = tmp_path / "long.jsonl"
    p.write_text("\n".join(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": f"line {i} " + "x" * 500}]}}) for i in range(40)) + "\n")
    text = judge.evidence(rec, p, limit=2000)
    assert "line 0 " in text and "characters of the middle of the run" in text and len(text) < 2200


def test_parse_verdict_reads_json_inside_other_text():
    v = judge.parse_verdict("```json\n" + json.dumps({**GOOD, "outcome": "fail", "wasteful": True}) + "\n```")
    assert v["outcome"] == "fail" and v["wasteful"] is True and v["outcome_reason"] == "step 2 wrote the file"


@pytest.mark.parametrize("text", [
    "", "I think it passed", "{not json}", '{"outcome": "maybe", "wasteful": false}',
    '{"outcome": "pass", "wasteful": "no"}', '["pass"]'])
def test_parse_verdict_rejects_anything_else(text):
    with pytest.raises(judge.JudgeError):
        judge.parse_verdict(text)


def test_judge_run_writes_verdicts_and_gives_the_model_no_tools(run_dir):
    seen = []
    out = judge.judge_run(run_dir, answering(seen=seen), model="m", effort="high", workers=1)
    assert len(out["verdicts"]) == 4 and out["judged"] == 4 and not out["skipped"]
    saved = json.loads((run_dir / "judge.json").read_text())
    assert saved["run_id"] == "r1" and saved["model"] == "m" and saved["spent_usd"] == pytest.approx(0.004)
    assert saved["verdicts"]["none/write/0"]["outcome"] == "pass"
    args = seen[0][1].extra_args
    assert args[args.index("--tools") + 1] == "" and "--strict-mcp-config" in args
    assert args[args.index("--system-prompt") + 1] == judge.SYSTEM
    assert seen[0][1].setting_sources == "" and seen[0][1].model == "m"
    assert not list((run_dir / "judge").glob("work-*"))


def test_judge_run_resumes_and_redoes(run_dir):
    seen = []
    judge.judge_run(run_dir, answering({2: "garbage"}, seen), model="m", workers=1)
    first = json.loads((run_dir / "judge.json").read_text())["verdicts"]
    assert sum(1 for v in first.values() if v.get("error")) == 1
    judge.judge_run(run_dir, answering(seen=seen), model="m", workers=1)
    assert len(seen) == 5
    assert not any(v.get("error") for v in json.loads((run_dir / "judge.json").read_text())["verdicts"].values())
    judge.judge_run(run_dir, answering(seen=seen), model="m", workers=1, redo=True)
    assert len(seen) == 9
    with pytest.raises(judge.JudgeError):
        judge.judge_run(run_dir, answering(seen=seen), model="other", workers=1)
    with pytest.raises(judge.JudgeError):
        judge.judge_run(run_dir, answering(seen=seen), model="other", workers=1, redo=True, cases=["write"])
    assert len(seen) == 9 and len(json.loads((run_dir / "judge.json").read_text())["verdicts"]) == 4
    judge.judge_run(run_dir, answering(seen=seen), model="other", workers=1, redo=True)
    assert len(seen) == 13 and json.loads((run_dir / "judge.json").read_text())["model"] == "other"


def test_redo_cut_short_by_the_spend_limit_keeps_the_old_verdicts(run_dir):
    judge.judge_run(run_dir, answering(), model="m", workers=1)
    out = judge.judge_run(run_dir, answering(), model="m", workers=1, redo=True, max_usd=0.0)
    assert len(out["skipped"]) == 4
    saved = json.loads((run_dir / "judge.json").read_text())
    assert len(saved["verdicts"]) == 4 and saved["spent_usd"] == pytest.approx(0.004)


def test_the_spend_limit_is_per_call(run_dir):
    judge.judge_run(run_dir, answering(), model="m", workers=1, max_usd=0.0015)
    out = judge.judge_run(run_dir, answering(), model="m", workers=1, max_usd=0.0015)
    assert out["judged"] == 2 and not out["skipped"] and out["total_usd"] == pytest.approx(0.004)


@pytest.mark.parametrize("wrap", ["%s (see {1})", "I say {pass}. %s", "%s %s", "{\"a\": 1} %s"])
def test_parse_verdict_finds_the_object_among_other_braces(wrap):
    v = judge.parse_verdict(wrap.replace("%s", json.dumps(GOOD)))
    assert v["outcome"] == "pass" and v["wasteful"] is False


def test_judge_run_stops_at_the_spend_limit_and_filters_cases(run_dir):
    out = judge.judge_run(run_dir, answering(), model="m", workers=1, max_usd=0.0015)
    assert out["judged"] == 2 and len(out["skipped"]) == 2


def test_redo_of_some_cases_keeps_the_other_verdicts(run_dir):
    results = json.loads((run_dir / "results.json").read_text())
    results["runs"][0]["case"] = "other"
    (run_dir / "results.json").write_text(json.dumps(results))
    judge.judge_run(run_dir, answering(), model="m", workers=1)
    seen = []
    out = judge.judge_run(run_dir, answering(seen=seen), model="m", workers=1, redo=True, cases=["other"])
    assert len(seen) == 1 and len(out["verdicts"]) == 4
    assert len(json.loads((run_dir / "judge.json").read_text())["verdicts"]) == 4


def test_parse_verdict_survives_deep_nesting_and_strips_control_characters():
    with pytest.raises(judge.JudgeError):
        judge.parse_verdict('{"outcome":"pass","wasteful":true,"x":' + "[" * 100000 + "}")
    with pytest.raises(judge.JudgeError):
        judge.parse_verdict("{" * 5000)
    v = judge.parse_verdict(json.dumps({**GOOD, "outcome_reason": "a\x1b[2Jb"}))
    assert v["outcome_reason"] == "a [2Jb"


def test_judge_transcript_name_cannot_leave_the_judge_folder(run_dir):
    results = json.loads((run_dir / "results.json").read_text())
    results["runs"][0]["case"] = "../../escape"
    (run_dir / "results.json").write_text(json.dumps(results))
    seen = []
    judge.judge_run(run_dir, answering(seen=seen), model="m", workers=1)
    assert all(Path(s.transcript_path).parent == run_dir / "judge" for _, s in seen)


def test_judge_run_refuses_a_suite_of_another_name(run_dir):
    with pytest.raises(judge.JudgeError):
        judge.judge_run(run_dir, answering(), suite_name="other")


def test_adapter_error_is_recorded_not_parsed(run_dir):
    def boom(prompt, workdir, settings):
        raise RuntimeError("no network")
    out = judge.judge_run(run_dir, StubAdapter(boom), model="m", workers=1, cases=["write"])
    assert all("no network" in v["error"] and "outcome" not in v for v in out["verdicts"].values())


def test_calibration_counts_outcome_and_efficiency_apart(run_dir):
    label(run_dir, {
        "none/write/0": {"verdict": "pass", "note": "", "at": AT},
        "none/write/1": {"verdict": "fail", "note": "wrong file", "at": AT},
        "new/write/0": {"verdict": "pass", "note": "", "at": AT, "wasteful": True},
        "new/write/1": {"verdict": "unsure", "note": "", "at": AT},
    })
    verdicts = {k: dict(GOOD) for k in ("none/write/0", "none/write/1", "new/write/0", "new/write/1")}
    verdicts["new/write/0"]["wasteful"] = True
    verdicts["none/write/0"]["wasteful"] = True
    results = json.loads((run_dir / "results.json").read_text())
    cal = judge.calibration(results, load_labels(run_dir), verdicts)
    o, e = cal["outcome"], cal["efficiency"]
    assert (o["n"], o["agree"]) == (3, 2)
    assert o["human_fail"] == {"n": 1, "agree": 0, "rate": 0.0}
    assert [x["key"] for x in o["disagreements"]] == ["none/write/1"]
    assert o["code_graders"]["agree"] == 2
    assert (e["n"], e["agree"]) == (4, 3) and e["human_wasteful"]["agree"] == 1
    assert [x["key"] for x in e["disagreements"]] == ["none/write/0"]
    text = judge.calibration_text(cal)
    assert "2 of 3 (67%)" in text and "none/write/1: label fail, judge pass" in text and "wrong file" in text


def test_report_embeds_the_judge_verdicts(run_dir):
    from skill_factory.html_report import report_html
    judge.judge_run(run_dir, answering(), model="m", workers=1)
    html = report_html(run_dir)[1]
    start = html.index('<script type="application/json" id="data">') + 42
    data = json.loads(html[start:html.index("</script>", start)])
    assert data["judge"]["model"] == "m" and data["judge"]["verdicts"]["none/write/0"]["outcome"] == "pass"


def test_calibration_without_labels_says_so(run_dir):
    results = json.loads((run_dir / "results.json").read_text())
    assert "no run has both" in judge.calibration_text(judge.calibration(results, {}, {}))


def test_labels_keep_the_wasteful_mark_and_reject_a_bad_one(run_dir):
    label(run_dir, {"none/write/0": {"verdict": "pass", "note": "", "at": AT, "wasteful": True},
                    "none/write/1": {"verdict": "pass", "note": "", "at": AT, "wasteful": False}})
    saved = load_labels(run_dir)
    assert saved["none/write/0"]["wasteful"] is True and "wasteful" not in saved["none/write/1"]
    with pytest.raises(LabelError):
        label(run_dir, {"none/write/0": {"verdict": "pass", "note": "", "at": AT, "wasteful": "yes"}})


def test_suite_rubric_and_judge_block(base, suite_dir):
    base["judge"] = {"model": "m", "effort": "low", "rubric": "general rule"}
    base["cases"][0]["rubric"] = "out.txt exists"
    suite = parse_suite(base, suite_dir)
    assert suite.judge == {"model": "m", "effort": "low", "rubric": "general rule"}
    assert suite.cases[0].rubric == "out.txt exists"
    base["judge"] = {"model": 3, "temperature": 1}
    base["cases"][0]["rubric"] = ["a"]
    with pytest.raises(SchemaError) as e:
        parse_suite(base, suite_dir)
    assert len(e.value.errors) == 3


def test_cli_judge_uses_the_suite_rubrics_and_prints_calibration(run_dir, base, write_suite, capsys):
    base["judge"] = {"rubric": "general rule"}
    base["cases"][0]["rubric"] = "out.txt exists"
    suite = write_suite(base)
    label(run_dir, {"none/write/0": {"verdict": "pass", "note": "", "at": AT}})
    seen = []
    assert main(["judge", str(run_dir), "--suite", str(suite), "--workers", "1"], adapter=answering(seen=seen)) == 0
    assert "general rule" in seen[0][0] and "out.txt exists" in seen[0][0]
    assert seen[0][1].model == judge.DEFAULT_MODEL and seen[0][1].effort == judge.DEFAULT_EFFORT
    out = capsys.readouterr().out
    assert "judged 4 runs" in out and "judge agrees with the labels on 1 of 1 (100%)" in out


def test_cli_judge_reports_unreadable_answers_and_a_wrong_suite(run_dir, base, write_suite, capsys):
    assert main(["judge", str(run_dir), "--workers", "1"], adapter=answering({1: "nope"}, [])) == 2
    assert "1 failed or unreadable" in capsys.readouterr().out
    base["suite"] = "other"
    assert main(["judge", str(run_dir), "--suite", str(write_suite(base))], adapter=answering()) == 1
