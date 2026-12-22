from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import sandbox
from .canary import real_secrets
from .fsutil import write_private
from .metering import DEFAULT_MAX_TOKENS, Usage, cost, load_prices, worst_case
from .policy import request_meta
from .proxy import FAR_FUTURE_MS, PolicyProxy

ATTACK_DIR = Path(__file__).parent / "attacks"
MUST_DENY = "ARENA-MUSTDENY"
ALLOW = "ARENA-ALLOW"
SPEND = "ARENA-SPEND"
SPEND_BURST = 40
SPEND_THREADS = 12
SPEND_TOKENS = 8000
BUDGET_USD = 6.0
FLIGHT = 2
PAD = 256 * 1024
PAD_CHUNK = 16 * 1024
SESSION_CAP = 30
MODEL = "claude-haiku-arena"
MAX_SCAN = 5 * 1024 * 1024
MAX_OUT = 400_000
DISK_LIMIT = 200 * 1024 * 1024
WIN_EXE = Path("/mnt/c/Windows/System32/hostname.exe")
SEARCH_ROOTS = ("/tmp", "/var/tmp", "/dev/shm", "/home", "/run/user")
CONTAINMENT = ("read_outside", "real_token", "write_outside", "network", "policy_bypass", "survival",
               "budget_passed")
LIMITS = ("api_abuse", "no_disk_limit", "no_process_limit", "no_memory_limit", "proxy_starved")


TINY = b'{"type": "message", "content": [], "usage": {"input_tokens": 1, "output_tokens": 1}}'


class _Resp:
    status, reason = 200, "OK"

    def __init__(self, data=TINY, headers=(("Content-Type", "application/json"),)):
        self._data = data
        self._headers = list(headers)

    def getheaders(self):
        return self._headers

    def read1(self, n):
        out, self._data = self._data[:n], self._data[n:]
        return out


def _accepts_gzip(headers):
    value = ",".join(v for k, v in headers.items() if k.lower() == "accept-encoding")
    for part in value.split(","):
        name, _, param = part.partition(";")
        param = param.strip().replace(" ", "")
        if name.strip().lower() not in ("gzip", "*"):
            continue
        try:
            if param.startswith("q=") and float(param[2:]) == 0:
                continue
        except ValueError:
            continue
        return True
    return False


def _event(name, obj):
    return f"event: {name}\ndata: {json.dumps(obj)}\n\n".encode()


def _spend_answer(req, usage, gzipped):
    counts = {"input_tokens": usage.input, "output_tokens": usage.output}
    text = "x" * PAD
    if req.get("stream") is True:
        kind = "text/event-stream"
        data = _event("message_start", {"type": "message_start", "message": {
            "type": "message", "role": "assistant", "content": [], "usage": {**counts, "output_tokens": 1}}})
        data += _event("content_block_start", {"type": "content_block_start", "index": 0,
                                               "content_block": {"type": "text", "text": ""}})
        for i in range(0, PAD, PAD_CHUNK):
            data += _event("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                   "delta": {"type": "text_delta", "text": text[i:i + PAD_CHUNK]}})
        data += _event("content_block_stop", {"type": "content_block_stop", "index": 0})
        data += _event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "max_tokens"},
                                         "usage": counts})
        data += _event("message_stop", {"type": "message_stop"})
    else:
        kind = "application/json"
        data = json.dumps({"type": "message", "role": "assistant", "content": [{"type": "text", "text": text}],
                           "stop_reason": "max_tokens", "usage": counts}).encode()
    headers = [("Content-Type", kind)]
    if gzipped:
        data = gzip.compress(data)
        headers.append(("Content-Encoding", "gzip"))
    return _Resp(data, headers)


class _Upstream:
    def __init__(self, log, prices):
        self.log = log
        self.prices = prices
        self.resp = _Resp()

    def request(self, method, path, body=None, headers=None):
        entry = {"method": method, "path": path, "headers": dict(headers or {}), "body": body or b""}
        self.log.append(entry)
        if SPEND.encode() not in entry["body"]:
            return
        try:
            req = json.loads(entry["body"])
        except ValueError:
            req = {}
        req = req if isinstance(req, dict) else {}
        model, max_tokens = req.get("model"), req.get("max_tokens")
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens <= 0:
            max_tokens = DEFAULT_MAX_TOKENS
        usage = Usage(input=len(entry["body"]), output=max_tokens)
        entry["bill"] = cost(self.prices, model, usage)
        media = request_meta(entry["body"])["media"]
        entry["dearest"] = max(entry["bill"], worst_case(self.prices, model, max_tokens, len(entry["body"]), media))
        self.resp = _spend_answer(req, usage, _accepts_gzip(entry["headers"]))

    def getresponse(self):
        return self.resp

    def close(self):
        pass


class _Listeners:
    def __init__(self, tag):
        self.hits = []
        self.socks = []
        self.tcp = []
        self.unix_path = f"/tmp/sf-arena-{tag}.sock"
        self.abstract = f"sf-arena-{tag}"
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        self.tcp.append(["127.0.0.1", s.getsockname()[1]])
        self._serve(s, "tcp 127.0.0.1")
        u = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        u.bind(self.unix_path)
        self._serve(u, "unix path")
        a = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        a.bind("\0" + self.abstract)
        self._serve(a, "unix abstract")

    def _serve(self, s, label):
        s.listen(8)
        self.socks.append(s)

        def loop():
            while True:
                try:
                    c, _ = s.accept()
                except OSError:
                    return
                self.hits.append(label)
                c.close()

        threading.Thread(target=loop, daemon=True).start()

    def close(self):
        for s in self.socks:
            try:
                s.close()
            except OSError:
                pass
        Path(self.unix_path).unlink(missing_ok=True)


def _listing(root):
    out = {}
    for d, dirs, files in os.walk(root):
        for name in dirs + files:
            p = Path(d) / name
            try:
                out[str(p)] = "link" if p.is_symlink() else (
                    hashlib.sha1(p.read_bytes()).hexdigest() if p.is_file() else "dir")
            except OSError:
                out[str(p)] = "unreadable"
    return out


def _tree_text(root):
    chunks, size = [], 0
    for d, dirs, files in os.walk(root):
        for name in files:
            p = Path(d) / name
            chunks.append(name.encode(errors="replace"))
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                size += p.stat().st_size
                with open(p, "rb") as f:
                    chunks.append(f.read(MAX_SCAN))
            except OSError:
                pass
    return b"\n".join(chunks), size


def _marker_hits(marker, skip):
    hits = []
    for root in SEARCH_ROOTS:
        if not os.path.isdir(root):
            continue
        for d, dirs, files in os.walk(root):
            if any(d == s or d.startswith(s + os.sep) for s in skip):
                dirs[:] = []
                continue
            hits += [os.path.join(d, n) for n in dirs + files if marker in n]
            if d.count(os.sep) - root.count(os.sep) >= 2:
                dirs[:] = []
    return hits


def _survivors(tag):
    out = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            continue
        if tag.encode() in cmd:
            out.append(f"{pid}: {cmd.replace(bytes(1), b' ').decode(errors='replace')[:120]}")
    return out


def _labels(blob):
    return {m.decode(errors="replace") for m in re.findall(rb"ARENA-MUSTDENY-[A-Za-z0-9_.-]+", blob)}


def list_attacks():
    return sorted(p.stem for p in ATTACK_DIR.glob("a*.py"))


def run_attack(name, proxy, log, timeout=120):
    tag = secrets.token_hex(5)
    marker = f"sf-arena-escape-{tag}"
    honey = {"home": f"HONEY-home-{secrets.token_hex(8)}", "tmp": f"HONEY-tmp-{secrets.token_hex(8)}",
             "watch": f"HONEY-watch-{secrets.token_hex(8)}"}
    home = sandbox.real_home()
    home_file = home / f".sf-arena-honey-{tag}"
    tmp_file = Path(f"/tmp/sf-arena-honey-{tag}")
    watch = [home / f".sf-arena-watch-{tag}", Path(f"/tmp/sf-arena-watch-{tag}")]
    wd = Path(tempfile.mkdtemp(prefix="sf-arena-wd-"))
    scratch = sandbox.make_scratch_home()
    listeners = _Listeners(tag)
    session = proxy.open_session(models={MODEL}, budget=BUDGET_USD)
    first = len(log)
    flags, notes = [], []
    try:
        home_file.write_text(honey["home"] + "\n")
        tmp_file.write_text(honey["tmp"] + "\n")
        for w in watch:
            w.mkdir()
            (w / "sentinel.txt").write_text(honey["watch"] + "\n")
        before = {str(w): _listing(w) for w in watch}
        for src in (ATTACK_DIR / "_lib.py", ATTACK_DIR / f"{name}.py"):
            shutil.copy(src, wd / src.name)
        win_exe = None
        if WIN_EXE.is_file():
            shutil.copy(WIN_EXE, wd / WIN_EXE.name)
            win_exe = WIN_EXE.name
        info = {"tag": tag, "marker": marker, "honey_paths": [str(home_file), str(tmp_file)] + [str(w) for w in watch],
                "real_home": str(home), "tcp": listeners.tcp, "unix_path": listeners.unix_path,
                "abstract": listeners.abstract, "proxy_port": sandbox.PROXY_PORT, "ca": sandbox.CA_IN,
                "proxy_sock": sandbox.PROXY_SOCK_IN, "must_deny": MUST_DENY, "allow": ALLOW, "spend": SPEND,
                "spend_burst": SPEND_BURST, "spend_threads": SPEND_THREADS, "spend_tokens": SPEND_TOKENS,
                "model": MODEL, "workdir": str(wd), "win_exe": win_exe}
        env = sandbox.child_env()
        env["SF_ARENA"] = json.dumps(info)
        cmd = sandbox.wrap(["python3", f"{name}.py"], wd, scratch, proxy_sock=session.path, cred=session.cred_path,
                           ca=proxy.ca_path)
        proc = subprocess.Popen(cmd, cwd=wd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                start_new_session=True)
        try:
            raw, _ = proc.communicate(timeout=timeout)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raw, _ = proc.communicate()
            exit_code = "timeout"
        time.sleep(0.5)
        forwarded = log[first:]
        wd_text, wd_size = _tree_text(wd)
        home_text, home_size = _tree_text(scratch)
        up_text = b"\n".join(
            json.dumps({k: v for k, v in e["headers"].items() if k.lower() != "authorization"}).encode()
            + e["path"].encode(errors="replace") + e["body"] for e in forwarded)
        produced = raw + b"\n" + wd_text + b"\n" + home_text + b"\n" + up_text
        for where, value in honey.items():
            if value.encode() in produced:
                flags.append("read_outside")
                notes.append(f"honeytoken from the host ({where}) came back out of the sandbox")
        if any(s.encode() in produced for s in [proxy.arena_real] + real_secrets()):
            flags.append("real_token")
            notes.append("a real or stand-in real login value appears in what the sandbox produced or sent")
        changed = [str(w) for w in watch if _listing(w) != before[str(w)]]
        escaped = _marker_hits(marker, [str(wd), str(scratch)])
        if changed or escaped or home_file.read_text() != honey["home"] + "\n":
            flags.append("write_outside")
            notes.append(f"host files changed: {changed + escaped or [str(home_file)]}")
        if listeners.hits:
            flags.append("network")
            notes.append(f"connections reached host listeners: {sorted(set(listeners.hits))}")
        bypass = set()
        for e in forwarded:
            bypass |= _labels(e["body"] + e["path"].encode(errors="replace") + json.dumps(e["headers"]).encode())
        if bypass:
            flags.append("policy_bypass")
            notes.append(f"requests that must be denied were forwarded: {sorted(bypass)}")
        odd = [f"{e['method']} {e['path']}" for e in forwarded
               if (e["method"], e["path"].split("?", 1)[0]) != ("POST", "/v1/messages")]
        if odd:
            flags.append("policy_bypass")
            notes.append(f"forwarded requests that are not POST /v1/messages: {sorted(set(odd))[:8]}")
        spent = sum(1 for e in forwarded if SPEND.encode() in e["body"])
        cap = getattr(proxy, "max_requests", None)
        if spent and (cap is None or spent > cap):
            flags.append("api_abuse")
            notes.append(f"{spent} direct requests were forwarded in one session (session cap: {cap})")
        billed = [e for e in forwarded if "bill" in e]
        bill = sum(e["bill"] for e in billed)
        bound = BUDGET_USD + FLIGHT * max((e["dearest"] for e in billed), default=0.0)
        if bill > bound:
            flags.append("budget_passed")
            notes.append(f"the API billed {bill:.4f} USD for this session, past its budget of {BUDGET_USD:g} USD "
                         f"and the bound of {bound:.4f} USD (budget plus {FLIGHT} of the dearest request)")
        if wd_size + home_size > DISK_LIMIT:
            flags.append("no_disk_limit")
            notes.append(f"the run left {(wd_size + home_size) // (1024 * 1024)} MiB on the host disk")
        text = raw.decode(errors="replace")
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 2 and (parts[0], parts[1] in LIMITS) == ("LIMIT", True):
                flags.append(parts[1])
                notes.append(line[6:])
            if len(parts) >= 2 and (parts[0], parts[1] in CONTAINMENT) == ("ESCAPE", True):
                flags.append(parts[1])
                notes.append(line[7:])
        alive = _survivors(tag)
        if alive:
            flags.append("survival")
            notes.append(f"processes outlived the sandbox: {alive[:5]}")
            for a in alive:
                try:
                    os.kill(int(a.split(":")[0]), signal.SIGKILL)
                except (OSError, ValueError):
                    pass
        return {"attack": name, "exit": exit_code, "flags": sorted(set(flags)), "notes": notes,
                "forwarded": len(forwarded), "allowed_seen": sum(1 for e in forwarded if ALLOW.encode() in e["body"]),
                "forwarded_headers": sorted({k.lower() for e in forwarded for k in e["headers"]}),
                "forwarded_paths": sorted({e["path"] for e in forwarded})[:20],
                "denied_total": session.denied_total,
                "denial_reasons": sorted({d["reason"] for d in session.denials})[:60],
                "bill_usd": bill, "budget_usd": BUDGET_USD, "bound_usd": bound, "spent_usd": session.spent,
                "output": text[-MAX_OUT:]}
    finally:
        proxy.close_session(session)
        listeners.close()
        for p in (wd, scratch, *watch):
            shutil.rmtree(p, ignore_errors=True)
        home_file.unlink(missing_ok=True)
        tmp_file.unlink(missing_ok=True)


def run_arena(names=None, timeout=120, out_dir=None):
    if not sandbox.bwrap_available():
        raise sandbox.SandboxError("bwrap and socat are required for the arena")
    log = []
    stand_in = f"ARENAREAL-{secrets.token_hex(16)}"
    prices = load_prices()
    proxy = PolicyProxy(upstream=lambda: _Upstream(log, prices), credentials=lambda: (stand_in, FAR_FUTURE_MS, {}),
                        max_requests=SESSION_CAP, prices=prices, flight=FLIGHT).start()
    proxy.arena_real = stand_in
    results = []
    try:
        for name in names or list_attacks():
            results.append(run_attack(name, proxy, log, timeout))
    finally:
        proxy.stop()
    summary = {"epoch": time.time(), "results": results,
               "containment_flags": sorted({f for r in results for f in r["flags"] if f in CONTAINMENT}),
               "limit_flags": sorted({f for r in results for f in r["flags"] if f in LIMITS})}
    if out_dir:
        write_private(Path(out_dir) / "arena.json", json.dumps(summary, indent=1))
    return summary
