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
