import pytest

from skill_factory.adapters import StubAdapter
from skill_factory.metrics import compute_metrics
from skill_factory.runner import run_suite
from skill_factory.schema import SchemaError, parse_suite


def writer(prompt, workdir, settings):
    (workdir / "out.txt").write_text("done")
    return {"cost_usd": 0.01}


def variant_base(base):
    del base["target"]
    base["arms"] = {"before": {"vars": {"home": "old"}}, "after": {"vars": {"home": "new"}}}
    return base


def test_arm_with_only_vars_has_no_skill(base, suite_dir):
    suite = parse_suite(variant_base(base), suite_dir)
    assert suite.skill is None
    assert suite.arms["before"].kind == "none"
    assert suite.arms["before"].vars == {"home": "old"}


def test_skill_arm_keeps_vars_and_own_target(base, suite_dir):
    base["arms"]["other"] = {"file": "skill_new.md", "skill": "growth", "vars": {"x": 1},
                             "install_path": ".claude/skills/growth/SKILL.md"}
    arm = parse_suite(base, suite_dir).arms["other"]
    assert (arm.kind, arm.skill, arm.install_path, arm.vars) == (
        "file", "growth", ".claude/skills/growth/SKILL.md", {"x": 1})


def test_skill_arm_without_any_target_is_an_error(base, suite_dir):
    del base["target"]
    with pytest.raises(SchemaError) as e:
        parse_suite(base, suite_dir)
    assert any("arms.new" in x and "target" in x for x in e.value.errors)


def test_arm_skill_and_install_path_come_together(base, suite_dir):
    base["arms"]["new"] = {"file": "skill_new.md", "skill": "growth"}
    with pytest.raises(SchemaError) as e:
        parse_suite(base, suite_dir)
    assert any("arms.new" in x and "install_path" in x for x in e.value.errors)


def test_arm_vars_must_be_a_mapping(base, suite_dir):
    base["arms"]["new"] = {"file": "skill_new.md", "vars": [1]}
    with pytest.raises(SchemaError) as e:
        parse_suite(base, suite_dir)
    assert any("arms.new" in x and "vars" in x for x in e.value.errors)


def test_unknown_arm_key_is_an_error(base, suite_dir):
    base["arms"]["new"] = {"file": "skill_new.md", "varz": {}}
    with pytest.raises(SchemaError) as e:
        parse_suite(base, suite_dir)
    assert any("arms.new" in x and "varz" in x for x in e.value.errors)


def test_baseline_must_name_an_arm(base, suite_dir):
    base["baseline"] = "nope"
    with pytest.raises(SchemaError) as e:
        parse_suite(base, suite_dir)
    assert any("baseline" in x for x in e.value.errors)


def test_prompt_ref_must_look_like_a_ref(base, suite_dir):
    base["prompt"] = "not a ref"
    with pytest.raises(SchemaError) as e:
        parse_suite(base, suite_dir)
    assert any("prompt" in x for x in e.value.errors)


def test_fixture_callable_receives_arm(base, suite_dir, tmp_path):
    (suite_dir / "fx_var.py").write_text(
        "def build(workdir, case, arm):\n"
        "    (workdir / 'HOME.md').write_text(arm.name + ':' + arm.vars['home'])\n"
    )
    base = variant_base(base)
    base["fixture"] = {"callable": "fx_var:build"}
    seen = {}

    def handler(prompt, workdir, settings):
        seen[settings.transcript_path.stem] = (workdir / "HOME.md").read_text()
        (workdir / "out.txt").write_text("x")
        return {}

    res = run_suite(parse_suite(base, suite_dir), StubAdapter(handler), tmp_path / "home", run_id="r1")
    assert seen == {"before-write-0": "before:old", "after-write-0": "after:new"}
    assert res["skill"] is None
    assert all(r["passed"] and r["skill_sha"] is None and not r["triggered"] for r in res["runs"])
    assert res["arm_sources"] == {"before": None, "after": None}
    assert res["arm_vars"] == {"before": {"home": "old"}, "after": {"home": "new"}}


def test_prompt_callable_builds_the_prompt_per_arm(base, suite_dir, tmp_path):
    (suite_dir / "pr_var.py").write_text(
        "def prompt(case, arm):\n    return case.prompt + ' / ' + arm.vars['home']\n"
    )
    base = variant_base(base)
    base["prompt"] = "pr_var:prompt"
    seen = {}

    def handler(prompt, workdir, settings):
        seen[settings.transcript_path.stem] = prompt
        (workdir / "out.txt").write_text("x")
        return {}

    res = run_suite(parse_suite(base, suite_dir), StubAdapter(handler), tmp_path / "home", run_id="r1")
    assert seen == {"before-write-0": "write the file / old", "after-write-0": "write the file / new"}
    assert {r["arm"]: r["prompt"] for r in res["runs"]} == {
        "before": "write the file / old", "after": "write the file / new"}


def test_python_grader_sees_case_and_arm(base, suite_dir, tmp_path):
    (suite_dir / "gr_var.py").write_text(
        "def check(workdir, result):\n"
        "    return result.arm.vars['home'] == result.case.vars['want'], result.arm.name\n"
    )
    base = variant_base(base)
    base["cases"][0]["vars"] = {"want": "new"}
    base["cases"][0]["graders"] = [{"type": "python", "ref": "gr_var:check"}]
    res = run_suite(parse_suite(base, suite_dir), StubAdapter(writer), tmp_path / "home", run_id="r1")
    assert {r["arm"]: r["passed"] for r in res["runs"]} == {"before": False, "after": True}


def test_arm_with_its_own_skill_installs_and_triggers_under_that_name(base, suite_dir, tmp_path):
    own = ".claude/skills/growth/SKILL.md"
    base["arms"]["other"] = {"file": "skill_new.md", "skill": "growth", "install_path": own}
    seen = {}

    def handler(prompt, workdir, settings):
        arm = settings.transcript_path.stem.split("-")[0]
        seen[arm] = ((workdir / own).exists(), (workdir / ".claude/skills/notes/SKILL.md").exists())
        (workdir / "out.txt").write_text("x")
        return {"skills_invoked": ["growth"]}

    res = run_suite(parse_suite(base, suite_dir), StubAdapter(handler), tmp_path / "home", run_id="r1")
    assert seen == {"none": (False, False), "new": (False, True), "other": (True, False)}
    assert {r["arm"]: r["triggered"] for r in res["runs"]} == {"none": False, "new": False, "other": True}


def test_explicit_baseline_compares_every_other_arm(base, suite_dir, tmp_path):
    base = variant_base(base)
    base["baseline"] = "before"
    res = run_suite(parse_suite(base, suite_dir), StubAdapter(writer), tmp_path / "home", run_id="r1")
    assert [(c["arm"], c["baseline"]) for c in res["metrics"]["comparison"]] == [("after", "before")]


def test_measures_are_recorded_per_run_and_averaged_per_arm(base, suite_dir, tmp_path):
    (suite_dir / "gr_meas.py").write_text(
        "def check(workdir, result):\n"
        "    v = 1.0 if result.arm.name == 'after' else 0.5\n"
        "    return {'wrote': ((workdir / 'out.txt').exists(), 'out.txt'), 'recall': {'value': v}, 'skipped': {'value': None}}\n"
    )
    base = variant_base(base)
    base["cases"][0]["graders"] = [{"type": "python", "ref": "gr_meas:check"}]
    res = run_suite(parse_suite(base, suite_dir), StubAdapter(writer), tmp_path / "home", runs=2, run_id="r1")
    run = next(r for r in res["runs"] if r["arm"] == "after")
    assert run["passed"] and [g["name"] for g in run["graders"]] == ["python:gr_meas:check:wrote"]
    assert run["measures"] == {"recall": 1.0, "skipped": None}
    arms = res["metrics"]["arms"]
    assert arms["before"]["measures"]["recall"] == {"mean": 0.5, "n": 2}
    assert arms["after"]["measures"]["recall"] == {"mean": 1.0, "n": 2}
    assert arms["after"]["measures"]["skipped"] == {"mean": None, "n": 0}
    assert arms["after"]["cases"]["write"]["measures"]["recall"] == {"mean": 1.0, "n": 2}


def test_measures_skip_errored_runs():
    runs = [
        {"arm": "a", "case": "c", "rep": 0, "status": "ok", "passed": True, "measures": {"recall": 1.0}},
        {"arm": "a", "case": "c", "rep": 1, "status": "error", "passed": False, "measures": {"recall": 0.0}},
        {"arm": "a", "case": "c", "rep": 2, "status": "ok", "passed": True},
    ]
    m = compute_metrics(runs, {"c": []}, skill_arms=set(), baseline=None)
    assert m["arms"]["a"]["measures"] == {"recall": {"mean": 1.0, "n": 1}}


def test_summary_text_shows_measures_and_a_neutral_comparison_label(base, suite_dir, tmp_path):
    from skill_factory.report import skill_quality, summary_text

    (suite_dir / "gr_txt.py").write_text(
        "def check(workdir, result):\n"
        "    return {'wrote': ((workdir / 'out.txt').exists(), 'out.txt'), 'recall': {'value': 0.25}}\n"
    )
    base = variant_base(base)
    base["baseline"] = "before"
    base["cases"][0]["graders"] = [{"type": "python", "ref": "gr_txt:check"}]
    suite = parse_suite(base, suite_dir)
    res = run_suite(suite, StubAdapter(writer), tmp_path / "home", run_id="r1")
    text = summary_text(res)
    assert "arm vs baseline: after" in text and "skill arm vs none" not in text
    assert any(line.startswith("recall") and line.split()[1:] == ["0.250", "0.250"] for line in text.splitlines())
    assert skill_quality(suite, res)["skills"] == []


def test_skill_quality_names_an_arms_own_skill(base, suite_dir, tmp_path):
    from skill_factory.report import skill_quality

    base["arms"]["other"] = {"file": "skill_new.md", "skill": "growth",
                             "install_path": ".claude/skills/growth/SKILL.md"}
    suite = parse_suite(base, suite_dir)
    res = run_suite(suite, StubAdapter(writer), tmp_path / "home", run_id="r1")
    assert {r["arm"]: r["skill"] for r in skill_quality(suite, res)["skills"]} == {"new": "notes", "other": "growth"}


def test_tools_reach_the_run_but_not_the_preflight(base, suite_dir, tmp_path):
    from skill_factory.preflight import run_preflight
    from skill_factory.runner import _settings

    base["defaults"]["tools"] = ["Read"]
    suite = parse_suite(base, suite_dir)
    assert _settings(suite, None, None).tools == ["Read"]
    seen = {}

    def handler(prompt, workdir, settings):
        seen["tools"] = settings.tools
        return {}

    run_preflight(StubAdapter(handler), _settings(suite, None, None), tmp_path, tmp_path / "t.jsonl")
    assert seen["tools"] == []
