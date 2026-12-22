from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, fields
from datetime import date
from enum import Enum
from pathlib import Path

PRICES_FILE = Path(__file__).with_name("prices.json")
PER_TOKENS = 1_000_000
DEFAULT_MAX_TOKENS = 128000
CONTEXT_TOKENS = 1_000_000
FRAMING_TOKENS = 4096
MAX_USAGE = 10**9
MAX_LINE = 1024 * 1024
MAX_JSON = 1024 * 1024
DATE_SUFFIX = re.compile(r"(.+)-\d{8}")
CLASSES = ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output")
USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
BREAKDOWN_FIELDS = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")


def _count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@dataclass(frozen=True)
class Usage:
    input: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    cache_read: int = 0
    output: int = 0

    def __post_init__(self):
        for f in fields(self):
            if not _count(getattr(self, f.name)):
                raise ValueError(f"usage {f.name} must be a non-negative int")

    @property
    def prompt(self):
        return self.input + self.cache_read + self.cache_write_5m + self.cache_write_1h


@dataclass(frozen=True)
class Rates:
    input: float
    cache_write_5m: float
    cache_write_1h: float
    cache_read: float
    output: float

    def charge(self, usage):
        return sum(getattr(usage, c) * getattr(self, c) for c in CLASSES) / PER_TOKENS

    def dearest(self, other):
        return Rates(*(max(getattr(self, c), getattr(other, c)) for c in CLASSES))


@dataclass(frozen=True)
class Tariff:
    base: Rates
    over_at: int | None = None
    over: Rates | None = None

    def rates(self, usage):
        if self.over is not None and usage.prompt > self.over_at:
            return self.over
        return self.base

    def dearest(self):
        return self.base if self.over is None else self.base.dearest(self.over)


@dataclass(frozen=True)
class Prices:
    checked: date
    models: dict
    ceiling: Tariff

    def tariff(self, model):
        if not isinstance(model, str):
            return self.ceiling
        if model in self.models:
            return self.models[model]
        m = DATE_SUFFIX.fullmatch(model)
        if m and m.group(1) in self.models:
            return self.models[m.group(1)]
        return self.ceiling


def _rates(obj, where):
    if not isinstance(obj, dict):
        raise ValueError(f"{where} must be an object")
    values = []
    for c in CLASSES:
        v = obj.get(c)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
            raise ValueError(f"{where}.{c} must be a positive number")
        values.append(float(v))
    return Rates(*values)


def _tariff(obj, where):
    base = _rates(obj, where)
    if "over" not in obj:
        return Tariff(base)
    over = obj["over"]
    over_at = over.get("prompt_tokens") if isinstance(over, dict) else None
    if not _count(over_at) or over_at == 0:
        raise ValueError(f"{where}.over.prompt_tokens must be a positive int")
    return Tariff(base, over_at, _rates(over, f"{where}.over"))


def load_prices(path=None):
    raw = json.loads(Path(path or PRICES_FILE).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("models"), dict) or not raw["models"]:
        raise ValueError("prices need a non-empty models object")
    checked = date.fromisoformat(raw.get("checked", ""))
    models = {name: _tariff(obj, name) for name, obj in raw["models"].items()}
    tiers = [t.dearest() for t in models.values()]
    top = tiers[0]
    for r in tiers[1:]:
        top = top.dearest(r)
    return Prices(checked, models, Tariff(top))


def cost(prices, model, usage):
    tariff = prices.tariff(model)
    return tariff.rates(usage).charge(usage)


def worst_case(prices, model, max_tokens, body_bytes, media=True):
    r = prices.tariff(model).dearest()
    if not _count(max_tokens) or max_tokens == 0:
        max_tokens = DEFAULT_MAX_TOKENS
    prompt = CONTEXT_TOKENS if media else min(max(body_bytes, 0) + FRAMING_TOKENS, CONTEXT_TOKENS)
    prompt_rate = max(r.input, r.cache_write_5m, r.cache_write_1h)
    return (prompt * prompt_rate + max_tokens * r.output) / PER_TOKENS


def stale(prices, today, days=90):
    return (today - prices.checked).days >= days


class _BadUsage(Exception):
    pass


class _Tally:
    def __init__(self):
        self.seen = dict.fromkeys(USAGE_FIELDS + BREAKDOWN_FIELDS, 0)

    def absorb(self, usage, final=False):
        if not isinstance(usage, dict) or (final and not _count(usage.get("output_tokens"))):
            raise _BadUsage
        values = {k: usage.get(k) for k in USAGE_FIELDS}
        breakdown = usage.get("cache_creation")
        if breakdown is not None:
            if not isinstance(breakdown, dict):
                raise _BadUsage
            values.update({k: breakdown.get(k) for k in BREAKDOWN_FIELDS})
        for k, v in values.items():
            if v is None:
                continue
            if not _count(v) or v > MAX_USAGE:
                raise _BadUsage
            self.seen[k] = max(self.seen[k], v)

    def usage(self):
        s = self.seen
        w5, w1h = s["ephemeral_5m_input_tokens"], s["ephemeral_1h_input_tokens"]
        uncovered = max(0, s["cache_creation_input_tokens"] - w5 - w1h)
        return Usage(input=s["input_tokens"], cache_write_5m=w5, cache_write_1h=w1h + uncovered,
                      cache_read=s["cache_read_input_tokens"], output=s["output_tokens"])


def usage_from_json(body):
    try:
        obj = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(obj, dict) or "usage" not in obj:
        return None
    tally = _Tally()
    try:
        tally.absorb(obj["usage"], final=True)
    except _BadUsage:
        return None
    return tally.usage()


class State(Enum):
    WAITING = "waiting"
    WORST = "worst"
    JSON_BODY = "json_body"
    ERROR_BODY = "error_body"
    FREE = "free"
    STREAM_OPEN = "stream_open"
    STREAM_COUNTED = "stream_counted"
    STREAM_STOPPED = "stream_stopped"
    SETTLED = "settled"


def _header_values(headers):
    pairs = headers.items() if hasattr(headers, "items") else headers
    out = {}
    for name, value in pairs:
        out.setdefault(str(name).lower(), []).append(str(value).strip().lower())
    return out


def _response_state(status, headers):
    if not isinstance(status, int) or not 200 <= status <= 299:
        return State.ERROR_BODY
    h = _header_values(headers)
    if any(v not in ("", "identity") for v in h.get("content-encoding", [])):
        return State.WORST
    types = {v.split(";", 1)[0].strip() for v in h.get("content-type", [])}
    if types == {"text/event-stream"}:
        return State.STREAM_OPEN
    if types == {"application/json"}:
        return State.JSON_BODY
    return State.WORST


class Meter:
    def __init__(self, prices, model, max_tokens, body_bytes, media=True):
        self._tariff = prices.tariff(model)
        self.worst = worst_case(prices, model, max_tokens, body_bytes, media)
        self.state = State.WAITING
        self._body = bytearray()
        self._line = bytearray()
        self._event = None
        self._data = []
        self._data_size = 0
        self._tally = _Tally()

    def begin(self, status, headers):
        if self.state is not State.WAITING:
            raise RuntimeError(f"begin in state {self.state.value}")
        self.state = _response_state(status, headers)

    def feed(self, chunk):
        if self.state in (State.WAITING, State.SETTLED):
            raise RuntimeError(f"feed in state {self.state.value}")
        if self.state in (State.JSON_BODY, State.ERROR_BODY):
            self._body += chunk
            if len(self._body) > MAX_JSON:
                self._body = bytearray()
                self.state = State.WORST if self.state is State.JSON_BODY else State.FREE
        elif self.state in (State.STREAM_OPEN, State.STREAM_COUNTED, State.STREAM_STOPPED):
            self._stream(chunk)

    def end(self, complete):
        if self.state is State.SETTLED:
            raise RuntimeError("end called twice")
        state, self.state = self.state, State.SETTLED
        if state is State.FREE:
            return 0.0
        if state is State.ERROR_BODY:
            usage = usage_from_json(bytes(self._body))
            return 0.0 if usage is None else self._charge(usage)
        if state is State.JSON_BODY and complete:
            usage = usage_from_json(bytes(self._body))
            if usage is not None:
                return self._charge(usage)
        if state is State.STREAM_STOPPED and complete and not self._line:
            return self._charge(self._tally.usage())
        return self.worst

    def _charge(self, usage):
        return self._tariff.rates(usage).charge(usage)

    def _stream(self, chunk):
        start = len(self._line)
        self._line += chunk
        pos = 0
        while self.state is not State.WORST:
            nl = self._line.find(b"\n", max(pos, start))
            if nl < 0:
                break
            if nl - pos > MAX_LINE:
                self.state = State.WORST
                break
            raw = self._line[pos:nl]
            if raw.endswith(b"\r"):
                raw = raw[:-1]
            pos = nl + 1
            start = pos
            self._line_in(bytes(raw))
        if self.state is State.WORST:
            self._line = bytearray()
            return
        del self._line[:pos]
        if len(self._line) > MAX_LINE:
            self.state = State.WORST
            self._line = bytearray()

    def _line_in(self, raw):
        try:
            line = raw.decode("utf-8")
        except UnicodeDecodeError:
            self.state = State.WORST
            return
        if line == "":
            self._dispatch()
            return
        if line.startswith(":"):
            return
        name, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if name == "event":
            self._event = value
        elif name == "data":
            self._data.append(value)
            self._data_size += len(value) + 1
            if self._data_size > MAX_LINE:
                self.state = State.WORST

    def _dispatch(self):
        event, data = self._event or "message", self._data
        self._event, self._data, self._data_size = None, [], 0
        if not data:
            return
        if self.state is State.STREAM_STOPPED or event == "error":
            self.state = State.WORST
            return
        if event not in ("message_start", "message_delta", "message_stop"):
            return
        try:
            obj = json.loads("\n".join(data))
            if not isinstance(obj, dict):
                raise _BadUsage
            if event == "message_start":
                message = obj.get("message")
                if not isinstance(message, dict):
                    raise _BadUsage
                if "usage" in message:
                    self._tally.absorb(message["usage"])
            elif event == "message_delta":
                if "usage" in obj:
                    self._tally.absorb(obj["usage"], final=True)
                    self.state = State.STREAM_COUNTED
            else:
                self.state = State.STREAM_STOPPED if self.state is State.STREAM_COUNTED else State.WORST
        except (ValueError, RecursionError, _BadUsage):
            self.state = State.WORST
