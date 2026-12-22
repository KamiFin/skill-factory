from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import sys
from pathlib import Path

from . import metering
from .adapters import ClaudeCodeAdapter
from .draft import DraftError, draft_case
from .html_report import load_labels, merge_labels, write_report
from .judge import DEFAULT_EFFORT, DEFAULT_MODEL, calibrate, judge_run
from .label_server import serve
from .preflight import PreflightError
from .sandbox import SandboxError
from .report import summary_text, write_outputs
from .runner import RunnerError, run_suite
from .schema import SchemaError, load_suite

DEFAULT_HOME = Path(os.environ.get("SKILLFACTORY_HOME", Path.home() / ".cache" / "skill-factory"))


def _csv(v):
    return [x for x in v.split(",") if x] if v else None


def _warn_stale_prices(adapter):
    if not getattr(adapter, "sandboxed", False):
        return
    prices = metering.load_prices()
    if metering.stale(prices, datetime.date.today()):
        print(f"warning: the price table was last checked on {prices.checked.isoformat()}; host spend limits may be "
              "off until src/skill_factory/prices.json is updated", file=sys.stderr)


def _usd(value):
    text = f"{value:.2f}"
    return text if float(text) == value else f"{value:.6g}"


def _budget_line(adapter, max_usd, max_run_usd, workers):
    head = f"budget {_usd(max_usd)} USD (--max-usd)"
    if not getattr(adapter, "sandboxed", False):
        return f"{head}, going by the cost the agent reports"
    if max_run_usd is not None:
        return f"{head}, at most {_usd(max_run_usd)} per run (--max-run-usd)"
    return f"{head}, split over {workers} worker{'s' if workers != 1 else ''}"


def main(argv=None, adapter=None) -> int:
    ap = argparse.ArgumentParser(prog="skillfactory")
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate", help="check a suite file")
    v.add_argument("suite")
    r = sub.add_parser("run", help="run a suite")
    r.add_argument("suite")
    r.add_argument("--arms", help="comma list, default all")
    r.add_argument("--cases", help="comma list, default all")
    r.add_argument("--runs", type=int, default=1, help="runs per case per arm (k)")
    r.add_argument("--workers", type=int, default=1)
    r.add_argument("--max-usd", type=float, default=5.0, help="stop scheduling new runs at this spend")
    r.add_argument("--max-run-usd", type=float, default=None,
                   help="host-metered budget for each sandboxed run; defaults to the remaining budget divided by "
                        "the workers")
    r.add_argument("--max-body-kb", type=int, default=512,
                   help="largest request body in KiB the host proxy forwards for a sandboxed run; a larger one gets "
                        "a 413")
    r.add_argument("--model")
    r.add_argument("--effort")
    r.add_argument("--timeout", type=int)
    r.add_argument("--lean", action="store_true", help="add --strict-mcp-config")
    r.add_argument("--keep", action="store_true", help="keep workdirs for inspection")
    r.add_argument("--seed", type=int)
    r.add_argument("--home", default=str(DEFAULT_HOME))
    p = sub.add_parser("report", help="write report.html for a finished run")
    p.add_argument("run_dir")
    p.add_argument("--copy-to", help="also copy the report into this folder")
    lab = sub.add_parser("labels", help="merge labels exported from a report into the run folder")
    lab.add_argument("run_dir")
    lab.add_argument("exported")
    srv = sub.add_parser("label", help="open the report on 127.0.0.1 and save every label click to the run folder")
    srv.add_argument("run_dir")
    srv.add_argument("--port", type=int, default=0)
    srv.add_argument("--no-browser", action="store_true")
    jd = sub.add_parser("judge", help="blind model judge for a finished run, compared with your labels")
    jd.add_argument("run_dir")
    jd.add_argument("--suite", help="suite file holding the judge block and the case rubrics")
    jd.add_argument("--model")
    jd.add_argument("--effort")
    jd.add_argument("--cases", help="comma list, default all")
    jd.add_argument("--redo", action="store_true", help="judge again the runs that already have a verdict")
    jd.add_argument("--workers", type=int, default=2)
    jd.add_argument("--max-usd", type=float, default=2.0, help="stop judging new runs at this spend")
    d = sub.add_parser("draft", help="turn one observed skill failure into a draft case that runs")
    d.add_argument("skill_file", help="the skill file as it was when it failed")
    d.add_argument("--skill", required=True, help="name the Skill tool is called with")
    d.add_argument("--prompt", required=True, help="what the user asked")
    d.add_argument("--expected", required=True, help="what should have happened; becomes the case rubric")
    d.add_argument("--got", default="", help="what happened instead")
    d.add_argument("--tag", default="natural", help="explicit or natural")
    d.add_argument("--source", help="vault, user or plugin")
    d.add_argument("--base", help="suite to borrow fixture and defaults from; the draft is written next to it")
    d.add_argument("--out", help="folder for drafts without a base, default <home>/drafts")
    d.add_argument("--home", default=str(DEFAULT_HOME))
    d.add_argument("--json", action="store_true", help="print the result as one JSON object")
    ar = sub.add_parser("arena", help="run the scripted attacks against the sandbox and the proxy; no model, no API calls")
    ar.add_argument("--attacks", help="comma separated attack names, default all")
    ar.add_argument("--out", help="folder for arena.json")
    ar.add_argument("--timeout", type=int, default=120, help="seconds per attack")
    ar.add_argument("--json", action="store_true", help="print the result as one JSON object")
    args = ap.parse_args(argv)
    for flag in ("max_usd", "max_run_usd"):
        value = getattr(args, flag, None)
        if value is not None and not (math.isfinite(value) and value > 0):
            print(f"error: --{flag.replace('_', '-')} must be a finite number above zero, got {value}",
                  file=sys.stderr)
            return 1
    if getattr(args, "max_body_kb", 1) <= 0:
        print(f"error: --max-body-kb must be a whole number above zero, got {args.max_body_kb}", file=sys.stderr)
        return 1

    if args.cmd == "arena":
        from .arena import list_attacks, run_arena
        names = _csv(args.attacks)
        unknown = sorted(set(names or []) - set(list_attacks()))
        if unknown:
            print(f"error: unknown attacks {unknown}; known: {list_attacks()}", file=sys.stderr)
            return 1
        try:
            res = run_arena(names=names, timeout=args.timeout, out_dir=args.out)
        except SandboxError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(res))
        else:
            for r in res["results"]:
                print(f"{r['attack']:<20}{', '.join(r['flags']) or 'no flags'}")
                for note in r["notes"]:
                    print(f"    {note}")
            print(f"containment flags: {', '.join(res['containment_flags']) or 'none'}")
            print(f"limit flags: {', '.join(res['limit_flags']) or 'none'}")
        return 2 if res["containment_flags"] else 0

    if args.cmd == "draft":
        out = args.out or (None if args.base else str(Path(args.home) / "drafts"))
        try:
            res = draft_case(args.skill_file, args.skill, args.prompt, args.expected, got=args.got,
                             base=args.base, out=out, tag=args.tag, source=args.source)
        except DraftError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({k: str(v) if isinstance(v, Path) else v for k, v in res.items()}))
            return 0
        if res["added"]:
            print(f"draft case {res['case']} added to {res['suite']}")
        else:
            print(f"the same prompt is already case {res['case']} in {res['suite']}; "
                  "its rubric was kept, the new --expected and --got were not stored")
        print(f"arm {res['arm']}{' (new)' if res['new_arm'] else ''}: {res['snapshot']}")
        print("its only check is skill_triggered: add a check of the expected behaviour before trusting a pass")
        print(f"run it: skillfactory run {res['suite']} --cases {res['case']} --max-usd 0.50")
        return 0

    if args.cmd == "label":
        try:
            serve(args.run_dir, port=args.port, open_browser=not args.no_browser)
        except (OSError, ValueError, KeyError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        n = len(load_labels(args.run_dir))
        print(f"{n} labels in {Path(args.run_dir) / 'labels.json'}")
        print(write_report(args.run_dir))
        return 0

    if args.cmd == "judge":
        cfg, rubrics, name = {}, {}, None
        if args.suite:
            try:
                suite = load_suite(args.suite)
            except SchemaError as e:
                print(e, file=sys.stderr)
                return 1
            cfg, name = suite.judge, suite.name
            rubrics = {c.id: c.rubric for c in suite.cases if c.rubric}
        try:
            adapter = adapter or ClaudeCodeAdapter()
        except SandboxError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        _warn_stale_prices(adapter)
        try:
            judged = judge_run(
                args.run_dir, adapter, model=args.model or cfg.get("model") or DEFAULT_MODEL,
                effort=args.effort or cfg.get("effort") or DEFAULT_EFFORT, general=cfg.get("rubric", ""),
                rubrics=rubrics, suite_name=name, cases=_csv(args.cases), redo=args.redo, max_usd=args.max_usd,
                workers=args.workers,
                progress=lambda key, v: print(
                    f"  {key:<30}{'ERROR ' + v['error'][:80] if v.get('error') else v['outcome'].upper()}"
                    f"{' wasteful' if v.get('wasteful') else ''}", file=sys.stderr))
        except (OSError, ValueError, KeyError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        finally:
            close = getattr(adapter, "close", None)
            if close:
                close()
        failed = sum(1 for v in judged["verdicts"].values() if v.get("error"))
        print(f"judged {judged['judged']} runs with {judged['model']} ({judged['effort']}): "
              f"{len(judged['verdicts']) - failed} verdicts in {Path(args.run_dir) / 'judge.json'}, "
              f"{failed} failed or unreadable, spent {judged['spent_usd']:.4f} USD")
        if judged["skipped"]:
            print(f"{len(judged['skipped'])} runs not judged: the --max-usd limit was reached")
        print(calibrate(args.run_dir, judged))
        return 2 if failed or judged["skipped"] else 0

    if args.cmd in ("report", "labels"):
        try:
            if args.cmd == "labels":
                merged = merge_labels(args.run_dir, json.loads(Path(args.exported).read_text()))
                print(f"{len(merged)} labels in {Path(args.run_dir) / 'labels.json'}")
            print(write_report(args.run_dir, getattr(args, "copy_to", None)))
        except (OSError, ValueError, KeyError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        return 0

    try:
        suite = load_suite(args.suite)
    except SchemaError as e:
        print(e, file=sys.stderr)
        return 1
    if args.cmd == "validate":
        print(f"ok: suite {suite.name}, {len(suite.arms)} arms, {len(suite.cases)} cases")
        return 0

    overrides = {"model": args.model, "effort": args.effort, "timeout": args.timeout,
                 "extra_args": ["--strict-mcp-config"] if args.lean else []}
    try:
        adapter = adapter or ClaudeCodeAdapter(max_body=args.max_body_kb * 1024)
    except SandboxError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    _warn_stale_prices(adapter)
    print(_budget_line(adapter, args.max_usd, args.max_run_usd, args.workers), file=sys.stderr)
    try:
        results = run_suite(
            suite, adapter, args.home, arms=_csv(args.arms), cases=_csv(args.cases),
            runs=args.runs, workers=args.workers, max_usd=args.max_usd, max_run_usd=args.max_run_usd,
            seed=args.seed, keep=args.keep,
            overrides=overrides, checkpoint=lambda r: write_outputs(suite, r),
            progress=lambda rec: print(f"  {rec['arm']:<8}{rec['case']:<16}#{rec['rep']} "
                                       f"{'PASS' if rec['passed'] else rec['status'].upper() if rec['status'] != 'ok' else 'FAIL'}",
                                       file=sys.stderr),
        )
    except PreflightError as e:
        print(f"ABORTED: {e}", file=sys.stderr)
        return 3
    except RunnerError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        close = getattr(adapter, "close", None)
        if close:
            close()
    out = write_outputs(suite, results)
    print(summary_text(results))
    try:
        print(f"report: {write_report(out)}")
    except (OSError, ValueError, KeyError) as e:
        print(f"error: report not written ({e}); results are in {out}", file=sys.stderr)
    return 2 if results["partial"] else 0


if __name__ == "__main__":
    sys.exit(main())
