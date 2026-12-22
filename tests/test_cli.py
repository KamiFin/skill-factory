from contextlib import nullcontext
from pathlib import Path

import pytest

from skill_factory.adapters import StubAdapter
from skill_factory.cli import main

DEMO = Path(__file__).resolve().parents[1] / "suites" / "demo" / "suite.yaml"


def stub(prompt, workdir, settings):
    (workdir / "notes").mkdir(exist_ok=True)
    (workdir / "notes" / "today.md").write_text("- remember the milk\n")
    return {"cost_usd": 0.01}


def test_validate_ok(capsys):
    assert main(["validate", str(DEMO)]) == 0
    assert "ok" in capsys.readouterr().out


def test_validate_reports_schema_errors(tmp_path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text("suite: x\n")
    assert main(["validate", str(bad)]) == 1
    assert "arms" in capsys.readouterr().err


def test_run_prints_summary_and_writes_files(tmp_path, capsys):
    code = main(["run", str(DEMO), "--home", str(tmp_path), "--runs", "2", "--max-usd", "1"],
                adapter=StubAdapter(stub))
    out = capsys.readouterr().out
    assert code == 0
    assert "skill arm vs none" in out and "pass^k" in out
    runs = list((tmp_path / "results").iterdir())
    assert len(runs) == 1
    assert (runs[0] / "results.json").exists() and (runs[0] / "skill_quality.json").exists()


def test_run_partial_exit_code(tmp_path, capsys):
    code = main(["run", str(DEMO), "--home", str(tmp_path), "--runs", "5", "--max-usd", "0.02"],
                adapter=StubAdapter(stub))
    assert code == 2
    assert "PARTIAL" in capsys.readouterr().out


def test_run_unknown_arm(tmp_path, capsys):
    assert main(["run", str(DEMO), "--home", str(tmp_path), "--arms", "bogus"], adapter=StubAdapter(stub)) == 1
    assert "unknown arms" in capsys.readouterr().err


def test_lean_flag_adds_strict_mcp(tmp_path):
    seen = []

    def handler(prompt, workdir, settings):
        seen.append(settings.extra_args)
        return stub(prompt, workdir, settings)

    main(["run", str(DEMO), "--home", str(tmp_path), "--arms", "none", "--lean"], adapter=StubAdapter(handler))
    assert "--strict-mcp-config" in seen[0]


def test_cli_run_checkpoints_results_while_running(tmp_path, monkeypatch):
    from pathlib import Path
    from skill_factory import cli
    from skill_factory.adapters import StubAdapter
    demo = Path(__file__).resolve().parents[1] / "suites" / "demo" / "suite.yaml"
    seen = []
    orig = cli.write_outputs
    monkeypatch.setattr(cli, "write_outputs", lambda s, r: seen.append(r["partial"]) or orig(s, r))
    cli.main(["run", str(demo), "--home", str(tmp_path / "h")], adapter=StubAdapter())
    assert len(seen) >= 2 and seen[:-1] == [True] * (len(seen) - 1) and seen[-1] is False


def sandboxed_stub():
    a = StubAdapter(stub)
    a.sandboxed = True
    return a


def checked_on(monkeypatch, day):
    import dataclasses
    from skill_factory import metering
    prices = dataclasses.replace(metering.load_prices(), checked=day)
    monkeypatch.setattr(metering, "load_prices", lambda path=None: prices)


def test_a_sandboxed_run_warns_once_when_the_price_table_is_stale(tmp_path, capsys, monkeypatch):
    import datetime
    checked_on(monkeypatch, datetime.date(2000, 1, 2))
    main(["run", str(DEMO), "--home", str(tmp_path), "--model", "m", "--max-usd", "1"], adapter=sandboxed_stub())
    warnings = [line for line in capsys.readouterr().err.splitlines() if line.startswith("warning")]
    assert len(warnings) == 1 and "2000-01-02" in warnings[0] and "src/skill_factory/prices.json" in warnings[0]


def test_no_price_warning_when_the_table_is_fresh_or_the_run_is_not_sandboxed(tmp_path, capsys, monkeypatch):
    import datetime
    checked_on(monkeypatch, datetime.date.today())
    main(["run", str(DEMO), "--home", str(tmp_path / "a"), "--model", "m"], adapter=sandboxed_stub())
    checked_on(monkeypatch, datetime.date(2000, 1, 2))
    main(["run", str(DEMO), "--home", str(tmp_path / "b")], adapter=StubAdapter(stub))
    assert "warning" not in capsys.readouterr().err


def test_max_run_usd_reaches_the_results(tmp_path, capsys):
    import json
    main(["run", str(DEMO), "--home", str(tmp_path), "--model", "m", "--max-usd", "1", "--max-run-usd", "0.25"],
         adapter=sandboxed_stub())
    results = json.loads(next((tmp_path / "results").iterdir()).joinpath("results.json").read_text())
    assert results["max_run_usd"] == 0.25
    assert {r["budget_usd"] for r in results["runs"] if r["status"] != "skipped"} == {0.25}


@pytest.mark.parametrize("cmd,flag,value", [("run", "--max-usd", "nan"), ("run", "--max-usd", "inf"),
                                            ("run", "--max-usd", "0"), ("run", "--max-usd", "-1"),
                                            ("run", "--max-run-usd", "nan"), ("run", "--max-run-usd", "0"),
                                            ("judge", "--max-usd", "nan"), ("judge", "--max-usd", "-inf")])
def test_a_spend_limit_that_is_not_a_finite_number_above_zero_is_a_usage_error(tmp_path, capsys, cmd, flag, value):
    target = str(DEMO) if cmd == "run" else str(tmp_path)
    home = ["--home", str(tmp_path)] if cmd == "run" else []
    code = main([cmd, target, *home, f"{flag}={value}"], adapter=StubAdapter(stub))
    assert code == 1 and flag in capsys.readouterr().err
    assert not (tmp_path / "results").exists()


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "abc"])
def test_a_body_cap_that_is_not_a_whole_number_above_zero_is_a_usage_error(tmp_path, capsys, value):
    with pytest.raises(SystemExit) if value in ("1.5", "abc") else nullcontext():
        code = main(["run", str(DEMO), "--home", str(tmp_path), f"--max-body-kb={value}"], adapter=StubAdapter(stub))
        assert code == 1
    assert "--max-body-kb" in capsys.readouterr().err
    assert not (tmp_path / "results").exists()


def test_the_body_cap_flag_reaches_the_adapter_in_bytes_and_defaults_to_512_kib(tmp_path, monkeypatch):
    from skill_factory import cli
    made = []
    monkeypatch.setattr(cli, "ClaudeCodeAdapter", lambda **kw: made.append(kw) or sandboxed_stub())
    main(["run", str(DEMO), "--home", str(tmp_path / "a"), "--model", "m", "--max-body-kb", "2048"])
    main(["run", str(DEMO), "--home", str(tmp_path / "b"), "--model", "m"])
    assert made == [{"max_body": 2048 * 1024}, {"max_body": 512 * 1024}]


def budget_lines(capsys):
    return [line for line in capsys.readouterr().err.splitlines() if line.startswith("budget ")]


@pytest.mark.parametrize("flags,line", [
    (["--max-usd", "5", "--max-run-usd", "1.25"], "budget 5.00 USD (--max-usd), at most 1.25 per run (--max-run-usd)"),
    (["--max-usd", "5", "--workers", "4"], "budget 5.00 USD (--max-usd), split over 4 workers"),
    (["--max-usd", "0.5"], "budget 0.50 USD (--max-usd), split over 1 worker"),
    (["--max-usd", "0.001", "--max-run-usd", "0.0005"],
     "budget 0.001 USD (--max-usd), at most 0.0005 per run (--max-run-usd)"),
])
def test_a_sandboxed_run_states_its_dollar_cap_before_the_first_run(tmp_path, capsys, flags, line):
    main(["run", str(DEMO), "--home", str(tmp_path), "--model", "m", *flags], adapter=sandboxed_stub())
    err = capsys.readouterr().err.splitlines()
    assert line in err and err.index(line) < min(i for i, x in enumerate(err) if x.startswith("  "))


def test_an_unsandboxed_run_states_that_its_cap_goes_by_reported_cost(tmp_path, capsys):
    main(["run", str(DEMO), "--home", str(tmp_path), "--max-usd", "1"], adapter=StubAdapter(stub))
    assert budget_lines(capsys) == ["budget 1.00 USD (--max-usd), going by the cost the agent reports"]
