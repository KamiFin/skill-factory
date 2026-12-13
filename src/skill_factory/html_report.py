from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from .fsutil import private_dir, write_private

TEXT_LIMIT = 4000
NOTE_LIMIT = 2000
AT_LIMIT = 40
LABELS_VERSION = 1
VERDICTS = ("pass", "fail", "unsure")
TEMPLATE = Path(__file__).with_name("report_template.html")
MARK = "/*__SKILL_FACTORY_DATA__*/"


class LabelError(ValueError):
    pass


def run_key(rec) -> str:
    return f"{rec['arm']}/{rec['case']}/{rec['rep']}"


def _clip(text, limit=TEXT_LIMIT) -> str:
    s = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    return s if len(s) <= limit else s[:limit] + f"\n[cut, {len(s) - limit} more characters]"


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", f"[{b.get('type', 'block')}]") if isinstance(b, dict) else str(b)
                         for b in content)
    return "" if content is None else str(content)


def transcript_steps(path, hide_tools=()) -> list[dict]:
    p = Path(path)
    if not p.is_file():
        return []
    steps, hidden = [], set()
    for line in p.read_text(errors="replace").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        kind = d.get("type")
        if kind == "result":
            steps.append({"kind": "result", "text": _clip(d.get("result") or ""),
                          "error": bool(d.get("is_error"))})
            continue
        if kind not in ("assistant", "user"):
            continue
        content = (d.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text" and kind == "assistant" and b.get("text"):
                steps.append({"kind": "text", "text": _clip(b["text"])})
            elif t == "tool_use" and b.get("name") in hide_tools:
                hidden.add(b.get("id"))
            elif t == "tool_use":
                steps.append({"kind": "tool_use", "name": str(b.get("name")), "text": _clip(b.get("input") or {})})
            elif t == "tool_result" and b.get("tool_use_id") in hidden:
                continue
            elif t == "tool_result":
                steps.append({"kind": "tool_result", "text": _clip(_result_text(b.get("content"))),
                              "error": bool(b.get("is_error"))})
    return steps


def load_labels(run_dir) -> dict:
    p = Path(run_dir) / "labels.json"
    if not p.is_file():
        return {}
    return json.loads(p.read_text()).get("labels", {})


def merge_labels(run_dir, exported, replace=False) -> dict:
    run_dir = Path(run_dir)
    results = json.loads((run_dir / "results.json").read_text())
    if not isinstance(exported, dict) or not isinstance(exported.get("labels"), dict):
        raise LabelError("labels file must be an object with a labels object")
    if exported.get("run_id") != results["run_id"]:
        raise LabelError(f"labels are for run {exported.get('run_id')!r}, this run is {results['run_id']!r}")
    known = {run_key(r) for r in results["runs"]}
    merged = {} if replace else load_labels(run_dir)
    for key, lab in exported["labels"].items():
        if key not in known:
            raise LabelError(f"unknown run {key!r}")
        if not isinstance(lab, dict) or lab.get("verdict") not in VERDICTS:
            raise LabelError(f"{key}: verdict must be one of {', '.join(VERDICTS)}")
        note = lab.get("note") or ""
        if not isinstance(note, str) or len(note) > NOTE_LIMIT:
            raise LabelError(f"{key}: note must be text of at most {NOTE_LIMIT} characters")
        at = lab.get("at")
        if not isinstance(at, str) or not at or len(at) > AT_LIMIT:
            raise LabelError(f"{key}: timestamp missing or longer than {AT_LIMIT} characters")
        wasteful = lab.get("wasteful", False)
        if not isinstance(wasteful, bool):
            raise LabelError(f"{key}: wasteful must be true or false")
        old = merged.get(key)
        if old is None or old.get("at", "") <= at:
            merged[key] = {"verdict": lab["verdict"], "note": note, "at": at, **({"wasteful": True} if wasteful else {})}
    write_private(run_dir / "labels.json", json.dumps(
        {"schema_version": LABELS_VERSION, "run_id": results["run_id"], "labels": merged}, indent=1))
    return merged


def _embed(payload) -> str:
    return (json.dumps(payload, ensure_ascii=False)
            .replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def load_judge(run_dir) -> dict:
    p = Path(run_dir) / "judge.json"
    return json.loads(p.read_text()) if p.is_file() else {}


def build_html(results, labels=None, steps=None, save_path=None, judge=None) -> str:
    payload = {"results": results, "labels": labels or {}, "steps": steps or {}, "save_path": save_path,
               "judge": judge or {}}
    template = TEMPLATE.read_text()
    if template.count(MARK) != 1:
        raise RuntimeError("report template must contain the data marker exactly once")
    return template.replace(MARK, _embed(payload))


def report_html(run_dir, save_path=None) -> tuple[dict, str]:
    run_dir = Path(run_dir)
    results = json.loads((run_dir / "results.json").read_text())
    steps = {run_key(r): transcript_steps(run_dir / "transcripts" / Path(r["transcript"]).name)
             for r in results["runs"] if r.get("transcript")}
    return results, build_html(results, load_labels(run_dir), steps, save_path, load_judge(run_dir))


def write_report(run_dir, copy_to=None) -> Path:
    run_dir = Path(run_dir)
    results, html = report_html(run_dir)
    out = write_private(run_dir / "report.html", html)
    if copy_to:
        name = re.sub(r"[^A-Za-z0-9._-]", "_", f"{results['suite']}-{results['run_id']}").lstrip(".")
        dest = private_dir(copy_to) / f"{name or 'report'}.html"
        shutil.copyfile(out, dest)
        return dest
    return out
