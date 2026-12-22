import threading

import pytest

from skill_factory.adapters import RunResult, StubAdapter
from skill_factory.runner import RunnerError, _Allocator, arm_sha, install_arm, run_suite
from skill_factory.schema import Arm, parse_suite

SKILL = ".claude/skills/notes/SKILL.md"


def make_suite(base, suite_dir, **over):
    base.update(over)
    return parse_suite(base, suite_dir)


def writer(prompt, workdir, settings):
    (workdir / "out.txt").write_text("done")
    return {"cost_usd": 0.01}


def test_install_arm_none_file_git(tmp_path, git_repo, suite_dir):
    repo, c1 = git_repo
    wd = tmp_path / "wd"
    wd.mkdir()
    install_arm(None, wd, SKILL)
    assert not (wd / SKILL).exists()
    install_arm(Arm("file", file=suite_dir / "skill_new.md"), wd, SKILL)
    assert (wd / SKILL).read_text() == "# new skill\n"
    install_arm(Arm("git", repo=str(repo), ref=c1, path="skill.md"), wd, SKILL)
    assert (wd / SKILL).read_text() == "v1\n"
    install_arm(Arm("git", repo=str(repo), ref="HEAD", path="skill.md"), wd, SKILL)
    assert (wd / SKILL).read_text() == "v2\n"


def test_install_arm_git_bad_ref(tmp_path, git_repo):
    repo, _ = git_repo
    with pytest.raises(RunnerError):
        install_arm(Arm("git", repo=str(repo), ref="deadbeef", path="skill.md"), tmp_path, SKILL)


def test_install_arm_missing_file(tmp_path):
    with pytest.raises(RunnerError):
        install_arm(Arm("file", file=tmp_path / "nope.md"), tmp_path, SKILL)


def skill_folder(root):
    d = root / "skill"
    (d / "themes").mkdir(parents=True)
    (d / "SKILL.md").write_text("# folder skill\n")
    (d / "themes" / "ocean.md").write_text("navy\n")
    return d


def test_install_arm_dir_copies_the_whole_folder(tmp_path):
    src = skill_folder(tmp_path)
    wd = tmp_path / "wd"
    wd.mkdir()
    install_arm(Arm("dir", file=src), wd, SKILL)
    assert (wd / SKILL).read_text() == "# folder skill\n"
    assert (wd / ".claude/skills/notes/themes/ocean.md").read_text() == "navy\n"


def test_install_arm_dir_refuses_a_folder_with_links(tmp_path):
    src = skill_folder(tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("host file\n")
    (src / "themes" / "link.txt").symlink_to(secret)
    wd = tmp_path / "wd"
    wd.mkdir()
    with pytest.raises(RunnerError, match="themes/link.txt"):
        install_arm(Arm("dir", file=src), wd, SKILL)
    assert not (wd / ".claude/skills/notes/themes").exists()


def test_install_arm_dir_needs_a_folder_in_the_install_path(tmp_path):
    src = skill_folder(tmp_path)
    wd = tmp_path / "wd"
    wd.mkdir()
    with pytest.raises(RunnerError, match="SKILL.md"):
        install_arm(Arm("dir", file=src), wd, "SKILL.md")
    assert not (wd / "themes").exists()


def test_install_arm_dir_refusals(tmp_path):
    src = skill_folder(tmp_path)
    with pytest.raises(RunnerError, match="SKILL.md"):
        install_arm(Arm("dir", file=src), tmp_path, ".claude/skills/notes/notes.md")
    (src / "SKILL.md").unlink()
    with pytest.raises(RunnerError, match="SKILL.md"):
        install_arm(Arm("dir", file=src), tmp_path, SKILL)
    with pytest.raises(RunnerError, match="not found"):
        install_arm(Arm("dir", file=tmp_path / "nope"), tmp_path, SKILL)


def test_arm_sha_of_a_folder_changes_with_any_file(tmp_path):
    src = skill_folder(tmp_path)
    first = arm_sha(Arm("dir", file=src))
    assert first and first == arm_sha(Arm("dir", file=src))
    (src / "themes" / "ocean.md").write_text("teal\n")
    second = arm_sha(Arm("dir", file=src))
    assert second != first
    (src / "themes" / "ocean.md").rename(src / "themes" / "sea.md")
    assert arm_sha(Arm("dir", file=src)) != second
    assert arm_sha(Arm("dir", file=tmp_path / "nope")) is None


def test_arms_see_their_own_skill(base, suite_dir, tmp_path):
    seen = {}

    def handler(prompt, workdir, settings):
        p = workdir / SKILL
        seen[settings.transcript_path.stem] = p.read_text() if p.exists() else None
        (workdir / "out.txt").write_text("x")
        return {}

    suite = make_suite(base, suite_dir)
    run_suite(suite, StubAdapter(handler), tmp_path / "home", runs=1, run_id="r1")
    assert seen["none-write-0"] is None
    assert seen["new-write-0"] == "# new skill\n"


def test_results_structure_and_grader_reasons(base, suite_dir, tmp_path):
    suite = make_suite(base, suite_dir)
    res = run_suite(suite, StubAdapter(writer), tmp_path / "home", runs=2, run_id="r1")
    assert res["suite"] == "demo" and res["run_id"] == "r1" and res["partial"] is False
    assert len(res["runs"]) == 4
    r = res["runs"][0]
    assert r["status"] == "ok" and r["passed"] is True
    assert r["graders"][0] == {"name": "file_exists:out.txt", "passed": True, "reason": "exists"}
    assert (tmp_path / "home" / "results" / "r1" / "transcripts" / f"{r['arm']}-write-{r['rep']}.jsonl").exists()
    assert res["spent_usd"] == pytest.approx(0.04)
    assert res["metrics"]["arms"]["new"]["pass_rate"] == 1.0


def test_fresh_workdir_per_run_and_cleanup(base, suite_dir, tmp_path):
    dirs, leftovers = [], []

    def handler(prompt, workdir, settings):
        leftovers.append((workdir / "marker").exists())
        (workdir / "marker").write_text("m")
        (workdir / "out.txt").write_text("x")
        dirs.append(workdir)
        return {}

    suite = make_suite(base, suite_dir)
    run_suite(suite, StubAdapter(handler), tmp_path / "home", runs=2, run_id="r1")
    assert not any(leftovers)
    assert len(set(dirs)) == 4
    assert not any(d.exists() for d in dirs)
    assert all(str(d).startswith(str(tmp_path / "home")) for d in dirs)


def test_keep_leaves_workdirs(base, suite_dir, tmp_path):
    dirs = []

    def handler(prompt, workdir, settings):
        dirs.append(workdir)
        return {}

    run_suite(make_suite(base, suite_dir), StubAdapter(handler), tmp_path / "home", keep=True, run_id="r1")
    assert all(d.exists() for d in dirs)


def test_fixture_callable_receives_case(base, suite_dir, tmp_path):
    (suite_dir / "fxmod_runner.py").write_text(
        "def build(workdir, case):\n    (workdir / 'seed.txt').write_text(case.vars.get('seed', 'none'))\n"
    )
    base["fixture"] = {"callable": "fxmod_runner:build"}
    base["cases"][0]["vars"] = {"seed": "hello"}
    base["cases"][0]["graders"] = [{"type": "file_contains", "path": "seed.txt", "text": "hello"},
                                   {"type": "file_exists", "path": "out.txt"}]
    suite = make_suite(base, suite_dir)
    res = run_suite(suite, StubAdapter(writer), tmp_path / "home", run_id="r1")
    assert all(r["passed"] for r in res["runs"])


def test_fixture_dir_is_copied_not_mutated(base, suite_dir, tmp_path):
    def handler(prompt, workdir, settings):
        (workdir / "readme.md").write_text("mutated")
        (workdir / "out.txt").write_text("x")
        return {}

    run_suite(make_suite(base, suite_dir), StubAdapter(handler), tmp_path / "home", run_id="r1")
    assert (suite_dir / "fixture" / "readme.md").read_text() == "fixture\n"


def test_cost_cap_stops_scheduling_and_marks_partial(base, suite_dir, tmp_path):
    def handler(prompt, workdir, settings):
        (workdir / "out.txt").write_text("x")
        return {"cost_usd": 0.4}

    base["cases"][0]["id"] = "c1"
    suite = make_suite(base, suite_dir)
    res = run_suite(suite, StubAdapter(handler), tmp_path / "home", runs=3, max_usd=1.0, workers=1, run_id="r1")
    statuses = [r["status"] for r in res["runs"]]
    assert statuses.count("ok") == 2 and statuses.count("skipped") == 4
    assert res["partial"] is True
    assert res["spent_usd"] == pytest.approx(0.8)
    assert res["max_usd"] == 1.0


def test_cost_cap_holds_with_parallel_workers(base, suite_dir, tmp_path):
    import time

    def handler(prompt, workdir, settings):
        time.sleep(0.05)
        (workdir / "out.txt").write_text("x")
        return {"cost_usd": 0.4}

    suite = make_suite(base, suite_dir)
    res = run_suite(suite, StubAdapter(handler), tmp_path / "home", runs=5, max_usd=1.0, workers=4, run_id="r1")
    assert res["spent_usd"] <= 1.0
    assert [r["status"] for r in res["runs"]].count("ok") == 2


def test_no_cost_data_yet_means_one_run_in_flight(base, suite_dir, tmp_path):
    import threading
    import time
    log, lock = [], threading.Lock()

    def handler(prompt, workdir, settings):
        with lock:
            log.append("start")
        time.sleep(0.1)
        (workdir / "out.txt").write_text("x")
        with lock:
            log.append("end")
        return {"cost_usd": 0.01}

    run_suite(make_suite(base, suite_dir), StubAdapter(handler), tmp_path / "home", runs=3, max_usd=5.0, workers=4,
              run_id="r1")
    assert log[:2] == ["start", "end"]


def test_cost_cap_not_hit_is_not_partial(base, suite_dir, tmp_path):
    res = run_suite(make_suite(base, suite_dir), StubAdapter(writer), tmp_path / "home", max_usd=5.0, run_id="r1")
    assert res["partial"] is False


def test_negative_control_flags_case_passing_on_untouched_fixture(base, suite_dir, tmp_path):
    base["cases"].append({"id": "trivial", "prompt": "nothing to do",
                          "graders": [{"type": "file_exists", "path": "readme.md"}]})
    suite = make_suite(base, suite_dir)
    res = run_suite(suite, StubAdapter(writer), tmp_path / "home", run_id="r1")
    nc = res["negative_control"]
    assert nc["trivial"]["invalid"] is True and nc["write"]["invalid"] is False
    assert res["metrics"]["invalid_cases"] == ["trivial"]
    assert res["metrics"]["arms"]["new"]["cases"]["trivial"]["invalid"] is True
    assert nc["trivial"]["graders"][0]["passed"] is True


def test_adapter_error_is_a_failed_run(base, suite_dir, tmp_path):
    def handler(*a):
        raise RuntimeError("model fell over")

    res = run_suite(make_suite(base, suite_dir), StubAdapter(handler), tmp_path / "home", run_id="r1")
    assert all(r["status"] == "error" and r["passed"] is False for r in res["runs"])
    assert "fell over" in res["runs"][0]["error"]


def test_grader_failure_means_case_fails_with_all_reasons(base, suite_dir, tmp_path):
    base["cases"][0]["graders"] = [{"type": "file_exists", "path": "out.txt"},
                                   {"type": "file_exists", "path": "other.txt"}]
    res = run_suite(make_suite(base, suite_dir), StubAdapter(writer), tmp_path / "home", run_id="r1")
    r = res["runs"][0]
    assert r["passed"] is False
    assert [g["passed"] for g in r["graders"]] == [True, False]


def test_python_grader_sees_before_snapshot(base, suite_dir, tmp_path):
    (suite_dir / "gr_runner.py").write_text(
        "from skill_factory.graders import snapshot\n"
        "def changed(workdir, result):\n"
        "    after = snapshot(workdir)\n"
        "    return sorted(k for k in after if after[k] != result.before.get(k)) == ['out.txt'], 'diff'\n"
    )
    base["cases"][0]["graders"] = [{"type": "python", "ref": "gr_runner:changed"}]
    res = run_suite(make_suite(base, suite_dir), StubAdapter(writer), tmp_path / "home", run_id="r1")
    assert all(r["passed"] for r in res["runs"])


def test_trigger_recorded_and_rate(base, suite_dir, tmp_path):
    def handler(prompt, workdir, settings):
        (workdir / "out.txt").write_text("x")
        return {"skills_invoked": ["notes"] if (workdir / SKILL).exists() else []}

    res = run_suite(make_suite(base, suite_dir), StubAdapter(handler), tmp_path / "home", run_id="r1")
    assert res["metrics"]["arms"]["new"]["trigger_rate"] == 1.0
    assert res["metrics"]["arms"]["none"]["trigger_rate"] is None


def test_arm_and_case_filters(base, suite_dir, tmp_path):
    res = run_suite(make_suite(base, suite_dir), StubAdapter(writer), tmp_path / "home", arms=["new"],
                    cases=["write"], run_id="r1")
    assert {r["arm"] for r in res["runs"]} == {"new"}
    with pytest.raises(RunnerError):
        run_suite(make_suite(base, suite_dir), StubAdapter(writer), tmp_path / "home", arms=["bogus"])
    with pytest.raises(RunnerError):
        run_suite(make_suite(base, suite_dir), StubAdapter(writer), tmp_path / "home", cases=["bogus"])


def test_parallel_workers(base, suite_dir, tmp_path):
    res = run_suite(make_suite(base, suite_dir), StubAdapter(writer), tmp_path / "home", runs=5, workers=4,
                    run_id="r1")
    assert len(res["runs"]) == 10 and all(r["passed"] for r in res["runs"])


def test_disallowed_tools_reach_adapter(base, suite_dir, tmp_path):
    got = []
    base["defaults"]["disallowed_tools"] = ["Write(//mnt/**)"]

    def handler(prompt, workdir, settings):
        got.append(settings.disallowed_tools)
        return {}

    run_suite(make_suite(base, suite_dir), StubAdapter(handler), tmp_path / "home", arms=["none"], run_id="r1")
    assert got[0] == ["Write(//mnt/**)"]


def test_a_sandboxed_adapter_needs_a_model_before_anything_runs(base, suite_dir, tmp_path):
    calls = []
    adapter = StubAdapter(lambda *a: calls.append(a) or {})
    adapter.sandboxed = True
    base["defaults"] = {"effort": "high", "timeout": 60}
    with pytest.raises(RunnerError, match="model"):
        run_suite(make_suite(base, suite_dir), adapter, tmp_path / "home", arms=["none"], run_id="r1")
    assert calls == []
    run_suite(make_suite(base, suite_dir), adapter, tmp_path / "home", arms=["none"], run_id="r2",
              overrides={"model": "m"}, max_usd=1.0)
    assert calls


def test_a_sandboxed_adapter_needs_a_dollar_cap_and_an_unsandboxed_one_does_not(base, suite_dir, tmp_path):
    calls = []
    adapter = StubAdapter(lambda *a: calls.append(a) or {})
    adapter.sandboxed = True
    with pytest.raises(ValueError, match="sandboxed run needs a dollar cap"):
        run_suite(make_suite(base, suite_dir), adapter, tmp_path / "home", arms=["none"], run_id="r1",
                  overrides={"model": "m"})
    assert calls == [] and not (tmp_path / "home" / "results" / "r1").exists()
    adapter.sandboxed = False
    run_suite(make_suite(base, suite_dir), adapter, tmp_path / "home", arms=["none"], run_id="r2")
    assert calls


def test_settings_passed_to_adapter(base, suite_dir, tmp_path):
    got = []

    def handler(prompt, workdir, settings):
        got.append(settings)
        return {}

    run_suite(make_suite(base, suite_dir), StubAdapter(handler), tmp_path / "home", arms=["none"], run_id="r1",
              overrides={"model": "other-model", "extra_args": ["--strict-mcp-config"]})
    assert got[0].model == "other-model" and got[0].effort == "high" and got[0].timeout == 60
    assert got[0].extra_args == ["--strict-mcp-config"]


class Metered:
    agent, real, sandboxed = "metered", False, True

    def __init__(self, max_usd, host, together=1):
        self.max_usd, self.host = max_usd, host
        self.lock = threading.Lock()
        self.budgets, self.live, self.spent = [], [], 0.0
        self.together = threading.Barrier(together) if together > 1 else None

    def describe(self):
        return {"adapter": "Metered", "agent": self.agent, "agent_version": None, "sandbox": True}

    def run(self, prompt, workdir, settings):
        budget = settings.budget_usd
        with self.lock:
            self.budgets.append(budget)
            self.live.append(budget)
            n = len(self.budgets)
            assert self.spent + sum(self.live) <= self.max_usd
        if self.together is not None and n <= self.together.parties:
            self.together.wait(5)
        (workdir / "out.txt").write_text("x")
        host = None
        try:
            host = self.host(n, budget)
            return RunResult(cost_usd=0.001, cost_usd_host=host)
        finally:
            with self.lock:
                self.live.remove(budget)
                self.spent += budget if host is None else host


def metered_run(base, suite_dir, tmp_path, adapter, **kw):
    return run_suite(make_suite(base, suite_dir), adapter, tmp_path / "home", run_id="r1", **kw)


def test_with_one_worker_each_sandboxed_run_gets_the_whole_remaining_budget(base, suite_dir, tmp_path):
    a = Metered(1.0, lambda n, b: 0.25)
    res = metered_run(base, suite_dir, tmp_path, a, runs=2, workers=1, max_usd=1.0)
    assert a.budgets == [1.0, 0.75, 0.5, 0.25]
    assert sorted(r["budget_usd"] for r in res["runs"]) == sorted(a.budgets)
    assert all(r["status"] == "ok" and r["cost_usd_host"] == 0.25 and r["cost_usd"] == 0.001 for r in res["runs"])
    assert res["spent_usd"] == 1.0 and res["partial"] is False and res["max_run_usd"] is None


def test_with_three_workers_each_run_gets_a_third_and_nothing_starts_once_the_budget_is_gone(base, suite_dir,
                                                                                              tmp_path):
    a = Metered(3.0, lambda n, b: b, together=3)
    res = metered_run(base, suite_dir, tmp_path, a, runs=3, workers=3, max_usd=3.0)
    assert a.budgets == [1.0, 1.0, 1.0]
    statuses = [r["status"] for r in res["runs"]]
    assert statuses.count("ok") == 3 and statuses.count("skipped") == 3
    assert all(r["budget_usd"] is None and r["cost_usd_host"] is None for r in res["runs"] if r["status"] == "skipped")
    assert res["spent_usd"] == 3.0 and res["partial"] is True


def test_max_run_usd_caps_each_allocation(base, suite_dir, tmp_path):
    a = Metered(1.0, lambda n, b: b)
    res = metered_run(base, suite_dir, tmp_path, a, runs=2, workers=1, max_usd=1.0, max_run_usd=0.25)
    assert a.budgets == [0.25] * 4 and res["max_run_usd"] == 0.25 and res["spent_usd"] == 1.0
    assert all(r["status"] == "ok" for r in res["runs"])


def test_a_run_that_spends_its_whole_allocation_leaves_nothing_for_the_next(base, suite_dir, tmp_path):
    a = Metered(1.0, lambda n, b: b)
    res = metered_run(base, suite_dir, tmp_path, a, workers=1, max_usd=1.0)
    assert a.budgets == [1.0]
    assert sorted(r["status"] for r in res["runs"]) == ["ok", "skipped"] and res["partial"] is True


def test_a_leftover_below_the_mean_run_cost_starts_no_run_and_is_reported_as_not_run(base, suite_dir, tmp_path):
    from skill_factory.report import summary_text
    a = Metered(1.0, lambda n, b: min(0.45, b))
    res = metered_run(base, suite_dir, tmp_path, a, runs=2, workers=1, max_usd=1.0)
    assert a.budgets == [1.0, 0.55]
    assert [r["status"] for r in res["runs"]].count("skipped") == 2 and res["partial"] is True
    assert res["spent_usd"] == pytest.approx(0.9)
    assert "2 runs not executed" in summary_text(res)


def test_the_first_runs_always_start_and_a_leftover_below_the_mean_does_not():
    gate = _Allocator(1.0, 0.0, 1, None)
    assert gate.admit() == (True, 1.0)
    gate.release(1.0, None, 0.9)
    assert gate.admit() == (False, None)


def test_a_small_explicit_max_run_usd_still_starts_every_run_the_budget_covers():
    gate = _Allocator(1.0, 0.0, 1, 0.1)
    for _ in range(10):
        admitted, grant = gate.admit()
        assert admitted and grant == pytest.approx(0.1)
        gate.release(grant, None, grant)
    assert gate.admit()[0] is False


def test_a_share_split_over_more_workers_than_are_running_is_raised_to_the_mean_cost():
    gate = _Allocator(1.0, 0.0, 4, None)
    grants = [gate.admit()[1] for _ in range(4)]
    for g in grants:
        gate.release(g, None, 0.15)
    assert gate.admit() == (True, pytest.approx(0.15))


@pytest.mark.parametrize("max_usd,share,runs", [(0.6, 0.2, 3), (0.3, 0.1, 3), (2.0, 0.4, 5), (0.7, 0.1, 7)])
def test_a_budget_that_pays_for_a_whole_number_of_runs_starts_all_of_them(max_usd, share, runs):
    gate = _Allocator(max_usd, 0.0, 1, share)
    started = 0
    while True:
        admitted, budget = gate.admit()
        if not admitted:
            break
        started += 1
        gate.release(budget, None, None)
    assert started == runs


def test_a_grant_below_the_floor_waits_for_a_release_while_other_grants_are_out():
    gate = _Allocator(1.0, 0.0, 2, None)
    first, second = gate.admit()[1], gate.admit()[1]
    gate.release(first, None, 0.45)
    got = []
    waiter = threading.Thread(target=lambda: got.append(gate.admit()))
    waiter.start()
    waiter.join(0.3)
    assert got == []
    gate.release(second, None, 0.1)
    waiter.join(5)
    assert got == [(True, pytest.approx(0.275))]


@pytest.mark.parametrize("workers", [1, 2, 3])
def test_the_total_granted_never_exceeds_max_usd_whatever_the_runs_cost(base, suite_dir, tmp_path, workers):
    import random
    rng, lock = random.Random(workers), threading.Lock()

    def host(n, budget):
        with lock:
            return budget * rng.random()

    a = Metered(2.0, host)
    res = metered_run(base, suite_dir, tmp_path, a, runs=6, workers=workers, max_usd=2.0)
    assert all(r["status"] in ("ok", "skipped") for r in res["runs"]) and a.budgets
    assert res["spent_usd"] <= 2.0


def no_host_cost(n, budget):
    if n == 1:
        return None
    return 0.0


def adapter_raises(n, budget):
    if n == 1:
        raise RuntimeError("adapter fell over")
    return 0.0


@pytest.mark.parametrize("host,status", [(no_host_cost, "ok"), (adapter_raises, "error")])
def test_a_run_without_a_host_cost_is_charged_its_whole_allocation(base, suite_dir, tmp_path, host, status):
    a = Metered(1.0, host)
    res = metered_run(base, suite_dir, tmp_path, a, runs=2, workers=1, max_usd=1.0, max_run_usd=0.25)
    assert a.budgets == [0.25] * 4 and res["spent_usd"] == 0.25
    assert [r["status"] for r in res["runs"]].count(status) == (1 if status == "error" else 4)


def test_an_unsandboxed_adapter_keeps_the_reported_cost_cap_and_gets_no_budget(base, suite_dir, tmp_path):
    seen = []

    def handler(prompt, workdir, settings):
        seen.append(settings.budget_usd)
        (workdir / "out.txt").write_text("x")
        return {"cost_usd": 0.4, "cost_usd_host": 9.0}

    base["cases"][0]["id"] = "c1"
    res = run_suite(make_suite(base, suite_dir), StubAdapter(handler), tmp_path / "home", runs=3, max_usd=1.0,
                    max_run_usd=0.25, workers=1, run_id="r1")
    assert [r["status"] for r in res["runs"]].count("ok") == 2 and res["spent_usd"] == pytest.approx(0.8)
    assert seen == [None, None] and all(r["budget_usd"] is None for r in res["runs"])


def test_the_preflight_of_a_sandboxed_adapter_gets_the_whole_budget_and_its_host_cost_is_spent(base, suite_dir,
                                                                                                 tmp_path, monkeypatch):
    from skill_factory import runner
    pre_budgets = []

    def fake_preflight(adapter, settings, *a, **k):
        pre_budgets.append(settings.budget_usd)
        return {"status": "ok", "problems": [], "cost_usd": 0.01, "cost_usd_host": 0.5, "error": None,
                "transcript": None, "denied_total": 0, "canary": None, "sandbox": True}

    monkeypatch.setattr(runner, "run_preflight", fake_preflight)
    a = Metered(2.0, lambda n, b: 0.0)
    res = metered_run(base, suite_dir, tmp_path, a, workers=1, max_usd=2.0, preflight=True)
    assert pre_budgets == [2.0] and a.budgets == [1.5, 1.5] and res["spent_usd"] == 0.5
