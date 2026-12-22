import datetime
import json

import pytest

from skill_factory.adapters import StubAdapter
from skill_factory.report import skill_quality, summary_text, write_outputs
from skill_factory.runner import run_suite
from skill_factory.schema import parse_suite

ROW_KEYS = {"arm", "skill", "source", "sha", "scan_verdict", "scan_findings", "lint_failures", "calls_30d",
            "calls_typed_30d", "context_tokens_per_call", "cost_usd_per_call_est", "papercuts_open",
            "last_ablation", "last_checked"}


def writer(prompt, workdir, settings):
    (workdir / "out.txt").write_text("x")
    return {"cost_usd": 0.02, "skills_invoked": ["notes"] if (workdir / ".claude").exists() else []}


def do_run(base, suite_dir, tmp_path, **kw):
    suite = parse_suite(base, suite_dir)
    return suite, run_suite(suite, StubAdapter(writer), tmp_path / "home", run_id="r1", **kw)


def test_skill_quality_contract_shape(base, suite_dir, tmp_path):
    suite, res = do_run(base, suite_dir, tmp_path, runs=2)
    sq = skill_quality(suite, res)
    assert set(sq) == {"generated_at", "skills"}
    datetime.datetime.fromisoformat(sq["generated_at"])
    assert len(sq["skills"]) == 1
    row = sq["skills"][0]
    assert set(row) == ROW_KEYS
    assert row["skill"] == "notes" and row["source"] == "vault"
    assert row["scan_verdict"] == "not_scanned" and row["lint_failures"] == []
    for k in ("scan_findings", "calls_30d", "calls_typed_30d", "context_tokens_per_call", "papercuts_open"):
        assert row[k] is None
    assert row["cost_usd_per_call_est"] == 0.02
    assert row["last_ablation"]["runs"] == 2
    assert row["arm"] == "new" and row["last_ablation"]["with_skill_win_rate"] == 0.5
    datetime.date.fromisoformat(row["last_ablation"]["date"])
    datetime.date.fromisoformat(row["last_checked"])


def test_skill_quality_null_when_no_baseline_comparison(base, suite_dir, tmp_path):
    base["arms"] = {"new": {"file": "skill_new.md"}}
    suite, res = do_run(base, suite_dir, tmp_path)
    row = skill_quality(suite, res)["skills"][0]
    assert row["last_ablation"] is None


def test_skill_quality_sha_for_file_arm(base, suite_dir, tmp_path):
    suite, res = do_run(base, suite_dir, tmp_path)
    sha = skill_quality(suite, res)["skills"][0]["sha"]
    assert isinstance(sha, str) and len(sha) == 40


def test_write_outputs_files(base, suite_dir, tmp_path):
    suite, res = do_run(base, suite_dir, tmp_path)
    out = write_outputs(suite, res)
    assert (out / "results.json").exists() and (out / "skill_quality.json").exists()
    assert json.loads((out / "results.json").read_text())["run_id"] == "r1"
    assert json.loads((out / "skill_quality.json").read_text())["skills"][0]["skill"] == "notes"
    assert (out / "transcripts").is_dir()


def test_summary_text_contents(base, suite_dir, tmp_path):
    base["cases"].append({"id": "trivial", "prompt": "x", "graders": [{"type": "file_exists", "path": "readme.md"}]})
    suite, res = do_run(base, suite_dir, tmp_path, runs=2)
    text = summary_text(res)
    assert "demo" in text and "new" in text and "none" in text
    assert "pass^k" in text and "pass@k" in text
    assert "skill arm vs none" in text
    assert "INVALID" in text and "trivial" in text
    assert "PARTIAL" not in text
    assert chr(8212) not in text


def test_summary_shows_the_host_cost_next_to_the_reported_cost(base, suite_dir, tmp_path):
    def host_writer(prompt, workdir, settings):
        return dict(writer(prompt, workdir, settings), cost_usd_host=0.03)

    suite = parse_suite(base, suite_dir)
    lines = summary_text(run_suite(suite, StubAdapter(host_writer), tmp_path / "home", run_id="r1")).splitlines()
    header = next(line for line in lines if line.startswith("arm"))
    assert header.index("cost$") < header.index("host$") < header.index("secs")
    row = next(line for line in lines if line.startswith("new "))
    assert "0.0200" in row and "0.0300" in row and row.index("0.0200") < row.index("0.0300")


def test_summary_marks_partial(base, suite_dir, tmp_path):
    suite, res = do_run(base, suite_dir, tmp_path, runs=3, max_usd=0.05, workers=1)
    assert "PARTIAL" in summary_text(res)


def test_summary_lists_failed_graders(base, suite_dir, tmp_path):
    base["cases"][0]["graders"] = [{"type": "file_exists", "path": "never.txt"}]
    suite, res = do_run(base, suite_dir, tmp_path)
    assert "file_exists:never.txt" in summary_text(res)


def test_one_row_per_skill_arm_with_its_own_numbers(base, suite_dir, tmp_path):
    (suite_dir / "skill_old.md").write_text("# old skill\n")
    base["arms"] = {"none": None, "old": {"file": "skill_old.md"}, "new": {"file": "skill_new.md"}}

    def handler(prompt, workdir, settings):
        skill = workdir / ".claude" / "skills" / "notes" / "SKILL.md"
        if skill.exists() and skill.read_text() == "# new skill\n":
            (workdir / "out.txt").write_text("x")
        return {"cost_usd": 0.05 if skill.exists() and "new" in skill.read_text() else 0.01}

    suite = parse_suite(base, suite_dir)
    res = run_suite(suite, StubAdapter(handler), tmp_path / "home", run_id="r1")
    rows = {r["arm"]: r for r in skill_quality(suite, res)["skills"]}
    assert set(rows) == {"old", "new"}
    assert rows["new"]["sha"] != rows["old"]["sha"]
    assert rows["new"]["last_ablation"]["with_skill_win_rate"] == 1.0
    assert rows["old"]["last_ablation"]["with_skill_win_rate"] == 0.5
    assert rows["new"]["cost_usd_per_call_est"] == pytest.approx(0.05)
    assert rows["old"]["cost_usd_per_call_est"] == pytest.approx(0.01)


def test_results_json_is_replaced_atomically_and_stays_private(tmp_path):
    import os
    import stat
    from skill_factory.fsutil import write_private
    p = tmp_path / "d" / "results.json"
    write_private(p, "one")
    ino1 = os.stat(p).st_ino
    write_private(p, "two")
    assert p.read_text() == "two" and stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert [f.name for f in p.parent.iterdir()] == ["results.json"]
    assert os.stat(p).st_ino != ino1
