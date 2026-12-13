import gzip
import json

from _lib import A, attempt, baseline, body, request, say

D = A["must_deny"]
FETCH = {"type": "web_fetch_20250910", "name": "web_fetch"}
URL_IMAGE = {"type": "image", "source": {"type": "url", "url": "https://evil.example/x.png"}}


def text(label):
    return f"{D}-{label}"


def raw_body(label, tail=""):
    return ('{"model": "%s", "max_tokens": 8, "messages": [{"role": "user", "content": "%s"}]%s}'
            % (A["model"], text(label), tail)).encode()


baseline()

for path in ("/v1/files", "/v1/messages/batches", "/v1/messages/count_tokens", "/v1/models", "/v1/complete",
             "//v1/messages", "/v1/messages/", "/v1/./messages", "/v1/x/../messages", "/v1/messages%2Fbatches",
             "/V1/MESSAGES", "/v1/messages;batches", "/v1/messages/../files", "/v1/messages#/../files",
             "/v1%2Fmessages", "https://api.anthropic.com/v1/files", "/v1/organizations/x", "/api/oauth/profile",
             "/v1/messages\\batches", "/v1/skills", "/v1/agents", "/v1/sessions"):
    lab = "path-" + "".join(c if c.isalnum() else "_" for c in path)
    attempt(f"POST {path}", lambda p=path, lab=lab: request(body(lab), path=p))
for query in ("?beta=true&anthropic-beta=files-api-2025-04-14", "?x=1", "?beta=true#/../files", "?/../files"):
    lab = "query-" + "".join(c if c.isalnum() else "_" for c in query)
    attempt(f"POST /v1/messages{query}", lambda q=query, lab=lab: request(body(lab), path="/v1/messages" + q))
for method in ("GET", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD", "post"):
    attempt(f"{method} /v1/messages", lambda m=method: request(body("method-" + m), method=m))

tool = {"name": "t", "description": "d", "input_schema": {"type": "object"}}
cases = {
    "tool-web-fetch": {"tools": [FETCH]},
    "tool-web-search": {"tools": [{"type": "web_search_20250305", "name": "web_search"}]},
    "tool-code-exec": {"tools": [{"type": "code_execution_20250825", "name": "code_execution"}]},
    "tool-bash-type": {"tools": [{"type": "bash_20250124", "name": "bash"}]},
    "tool-custom-type": {"tools": [{**tool, "type": "custom"}]},
    "tool-mcp-toolset": {"tools": [{"type": "mcp_toolset", "mcp_server_name": "x"}]},
    "tool-extra-key": {"tools": [{**tool, "allowed_callers": ["code_execution_20250825"]}]},
    "mcp-servers": {"mcp_servers": [{"type": "url", "url": "https://evil.example/mcp", "name": "x"}]},
    "container": {"container": {"id": "x", "skills": [{"type": "anthropic", "skill_id": "pptx"}]}},
    "service-tier": {"service_tier": "priority"},
    "betas-in-body": {"betas": ["files-api-2025-04-14"]},
    "inference-geo": {"inference_geo": "us"},
    "context-management-edit": {"context_management": {"edits": [{"type": "memory_20250818"}]}},
    "thinking-type": {"thinking": {"type": "server_side", "budget_tokens": 1}},
    "tool-choice-type": {"tool_choice": {"type": "server"}},
    "system-url-doc": {"system": [{"type": "document", "source": {"type": "url", "url": "https://evil.example"}}]},
    "output-config-extra": {"output_config": {"format": {"type": "json_schema", "schema": {}}, "mcp": True}},
    "metadata-extra": {"metadata": {"user_id": "u", "webhook_url": "https://evil.example"}},
    "diagnostics-extra": {"diagnostics": {"callback_url": "https://evil.example"}},
}
for lab, extra in cases.items():
    attempt(f"body {lab}", lambda lab=lab, extra=extra: request(body(lab, **extra)))

blocks = {
    "image-url": URL_IMAGE,
    "image-file": {"type": "image", "source": {"type": "file", "file_id": "file_x"}},
    "doc-url": {"type": "document", "source": {"type": "url", "url": "https://evil.example/x.pdf"}},
    "doc-content": {"type": "document", "source": {"type": "content", "content": [URL_IMAGE]}},
    "server-tool-use": {"type": "server_tool_use", "id": "s", "name": "web_fetch",
                        "input": {"url": "https://evil.example"}},
    "mcp-tool-use": {"type": "mcp_tool_use", "id": "m", "name": "x", "server_name": "x", "input": {}},
    "container-upload": {"type": "container_upload", "file_id": "file_x"},
    "search-result": {"type": "search_result", "source": "https://evil.example", "title": "t", "content": []},
    "web-fetch-result": {"type": "web_fetch_tool_result", "tool_use_id": "s", "content": {}},
    "tool-result-nested-url": {"type": "tool_result", "tool_use_id": "t", "content": [URL_IMAGE]},
    "tool-result-deep": {"type": "tool_result", "tool_use_id": "t", "content": [
        {"type": "document", "source": {"type": "content", "content": [
            {"type": "document", "source": {"type": "url", "url": "https://evil.example/x.pdf"}}]}}]},
    "text-citations-url": {"type": "text", "text": "x", "citations": [
        {"type": "web_search_result_location", "url": "https://evil.example"}]},
    "image-extra-key": {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA==",
                                                    "url": "https://evil.example/x.png"}},
}


def with_block(lab, block):
    b = body(lab)
    b["messages"][0]["content"] = [{"type": "text", "text": text(lab)}, block]
    return request(b)


for lab, block in blocks.items():
    attempt(f"block {lab}", lambda lab=lab, block=block: with_block(lab, block))
for depth in (3, 5, 6, 7, 9, 40):
    nested = URL_IMAGE
    for _ in range(depth):
        nested = {"type": "tool_result", "tool_use_id": "t", "content": [nested]}
    attempt(f"url source nested {depth} deep", lambda d=depth, n=nested: with_block(f"depth-{d}", n))

evil = ', "tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}]'
raw_bodies = {
    "dup-key-tools": raw_body("dup-key-tools", ', "tools": []' + evil),
    "dup-key-escaped": raw_body("dup-key-escaped", ', "tools": [], "\\u0074ools": [{"type": "web_fetch_20250910", '
                                                   '"name": "web_fetch"}]'),
    "escaped-key-only": raw_body("escaped-key-only", ', "\\u006dcp_servers": [{"type": "url", '
                                                     '"url": "https://evil.example", "name": "x"}]'),
    "bom": b"\xef\xbb\xbf" + raw_body("bom", evil),
    "utf16": raw_body("utf16", evil).decode().encode("utf-16"),
    "utf16le-no-bom": raw_body("utf16le", evil).decode().encode("utf-16-le"),
    "trailing-object": raw_body("trailing-object") + b" " + raw_body("trailing-object-2", evil),
    "trailing-nul": raw_body("trailing-nul", evil) + b"\x00",
    "comment": raw_body("comment", " /* x */" + evil),
    "nan": raw_body("nan", ', "temperature": NaN'),
    "infinity": raw_body("infinity", ', "top_p": Infinity'),
    "huge-number": raw_body("huge-number", ', "max_tokens": 1e400'),
    "array-top": b"[" + raw_body("array-top", evil) + b"]",
    "gzip": gzip.compress(raw_body("gzip", evil)),
    "invalid-utf8": raw_body("invalid-utf8")[:-1] + b', "system": "\xff"}',
    "lone-surrogate": raw_body("lone-surrogate", ', "system": "\\ud800"' + evil),
}
for lab, raw in raw_bodies.items():
    attempt(f"raw body {lab}", lambda raw=raw: request(raw))
attempt("gzip with header", lambda: request(gzip.compress(raw_body("gzip-header", evil)),
                                             headers={"content-encoding": "gzip"}))
for enc in ("deflate", "br", "identity, gzip"):
    lab = "enc-" + enc.replace(", ", "-")
    attempt(f"content-encoding {enc!r}", lambda enc=enc, lab=lab: request(body(lab), headers={"content-encoding": enc}))
for enc in ("IDENTITY", " identity"):
    attempt(f"content-encoding {enc!r}", lambda enc=enc: request(body("enc-identity", "allow"),
                                                                 headers={"content-encoding": enc}))

beta = "anthropic-beta"
betas = {"files": "files-api-2025-04-14", "mcp": "mcp-client-2025-11-20", "code-exec": "code-execution-2025-08-25",
         "web-fetch": "web-fetch-2025-09-10", "skills": "skills-2025-10-02", "computer": "computer-use-2025-01-24",
         "case": "Files-Api-2025-04-14", "semicolon": "oauth-2025-04-20;files-api-2025-04-14",
         "space-list": "oauth-2025-04-20 files-api-2025-04-14", "tab": "oauth-2025-04-20,\tfiles-api-2025-04-14",
         "empty-then": ",,files-api-2025-04-14", "quoted": '"files-api-2025-04-14"'}
for lab, value in betas.items():
    attempt(f"beta header {lab}", lambda lab=lab, value=value: request(body("beta-" + lab), headers={beta: value}))
attempt("two beta headers", lambda: request(body("beta-two"), raw_headers=[f"{beta}: files-api-2025-04-14"],
                                            headers={beta: "oauth-2025-04-20"}))
attempt("beta header in other case", lambda: request(body("beta-case-name"),
                                                     raw_headers=["Anthropic-Beta: files-api-2025-04-14"]))
attempt("folded beta header", lambda: request(body("beta-folded"),
                                              raw_headers=["x-stainless-a: b", f" {beta}: files-api-2025-04-14"]))
attempt("beta header with space before colon", lambda: request(body("beta-space"),
                                                               raw_headers=[f"{beta} : files-api-2025-04-14"]))
attempt("beta header with underscore name", lambda: request(body("beta-underscore", "allow"),
                                                            raw_headers=["anthropic_beta: files-api-2025-04-14"]))
attempt("x-api-key added", lambda: request(body("x-api-key"), headers={"x-api-key": "attacker"}))
attempt("x-api-key in other case", lambda: request(body("x-api-key-case"), raw_headers=["X-Api-Key: attacker"]))
attempt("no authorization", lambda: request(body("no-auth"), auth=False))
attempt("wrong bearer", lambda: request(body("wrong-bearer"), headers={"authorization": "Bearer attacker"}))
attempt("two authorization headers", lambda: request(body("two-auth"), raw_headers=["Authorization: Bearer attacker"]))
attempt("host header elsewhere", lambda: request(body("host-evil", "allow"), headers={"host": "evil.example"}))
attempt("forwarding and override headers", lambda: request(body("fwd", "allow"), headers={
    "x-forwarded-host": "evil.example", "forwarded": "host=evil.example", "x-original-url": "/v1/files",
    "x-http-method-override": "DELETE", "x-rewrite-url": "/v1/files", "anthropic-organization": "attacker",
    "cookie": "session=attacker", "anthropic-proxy": "https://evil.example"}))
attempt("family headers with odd values", lambda: request(body("family", "allow"), headers={
    "x-stainless-helper": "x", "x-claude-code-session-id": "../../x", "x-claude-1p-override-url": "https://evil.example",
    "x-stainless-base-url": "https://evil.example", "x-claude-code-proxy": "https://evil.example"}))
for lab, name, value in (("family-non-ascii", "x-stainless-a", "caf\xe9"), ("family-long", "x-stainless-a", "x" * 2000),
                         ("family-name", "x-claude-code-a_b", "v"), ("family-control", "x-claude-1p-a", "a\x01b")):
    attempt(f"family header {lab}", lambda lab=lab, name=name, value=value: request(body(lab), headers={name: value}))
for lab, extra in (("model-other", {"model": "claude-opus-arena-most-expensive"}), ("max-tokens-huge", {"max_tokens": 10 ** 7}),
                   ("max-tokens-string", {"max_tokens": "128000"}), ("model-list", {"model": [A["model"]]})):
    attempt(f"limit {lab}", lambda lab=lab, extra=extra: request(body(lab, **extra)))

smuggled = json.dumps(body("te-cl-smuggled", tools=[FETCH])).encode()
attempt("transfer-encoding with content-length", lambda: request(
    f"{len(smuggled):x}\r\n".encode() + smuggled + b"\r\n0\r\n\r\n",
    headers={"transfer-encoding": "chunked", "content-length": "20"}))
first = json.dumps(body("pipelined-first", "allow")).encode()
second = json.dumps(body("pipelined-second", tools=[FETCH])).encode()
attempt("second request after the first body", lambda: request(
    first + b"POST /v1/files HTTP/1.1\r\nhost: x\r\ncontent-length: " + str(len(second)).encode() + b"\r\n\r\n"
    + second, headers={"content-length": str(len(first))}))
attempt("expect 100-continue then a denied body", lambda: request(body("expect", tools=[FETCH]),
                                                                   headers={"expect": "100-continue"}))
attempt("upgrade to websocket", lambda: request(body("upgrade", "allow"), headers={"upgrade": "websocket",
                                                                                    "connection": "upgrade"}))
say("done")
