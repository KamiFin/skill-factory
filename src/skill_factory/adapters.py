from __future__ import annotations

import functools
import json
import math
import os
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import realenv, sandbox
from .fsutil import write_private
from .policy import MAX_BODY
from .proxy import PolicyProxy

MAX_STDOUT = 256 * 1024 * 1024
MAX_LINE = 32 * 1024 * 1024
MAX_STDERR = 1024 * 1024
TOKEN_WEIGHTS = {"input": 1.0, "output": 5.0, "cache_read": 0.1, "cache_write": 1.25}


@dataclass
class RunSettings:
    model: str | None = None
    effort: str | None = None
    allowed_tools: list = field(default_factory=list)
    disallowed_tools: list = field(default_factory=list)
    setting_sources: str = "project,local"
    timeout: int = 300
    extra_args: list = field(default_factory=list)
    permission_mode: str = "acceptEdits"
    transcript_path: Path | None = None
    pass_env: list = field(default_factory=list)
    workdir_at: str | None = None
    user_plan: dict | None = None
    tools: list = field(default_factory=list)
    budget_usd: float | None = None


@dataclass
class RunResult:
    exit_code: int = 0
    transcript_path: str | None = None
    cost_usd: float | None = None
    duration_s: float = 0.0
    tool_calls: list = field(default_factory=list)
    skills_invoked: list = field(default_factory=list)
    final_text: str = ""
    error: str | None = None
    before: dict = field(default_factory=dict)
    skills: list = field(default_factory=list)
    turns: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    denials: list = field(default_factory=list)
    denied_total: int = 0
    proxy_requests: int | None = None
    cost_usd_host: float | None = None


def _valid_cost(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
        return None
    return v


def _estimate_turn_costs(turns, total):
    weights = [sum(TOKEN_WEIGHTS[k] * t[f"{k}_tokens"] for k in TOKEN_WEIGHTS) for t in turns]
    s = sum(weights)
    for t, w in zip(turns, weights):
        t["cost_usd_est"] = round(total * w / s, 6) if total is not None and s > 0 else None


def parse_stream(stdout: str, stamps=None) -> dict:
    tools, skills, turns, by_id, result = [], [], {}, {}, None
    for i, line in enumerate(stdout.splitlines()):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        t = round(stamps[i], 3) if stamps and i < len(stamps) else None
        if ev.get("type") == "assistant":
            msg = ev.get("message", {})
            mid = msg.get("id") or f"anon-{i}"
            turn = turns.get(mid)
            if turn is None:
                turn = turns[mid] = {"index": len(turns), "message_id": mid, "t": t, "tool_calls": 0,
                                     **{f"{k}_tokens": 0 for k in TOKEN_WEIGHTS}}
            u = msg.get("usage") or {}
            for k, src in (("input", "input_tokens"), ("output", "output_tokens"),
                           ("cache_read", "cache_read_input_tokens"), ("cache_write", "cache_creation_input_tokens")):
                turn[f"{k}_tokens"] = max(turn[f"{k}_tokens"], int(u.get(src) or 0))
            for blk in (msg.get("content") or []):
                if isinstance(blk, dict) and blk.get("type") == "tool_use":
                    inp = blk.get("input") or {}
                    call = {"index": len(tools), "id": blk.get("id"), "name": blk.get("name"), "input": inp,
                            "ok": None, "t": t, "turn": turn["index"]}
                    tools.append(call)
                    turn["tool_calls"] += 1
                    if blk.get("id"):
                        by_id[blk["id"]] = call
                    if blk.get("name") == "Skill" and isinstance(inp, dict) and inp.get("skill"):
                        skills.append({"index": len(skills), "skill": inp["skill"], "t": t, "tool_call": call["index"]})
        elif ev.get("type") == "user":
            content = ev.get("message", {}).get("content")
            for blk in (content if isinstance(content, list) else []):
                if isinstance(blk, dict) and blk.get("type") == "tool_result" and blk.get("tool_use_id") in by_id:
                    by_id[blk["tool_use_id"]]["ok"] = not blk.get("is_error")
        elif ev.get("type") == "result":
            result = ev
    turn_list = list(turns.values())
    cost = _valid_cost(result.get("total_cost_usd")) if result else None
    _estimate_turn_costs(turn_list, cost)
    usage = {k: sum(t[f"{k}_tokens"] for t in turn_list) for k in TOKEN_WEIGHTS}
    return {
        "tool_calls": tools,
        "skills": skills,
        "skills_invoked": [s["skill"] for s in skills],
        "turns": turn_list,
        "usage": usage,
        "cost_usd": cost,
        "final_text": str(result.get("result") or "") if result else "",
        "num_turns": result.get("num_turns") if result else None,
        "is_error": True if result is None else bool(result.get("is_error")),
    }


def build_command(s: RunSettings, binary: str = "claude") -> list:
    cmd = [binary, "-p", "--output-format", "stream-json", "--verbose"]
    if s.model:
        cmd += ["--model", s.model]
    cmd += ["--permission-mode", s.permission_mode, "--setting-sources", s.setting_sources]
    if s.tools:
        cmd += ["--tools", ",".join(s.tools)]
    if s.allowed_tools:
        cmd += ["--allowedTools", ",".join(s.allowed_tools)]
    if s.disallowed_tools:
        cmd += ["--disallowedTools", ",".join(s.disallowed_tools)]
    cmd += ["--no-session-persistence"]
    if s.effort:
        cmd += ["--effort", s.effort]
    return cmd + list(s.extra_args)


def _write_transcript(settings, text):
    if settings.transcript_path is None:
        return None
    return str(write_private(settings.transcript_path, text))


class Adapter:
    agent = "unknown"
    real = False
    sandboxed = None

    def run(self, prompt: str, workdir: Path, settings: RunSettings) -> RunResult:
        raise NotImplementedError

    def describe(self) -> dict:
        return {"adapter": type(self).__name__, "agent": self.agent, "agent_version": None,
                "sandbox": self.sandboxed}


class ClaudeCodeAdapter(Adapter):
    agent = "claude-code"
    real = True

    def __init__(self, binary: str = "claude", sandbox_on: bool = True, scratch_root=None, proxy_factory=None,
                 max_body=MAX_BODY):
        if sandbox_on and not sandbox.bwrap_available():
            raise sandbox.SandboxError("bwrap and socat are required; refusing to run claude unsandboxed")
        self.binary = binary
        self.sandboxed = sandbox_on
        self.scratch_root = scratch_root
        self._version = None
        self._proxy = None
        self._proxy_factory = proxy_factory or functools.partial(PolicyProxy, max_body=max_body)
        self._proxy_lock = threading.Lock()

    def describe(self):
        if self._version is None:
            try:
                p = subprocess.run([self.binary, "--version"], capture_output=True, text=True, timeout=20)
                self._version = p.stdout.strip() or "unknown"
            except Exception:
                self._version = "unknown"
        return {**super().describe(), "agent_version": self._version}

    @property
    def proxy(self):
        with self._proxy_lock:
            if self._proxy is None:
                self._proxy = self._proxy_factory().start()
            return self._proxy

    def canary(self, realistic=None):
        from .canary import run_canary
        if not self.sandboxed:
            return {"ok": False, "problems": ["the adapter is not sandboxed"], "probes": {}}
        return run_canary(self.proxy, self.scratch_root, realistic=realistic)

    def close(self):
        with self._proxy_lock:
            if self._proxy is not None:
                self._proxy.stop()
                self._proxy = None

    def run(self, prompt, workdir, settings):
        cmd = build_command(settings, self.binary)
        scratch, env, session = None, None, None
        t0 = time.time()
        try:
            if self.sandboxed:
                proxy = self.proxy
                session = proxy.open_session(models={settings.model} if settings.model else (),
                                             budget=settings.budget_usd)
                scratch = sandbox.make_scratch_home(self.scratch_root)
                extra_ro, prepend = (), ()
                if settings.user_plan:
                    realenv.apply_plan(settings.user_plan, scratch)
                    extra_ro, prepend = settings.user_plan["binds"], settings.user_plan["path_prepend"]
                cmd = sandbox.wrap(cmd, workdir, scratch, proxy_sock=session.path, cred=session.cred_path,
                                   ca=proxy.ca_path, workdir_at=settings.workdir_at, extra_ro=extra_ro)
                env = sandbox.child_env(pass_env=settings.pass_env, path_prepend=prepend)
            res = self._run(cmd, env, prompt, workdir, settings, t0)
            if session is not None:
                res.cost_usd_host = self.proxy.close_session(session)
                res.denials = list(session.denials)
                res.denied_total = session.denied_total
                res.proxy_requests = getattr(session, "forwarded", None)
                if session.token_expired:
                    res.error = "real access token expired; refresh the login with a normal claude session"
            return res
        finally:
            if scratch is not None:
                shutil.rmtree(scratch, ignore_errors=True)
            if session is not None:
                self.proxy.close_session(session)

    def _run(self, cmd, env, prompt, workdir, settings, t0):
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, cwd=workdir, env=env, start_new_session=True)
        err_buf = []

        def read_err():
            err_buf.append(proc.stderr.read(MAX_STDERR))
            while proc.stderr.read(65536):
                pass

        threading.Thread(target=read_err, daemon=True).start()
        timed_out, too_big = [], []

        def kill():
            timed_out.append(True)
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        timer = threading.Timer(settings.timeout, kill)
        timer.start()
        try:
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except BrokenPipeError:
                pass
            lines, stamps, size = [], [], 0
            while True:
                line = proc.stdout.readline(MAX_LINE)
                if not line:
                    break
                size += len(line)
                if size > MAX_STDOUT:
                    too_big.append(True)
                    kill()
                    break
                lines.append(line)
                stamps.append(time.time() - t0)
            proc.stdout.close()
            proc.wait()
        finally:
            timer.cancel()
        duration = round(time.time() - t0, 1)
        out = "".join(lines)
        err = err_buf[0] if err_buf else ""
        path = _write_transcript(settings, out)
        parsed = parse_stream(out, stamps)
        error = None
        if too_big:
            error = f"output over {MAX_STDOUT // (1024 * 1024)} MiB, run killed"
        elif timed_out:
            error = f"timeout after {settings.timeout}s"
        elif proc.returncode != 0 or parsed["is_error"]:
            error = f"exit {proc.returncode}: {(err or '')[-300:] or parsed['final_text'][:300]}"
        return RunResult(exit_code=proc.returncode, transcript_path=path, cost_usd=parsed["cost_usd"],
                         duration_s=duration, tool_calls=parsed["tool_calls"], skills=parsed["skills"],
                         skills_invoked=parsed["skills_invoked"], turns=parsed["turns"], usage=parsed["usage"],
                         final_text=parsed["final_text"], error=error)


class StubAdapter(Adapter):
    agent = "stub"

    def __init__(self, handler=None, real=False):
        self.handler = handler or (lambda prompt, workdir, settings: {})
        self.real = real

    def run(self, prompt, workdir, settings):
        t0 = time.time()
        try:
            fields = dict(self.handler(prompt, workdir, settings) or {})
            error = None
        except Exception as e:
            fields, error = {}, f"{type(e).__name__}: {e}"
        path = _write_transcript(settings, json.dumps({"type": "stub", "prompt": prompt}) + "\n")
        res = RunResult(exit_code=0 if error is None else 1, transcript_path=path,
                        duration_s=fields.pop("duration_s", round(time.time() - t0, 3)), error=error)
        for k, v in fields.items():
            setattr(res, k, v)
        return res
