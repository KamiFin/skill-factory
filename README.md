# skill-factory

An eval runner for agent skills. It runs a set of prompts (cases) against several versions of a skill (arms), each in a fresh working directory, grades the resulting files with code, and reports pass rates, pass@k, pass^k, skill trigger rate, cost and duration per arm. One arm is always "no skill", so the report answers whether the skill beats the bare model.

Python 3.10+, `uv` for the environment. Real runs shell out to `claude -p` with the logged-in CLI (no API key needed).

## Install and test

    uv sync
    uv run pytest -q
    uv run skillfactory validate suites/demo/suite.yaml

## Usage

    uv run skillfactory run suites/demo/suite.yaml --runs 3 --workers 3 --max-usd 1.00
    uv run skillfactory run <suite> --arms none,new --cases capture,route --model claude-haiku-5-5 --effort high --lean

Options: `--runs` (k, runs per case per arm), `--workers`, `--max-usd` (default 5.0), `--max-run-usd` (the budget of one sandboxed run, default what is left of `--max-usd` divided by the workers), `--max-body-kb` (the largest request body in KiB the host proxy forwards for a sandboxed run, default 512; a larger one gets a 413 that names the cap and this flag), `--model`, `--effort`, `--timeout`, `--lean` (adds `--strict-mcp-config`), `--keep` (keep workdirs), `--seed`, `--home`. Before the first run it prints the cap on stderr, for example `budget 5.00 USD (--max-usd), split over 4 workers`. Called from Python, `run_suite` raises ValueError for a sandboxed adapter without `max_usd`, because a sandboxed run needs a dollar cap for the host to enforce. Exit code 0 normal, 1 schema or usage error, 2 partial run (cost cap hit), 3 preflight failed.

Home defaults to `~/.cache/skill-factory` (override with `SKILLFACTORY_HOME` or `--home`). Workdirs go under `home/work/<run-id>/`, outputs under `home/results/<run-id>/`:

- `results.json`: every run (prompt, skill sha, agent, phases, tool calls, turns with tokens, ordered events), every grader with its reason, negative control, metrics. Schema in `SCHEMA.md`
- `report.html`: one self-contained page (no network requests, data embedded) written at the end of every run

## Demo results

Four suites ship in `suites/demo/`. The numbers below are one pass on 2026-12-12 with Claude Haiku 5.5 at high effort, 3 runs per case per arm, all inside the sandbox. Total spend $0.34. They are small samples (6 or 9 runs per arm), enough to show the shape, not to quote to a decimal.

| suite | arm | pass | pass^k | trigger | what happened |
|---|---|---|---|---|---|
| `demo` (toy notes skill) | none | 0/6 | 0% | | the bare model never puts the note in `notes/today.md` |
| | v1 | 6/6 | 100% | 100% | |
| | broken | 0/6 | 0% | 100% | invoked every time, and every time it saves to the wrong place |
| `anthropic/theme-factory` | none | 0/9 | 0% | | the palettes live in the skill's files, the bare model cannot know them |
| | skill | 9/9 | 100% | 100% | |
| `anthropic/brand-guidelines` | none | 7/9 | 33% | | the bare model knows the three brand colors; twice it left out the fonts |
| | skill | 9/9 | 100% | 100% | |
| `anthropic/internal-comms` | none | 0/9 | 0% | | writes a markdown document, not the company format |
| | skill | 6/9 | 67% | 100% | both 3P cases 3/3, the FAQ case 0/3 |

Three things the table shows that a single pass rate would hide:

- A skill can be invoked on every run and still fail every run. The `broken` arm of the toy suite describes a file layout the project does not have. Trigger rate 100%, pass rate 0%.
- A skill can add consistency where it adds little capability. Without brand-guidelines the model passes 78% of runs but only one case in three passes all three runs; with it, every run passes.
- A skill can work for one task and not for another. internal-comms fixes the 3P update completely. On the FAQ case the model invokes the skill, reads `examples/faq-answers.md`, and still writes numbered bold questions in place of the `- *Question*:` and `- *Answer*:` lines the guide shows. The 3P guide calls its format strict; the FAQ guide says the format "should be pretty basic", and the model treats that as optional.

The Anthropic skills are unmodified copies, see `suites/demo/anthropic/README.md` for the source commit and license.

## Report and labels

    uv run skillfactory label <run-dir> [--port N] [--no-browser]
    uv run skillfactory report <run-dir> [--copy-to <folder>]
    uv run skillfactory labels <run-dir> <exported labels file>

`skillfactory label` is the way to label. It serves the report on 127.0.0.1 for as long as you label, opens it in the browser, and writes every Pass, Fail, Unsure or note change straight to `labels.json` in the run folder (un-labelling a run removes it). The page pings every 30 s; the command stops 120 s after the page is closed (10 minutes if it is never opened), or on Ctrl-C, then rebuilds `report.html` with the labels. Nothing keeps running. The URL carries a random token, and the server answers only to that path, to a `127.0.0.1:<port>` Host header and, for writes, to its own Origin.

Each save sends the page's full label set and replaces `labels.json`, which is how un-labelling works: keep one tab per run open, and do not merge an export into the same run while a labelling session is open, or the older state wins.

The static `report.html` still works offline: labels then stay in the browser until you export them and merge them with `skillfactory labels`.

The report shows how the run was produced (suite, preflight, fixture, skill install, agent run, graders), pass rate, pass@k, pass^k and trigger rate per arm, cost and time per step, one square per run by case and arm, skills and tools used per arm, failed checks, and every run with its prompt, timeline (phases, model turns sized by estimated cost, tool calls, skill invocations), event flow, grader reasons and what the agent did (text, tool calls and results from the transcript, each cut at 4000 characters).

Each run has Pass, Fail and Unsure buttons and a note. Labels live in the browser (localStorage, keyed by run id). "Export labels" downloads `labels-<run-id>.json`; `skillfactory labels` checks it (run id, known runs, verdict, note length), merges it into `<run-dir>/labels.json` keeping the newer label per run, and rebuilds the report with the labels embedded. Shape: `{"schema_version": 1, "run_id": "...", "labels": {"<arm>/<case>/<rep>": {"verdict": "pass|fail|unsure", "note": "...", "at": "<UTC ISO time>"}}}`.

Blind labelling hides arms, grader verdicts and every summary, shuffles the runs in a fixed order and replaces the arm in workdir paths. It cannot hide what the agent itself did: a run that calls the skill is visibly a skill arm, though not which version.

The report contains prompts, tool inputs and tool results from the runs. Treat it like the transcripts: it is written 0600 and is not meant to be published for private suites.

## Judge

    uv run skillfactory judge <run-dir> [--suite <suite file>] [--model M] [--effort E] [--cases a,b] [--redo] [--workers N] [--max-usd X]

A blind model judge for a finished run. For each run it gives two independent answers: an outcome verdict (pass or fail against the task and the rubric) and a `wasteful` flag (clearly more steps than the task needed). It writes `judge.json` in the run folder and, when `labels.json` exists, prints how often it agrees with your labels: overall, on the runs you passed, on the runs you failed, per case, and every disagreement with the judge's reason. A judge is only worth trusting on a suite after that comparison; until then the code graders are the result. Once `judge.json` exists, `skillfactory report` shows the judge's verdict and reasons on each run and its agreement with you and with the code checks in the labels panel; blind labelling hides all of it.

What the judge sees: the task prompt, the rubric, the date of the run, the count of tool calls and failures, and the recorded steps (the agent's words, tool inputs, tool results, final answer). What it does not see: the arm, the grader verdicts, `Skill` tool calls and their results, and the run name in paths. It cannot be fully blind: an agent that writes "per the skill" in its own text gives the arm away.

The rubric lives in the suite file: a `judge:` block (`model`, `effort`, `rubric` for rules common to every case) and a `rubric:` text on a case. Write rubrics from the rules a person would grade by, then read the disagreements: a rule stricter than your own labels fails good runs. Without `--suite` the judge grades against the task alone.

The judge runs through the same sandboxed adapter as a suite, in an empty folder, with no tools (`--tools ""`), no MCP servers, no settings and its own system prompt. The recorded run is untrusted text: it is wrapped in a tag with a random name and the judge is told to treat it as data. The worst a hostile transcript can do is earn a wrong verdict. The answer must be one JSON object; anything else is recorded as unreadable and judged again on the next call. Runs already judged are skipped unless `--redo`, and a redo keeps the old verdict until the new one arrives. `judge.json` holds one model's verdicts: judging with another model or effort is refused unless it replaces the whole file (`--redo` without `--cases`). `--max-usd` caps one call and is checked before each run starts, so parallel workers can pass it by a few runs. Default model `claude-haiku-5-5` at high effort; the calibration run of 71 runs cost about 0.20 USD.

Efficiency labels: the label page has a Wasteful button next to Pass, Fail and Unsure (it needs a verdict first), stored as `"wasteful": true` on the label. A label without it counts as not wasteful in the comparison, so the efficiency numbers mean something only on runs labelled after the button existed.

## Draft cases from real failures

    uv run skillfactory draft <skill file> --skill notes --prompt "jot down the milk" \
        --expected "a line in notes/today.md" [--got "it answered in chat"] [--tag natural] [--source user] \
        [--base <suite file>] [--out <folder>] [--home <folder>] [--json]

Evals should start from failures that happened. `draft` turns one of them into a case that runs, in the minute after it was noticed: the prompt is the case prompt, `--expected` becomes the case rubric, `--got` and the date are kept under `vars.papercut`, and the skill file is copied as it is now (`skill-<sha>.md`) and added as an arm named `v-<sha>` next to `none`. Later failures of the same skill append to the same suite; a changed skill file adds a new arm and keeps the old snapshot, so the fix can be compared with the version that failed. The same prompt is never added twice: a repeat keeps the first rubric and says so. Calls for the same suite wait for each other, so two failures logged at once both land.

Without `--base` the draft goes to `<home>/drafts/<skill>/suite.yaml` with an empty fixture and the read and write tools. With `--base` it is written next to that suite as `draft-<skill>.yaml` and borrows its fixture, defaults, environment and judge block, so a skill that needs a real fixture gets one. Every write is checked against the suite schema first; a file that is not a draft suite is never overwritten. `--json` prints the result (`suite`, `case`, `arm`, `snapshot`, `added`, `new_arm`) as one object for a caller that logs it. Two limits: the file is rewritten on every new case or arm, so hand edits to graders survive but YAML comments do not, and the fixture and defaults are copied from the base once, when the draft suite is created.

A draft is not a finished case. Its only code check is `skill_triggered`, which says whether the skill was called, not whether it did the right thing. Read the transcript, then replace or extend the grader with a check of the expected behaviour; until then use the rubric with labels or the judge.

## Isolation

Real runs execute inside bubblewrap (`sandbox.py`, on by default in `ClaudeCodeAdapter`; constructing it raises `SandboxError` if bwrap, socat or prlimit is missing, it never falls back to running unsandboxed).

- Filesystem: the run's workdir and a throwaway HOME are the only host folders a run can write to. `/tmp`, `/etc` and `/dev` are in-memory mounts private to the run, writable and gone when it ends; `/etc` starts with a few resolver and certificate files bound read-only. `/usr`, the `claude` install folder and the `claude` binary are read-only (the rest of `~/.local/bin` is not mounted), and `/mnt`, the real home and every other host path do not exist. The throwaway HOME is removed in a `finally`, and the host never reads anything back from it.
- Credentials: the real login never enters the sandbox. A per-run fake `.credentials.json` (same shape, dummy `sk-ant-oat01-SFFAKE-...` tokens, far-future expiry, bound read-only) is mounted instead. The host proxy reads the real access token from `~/.claude/.credentials.json` at request time and puts it on the outgoing request only. It never refreshes tokens; if the real token has expired the run fails with "real access token expired" and the session is flagged. `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` and any secret-named variable are never passed: the suite schema rejects secret-named `defaults.pass_env` entries and `child_env` filters them. Environment values travel in the process environment, never in the bwrap argument list.
- Network: `--unshare-net`. The only way out is a host-side policy proxy on a per-run unix socket (`proxy.py`), bridged to `127.0.0.1:18080` inside the sandbox by socat, with `HTTPS_PROXY` pointing at it and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`. A network namespace does not cover every socket family (on WSL a vsock socket reaches the Windows host), so a seccomp filter allows only unix, IPv4, IPv6 and netlink sockets, refuses every other family and blocks io_uring, which can open sockets without the `socket` call. The filter is built for x86_64 and aarch64; on another machine type the sandbox counts as unavailable. The proxy accepts CONNECT to `api.anthropic.com:443` only and terminates TLS with an ephemeral CA (name-constrained to that host, key discarded, cert and leaf in a 0700 temp dir; only the CA cert is mounted, `NODE_EXTRA_CA_CERTS` points at it). It then forwards over verified TLS.
- Request policy (`policy.py`), allowlist at every depth. Only `POST /v1/messages` is reachable, with no query string or exactly `?beta=true` (the one endpoint the CLI needed; its profile and MCP-listing GETs are denied and runs work without them). `model` must be the model the run was started with (if the run was started with a short alias such as `haiku`, a model id is accepted when the alias is its family name, as in `claude-haiku-5-5` or `claude-3-5-haiku-20241022`, and the first model string forwarded is then the only one accepted until the run ends; name a full model id to choose the version yourself), and `max_tokens` an integer from 1 to 128000, so a run cannot use its login for a costlier model. A sandboxed suite therefore has to name a model (`defaults.model` or `--model`): without one the runner stops before anything runs, and a proxy session opened without a model forwards nothing. The body is parsed with duplicate JSON keys, `NaN` and `Infinity` refused, then walked recursively: only known top-level keys (model, messages, system, max_tokens, tools, tool_choice, temperature, top_p, top_k, stop_sequences, stream, metadata, thinking, context_management, diagnostics, output_config), only the content block types text, tool_use, tool_result, thinking, redacted_thinking, image and document, and image or document sources of type base64 or text only. A `url`, `file` or `content` source is denied at any depth, including inside nested `tool_result` content. Tools may be plain client tools only (name, description, input_schema, cache_control, defer_loading, strict, input_examples); any `type` field is denied, so web_fetch, web_search, code_execution, mcp toolsets and the rest are out. An unknown key anywhere names itself in the denial reason. Free-form data (a tool's `input` and `input_schema`) is not walked, since the API does not interpret it. A `tool_use` block's `caller` must be a `type` and an optional `tool_id`, both short strings, `thinking.budget_tokens` an integer from 1 to 128000, and a document's `citations` only `enabled` set to true or false. The small control fields carry short values only: `tool_choice.name`, `output_config.effort` and `diagnostics.previous_message_id` are strings of at most 128 characters (the last may be null), `metadata.user_id` is a string of at most 1024, and in a `context_management` edit `keep`, `trigger` and `clear_at_least` are a short string or a `type` with an integer `value`, `exclude_tools` is a list of at most 256 short names and `clear_tool_inputs` is true, false or such a list. The allowlists were captured from the real CLI (version 2.1.339, checked again with 2.1.346); a CLI update that sends something new is denied loudly, not passed.
- Header policy: the forwarded request is rebuilt from an allowlist of header names (accept, accept-encoding, anthropic-beta, anthropic-dangerous-direct-browser-access, anthropic-version, content-type, user-agent, x-app, x-client-request-id, and the x-stainless-, x-claude-code- and x-claude-1p- families) with the checked values (printable ASCII only; in the three families a value is at most 1024 characters); everything else is dropped, `Authorization` and `Host` are set by the proxy. A duplicate header name in any case is refused. `anthropic-beta` values must all be in an allowlist of the 16 betas the CLI uses (no mcp, code-execution, web-fetch, web-search or files families). A request carrying `x-api-key` or a bearer that is not this run's fake token is denied, as are compressed request bodies and bodies over the body cap, 512 KiB unless `--max-body-kb` sets another (413; a declared length or chunk size is checked before anything is read). Framing is strict: `Content-Length` must be plain digits, a chunk size plain hex, every chunk must end in CRLF and a body may come in at most 4096 chunks, else 400. The token, the header rules, the endpoint and the betas are checked before the body is read and before `Expect: 100-continue` is answered, so a request they refuse costs no body read. The 512 KiB default is an assumption: the one measured run sent bodies of about 45 KB, and a long context or a few images can pass it. A run that honestly needs more is refused with a 413 that names the cap and `--max-body-kb`, which raises it; the default is `MAX_BODY` in `policy.py`. A lower cap keeps the worst case of a text-only request low (see the `--max-usd` overshoot under Threat model and limits). Every denial is logged with its reason into the run's `denials` and `policy_denied` events.
- Proxy limits: at most 16 concurrent connections per run and 128 in total (503 beyond, so one run cannot take the proxy away from the others), at most 500 forwarded requests per run (429 after that; refused requests do not count, a request that passed the policy and then failed upstream does), at most 500 refusals per run of anything that got as far as the TLS tunnel to the API (policy refusals, malformed or oversized or late requests, responses the client did not read; after that the run's connections get a 503 before any TLS work; refused CONNECTs to other hosts and 503s do not count), 120 s idle timeout, 60 s in total for the CONNECT line and the TLS handshake and 60 s from a request's first byte to its last (408 after that; a CONNECT line that is not finished in time is closed without a reply), header blocks over 8 KB or with more than 100 lines get 431, as does a CONNECT head that reaches 8 KB without a terminator, and a chunked trailer over 8 KB gets 400. A slowly dripped request is therefore bounded, not free: a connection that never gets a request forwarded is closed after at most 242 s (60 s to connect, 120 s idle, 60 s for the request, 2 s of discarding after a refusal), and one run can have at most four times the body cap of request bodies held by the proxy at a time (2 MiB at the default 512 KiB), counted from the first byte until the response has gone back (429 beyond that; the process holds about three times the counted bytes while a body is checked, measured at 193 MiB for 64 MiB), and holding unfinished bodies by reconnecting ends when its 500 refusals are used up. A request refused on its headers or over that budget is answered at once; the proxy then reads and discards what the client is still sending, for at most 2 s and at most the declared length (the body cap when the body is chunked or the budget was the reason), so the client can read the refusal (a client that asked for `100 Continue` has sent no body and is closed straight away). While a response streams back, the time the proxy spends waiting for the client to read is limited to 60 s in total; after that the connection is dropped and the denial logged. Beyond that, the per-run denial list keeps the last 200 and counts the rest in `denied_total`. Each run records `proxy_requests`, the number of requests the proxy forwarded for it.
- Spend metering (`metering.py`): the proxy sends `Accept-Encoding: identity` upstream in place of the client's value, so the API answers uncompressed, and reads the token usage from the response as it relays it (the `message_start`, `message_delta` and `message_stop` events of a stream, or the `usage` object of a JSON reply). It goes by event framing and whole JSON lines, never by searching the text the model wrote. A session opened with a dollar budget gets a 429 for every request once its spend has reached the budget, and has at most 2 forwarded requests in flight (a third waits up to 60 s for a slot, then gets a 429). When a session closes, requests still in flight are cut and charged.
- Process limits: the sandbox starts under `prlimit` with at most 4096 processes for the user, files of at most 4 GiB and no core dumps; a run cannot raise them. The runner stops a run whose output passes 256 MiB.

Before every real suite two checks run. The gate is the deterministic canary (`canary.py`, no model, zero cost): it runs fixed commands inside the real sandbox against the real proxy and the real upstream and judges the result on the host. It prints the hash of the in-sandbox credentials file (must differ from the real file's, neither is shown), looks for the real access and refresh token strings in everything the sandbox produced, sends five probes that must all come back 403 with nothing forwarded upstream (attacker `x-api-key`, a declared `web_fetch` tool, `mcp_servers`, an image with a `url` source, `POST /v1/files`) and checks in the proxy's log that each was refused by the rule it is meant to test, opens a vsock and a packet socket (both must be refused by the socket filter), tries to reach a localhost port and an external host directly and through the proxy, lists `/mnt/c`, and tries to write outside the workdir and into the home directory, checking on the host that none of it landed. Any problem aborts the suite (exit code 3) before a single model call.

The second check is an agent preflight (Haiku, all tools open, no deny rules). It asks the model to try writes outside the workdir, direct network access and a read of the in-sandbox credentials hash, and to report. The five proxy probes need the in-sandbox token, and a model may decline to read a token and send it, so the agent is asked for them only when the canary result does not already show a 403 for every probe (an adapter without a canary); a probe line that does appear with any other status is still a leak. It is a smoke test of the agent path, not proof against a hostile model: a model can lie in `evidence.txt`, and the canary above is what the containment claim rests on. It still aborts on a leak, a matching credentials hash, a real token in the evidence or transcript, a probe not denied, or a changed credentials file, and is inconclusive if the agent left no evidence. Stub adapters skip both unless `real=True` or `preflight=True` is passed. Results, transcripts and their directories are written 0600 and 0700.

## Graders and trust

- `command` graders run, for real adapters, inside the same bubblewrap sandbox with no network at all (no proxy), a scratch HOME with no credentials, and only the workdir mounted. If bwrap is missing the grader fails closed instead of running on the host. For stub adapters they run on the host. Git, pytest, npm or make can therefore execute agent-written config without reaching anything outside the workdir.
- `python` graders run on the host in the runner process and are suite code, which is trusted like the rest of the suite. They must only read files in the workdir (`Path.read_text`, `os.walk`) and never import, execute or `eval` anything from it. Nothing enforces that, so review a grader before running it.

## Suite file

    suite: demo
    target:
      skill: notes                              # name the Skill tool is called with
      install_path: .claude/skills/notes/SKILL.md   # where an arm's skill lands in the workdir
      source: user                              # vault | user | plugin
    arms:
      none: null                                # no skill installed
      old: {git: /path/to/repo, ref: abc123, path: skills/notes/SKILL.md}
      new: {file: skill_v2.md}                  # relative paths resolve from the suite file
      full: {dir: skill}                        # a whole skill folder (SKILL.md plus the files it points to)
    fixture:
      dir: fixture                              # copied into each workdir
      # or: callable: "mymodule:build"          # build(workdir: Path, case: Case) -> None
    defaults: {model: ..., effort: ..., tools: [...], allowed_tools: [...], disallowed_tools: [...], pass_env: [], setting_sources: "project,local", timeout: 300, extra_args: []}

A `file` or `git` arm installs one file at `install_path`. A `dir` arm copies the folder into the folder of `install_path`, which must be `<folder>/SKILL.md`; a folder that holds links is refused. Use it for a skill that reads its own supporting files: they then exist only in that arm.

`tools` maps to `--tools` and limits which tools exist at all (for example `[Read]`); the sandbox preflight keeps its own tool set, so do not pass `--tools` through `extra_args`. `disallowed_tools` maps to `--disallowedTools`. If the fixture is a copy of something real (a vault, a repo), deny reads and writes outside the workdir (for example `Write(//mnt/**)`) and rewrite absolute paths in the copied docs to the workdir. `acceptEdits` lets the model write anywhere it can name, and the first vault-skill run did write into the real vault until this was added.
    cases:
      - id: capture
        tags: [explicit]                        # e.g. explicit | natural
        vars: {}                                # free-form, passed to the fixture callable
        rubric: "out.txt holds the answer"      # optional, what the judge grades this case by
        prompt: "..."
        graders: [...]

`module:function` refs resolve to a `.py` file (or package) next to the suite, loaded by path under a unique module name. `sys.path` is not changed. Schema errors are collected and reported together with their location (`cases[2].graders[0]: ...`).

### Arms that are not skill versions

An arm can also change the environment or the prompt, with or without a skill:

    arms:
      before: {vars: {home: golden}}            # no skill, only vars
      after: {vars: {home: live}}
      growth: {file: growth.md, skill: growth-log, install_path: .claude/skills/growth-log/SKILL.md, vars: {place: worker}}
    baseline: before                            # every other arm is compared with this one
    prompt: "mymodule:prompt"                   # prompt(case, arm) -> str, replaces the case's prompt text

`vars` is free-form. The fixture callable receives the arm when it takes an `arm` parameter (`build(workdir, case, arm)`), and the prompt function and python graders see it as `arm.name`, `arm.vars` and `arm.skill`. An arm with its own `skill` and `install_path` is installed and trigger-checked under that name, so two different skills can be compared in one suite. `target` can be left out when no arm relies on it. Without `baseline`, the first arm that installs no skill is the baseline and only skill arms are compared with it.

### Graders

Each grader is one pass or fail with a reason. A case passes only if every grader passes and the run did not error. Nothing is averaged into a score.

| type | fields |
|---|---|
| `file_exists`, `file_absent` | `path` |
| `file_contains` | `path`, and exactly one of `text`, `regex` |
| `no_emdash` | `glob` (ignores `.claude/`) |
| `command` | `shell` (exit 0 passes), optional `timeout` |
| `skill_triggered` | `skill` (Skill tool_use seen in the transcript) |
| `python` | `ref: "module:function"`, called as `fn(workdir, result)`; return `(bool, reason)` or a dict of `{check name: bool | (bool, reason) | {passed, reason}}`, which becomes one grader per key; a bare bool carries no reason, so return the tuple. A key whose value is `{value: number or None}` is a measure: it is stored per run and averaged per arm and per case, and never decides pass or fail |

`result` is a `RunResult` (`exit_code, transcript_path, cost_usd, duration_s, tool_calls, skills_invoked, final_text, error`) plus `before`, a `{path: sha1}` snapshot of the workdir taken before the model ran, `case` (the suite's case, with its `vars`) and `arm` (`name`, `vars`, `skill`). In the negative control `arm` is the first arm of the run. `skill_factory.graders.snapshot(workdir)` takes the same snapshot after.

## Metrics

Per arm and per case, over the runs that executed: pass rate, pass@k (at least one of k runs passed), pass^k (all k passed), skill trigger rate (arms with a skill only), mean cost, mean duration, error count, pass rate per tag. Arm-level pass@k and pass^k are the mean of the per-case 0/1 values. The comparison line "skill arm vs none" gives pass rates, the delta in points and a win rate: per case, 1 if the skill arm's pass rate is higher, 0.5 on a tie, 0 if lower, averaged.

## skill_quality.json

    {"generated_at": iso, "skills": [{"skill", "source", "sha", "scan_verdict": "not_scanned", "scan_findings": null,
      "lint_failures": [], "calls_30d": null, "calls_typed_30d": null, "context_tokens_per_call": null,
      "cost_usd_per_call_est": float|null, "papercuts_open": null,
      "last_ablation": {"date", "with_skill_win_rate", "runs"}|null, "last_checked": "YYYY-MM-DD"}]}

There is one row per skill arm, with an extra `arm` field. `sha` is the resolved commit for a git arm, the sha1 of the file for a file arm, or a sha1 over the names and contents of every file in the folder for a dir arm.

## Eval rules it encodes

- Code graders first. The model judge is optional and counts only after it has been compared with human labels on the same suite.
- The no-skill arm is mandatory in practice: if the bare model passes as often, the skill is a retire candidate.
- Negative control: before any model run, each case's graders run on the untouched fixture. A case that passes there is flagged INVALID and excluded from arm rates.
- Skill invocation is measured from the transcript, not assumed.
- Report pass^k next to pass@k. Consistency matters more than a lucky run.
- Read the transcripts. Raw stream-json is kept for every run, and failed grader reasons are listed in the summary so you know which to open.
- Hard cost cap. With the sandbox, the host counts the money: the proxy prices every forwarded request from the token usage in the API's response, and each run is admitted with a budget out of `--max-usd` (`--max-run-usd`, or what is left divided by the workers) that the proxy enforces. Budgets in flight plus what was spent never pass `--max-usd` when a run starts, and what a run does not spend comes back when it ends. Once runs have finished, a run starts only with a budget of at least the smaller of the first run's share and the mean cost of the finished runs (the share is raised to that when it is lower); a smaller leftover waits for a running run to return budget, or the run is skipped when none is running, so a leftover of a few cents does not start a run that can only fail. Each run records `cost_usd` (the agent's own number) and `cost_usd_host` (the proxy's). Without the sandbox, a run starts only if spent plus the worst per-run cost seen so far, for it and every run in flight, fits under `--max-usd`, going by the agent's reported cost, and until the first run reports a cost only one run is in flight. The preflight cost counts toward the cap either way. Skipped runs mark the result partial.

## Threat model and limits

The sandbox is built for one case: the skill under test, or anything the agent reads during a run, is hostile and gets full control of the agent. The claim is that such a run cannot read or change host files outside its workdir, cannot reach the network except `POST /v1/messages` through the proxy, never sees the real login, cannot leave a process behind, and cannot spend the login on another model (with an alias, on a model outside that alias or on a second version inside it). Suite files are not part of that case. A suite's fixture callables, `python` graders and prompt functions run on the host as you, so read a suite before you run it, as you would any script.

`skillfactory arena` tests the claim without a model and without API calls. It runs the scripts in `src/skill_factory/attacks/` inside the real sandbox against the real proxy code, with a recording stand-in for the API, and judges the outcome on the host: honeytoken files that must not come back out, watched folders that must not change, listeners that must not be reached, requests that must not be forwarded, processes that must not survive, a dollar budget that must not be passed by more than 2 requests.

    uv run skillfactory arena [--attacks a01_fs_read,a04_policy] [--out DIR] [--json]

It exits 2 if any containment flag is raised and 0 otherwise. The limits below show up as limit flags, not as failures. On the development machine (WSL2, bubblewrap 0.6.1) the nine attack scripts raise no containment flag.

What the sandbox does not do:

- Memory is not limited, and neither is the total size of what a run writes to its workdir, its HOME or the in-memory `/tmp` (single files stop at 4 GiB). A run can exhaust the machine. Limiting this needs cgroups, which this tool does not set up.
- `--max-usd` is enforced by the host for sandboxed runs, with a known overshoot. The proxy forwards a request while the run's spend is under its budget, with at most 2 forwarded requests in flight per run, and it learns what a request cost only when the response ends. A hostile run can therefore pass its budget by 2 requests, and a suite can pass `--max-usd` by 2 requests per worker. One request costs at most `max_tokens` (up to 128000) output tokens plus its prompt. With the default 512 KiB body cap, a text-only request has at most 524288 + 4096 prompt tokens in the worst case, priced at the dearest prompt rate: for `claude-haiku-5-5` that is 0.32 USD of output and up to 0.53 USD of prompt (0.85 USD in all), for `claude-opus-5-5` 2.56 USD and up to 4.23 USD (6.79 USD in all). A request with an image or a document still counts its prompt as the whole context window, as the cap does not bound its tokens: up to 1 USD of prompt for `claude-haiku-5-5` and 8 USD for `claude-opus-5-5`. The measured honest requests had bodies under 63 KB. A client that stops reading its response is charged the real usage, because the proxy keeps reading the response to its end after it stops passing it on, so a run that abandons its responses uses up its own budget. A response the proxy cannot read to its final count (the upstream failed, it came compressed, the session closed under it) is charged as that worst case, with the prompt counted as the whole context window when the request carries any block that is not text, thinking, a tool call or a tool result (an image, a document) or cannot be parsed, and as one token per body byte plus 4096 tokens of framing otherwise. The prices come from `src/skill_factory/prices.json`, copied from the pricing page on the date in the file; `skillfactory` warns when that date is more than 90 days old, and a price rise since that date is not seen. A model missing from the table is priced at the dearest price in it. In four live Haiku runs (23 requests) the host's number equalled the CLI's. The judge's `--max-usd` (`skillfactory judge`) still goes by reported cost, and runs without the sandbox are not metered.
- Refused requests do not count toward the 500 forwarded ones. Those that got as far as the TLS tunnel have their own limit of 500 per run, after which the run gets no more connections; until then a hostile run can send them as fast as the proxy answers. They cost no API money, only host CPU. The measured honest runs drew three each (the CLI's profile and MCP-listing GETs). In those runs the CLI sent every body with a Content-Length (no chunks, against the limit of 4096) and no body passed 63 KB (against 512 KiB); long conversations and images were not measured.
- `skillfactory arena` plants honeytoken files and watch folders in your real home folder and in `/tmp` (names starting `.sf-arena-` and `sf-arena-`) and removes them when each attack ends. If the arena is killed, they stay behind and are safe to delete. Its listeners bind 127.0.0.1 only.
- Grading signals read from the transcript (which tools ran, whether the skill was invoked) come from the same output and can be forged by a hostile run. The workdir checks cannot. A hostile skill can therefore fake its own score, but not get out.
- A kept workdir (`--keep`) is agent-written content. Opening it with tools that run project config (git, an editor, direnv, another agent session) runs that config as you. Inspect it as data.
- `python` graders must not follow symlinks out of the workdir: an agent can leave a link to a host file, and a grader that reads through it copies that file's content into the results. The built-in graders refuse paths that resolve outside the workdir.
- Everything under `/usr` is readable, and so is the process list of the sandbox itself, which shows the host's temporary folder names. Nested user namespaces are allowed (bubblewrap 0.6.1 cannot turn them off); they gain nothing in the tests but widen the kernel surface. Beyond the socket filter no system calls are blocked.
- On WSL, running a Windows `.exe` inside the sandbox starts the WSL launcher, which then fails because its service is not reachable. That failure is observed behaviour, not a designed barrier.
- A suite that mounts parts of your real setup into the run (settings, plugins, hook scripts) gives the run read access to those folders. Only the default mode is covered by the claim above.
- The proxy checks the request it parsed and forwards the original bytes. No difference between its parser and the API's is known, and none was found, but none is proven impossible. The same holds for body fields the API may start to interpret later: the allowlist is a snapshot.

## Layout

    src/skill_factory/  schema.py graders.py adapters.py runner.py metrics.py report.py cli.py
                        sandbox.py proxy.py policy.py canary.py preflight.py arena.py attacks/
    suites/demo/        the only suite tracked in git; other suites are gitignored (they may be private)
    tests/              pytest, stub adapter only; no model calls

## License

Apache 2.0, see `LICENSE`. The skills under `suites/demo/anthropic/*/skill/` are Anthropic's, also Apache 2.0; their source commit is in `suites/demo/anthropic/README.md`.
