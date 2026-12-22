import pytest

from skill_factory.metrics import compute_metrics, pass_at_k, pass_hat_k


def run(arm, case, rep, passed, cost=0.01, dur=2.0, trig=False, status="ok"):
    return {"arm": arm, "case": case, "rep": rep, "status": status, "passed": passed,
            "cost_usd": cost, "duration_s": dur, "triggered": trig}


def test_pass_at_k_vs_pass_hat_k():
    assert pass_at_k([True, False, False]) is True
    assert pass_hat_k([True, False, False]) is False
    assert pass_at_k([False, False]) is False
    assert pass_hat_k([True, True, True]) is True
    assert pass_at_k([]) is False and pass_hat_k([]) is False


CASES = {"a": ["explicit"], "b": ["natural"]}


def test_arm_metrics_and_k_math():
    runs = [
        run("new", "a", 0, True, trig=True), run("new", "a", 1, True, trig=True), run("new", "a", 2, True, trig=False),
        run("new", "b", 0, True), run("new", "b", 1, False), run("new", "b", 2, False),
        run("none", "a", 0, True), run("none", "a", 1, False), run("none", "a", 2, False),
        run("none", "b", 0, False), run("none", "b", 1, False), run("none", "b", 2, False),
    ]
    m = compute_metrics(runs, CASES, skill_arms={"new"}, baseline="none")
    new = m["arms"]["new"]
    assert new["runs"] == 6 and new["passed"] == 4
    assert new["pass_rate"] == pytest.approx(4 / 6)
    assert new["pass_at_k"] == 1.0
    assert new["pass_hat_k"] == 0.5
    assert new["trigger_rate"] == pytest.approx(2 / 6)
    assert new["mean_cost_usd"] == pytest.approx(0.01)
    assert new["mean_duration_s"] == 2.0
    assert new["cases"]["a"]["pass_hat_k"] == 1.0 and new["cases"]["b"]["pass_hat_k"] == 0.0
    assert new["cases"]["b"]["k"] == 3
    assert new["by_tag"] == {"explicit": 1.0, "natural": pytest.approx(1 / 3)}
    none = m["arms"]["none"]
    assert none["trigger_rate"] is None
    assert none["pass_at_k"] == 0.5 and none["pass_hat_k"] == 0.0


def test_comparison_vs_none():
    runs = [run("new", "a", 0, True), run("new", "b", 0, True), run("none", "a", 0, True), run("none", "b", 0, False)]
    m = compute_metrics(runs, CASES, skill_arms={"new"}, baseline="none")
    c = m["comparison"][0]
    assert c["arm"] == "new" and c["baseline"] == "none"
    assert c["pass_rate"] == 1.0 and c["baseline_pass_rate"] == 0.5 and c["delta"] == 0.5
    assert c["win_rate"] == 0.75


def test_win_rate_counts_ties_as_half():
    runs = [run("new", "a", 0, True), run("none", "a", 0, True)]
    m = compute_metrics(runs, {"a": []}, skill_arms={"new"}, baseline="none")
    assert m["comparison"][0]["win_rate"] == 0.5


def test_invalid_cases_excluded_from_arm_rates_but_listed():
    runs = [run("new", "a", 0, True), run("new", "b", 0, False)]
    m = compute_metrics(runs, CASES, skill_arms={"new"}, baseline=None, invalid={"b"})
    assert m["arms"]["new"]["pass_rate"] == 1.0
    assert m["arms"]["new"]["cases"]["b"]["invalid"] is True
    assert m["invalid_cases"] == ["b"]


def test_host_cost_is_averaged_per_arm_beside_the_reported_cost():
    runs = [dict(run("new", "a", 0, True), cost_usd_host=0.02), dict(run("new", "a", 1, True), cost_usd_host=0.04),
            run("none", "a", 0, True)]
    arms = compute_metrics(runs, {"a": []}, skill_arms={"new"}, baseline="none")["arms"]
    assert arms["new"]["mean_cost_usd_host"] == pytest.approx(0.03) and arms["new"]["mean_cost_usd"] == 0.01
    assert arms["new"]["cases"]["a"]["mean_cost_usd_host"] == pytest.approx(0.03)
    assert arms["none"]["mean_cost_usd_host"] is None


def test_skipped_runs_are_ignored():
    runs = [run("new", "a", 0, True), run("new", "a", 1, False, status="skipped", cost=None)]
    m = compute_metrics(runs, {"a": []}, skill_arms={"new"}, baseline=None)
    assert m["arms"]["new"]["runs"] == 1 and m["arms"]["new"]["cases"]["a"]["k"] == 1


def test_errored_runs_count_as_failures():
    runs = [run("new", "a", 0, False, status="error")]
    m = compute_metrics(runs, {"a": []}, skill_arms={"new"}, baseline=None)
    assert m["arms"]["new"]["pass_rate"] == 0.0 and m["arms"]["new"]["errors"] == 1


def test_no_baseline_means_no_comparison():
    m = compute_metrics([run("new", "a", 0, True)], {"a": []}, skill_arms={"new"}, baseline=None)
    assert m["comparison"] == []
