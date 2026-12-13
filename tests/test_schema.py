import pytest

from skill_factory.schema import SchemaError, load_suite, parse_suite


def errors_of(data, base_dir):
    with pytest.raises(SchemaError) as e:
        parse_suite(data, base_dir)
    return "\n".join(e.value.errors)


def test_valid_suite_loads(write_suite, base, suite_dir):
    suite = load_suite(write_suite(base))
    assert suite.name == "demo"
    assert suite.skill.name == "notes"
    assert suite.arms["none"] is None
    assert suite.arms["new"].kind == "file"
    assert suite.arms["new"].file == suite_dir / "skill_new.md"
    assert suite.fixture.kind == "dir" and suite.fixture.dir == suite_dir / "fixture"
    assert suite.defaults.model == "claude-haiku-5-5"
    assert suite.defaults.timeout == 60
    assert suite.cases[0].tags == ["explicit"]


def test_git_arm(base, suite_dir):
    base["arms"]["old"] = {"git": "/some/repo", "ref": "abc123", "path": "SKILL.md"}
    suite = parse_suite(base, suite_dir)
    arm = suite.arms["old"]
    assert (arm.kind, arm.ref, arm.path) == ("git", "abc123", "SKILL.md")


def test_missing_suite_name(base, suite_dir):
    del base["suite"]
    assert "suite" in errors_of(base, suite_dir)


def test_missing_target_fields(base, suite_dir):
    base["target"] = {"skill": "notes"}
    assert "target.install_path" in errors_of(base, suite_dir)


def test_git_arm_missing_ref(base, suite_dir):
    base["arms"]["old"] = {"git": "/r", "path": "SKILL.md"}
    assert "arms.old" in errors_of(base, suite_dir)


def test_arm_with_two_sources(base, suite_dir):
    base["arms"]["old"] = {"file": "a.md", "git": "/r", "ref": "x", "path": "p"}
    assert "arms.old" in errors_of(base, suite_dir)


def test_dir_arm(base, suite_dir):
    base["arms"]["folder"] = {"dir": "skill"}
    arm = parse_suite(base, suite_dir).arms["folder"]
    assert (arm.kind, arm.file) == ("dir", suite_dir / "skill")


@pytest.mark.parametrize("other", [{"file": "a.md"}, {"git": "/r", "ref": "x", "path": "p"}])
def test_dir_arm_with_a_second_source(base, suite_dir, other):
    base["arms"]["folder"] = {"dir": "skill", **other}
    assert "arms.folder" in errors_of(base, suite_dir)


def test_dir_arm_must_be_text(base, suite_dir):
    base["arms"]["folder"] = {"dir": ["skill"]}
    assert "arms.folder" in errors_of(base, suite_dir)


def test_arm_bad_type(base, suite_dir):
    base["arms"]["old"] = "just a string"
    assert "arms.old" in errors_of(base, suite_dir)


def test_no_arms(base, suite_dir):
    base["arms"] = {}
    assert "arms" in errors_of(base, suite_dir)


def test_fixture_needs_exactly_one(base, suite_dir):
    base["fixture"] = {"dir": "fixture", "callable": "m:f"}
    assert "fixture" in errors_of(base, suite_dir)
    base["fixture"] = {}
    assert "fixture" in errors_of(base, suite_dir)


def test_fixture_callable_format(base, suite_dir):
    base["fixture"] = {"callable": "nocolon"}
    assert "module:function" in errors_of(base, suite_dir)


def test_fixture_dir_must_exist(base, suite_dir):
    base["fixture"] = {"dir": "nope"}
    assert "does not exist" in errors_of(base, suite_dir)


def test_unknown_grader_type(base, suite_dir):
    base["cases"][0]["graders"] = [{"type": "vibes"}]
    msg = errors_of(base, suite_dir)
    assert "cases[0].graders[0]" in msg and "vibes" in msg


def test_grader_required_fields(base, suite_dir):
    base["cases"][0]["graders"] = [{"type": "file_exists"}, {"type": "command"}, {"type": "skill_triggered"}]
    msg = errors_of(base, suite_dir)
    assert "graders[0]" in msg and "graders[1]" in msg and "graders[2]" in msg


def test_file_contains_needs_text_xor_regex(base, suite_dir):
    base["cases"][0]["graders"] = [{"type": "file_contains", "path": "a"}]
    assert "text or regex" in errors_of(base, suite_dir)
    base["cases"][0]["graders"] = [{"type": "file_contains", "path": "a", "text": "x", "regex": "y"}]
    assert "text or regex" in errors_of(base, suite_dir)


def test_bad_regex(base, suite_dir):
    base["cases"][0]["graders"] = [{"type": "file_contains", "path": "a", "regex": "("}]
    assert "regex" in errors_of(base, suite_dir)


def test_python_grader_ref_format(base, suite_dir):
    base["cases"][0]["graders"] = [{"type": "python", "ref": "nocolon"}]
    assert "module:function" in errors_of(base, suite_dir)


def test_case_without_prompt_or_graders(base, suite_dir):
    base["cases"] = [{"id": "x", "graders": []}]
    msg = errors_of(base, suite_dir)
    assert "prompt" in msg and "graders" in msg


def test_duplicate_case_ids(base, suite_dir):
    base["cases"].append(dict(base["cases"][0]))
    assert "duplicate" in errors_of(base, suite_dir)


def test_no_cases(base, suite_dir):
    base["cases"] = []
    assert "cases" in errors_of(base, suite_dir)


def test_errors_are_aggregated(base, suite_dir):
    del base["suite"]
    base["cases"][0]["graders"] = [{"type": "vibes"}]
    base["arms"]["old"] = 5
    e = pytest.raises(SchemaError, parse_suite, base, suite_dir).value
    assert len(e.errors) >= 3


def test_defaults_validation(base, suite_dir):
    base["defaults"] = {"timeout": "soon", "allowed_tools": "Read", "disallowed_tools": 3}
    msg = errors_of(base, suite_dir)
    assert "defaults.timeout" in msg and "defaults.allowed_tools" in msg and "defaults.disallowed_tools" in msg


def test_non_mapping_top_level(suite_dir):
    assert "mapping" in errors_of(["a"], suite_dir)


def test_invalid_yaml_file(suite_dir):
    p = suite_dir / "bad.yaml"
    p.write_text("a: [1,\n")
    with pytest.raises(SchemaError):
        load_suite(p)


def test_case_vars_and_defaults(base, suite_dir):
    base["cases"][0]["vars"] = {"inbox": "x"}
    suite = parse_suite(base, suite_dir)
    assert suite.cases[0].vars == {"inbox": "x"}
    assert suite.defaults.allowed_tools == []
    assert suite.defaults.setting_sources == "project,local"


def test_pass_env_defaults_empty_and_validates(base, suite_dir):
    assert parse_suite(base, suite_dir).defaults.pass_env == []
    base["defaults"] = {"pass_env": ["MY_FLAG"]}
    assert parse_suite(base, suite_dir).defaults.pass_env == ["MY_FLAG"]
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GITHUB_TOKEN", "DB_PASSWORD"):
        base["defaults"] = {"pass_env": [name]}
        assert "must not name secrets" in errors_of(base, suite_dir)
    base["defaults"] = {"pass_env": "KEY"}
    assert "defaults.pass_env" in errors_of(base, suite_dir)


def test_git_ref_that_looks_like_an_option_is_refused(base, suite_dir):
    base["arms"]["old"] = {"git": "/r", "ref": "--output=/tmp/x", "path": "SKILL.md"}
    assert "option" in errors_of(base, suite_dir)
    base["arms"]["old"] = {"git": "/r", "ref": "634b07b", "path": "-evil"}
    assert "option" in errors_of(base, suite_dir)


def test_environment_defaults_to_bare_and_accepts_realistic_with_a_vault(base, suite_dir, tmp_path):
    s = parse_suite(base, suite_dir)
    assert s.environment == "bare" and s.vault is None
    base["environment"] = "realistic"
    base["vault"] = str(tmp_path)
    s = parse_suite(base, suite_dir)
    assert s.environment == "realistic" and s.vault == tmp_path


def test_environment_must_be_known_and_realistic_needs_an_existing_vault(base, suite_dir, tmp_path):
    base["environment"] = "weird"
    assert "environment" in errors_of(base, suite_dir)
    base["environment"] = "realistic"
    assert "vault" in errors_of(base, suite_dir)
    base["vault"] = str(tmp_path / "nope")
    assert "vault" in errors_of(base, suite_dir)
    base["environment"] = "bare"
    base["vault"] = str(tmp_path)
    assert "vault" in errors_of(base, suite_dir)


def test_defaults_tools_is_a_list_and_reaches_the_suite(base, suite_dir):
    base["defaults"]["tools"] = ["Read"]
    assert parse_suite(base, suite_dir).defaults.tools == ["Read"]
    base["defaults"]["tools"] = "Read"
    with pytest.raises(SchemaError) as e:
        parse_suite(base, suite_dir)
    assert any("defaults.tools" in x for x in e.value.errors)


def test_tools_flag_in_extra_args_is_refused(base, suite_dir):
    base["defaults"]["extra_args"] = ["--strict-mcp-config", "--tools", "Read"]
    with pytest.raises(SchemaError) as e:
        parse_suite(base, suite_dir)
    assert any("defaults.tools" in x and "extra_args" in x for x in e.value.errors)
