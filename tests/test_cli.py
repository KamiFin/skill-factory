from pathlib import Path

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
