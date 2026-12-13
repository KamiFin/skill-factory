import datetime
import json

import pytest
import yaml

from skill_factory.adapters import StubAdapter
from skill_factory.cli import main
from skill_factory.draft import DraftError, draft_case
from skill_factory.schema import load_suite

DAY = datetime.date(2026, 12, 11)


@pytest.fixture
def skill_file(tmp_path):
    p = tmp_path / "src" / "SKILL.md"
    p.parent.mkdir()
    p.write_text("---\nname: notes\n---\n# notes\nSave notes to notes/today.md\n")
    return p


def make(skill_file, tmp_path, **kw):
    args = {"skill": "notes", "prompt": "jot down the milk", "expected": "a line in notes/today.md",
            "out": tmp_path / "drafts", "today": DAY}
    args.update(kw)
    return draft_case(skill_file, **args)


def test_first_papercut_writes_a_valid_suite(skill_file, tmp_path):
    res = make(skill_file, tmp_path, got="it answered in chat and wrote nothing")
    assert res["suite"] == tmp_path / "drafts" / "notes" / "suite.yaml"
    assert res["added"] and res["case"] == "pc-20261211-1"
    suite = load_suite(res["suite"])
    assert suite.name == "draft-notes"
    assert suite.skill.name == "notes" and suite.skill.install_path == ".claude/skills/notes/SKILL.md"
    assert list(suite.arms) == ["none", res["arm"]]
    assert suite.arms[res["arm"]].file.read_text() == skill_file.read_text()
    case = suite.cases[0]
    assert case.prompt == "jot down the milk"
    assert case.rubric == "a line in notes/today.md"
    assert case.tags == ["draft", "natural"]
    assert case.graders == [{"type": "skill_triggered", "skill": "notes"}]
    assert case.vars["papercut"]["got"] == "it answered in chat and wrote nothing"
    assert case.vars["papercut"]["date"] == "2026-12-11"


def test_second_papercut_appends_and_reuses_the_arm(skill_file, tmp_path):
    first = make(skill_file, tmp_path)
    second = make(skill_file, tmp_path, prompt="note: call the bank")
    assert second["case"] == "pc-20261211-2" and second["arm"] == first["arm"]
    suite = load_suite(second["suite"])
    assert [c.id for c in suite.cases] == ["pc-20261211-1", "pc-20261211-2"]
    assert len(suite.arms) == 2


def test_changed_skill_adds_an_arm_and_keeps_the_old_snapshot(skill_file, tmp_path):
    first = make(skill_file, tmp_path)
    old_text = skill_file.read_text()
    skill_file.write_text(old_text + "Never answer in chat only.\n")
    second = make(skill_file, tmp_path, prompt="note: call the bank")
    suite = load_suite(second["suite"])
    assert second["arm"] != first["arm"]
    assert list(suite.arms) == ["none", first["arm"], second["arm"]]
    assert suite.arms[first["arm"]].file.read_text() == old_text


def test_same_prompt_is_not_added_twice(skill_file, tmp_path):
    first = make(skill_file, tmp_path)
    again = make(skill_file, tmp_path, expected="something else")
    assert not again["added"] and again["case"] == first["case"]
    assert len(load_suite(again["suite"]).cases) == 1


def test_base_suite_lends_fixture_and_defaults(skill_file, suite_dir, write_suite, base, tmp_path):
    base["defaults"]["disallowed_tools"] = ["Read(//mnt/**)"]
    base["prompt"] = "mod:prompt"
    base_path = write_suite(base)
    res = draft_case(skill_file, skill="handoff", prompt="handoff", expected="a state file", base=base_path, today=DAY)
    assert res["suite"] == suite_dir / "draft-handoff.yaml"
    raw = yaml.safe_load(res["suite"].read_text())
    assert raw["fixture"] == {"dir": "fixture"}
    assert raw["defaults"] == base["defaults"]
    assert "prompt" not in raw
    assert raw["target"] == {"skill": "handoff", "install_path": ".claude/skills/handoff/SKILL.md", "source": "vault"}
    suite = load_suite(res["suite"])
    assert suite.arms[res["arm"]].file.parent == suite_dir
    assert yaml.safe_load(base_path.read_text()) == base


def test_plugin_skill_is_installed_under_its_short_name(skill_file, tmp_path):
    res = make(skill_file, tmp_path, skill="ecc:tdd")
    suite = load_suite(res["suite"])
    assert res["suite"].parent.name == "ecc-tdd"
    assert suite.skill.name == "tdd" and suite.skill.install_path == ".claude/skills/tdd/SKILL.md"
    assert suite.cases[0].vars["papercut"]["skill"] == "ecc:tdd"


@pytest.mark.parametrize("kw", [{"skill": "../x"}, {"skill": "-x"}, {"prompt": "  "}, {"expected": ""}, {"tag": "a b"}])
def test_bad_input_is_refused_and_writes_nothing(skill_file, tmp_path, kw):
    with pytest.raises(DraftError):
        make(skill_file, tmp_path, **kw)
    assert not (tmp_path / "drafts").exists()


def test_missing_skill_file_is_refused(tmp_path):
    with pytest.raises(DraftError, match="skill file"):
        make(tmp_path / "nope.md", tmp_path)


def test_base_and_out_together_are_refused(skill_file, suite_dir, write_suite, base, tmp_path):
    with pytest.raises(DraftError, match="either"):
        make(skill_file, tmp_path, base=write_suite(base))


def test_a_file_that_is_not_a_draft_suite_is_left_alone(skill_file, tmp_path):
    target = tmp_path / "drafts" / "notes" / "suite.yaml"
    target.parent.mkdir(parents=True)
    target.write_text("suite: mine\ncases: nope\n")
    with pytest.raises(DraftError):
        make(skill_file, tmp_path)
    assert target.read_text() == "suite: mine\ncases: nope\n"
    assert [p.name for p in target.parent.iterdir()] == ["suite.yaml"]


def test_cli_draft_then_run(skill_file, tmp_path, capsys):
    code = main(["draft", str(skill_file), "--skill", "notes", "--prompt", "jot down the milk",
                 "--expected", "a line in notes/today.md", "--out", str(tmp_path / "drafts")])
    out = capsys.readouterr().out
    suite_path = tmp_path / "drafts" / "notes" / "suite.yaml"
    assert code == 0
    assert str(suite_path) in out and "skillfactory run" in out
    assert main(["validate", str(suite_path)]) == 0
    code = main(["run", str(suite_path), "--home", str(tmp_path / "home"), "--max-usd", "1"],
                adapter=StubAdapter(lambda prompt, workdir, settings: {"cost_usd": 0.01}))
    assert code == 0
    runs = list((tmp_path / "home" / "results").iterdir())
    assert len(runs) == 1 and (runs[0] / "results.json").exists()


def test_cli_draft_json(skill_file, tmp_path, capsys):
    code = main(["draft", str(skill_file), "--skill", "notes", "--prompt=-x is not an option here",
                 "--expected", "e", "--home", str(tmp_path / "home"), "--json"])
    res = json.loads(capsys.readouterr().out)
    assert code == 0
    assert res["suite"] == str(tmp_path / "home" / "drafts" / "notes" / "suite.yaml")
    assert res["case"].startswith("pc-") and res["added"] is True and res["arm"].startswith("v-")
    assert load_suite(res["suite"]).cases[0].prompt == "-x is not an option here"


def test_cli_draft_reports_errors(skill_file, tmp_path, capsys):
    code = main(["draft", str(skill_file), "--skill", "../x", "--prompt", "p", "--expected", "e",
                 "--out", str(tmp_path / "drafts")])
    assert code == 1
    assert "error" in capsys.readouterr().err


def test_parallel_calls_keep_every_case(skill_file, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(lambda i: make(skill_file, tmp_path, prompt=f"prompt {i}"), range(16)))
    suite = load_suite(got[0]["suite"])
    assert len(suite.cases) == 16
    assert sorted(r["case"] for r in got) == sorted(c.id for c in suite.cases)
    assert {c.prompt for c in suite.cases} == {f"prompt {i}" for i in range(16)}


@pytest.mark.parametrize("field", ["prompt", "expected", "got"])
def test_control_characters_are_refused(skill_file, tmp_path, field):
    with pytest.raises(DraftError, match="control"):
        make(skill_file, tmp_path, **{field: "next\x85line"})


def test_newlines_and_unicode_round_trip(skill_file, tmp_path):
    text = "line one\n- bullet: \"quoted\" # hash\n\tcaf\u00e9 \u65e5\u672c"
    res = make(skill_file, tmp_path, prompt=text)
    assert load_suite(res["suite"]).cases[0].prompt == text
    assert not make(skill_file, tmp_path, prompt=text)["added"]


def test_two_skill_names_with_one_slug_do_not_share_a_suite(skill_file, tmp_path):
    make(skill_file, tmp_path, skill="a:b")
    with pytest.raises(DraftError, match="another skill"):
        make(skill_file, tmp_path, skill="a-b")
    assert len(load_suite(tmp_path / "drafts" / "a-b" / "suite.yaml").cases) == 1


def test_repeat_prompt_with_changed_skill_reports_the_new_arm(skill_file, tmp_path, capsys):
    first = make(skill_file, tmp_path)
    assert first["new_arm"]
    skill_file.write_text(skill_file.read_text() + "more\n")
    again = make(skill_file, tmp_path)
    assert not again["added"] and again["new_arm"] and again["arm"] != first["arm"]
