from __future__ import annotations

import json
import re

MODEL_TAIL = r"(?:-[a-z0-9]+)*"
MAX_SHORT = 128
MAX_BODY = 512 * 1024
MAX_DEPTH = 6
ENDPOINTS = {("POST", "/v1/messages")}
QUERIES = frozenset({"beta=true"})
MAX_OUTPUT_TOKENS = 128000
MAX_FAMILY_VALUE = 1024
MAX_USER_ID = 1024
MAX_NAMES = 256
MAX_AMOUNT = 10**9

ALLOWED_BETAS = frozenset({
    "advanced-tool-use-2025-11-20", "cache-diagnosis-2026-04-07", "claude-code-20250219",
    "context-management-2025-06-27", "effort-2025-11-24", "extended-cache-ttl-2025-04-11",
    "interleaved-thinking-2025-05-14", "mid-conversation-system-clear-at-2026-08-21",
    "mid-conversation-tool-changes-2026-07-01", "oauth-2025-04-20", "per-turn-control-2026-07-01",
    "prompt-caching-scope-2026-01-05", "thinking-binding-controls-2026-08-01",
    "thinking-display-updates-2026-08-18", "thinking-token-count-2026-05-13", "tool-provenance-2026-10-26",
})

FORWARD_HEADERS = frozenset({"accept", "accept-encoding", "anthropic-beta", "anthropic-dangerous-direct-browser-access",
                             "anthropic-version", "content-type", "user-agent", "x-app", "x-client-request-id"})
FORWARD_PREFIXES = ("x-stainless-", "x-claude-code-", "x-claude-1p-")

ALLOWED_TOP_KEYS = frozenset({"model", "messages", "system", "max_tokens", "tools", "tool_choice", "temperature",
                              "top_p", "top_k", "stop_sequences", "stream", "metadata", "thinking",
                              "context_management", "diagnostics", "output_config"})
MESSAGE_KEYS = {"role", "content", "output_config"}
CACHE_KEYS = {"type", "ttl", "scope"}
BLOCK_KEYS = {
    "text": {"type", "text", "cache_control"},
    "tool_use": {"type", "id", "name", "input", "cache_control", "caller"},
    "tool_result": {"type", "tool_use_id", "content", "is_error", "cache_control"},
    "thinking": {"type", "thinking", "signature"},
    "redacted_thinking": {"type", "data"},
    "image": {"type", "source", "cache_control"},
    "document": {"type", "source", "title", "context", "citations", "cache_control"},
}
BYTE_BOUND_BLOCKS = ("text", "tool_use", "tool_result", "thinking")
SOURCE_TYPES = {"base64", "text"}
SOURCE_KEYS = {"type", "media_type", "data"}
TOOL_KEYS = {"name", "description", "input_schema", "cache_control", "defer_loading", "strict", "input_examples"}
TOOL_CHOICE_TYPES = {"auto", "any", "tool", "none"}
TOOL_CHOICE_KEYS = {"type", "name", "disable_parallel_tool_use"}
THINKING_TYPES = {"adaptive", "enabled", "disabled"}
THINKING_KEYS = {"type", "display", "budget_tokens"}
EDIT_TYPES = {"clear_thinking_20251015", "clear_tool_uses_20250919"}
EDIT_KEYS = {"type", "keep", "trigger", "clear_at_least", "exclude_tools", "clear_tool_inputs"}


class Denied(Exception):
    pass


class _DuplicateKey(Exception):
    pass


def _no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise _DuplicateKey(k)
        out[k] = v
    return out


def _among(value, allowed):
    return isinstance(value, str) and value in allowed


def _keys(obj, allowed, where):
    if not isinstance(obj, dict):
        raise Denied(f"{where} must be an object")
    for k in obj:
        if k not in allowed:
            raise Denied(f"unknown key {k!r} in {where}")


def _short(value, where, limit=MAX_SHORT):
    if not (isinstance(value, str) and len(value) <= limit):
        raise Denied(f"{where} must be a string of at most {limit} characters")


def _names(value, where):
    if not isinstance(value, list) or len(value) > MAX_NAMES:
        raise Denied(f"{where} must be a list of at most {MAX_NAMES} names")
    for v in value:
        _short(v, f"{where} entry")


def _amount(value, where):
    if isinstance(value, str):
        return _short(value, where)
    _keys(value, {"type", "value"}, where)
    _short(value.get("type"), f"{where} type")
    n = value.get("value", 0)
    if type(n) is not int or not 0 <= n <= MAX_AMOUNT:
        raise Denied(f"{where} value must be an integer from 0 to {MAX_AMOUNT}")


def _effort(oc, where):
    _keys(oc, {"effort"}, where)
    if "effort" in oc:
        _short(oc["effort"], f"{where} effort")


def _edit(e):
    _keys(e, EDIT_KEYS, "context_management edit")
    if not _among(e.get("type"), EDIT_TYPES):
        raise Denied(f"context_management edit type {e.get('type')!r} not allowed")
    for k in ("keep", "trigger", "clear_at_least"):
        if k in e:
            _amount(e[k], f"context_management edit {k}")
    if "exclude_tools" in e:
        _names(e["exclude_tools"], "context_management edit exclude_tools")
    if "clear_tool_inputs" in e and type(e["clear_tool_inputs"]) is not bool:
        _names(e["clear_tool_inputs"], "context_management edit clear_tool_inputs")


def _cache(cc, where):
    _keys(cc, CACHE_KEYS, f"{where}.cache_control")
    if cc.get("type") != "ephemeral":
        raise Denied(f"unsupported cache_control type in {where}")


def _source(src, where):
    if not isinstance(src, dict) or not _among(src.get("type"), SOURCE_TYPES):
        kind = src.get("type") if isinstance(src, dict) else src
        raise Denied(f"{where} source type {kind!r} not allowed (only base64 or text)")
    _keys(src, SOURCE_KEYS, f"{where}.source")


def _caller(c):
    _keys(c, {"type", "tool_id"}, "tool_use caller")
    if "type" not in c or not all(isinstance(v, str) and len(v) <= MAX_SHORT for v in c.values()):
        raise Denied("tool_use caller must be a type and an optional tool_id, both short strings")


def _block(b, where, depth):
    if depth > MAX_DEPTH:
        raise Denied(f"content nested too deep at {where}")
    if not isinstance(b, dict):
        raise Denied(f"content block at {where} must be an object")
    t = b.get("type")
    if t == "tool_reference":
        if depth < 2:
            raise Denied(f"content block type 'tool_reference' only allowed inside tool_result content ({where})")
        _keys(b, {"type", "tool_name"}, "tool_reference block")
        if not isinstance(b.get("tool_name"), str):
            raise Denied("tool_reference tool_name must be a string")
        return
    if not _among(t, BLOCK_KEYS):
        raise Denied(f"content block type {str(t)[:80]!r} not allowed at {where}")
    _keys(b, BLOCK_KEYS[t], f"{t} block")
    if "cache_control" in b:
        _cache(b["cache_control"], where)
    if t in ("image", "document"):
        _source(b.get("source"), f"{t} block")
    if t == "tool_use" and "caller" in b:
        _caller(b["caller"])
    if t == "document" and "citations" in b:
        _keys(b["citations"], {"enabled"}, "document citations")
        if type(b["citations"].get("enabled")) is not bool:
            raise Denied("document citations must carry enabled as true or false")
    if t == "tool_result" and "content" in b:
        _content(b["content"], f"{where}.tool_result", depth + 1)


def _content(content, where, depth):
    if isinstance(content, str):
        return
    if not isinstance(content, list):
        raise Denied(f"content at {where} must be a string or a list of blocks")
    for i, b in enumerate(content):
        _block(b, f"{where}[{i}]", depth)


def _messages(msgs):
    if not isinstance(msgs, list):
        raise Denied("messages must be a list")
    for i, m in enumerate(msgs):
        _keys(m, MESSAGE_KEYS, f"message {i}")
        if m.get("role") not in ("user", "assistant", "system"):
            raise Denied(f"message {i} role not allowed")
        if "output_config" in m:
            _effort(m["output_config"], f"message {i} output_config")
        _content(m.get("content"), f"messages[{i}]", 1)


def _system(s):
    if isinstance(s, str):
        return
    if not isinstance(s, list):
        raise Denied("system must be a string or a list of text blocks")
    for i, b in enumerate(s):
        if not isinstance(b, dict) or b.get("type") != "text":
            raise Denied(f"system block {i} must be a text block")
        _block(b, f"system[{i}]", 1)


def _tools(tools):
    if not isinstance(tools, list) or not all(isinstance(t, dict) for t in tools):
        raise Denied("tools must be a list of objects")
    for t in tools:
        if "type" in t:
            raise Denied(f"tool with a type field is not allowed (server-side or typed tool): {t.get('type')}")
        _keys(t, TOOL_KEYS, f"tool {t.get('name')!r}")
        if "cache_control" in t:
            _cache(t["cache_control"], "tool")


def _small(body):
    if "tool_choice" in body:
        tc = body["tool_choice"]
        _keys(tc, TOOL_CHOICE_KEYS, "tool_choice")
        if not _among(tc.get("type"), TOOL_CHOICE_TYPES):
            raise Denied(f"tool_choice type {tc.get('type')!r} not allowed")
        if "name" in tc:
            _short(tc["name"], "tool_choice name")
        if type(tc.get("disable_parallel_tool_use", False)) is not bool:
            raise Denied("tool_choice disable_parallel_tool_use must be true or false")
    if "metadata" in body:
        _keys(body["metadata"], {"user_id"}, "metadata")
        if "user_id" in body["metadata"]:
            _short(body["metadata"]["user_id"], "metadata user_id", MAX_USER_ID)
    if "thinking" in body:
        th = body["thinking"]
        _keys(th, THINKING_KEYS, "thinking")
        if not _among(th.get("type"), THINKING_TYPES):
            raise Denied(f"thinking type {th.get('type')!r} not allowed")
        if "budget_tokens" in th:
            n = th["budget_tokens"]
            if type(n) is not int or not 0 < n <= MAX_OUTPUT_TOKENS:
                raise Denied(f"thinking budget_tokens must be an integer from 1 to {MAX_OUTPUT_TOKENS}")
        if "display" in th and not (isinstance(th["display"], str) and len(th["display"]) <= MAX_SHORT):
            raise Denied("thinking display must be a short string")
    if "output_config" in body:
        _effort(body["output_config"], "output_config")
    if "diagnostics" in body:
        _keys(body["diagnostics"], {"previous_message_id"}, "diagnostics")
        if body["diagnostics"].get("previous_message_id") is not None:
            _short(body["diagnostics"]["previous_message_id"], "diagnostics previous_message_id")
    if "context_management" in body:
        cm = body["context_management"]
        _keys(cm, {"edits"}, "context_management")
        if not isinstance(cm.get("edits", []), list):
            raise Denied("context_management edits must be a list")
        for e in cm.get("edits", []):
            _edit(e)


def check_body(data):
    for k in data:
        if k not in ALLOWED_TOP_KEYS:
            raise Denied(f"unknown top-level key {k!r} is not allowed")
    _messages(data.get("messages"))
    if "system" in data:
        _system(data["system"])
    if "tools" in data:
        _tools(data["tools"])
    _small(data)


def _no_constants(name):
    raise ValueError(name)


def _model_ok(model, allowed):
    if not isinstance(model, str) or not model:
        return False
    if model in allowed:
        return True
    return any(re.fullmatch(rf"claude-(?:[0-9]+-)*{re.escape(a)}{MODEL_TAIL}", model)
               for a in allowed if a and not a.startswith("claude-"))


def check_head(method: str, path: str, headers: dict, endpoints=ENDPOINTS):
    base, has_query, query = path.partition("?")
    if endpoints is not None and (method, base) not in endpoints:
        return False, f"endpoint not allowed: {method} {base}"
    if endpoints is not None and has_query and query not in QUERIES:
        return False, f"query string not allowed: {query[:80]!r}"
    h = {k.lower(): v for k, v in headers.items()}
    enc = h.get("content-encoding", "identity").strip().lower()
    if enc not in ("", "identity"):
        return False, f"content-encoding {enc} cannot be inspected"
    for token in (t.strip() for t in h.get("anthropic-beta", "").split(",")):
        if token and token not in ALLOWED_BETAS:
            return False, f"beta feature not allowed: {token}"
    return True, ""


def body_too_large(max_body):
    return f"request body too large: over the {max_body / 1024:g} KiB cap, raise it with --max-body-kb"


def check_request(method: str, path: str, headers: dict, body: bytes, endpoints=ENDPOINTS, models=None,
                  max_tokens=MAX_OUTPUT_TOKENS, max_body=MAX_BODY):
    ok, reason = check_head(method, path, headers, endpoints)
    if not ok:
        return False, reason
    if len(body) > max_body:
        return False, body_too_large(max_body)
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_no_duplicates, parse_constant=_no_constants)
    except _DuplicateKey as e:
        return False, f"duplicate JSON key in the request body: {e.args[0]}"
    except (ValueError, UnicodeDecodeError, RecursionError):
        return False, "request body is not valid JSON"
    if not isinstance(data, dict):
        return False, "request body is not a JSON object"
    try:
        check_body(data)
    except Denied as e:
        return False, str(e)
    if models is not None and not models:
        return False, "no model was set for this run, so no request is forwarded"
    if models is not None and not _model_ok(data.get("model"), models):
        return False, f"model not allowed for this run: {str(data.get('model'))[:80]!r}"
    limit = data.get("max_tokens")
    if max_tokens is not None and (type(limit) is not int or not 0 < limit <= max_tokens):
        return False, f"max_tokens must be an integer from 1 to {max_tokens}, got {str(limit)[:40]!r}"
    return True, ""


def _carries_media(data):
    msgs = data.get("messages")
    if not isinstance(msgs, list):
        return True
    stack = [data.get("system")] + [m.get("content") if isinstance(m, dict) else None for m in msgs]
    while stack:
        content = stack.pop()
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") not in BYTE_BOUND_BLOCKS:
                return True
            if b.get("type") == "tool_result":
                stack.append(b.get("content"))
    return False


def request_meta(body: bytes) -> dict:
    unknown = {"model": None, "max_tokens": None, "stream": False, "media": True}
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        return unknown
    if not isinstance(data, dict):
        return unknown
    return {"model": data.get("model"), "max_tokens": data.get("max_tokens"), "stream": bool(data.get("stream")),
            "media": _carries_media(data)}


def forward_headers(pairs):
    seen = set()
    out = {}
    for name, value in pairs:
        low = name.strip().lower()
        if low in seen:
            return False, f"duplicate header: {low}", {}
        seen.add(low)
        if "\r" in value or "\n" in value or "\r" in name or "\n" in name:
            return False, f"header {low} contains a line break", {}
        family = low.startswith(FORWARD_PREFIXES)
        if low in FORWARD_HEADERS or family:
            if any(not 32 <= ord(c) <= 126 for c in value):
                return False, f"header {low[:60]} carries a value outside printable ASCII", {}
            if family and (len(value) > MAX_FAMILY_VALUE or not all(c.isalnum() or c == "-" for c in low)
                           or not low.isascii()):
                return False, f"header {low[:60]} has a name or value outside the allowed shape", {}
            out[low] = value.strip()
    return True, "", out
