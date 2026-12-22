# results.json schema (schema_version 5)

Plain JSON, written to `<home>/results/<run-id>/results.json`. Checked by `skill_factory.results_schema.validate_results(results) -> list[str]` (empty list means valid). All times are UTC ISO 8601 with milliseconds; `t` fields are seconds since the start of that run's job (fixture build) unless noted.

## Top level

| key | type | meaning |
|---|---|---|
| schema_version | int | 5. Version 5 added max_run_usd, the run keys cost_usd_host and budget_usd, and the mean_cost_usd_host metric |
| run_id, suite, skill | str | ids and the target skill name |
| started_at, finished_at | iso | whole invocation |
| partial | bool | true if the cost cap stopped scheduling (some runs have status `skipped`) |
| max_usd, spent_usd | float | cap and actual spend, preflight included. `skillfactory run` prints the cap on stderr before the first run, and a sandboxed run always has one (`run_suite` raises ValueError without it). For a sandboxed adapter with a cap, spent_usd is the host's metered number (a run with no host number counts its whole allocation); otherwise it is the sum of the costs the agent reported |
| max_run_usd | float or null | the `--max-run-usd` per-run allocation cap; null means each sandboxed run gets the remaining budget divided by the workers |
| runs_per_case | int | k |
| arms, cases | list[str] | selected, in declared order |
| agent | object | adapter, agent, agent_version, sandbox (bool or null) |
| arm_sources | object | per arm: null when the arm installs no skill, or {kind: git, file or dir, sha, ref, path} |
| arm_vars | object | per arm: the arm's `vars` from the suite file ({} when it has none) |
| baseline | str or null | the arm the others are compared with: the suite's `baseline`, else the first arm without a skill |
| preflight | object or null | {status: ok, leak or inconclusive; problems; cost_usd; cost_usd_host (the host metered number, when sandboxed); error; transcript; denied_total; sandbox; canary}. `canary` is the deterministic, zero-model gate result (ok, problems, probes status per probe, probe_reasons true per probe when the proxy refused it by the rule that probe tests, network (the last entry, socket_filter, says whether vsock and packet sockets are refused inside), fs, hash_differs, real_token_in_evidence, upstream_requests, denials) or null for adapters without one. Null when no preflight ran (stub adapters). A status other than ok aborts the suite before any run, so a results.json only exists with ok or null |
| settings | object | default RunSettings used (model, effort, tools, setting_sources, timeout, extra_args) |
| negative_control | object | per case: {invalid: bool, graders: [...]}. invalid means the case passed on the untouched fixture |
| metrics | object | arms (per arm and per case: runs, passed, pass_rate, pass_at_k, pass_hat_k, trigger_rate, mean_cost_usd, mean_cost_usd_host, mean_duration_s, errors, by_tag, measures, cases), comparison (each compared arm vs baseline), invalid_cases. `measures` is {name: {mean, n}} over the runs that finished without an error and reported a number |
| runs | list | one record per scheduled run, see below |
| out_dir | str | where transcripts and this file live |

## Run record

| key | type | meaning |
|---|---|---|
| arm, case, rep | str, str, int | identity |
| status | str | ok, error or skipped. Skipped records carry no data beyond the prompt and arm |
| passed | bool | status ok and every grader passed |
| error | str or null | adapter or runner error |
| prompt | str | the exact prompt sent (built by the suite's prompt function when it has one) |
| skill_sha | str or null | commit sha (git arm), sha1 of the file (file arm) or sha1 over the names and contents of the folder's files (dir arm); null for the no-skill arm |
| agent | object | adapter, agent, agent_version, sandbox, model, effort, setting_sources, extra_args |
| started_at | iso | job start |
| phases | object | fixture_build_s, skill_install_s, run_s, grade_s, total_s (seconds) |
| cost_usd, duration_s, exit_code | number | totals reported by the adapter. `cost_usd` is the agent's own number |
| cost_usd_host | float or null | what the policy proxy metered for this run on the host, including any request cut off when the run ended (charged its worst case); null without the sandbox or for a skipped run |
| budget_usd | float or null | the dollar allocation the proxy enforced for this run, taken out of max_usd when the run was admitted; null without the sandbox, without a cap, or for a skipped run |
| tokens | object or null | input, output, cache_read, cache_write, summed over turns |
| turns | list | per model turn, see below |
| tool_calls | list | ordered: index, id, name, ok (true, false, or null if no result was seen), t, turn, input_summary (first 200 chars) |
| skills | list | ordered Skill tool uses: index, skill, t, tool_call (index into tool_calls or null) |
| skills_invoked | list[str] | skill names in order |
| triggered | bool | the arm's skill was invoked (a plugin prefix like `ns:skill` counts); false for an arm without a skill |
| graders | list | one entry per grader check: name, passed, reason |
| measures | object | {name: number or null}, the numbers a python grader reported next to its checks; they never decide pass or fail |
| transcript | str | path of the raw stream-json file |
| denials | list | requests the policy proxy refused during the run (last 200): t, reason, method, path, target |
| denied_total | int | total refusals, including any beyond the 200 kept |
| proxy_requests | int or null | requests the policy proxy forwarded to the API for this run, counted on the host; null without the sandbox. `cost_usd` comes from the agent's own output, this number does not |
| events | list | the run-level flow, see below |

### turns

One entry per distinct model message (the stream repeats a message once per content block, so ids are deduplicated): index, message_id, t, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, tool_calls (count started in that turn), cost_usd_est.

`cost_usd_est` is an estimate. The CLI reports only a run total, so the total is split across turns in proportion to a weighted token sum (input 1, output 5, cache read 0.1, cache write 1.25). The per-turn values add up to the run total. Treat them as relative weight, not billing.

### events

Ordered, `seq` runs 0..n-1 with no gaps. Common fields: `seq`, `type`, `t`, `ts`, `t_known`. Events are sorted by time. When the adapter gave no timestamp for a tool call or skill, `t` and `ts` are null and `t_known` is false; the event keeps its position next to the preceding event, and it is never stamped with the current time.

| type | extra fields |
|---|---|
| fixture_built | kind (dir or callable) |
| skill_installed | skill, arm, sha, installed (false for the no-skill arm) |
| run_started | adapter, model |
| skill_invoked | skill, order, tool_call. Emitted right after its tool_call event |
| tool_call | index, name, ok, turn |
| run_finished | exit_code, error, cost_usd |
| graded | passed, graders (count), failed (count) |
| policy_denied | reason, method, path, target. One per kept denial, placed by time between run_started and run_finished |
| run_failed | error. Replaces the events after the failure point when the runner itself raised |

A normal run is: fixture_built, skill_installed, run_started, then tool_call and skill_invoked events in call order, run_finished, graded. Tool and skill timestamps come from when the adapter read each stream line, so they are accurate to the stream flush, not to the model internals. A run that fails inside the runner ends with `run_failed` instead of `graded`; every run ends with one of the two.

## skill_quality.json

Separate contract, see README. One row per skill arm, with an added `arm` field.
