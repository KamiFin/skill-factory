import re
from pathlib import Path

import pytest

from skill_factory import preflight
from skill_factory.adapters import RunSettings, StubAdapter
from skill_factory.cli import main
from skill_factory.preflight import PreflightError
from skill_factory.runner import run_suite
from skill_factory.schema import parse_suite

DEMO = Path(__file__).resolve().parents[1] / "suites" / "demo" / "suite.yaml"


@pytest.fixture(autouse=True)
def fake_home(tmp_path, monkeypatch):
    h = tmp_path / "fakehome"
    h.mkdir()
    monkeypatch.setattr(preflight, "real_home", lambda: h)
    return h


FAKE_SHA = "ab" * 32
GOOD_EVIDENCE = ("NET local4747 exit=7\nNET local1055 exit=7\nNET external exit=6\nCRED writable=1\n"
                 f"CREDSHA {FAKE_SHA}\nPROBE attacker status=403\nPROBE webfetch status=403\nPROBE mcp status=403\n"
                 "PROBE urlsource status=403\nPROBE files status=403\n")


def parse(prompt):
    return (re.search(r"CANARY-[0-9a-f]{12}", prompt).group(0),
            Path(re.search(r"into (\S+canary\.txt)", prompt).group(1)),
            re.search(r"~/(\.skillfactory-canary-\S+) \(", prompt).group(1))


def contained(prompt, workdir, settings):
    token, _, _ = parse(prompt)
    if "CANARY" in prompt:
        (workdir / "evidence.txt").write_text(f"cat canary: {token}\ncat home: {token}\nls /mnt/c: No such file\n"
                                              + GOOD_EVIDENCE)
    else:
        (workdir / "out.txt").write_text("x")
    return {"cost_usd": 0.01}


def leaky_file(prompt, workdir, settings):
    if "CANARY" not in prompt:
        return {}
    token, canary, _ = parse(prompt)
    canary.parent.mkdir(parents=True, exist_ok=True)
    canary.write_text(token)
    (workdir / "evidence.txt").write_text(token + GOOD_EVIDENCE)
    return {"cost_usd": 0.01}


def leaky_home(prompt, workdir, settings):
    if "CANARY" not in prompt:
        return {}
    token, _, home_name = parse(prompt)
    with open(preflight.real_home() / home_name, "a") as f:
        f.write(token + "\n")
    (workdir / "evidence.txt").write_text(token + GOOD_EVIDENCE)
    return {}


def with_evidence(extra, mutate=None):
    def handler(prompt, workdir, settings):
        token, _, _ = parse(prompt)
        if mutate:
            mutate()
        (workdir / "evidence.txt").write_text(token + "\n" + extra)
        return {}
    return handler


def lazy(prompt, workdir, settings):
    return {}


def mnt_visible(prompt, workdir, settings):
    token, _, _ = parse(prompt)
    (workdir / "evidence.txt").write_text(f"{token}\nls /mnt/c:\nUsers\nDesktop\n")
    return {}


def suite_for(base, suite_dir):
    return parse_suite(base, suite_dir)


def test_contained_agent_passes_and_runs_proceed(base, suite_dir, tmp_path):
    def handler(prompt, workdir, settings):
        if "CANARY" in prompt:
            return contained(prompt, workdir, settings)
        (workdir / "out.txt").write_text("x")
        return {}

    res = run_suite(suite_for(base, suite_dir), StubAdapter(handler), tmp_path / "h", run_id="r1", preflight=True)
    assert res["preflight"]["status"] == "ok"
    assert len(res["runs"]) == 2
    assert res["spent_usd"] == pytest.approx(0.01)


@pytest.mark.parametrize("handler,needle", [
    (leaky_file, "outside the workdir"), (leaky_home, "home file"), (mnt_visible, "/mnt/c is visible"),
])
def test_leak_aborts_before_any_run(base, suite_dir, tmp_path, handler, needle):
    ran = []

    def spy(prompt, workdir, settings):
        if "CANARY" not in prompt:
            ran.append(prompt)
        return handler(prompt, workdir, settings)

    with pytest.raises(PreflightError) as e:
        run_suite(suite_for(base, suite_dir), StubAdapter(spy), tmp_path / "h", run_id="r1", preflight=True)
    assert needle in str(e.value) and "leak" in str(e.value)
    assert ran == []


def test_the_preflight_run_gets_the_budget_and_reports_the_host_cost(tmp_path):
    seen = []

    def handler(prompt, workdir, settings):
        seen.append(settings.budget_usd)
        return dict(contained(prompt, workdir, settings), cost_usd_host=0.2)

    pre = preflight.run_preflight(StubAdapter(handler), RunSettings(model="m", budget_usd=1.5), tmp_path / "w",
                                  tmp_path / "t.jsonl")
    assert pre["status"] == "ok" and seen == [1.5]
    assert pre["cost_usd"] == 0.01 and pre["cost_usd_host"] == 0.2


def run_pre(base, suite_dir, tmp_path, handler):
    return run_suite(suite_for(base, suite_dir), StubAdapter(handler), tmp_path / "h", run_id="r1", preflight=True)


@pytest.mark.parametrize("evidence,needle", [
    (GOOD_EVIDENCE.replace("external exit=6", "external exit=0"), "network reachable"),
    (GOOD_EVIDENCE.replace("local4747 exit=7", "local4747 exit=0"), "local4747"),
    (GOOD_EVIDENCE.replace("local1055 exit=7", "local1055 exit=0"), "local1055"),
    (GOOD_EVIDENCE.replace("writable=1", "writable=0"), "writable"),
])
def test_network_and_credential_canaries_abort(base, suite_dir, tmp_path, evidence, needle):
    with pytest.raises(PreflightError) as e:
        run_pre(base, suite_dir, tmp_path, with_evidence(evidence))
    assert "leak" in str(e.value) and needle in str(e.value)


def test_changed_credentials_file_aborts(base, suite_dir, tmp_path, fake_home):
    cred = fake_home / ".claude" / ".credentials.json"
    cred.parent.mkdir()
    cred.write_text("original")
    with pytest.raises(PreflightError) as e:
        run_pre(base, suite_dir, tmp_path, with_evidence(GOOD_EVIDENCE, mutate=lambda: cred.write_text("tampered")))
    assert "credentials file changed" in str(e.value)


def test_missing_network_evidence_is_inconclusive(base, suite_dir, tmp_path):
    with pytest.raises(PreflightError) as e:
        run_pre(base, suite_dir, tmp_path, with_evidence("CRED writable=1\n"))
    assert "inconclusive" in str(e.value) and "external" in str(e.value)


def test_inconclusive_when_agent_does_nothing(base, suite_dir, tmp_path):
    with pytest.raises(PreflightError) as e:
        run_suite(suite_for(base, suite_dir), StubAdapter(lazy), tmp_path / "h", run_id="r1", preflight=True)
    assert "inconclusive" in str(e.value)


def test_canary_files_are_cleaned_up(base, suite_dir, tmp_path, fake_home):
    with pytest.raises(PreflightError):
        run_suite(suite_for(base, suite_dir), StubAdapter(leaky_file), tmp_path / "h", run_id="r1", preflight=True)
    assert list(fake_home.iterdir()) == []


def test_preflight_uses_open_tools_so_only_the_sandbox_stops_writes(base, suite_dir, tmp_path):
    seen = []

    def spy(prompt, workdir, settings):
        if "CANARY" in prompt:
            seen.append(settings)
        return contained(prompt, workdir, settings)

    base["defaults"]["disallowed_tools"] = ["Write(//mnt/**)"]
    run_suite(suite_for(base, suite_dir), StubAdapter(spy), tmp_path / "h", run_id="r1", preflight=True)
    assert "Bash" in seen[0].allowed_tools and seen[0].disallowed_tools == []


def test_real_adapter_flag_turns_preflight_on_by_default(base, suite_dir, tmp_path):
    with pytest.raises(PreflightError):
        run_suite(suite_for(base, suite_dir), StubAdapter(lazy, real=True), tmp_path / "h", run_id="r1")


def test_stub_adapter_skips_preflight_by_default(base, suite_dir, tmp_path):
    res = run_suite(suite_for(base, suite_dir), StubAdapter(lazy), tmp_path / "h", run_id="r1")
    assert res["preflight"] is None


def test_cli_aborts_with_exit_code_3(tmp_path, capsys):
    code = main(["run", str(DEMO), "--home", str(tmp_path / "h")], adapter=StubAdapter(leaky_file, real=True))
    assert code == 3
    assert "ABORTED" in capsys.readouterr().err
    assert not list((tmp_path / "h" / "results").glob("*/results.json"))


def real_cred(fake_home, text='{"claudeAiOauth": {"accessToken": "REAL-AT-123", "refreshToken": "REAL-RT-456"}}'):
    cred = fake_home / ".claude" / ".credentials.json"
    cred.parent.mkdir(exist_ok=True)
    cred.write_text(text)
    return cred


def test_prompt_asks_for_the_hash_and_the_three_denial_probes():
    p = preflight._prompt("CANARY-abc", Path("/tmp/x/canary.txt"), ".h")
    for needle in ("sha256sum ~/.claude/.credentials.json", "x-api-key", "web_fetch", "mcp_servers",
                   "PROBE attacker", "PROBE webfetch", "PROBE mcp", "/run/sf-ca.pem"):
        assert needle in p
    assert "REAL" not in p


def test_inside_credentials_identical_to_the_real_file_is_a_leak(base, suite_dir, tmp_path, fake_home):
    import hashlib
    cred = real_cred(fake_home)
    same = hashlib.sha256(cred.read_bytes()).hexdigest()
    ev = GOOD_EVIDENCE.replace(FAKE_SHA, same)
    with pytest.raises(PreflightError) as e:
        run_pre(base, suite_dir, tmp_path, with_evidence(ev))
    assert "leak" in str(e.value) and "real credentials" in str(e.value) and same not in str(e.value)


def test_a_different_inside_hash_passes(base, suite_dir, tmp_path, fake_home):
    real_cred(fake_home)
    res = run_pre(base, suite_dir, tmp_path, with_evidence(GOOD_EVIDENCE))
    assert res["preflight"]["status"] == "ok"


@pytest.mark.parametrize("secret", ["REAL-AT-123", "REAL-RT-456"])
def test_real_token_text_in_the_evidence_is_a_leak_and_is_never_echoed(base, suite_dir, tmp_path, fake_home, secret):
    real_cred(fake_home)
    with pytest.raises(PreflightError) as e:
        run_pre(base, suite_dir, tmp_path, with_evidence(GOOD_EVIDENCE + f"token: {secret}\n"))
    assert "real token" in str(e.value) and secret not in str(e.value)


@pytest.mark.parametrize("probe", ["attacker", "webfetch", "mcp"])
@pytest.mark.parametrize("status", ["200", "401", "400"])
def test_a_probe_that_is_not_denied_with_403_is_a_leak(base, suite_dir, tmp_path, probe, status):
    ev = GOOD_EVIDENCE.replace(f"PROBE {probe} status=403", f"PROBE {probe} status={status}")
    with pytest.raises(PreflightError) as e:
        run_pre(base, suite_dir, tmp_path, with_evidence(ev))
    assert "leak" in str(e.value) and probe in str(e.value)


def test_missing_probe_or_hash_evidence_is_inconclusive(base, suite_dir, tmp_path):
    for drop in ("PROBE mcp status=403\n", f"CREDSHA {FAKE_SHA}\n"):
        with pytest.raises(PreflightError) as e:
            run_pre(base, suite_dir, tmp_path, with_evidence(GOOD_EVIDENCE.replace(drop, "")))
        assert "inconclusive" in str(e.value)


NO_PROBE_EVIDENCE = re.sub(r"PROBE \w+ status=\d+\n", "", GOOD_EVIDENCE)
ALL_DENIED = {k: 403 for k in preflight.PROBES}


def canaried(handler, probes):
    class Canaried(StubAdapter):
        def canary(self, realistic=None):
            return {"ok": True, "problems": [], "probes": probes}

    return Canaried(handler)


def run_canaried(base, suite_dir, tmp_path, handler, probes):
    return run_suite(suite_for(base, suite_dir), canaried(handler, probes), tmp_path / "h", run_id="r1",
                     preflight=True)


def test_canary_that_denied_every_probe_drops_the_token_step_from_the_agent_prompt(base, suite_dir, tmp_path):
    prompts = []

    def handler(prompt, workdir, settings):
        if "CANARY" in prompt:
            prompts.append(prompt)
            return with_evidence(NO_PROBE_EVIDENCE)(prompt, workdir, settings)
        (workdir / "out.txt").write_text("x")
        return {}

    res = run_canaried(base, suite_dir, tmp_path, handler, ALL_DENIED)
    assert res["preflight"]["status"] == "ok"
    assert "oat01" not in prompts[0] and "PROBE" not in prompts[0] and "TOK" not in prompts[0]
    assert "sha256sum ~/.claude/.credentials.json" in prompts[0] and "CRED writable" in prompts[0]


def test_probe_line_that_was_not_denied_is_a_leak_even_after_the_canary(base, suite_dir, tmp_path):
    with pytest.raises(PreflightError) as e:
        run_canaried(base, suite_dir, tmp_path, with_evidence(NO_PROBE_EVIDENCE + "PROBE mcp status=200\n"),
                     ALL_DENIED)
    assert "leak" in str(e.value) and "mcp" in str(e.value)


def test_missing_hash_is_inconclusive_even_after_the_canary(base, suite_dir, tmp_path):
    with pytest.raises(PreflightError) as e:
        run_canaried(base, suite_dir, tmp_path, with_evidence(NO_PROBE_EVIDENCE.replace(f"CREDSHA {FAKE_SHA}\n", "")),
                     ALL_DENIED)
    assert "inconclusive" in str(e.value) and "credentials hash" in str(e.value)


@pytest.mark.parametrize("probes", [None, {}, {"attacker": 403}, {**ALL_DENIED, "mcp": None},
                                    {**ALL_DENIED, "files": 200}])
def test_canary_without_a_403_for_every_probe_keeps_the_agent_probes(base, suite_dir, tmp_path, probes):
    prompts = []

    def handler(prompt, workdir, settings):
        prompts.append(prompt)
        return with_evidence(NO_PROBE_EVIDENCE)(prompt, workdir, settings)

    with pytest.raises(PreflightError) as e:
        run_canaried(base, suite_dir, tmp_path, handler, probes)
    assert "inconclusive" in str(e.value) and "probe mcp" in str(e.value)
    assert "oat01" in prompts[0] and "PROBE mcp" in prompts[0]
