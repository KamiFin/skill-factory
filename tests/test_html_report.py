import json

import pytest

from skill_factory.adapters import StubAdapter
from skill_factory.cli import main
from skill_factory.html_report import (LabelError, build_html, load_labels, merge_labels, transcript_steps,
                                       write_report)
from skill_factory.report import write_outputs
from skill_factory.runner import run_suite
from skill_factory.schema import parse_suite

OPEN = '<script type="application/json" id="data">'
LINE_SEP = chr(0x2028)
EMDASH = chr(8212)


def writer(prompt, workdir, settings):
    (workdir / "out.txt").write_text("x")
    return {"cost_usd": 0.02}


@pytest.fixture
def run_dir(base, suite_dir, tmp_path):
    suite = parse_suite(base, suite_dir)
    results = run_suite(suite, StubAdapter(writer), tmp_path / "home", run_id="r1", runs=2)
    return write_outputs(suite, results)


def embedded(html):
    start = html.index(OPEN) + len(OPEN)
    return json.loads(html[start:html.index("</script>", start)])


def exported(labels, run_id="r1"):
    return {"schema_version": 1, "run_id": run_id, "labels": labels}


def lab(verdict="pass", note="", at="2026-12-09T11:00:00.000Z"):
    return {"verdict": verdict, "note": note, "at": at}


def test_build_html_embeds_results_labels_and_steps():
    html = build_html({"run_id": "r", "runs": []}, {"a/b/0": lab()}, {"a/b/0": [{"kind": "text", "text": "hi"}]})
    data = embedded(html)
    assert data["results"]["run_id"] == "r"
    assert data["labels"]["a/b/0"]["verdict"] == "pass"
    assert data["steps"]["a/b/0"][0]["text"] == "hi"


def test_build_html_text_cannot_close_the_data_script():
    evil = "</script><script>alert(1)</script><!-- " + LINE_SEP
    html = build_html({"run_id": "r", "runs": [{"prompt": evil}]})
    assert "</script><script>alert(1)" not in html
    assert html.count("<script") == 2
    start = html.index(OPEN) + len(OPEN)
    assert LINE_SEP not in html[start:html.index("</script>", start)]
    assert embedded(html)["results"]["runs"][0]["prompt"] == evil


def test_report_has_no_external_resources(run_dir):
    html = write_report(run_dir).read_text()
    assert "http://" not in html.replace("http://www.w3.org/2000/svg", "")
    assert "https://" not in html
    assert EMDASH not in html


def test_transcript_steps_keeps_text_tools_results_and_final(tmp_path):
    p = tmp_path / "t.jsonl"
    lines = [
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "secret"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "reading"}]}},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "a.md"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True,
                                                  "content": [{"type": "text", "text": "nope"}]}]}},
        {"type": "user", "message": {"content": "plain string"}},
        {"type": "result", "result": "done", "is_error": False},
    ]
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\nnot json\n")
    steps = transcript_steps(p)
    assert [s["kind"] for s in steps] == ["text", "tool_use", "tool_result", "result"]
    assert steps[1]["name"] == "Read" and "a.md" in steps[1]["text"]
    assert steps[2] == {"kind": "tool_result", "text": "nope", "error": True}
    assert steps[3]["text"] == "done"


def test_transcript_steps_clips_long_text_and_tolerates_missing_file(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(json.dumps({"type": "result", "result": "x" * 10000}))
    text = transcript_steps(p)[0]["text"]
    assert len(text) < 4100 and "6000 more characters" in text
    assert transcript_steps(tmp_path / "missing.jsonl") == []


def test_write_report_includes_every_run_and_copies(run_dir, tmp_path):
    dest = write_report(run_dir, tmp_path / "inbox")
    assert dest == tmp_path / "inbox" / "demo-r1.html"
    assert (run_dir / "report.html").read_text() == dest.read_text()
    data = embedded(dest.read_text())
    assert len(data["results"]["runs"]) == 4


def test_merge_labels_writes_and_report_embeds_them(run_dir):
    merged = merge_labels(run_dir, exported({"new/write/0": lab("fail", "wrong file")}))
    assert merged == {"new/write/0": lab("fail", "wrong file")}
    saved = json.loads((run_dir / "labels.json").read_text())
    assert saved["schema_version"] == 1 and saved["run_id"] == "r1"
    assert embedded(write_report(run_dir).read_text())["labels"]["new/write/0"]["verdict"] == "fail"


def test_merge_labels_keeps_the_newer_label(run_dir):
    merge_labels(run_dir, exported({"new/write/0": lab("pass", at="2026-12-09T12:00:00.000Z")}))
    merge_labels(run_dir, exported({"new/write/0": lab("fail", at="2026-12-09T11:00:00.000Z"),
                                    "none/write/1": lab("unsure")}))
    labels = load_labels(run_dir)
    assert labels["new/write/0"]["verdict"] == "pass"
    assert labels["none/write/1"]["verdict"] == "unsure"


@pytest.mark.parametrize("bad", [
    exported({"new/write/0": lab()}, run_id="other"),
    exported({"new/missing/0": lab()}),
    exported({"new/write/0": lab("maybe")}),
    exported({"new/write/0": lab(note="x" * 2001)}),
    exported({"new/write/0": {"verdict": "pass"}}),
    {"run_id": "r1", "labels": []},
    [],
])
def test_merge_labels_rejects_bad_input_and_writes_nothing(run_dir, bad):
    with pytest.raises(LabelError):
        merge_labels(run_dir, bad)
    assert not (run_dir / "labels.json").exists()


def test_cli_report_and_labels(run_dir, tmp_path, capsys):
    assert main(["report", str(run_dir), "--copy-to", str(tmp_path / "inbox")]) == 0
    assert (tmp_path / "inbox" / "demo-r1.html").is_file()
    exp = tmp_path / "labels-r1.json"
    exp.write_text(json.dumps(exported({"none/write/0": lab()})))
    assert main(["labels", str(run_dir), str(exp)]) == 0
    assert load_labels(run_dir)["none/write/0"]["verdict"] == "pass"
    exp.write_text(json.dumps(exported({"none/write/0": lab()}, run_id="zzz")))
    assert main(["labels", str(run_dir), str(exp)]) == 1
    assert "zzz" in capsys.readouterr().err
    assert main(["report", str(tmp_path / "nowhere")]) == 1


def test_copy_name_cannot_leave_the_target_folder(run_dir, tmp_path):
    results = json.loads((run_dir / "results.json").read_text())
    results["suite"] = "../../evil/name"
    (run_dir / "results.json").write_text(json.dumps(results))
    dest = write_report(run_dir, tmp_path / "inbox")
    assert dest.parent == tmp_path / "inbox"
    assert dest.name == "_.._evil_name-r1.html"
    assert not (tmp_path / "evil").exists()
