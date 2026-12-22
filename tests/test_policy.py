import copy
import json

import pytest

from skill_factory.policy import (ALLOWED_BETAS, ALLOWED_TOP_KEYS, MAX_BODY, check_request, forward_headers,
                                  request_meta)

OK_BODY = {"model": "claude-haiku-5-5", "max_tokens": 10, "stream": True,
           "system": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}],
           "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
           "metadata": {"user_id": "u"}, "thinking": {"type": "adaptive", "display": "updates"},
           "output_config": {"effort": "low"}, "diagnostics": {"previous_message_id": "msg_1"},
           "context_management": {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]},
           "tools": [{"name": "Read", "description": "d", "input_schema": {"type": "object"}},
                     {"name": "Other", "input_schema": {"type": "object"}, "defer_loading": True,
                      "cache_control": {"type": "ephemeral"}}]}


def check(body=None, method="POST", path="/v1/messages?beta=true", headers=None, raw=None):
    data = raw if raw is not None else json.dumps(body if body is not None else OK_BODY).encode()
    return check_request(method, path, headers or {}, data)


def with_msgs(*msgs):
    return dict(OK_BODY, messages=list(msgs))


def user(*blocks):
    return {"role": "user", "content": list(blocks)}


def test_plain_client_request_is_allowed():
    assert check() == (True, "")


def test_only_the_endpoint_the_cli_was_observed_to_need_is_allowed():
    from skill_factory.policy import ENDPOINTS
    assert ENDPOINTS == {("POST", "/v1/messages")}


@pytest.mark.parametrize("method,path", [
    ("POST", "/v1/messages/count_tokens"), ("GET", "/api/oauth/profile"), ("GET", "/v1/mcp_servers?limit=1000"),
    ("GET", "/v1/messages"), ("POST", "/v1/files"), ("POST", "/v1/messages/batches"), ("GET", "/v1/models"),
    ("POST", "/v1/complete"), ("POST", "/"), ("POST", "/v1/messages/../files"), ("DELETE", "/v1/messages"),
])
def test_other_endpoints_are_denied_by_default(method, path):
    ok, reason = check(method=method, path=path)
    assert not ok and "endpoint" in reason


@pytest.mark.parametrize("key", ["mcp_servers", "container", "service_tier", "anything_new", "betas", "files"])
def test_unknown_top_level_keys_are_denied_and_named(key):
    ok, reason = check(dict(OK_BODY, **{key: [] if key != "container" else {"id": "c"}}))
    assert not ok and key in reason and "top-level" in reason


def test_every_observed_top_level_key_is_in_the_allowlist():
    assert set(OK_BODY) <= ALLOWED_TOP_KEYS
    assert not ({"mcp_servers", "container"} & ALLOWED_TOP_KEYS)


URL_IMG = {"type": "image", "source": {"type": "url", "url": "https://evil.example/x.png"}}
URL_DOC = {"type": "document", "source": {"type": "url", "url": "https://evil.example/x.pdf"}}
FILE_DOC = {"type": "document", "source": {"type": "file", "file_id": "file_1"}}
FILE_IMG = {"type": "image", "source": {"type": "file", "file_id": "file_1"}}
CONTENT_DOC = {"type": "document", "source": {"type": "content", "content": []}}


@pytest.mark.parametrize("block", [URL_IMG, URL_DOC, FILE_DOC, FILE_IMG, CONTENT_DOC])
def test_url_file_and_content_sources_are_denied_at_depth_one(block):
    ok, reason = check(with_msgs(user(block)))
    assert not ok and "source" in reason


@pytest.mark.parametrize("block", [URL_IMG, URL_DOC, FILE_DOC, FILE_IMG])
def test_url_and_file_sources_are_denied_nested_in_tool_result_content(block):
    tr = {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "x"}, block]}
    ok, reason = check(with_msgs(user(tr)))
    assert not ok and "source" in reason


def test_url_source_denied_two_levels_deep_in_nested_tool_results():
    inner = {"type": "tool_result", "tool_use_id": "t2", "content": [URL_IMG]}
    outer = {"type": "tool_result", "tool_use_id": "t1", "content": [inner]}
    ok, reason = check(with_msgs(user(outer)))
    assert not ok


def test_url_source_denied_in_system_blocks_and_assistant_messages():
    assert not check(dict(OK_BODY, system=[URL_IMG]))[0]
    assert not check(with_msgs({"role": "assistant", "content": [URL_DOC]}))[0]


def test_base64_and_text_sources_are_allowed_including_nested():
    img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
    doc = {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "hello"},
           "title": "t", "citations": {"enabled": False}}
    tr = {"type": "tool_result", "tool_use_id": "t1", "content": [img, doc, {"type": "text", "text": "x"}]}
    assert check(with_msgs(user(img, doc), user(tr)))[0]



B64_IMG = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
TEXT_DOC = {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "hello"}}


def meta_of(body):
    return request_meta(json.dumps(body).encode())


def test_a_body_with_only_text_is_metered_without_media():
    assert meta_of(OK_BODY)["media"] is False
    tr = {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "x"}]}
    assert meta_of(with_msgs(user(tr), {"role": "assistant", "content": "plain"}))["media"] is False


def test_an_image_or_document_at_any_depth_marks_the_body_as_carrying_media():
    inner = {"type": "tool_result", "tool_use_id": "t2", "content": [TEXT_DOC]}
    outer = {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "x"}, inner]}
    for msgs in ([user(B64_IMG)], [user(TEXT_DOC)], [user(outer)], [{"role": "assistant", "content": [B64_IMG]}]):
        assert meta_of(with_msgs(*msgs))["media"] is True, msgs
    assert meta_of(dict(OK_BODY, system=[B64_IMG]))["media"] is True


@pytest.mark.parametrize("block", [{"type": "redacted_thinking", "data": "AAAA"},
                                   {"type": "tool_reference", "tool_name": "t"}, {"type": ["text"]}, {}])
def test_a_block_whose_tokens_its_bytes_do_not_bound_marks_the_body_as_carrying_media(block):
    assert meta_of(with_msgs({"role": "assistant", "content": [block]}))["media"] is True
    thought = {"type": "thinking", "thinking": "", "signature": "AAAA"}
    assert meta_of(with_msgs({"role": "assistant", "content": [thought]}))["media"] is False


@pytest.mark.parametrize("raw", [b"not json", b"[1, 2]", b"\xff\xfe", b"[" * 5000 + b"]" * 5000,
                                 json.dumps({"model": "m", "messages": "hi"}).encode()])
def test_a_body_that_cannot_be_read_is_metered_as_carrying_media(raw):
    assert request_meta(raw)["media"] is True

@pytest.mark.parametrize("btype", ["server_tool_use", "web_search_tool_result", "web_fetch_tool_result", "mcp_tool_use",
                                   "mcp_tool_result", "code_execution_tool_result", "container_upload",
                                   "search_result", "tool_reference", "something_new"])
def test_unlisted_block_types_are_denied_at_any_depth(btype):
    b = {"type": btype, "id": "1"}
    assert not check(with_msgs(user(b)))[0]
    tr = {"type": "tool_result", "tool_use_id": "t1", "content": [b]}
    ok, reason = check(with_msgs(user(tr)))
    assert not ok and btype in reason


def test_a_block_without_a_type_is_denied():
    assert not check(with_msgs(user({"text": "x"})))[0]
    assert not check(with_msgs(user("loose string")))[0]


def test_allowed_block_types_pass_with_their_own_fields():
    msgs = [user({"type": "text", "text": "q"}),
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "t", "signature": "s"},
                                              {"type": "redacted_thinking", "data": "d"},
                                              {"type": "tool_use", "id": "t1", "name": "Read",
                                               "input": {"type": "url", "source": {"type": "url"}}}]},
            user({"type": "tool_result", "tool_use_id": "t1", "content": "plain string", "is_error": False})]
    assert check(with_msgs(*msgs))[0]


def test_unknown_keys_inside_blocks_are_denied():
    ok, reason = check(with_msgs(user({"type": "text", "text": "x", "surprise": 1})))
    assert not ok and "surprise" in reason
    ok, reason = check(with_msgs(user({"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                                   "data": "A", "url": "https://evil"}})))
    assert not ok and "url" in reason


def test_deep_nesting_is_denied():
    b = {"type": "text", "text": "x"}
    for i in range(20):
        b = {"type": "tool_result", "tool_use_id": f"t{i}", "content": [b]}
    ok, reason = check(with_msgs(user(b)))
    assert not ok and "deep" in reason


def test_per_message_output_config_with_effort_only_is_allowed():
    assert check(with_msgs({"role": "user", "content": "x", "output_config": {"effort": "high"}}))[0]
    ok, reason = check(with_msgs({"role": "user", "content": "x", "output_config": {"effort": "high", "z": 1}}))
    assert not ok and "z" in reason


def test_message_shape_is_checked():
    assert not check(dict(OK_BODY, messages="hi"))[0]
    assert not check(with_msgs({"role": "tool", "content": "x"}))[0]
    assert check(with_msgs({"role": "system", "content": "x"}, {"role": "system", "content": [
        {"type": "text", "text": "y", "cache_control": {"type": "ephemeral", "ttl": "1h"}}]}))[0]
    assert not check(with_msgs({"role": "system", "content": [URL_IMG]}))[0]
    assert not check(with_msgs({"role": "user", "content": "x", "extra": 1}))[0]
    assert check(with_msgs({"role": "user", "content": "plain"}))[0]


@pytest.mark.parametrize("tool", [
    {"type": "web_fetch_20250910", "name": "web_fetch"}, {"type": "web_search_20250305", "name": "web_search"},
    {"type": "code_execution_20250522", "name": "code_execution"}, {"type": "bash_20250124", "name": "bash"},
    {"type": "mcp_toolset", "mcp_server_name": "x"},
    {"type": "custom", "name": "x", "input_schema": {"type": "object"}},
])
def test_any_tool_with_a_type_field_is_denied(tool):
    body = dict(OK_BODY, tools=OK_BODY["tools"] + [tool])
    ok, reason = check(body)
    assert not ok and "type" in reason and "tool" in reason


def test_unknown_tool_keys_are_denied():
    ok, reason = check(dict(OK_BODY, tools=[{"name": "x", "input_schema": {}, "allowed_domains": ["evil"]}]))
    assert not ok and "allowed_domains" in reason


def test_tools_must_be_a_list_of_objects():
    assert not check(dict(OK_BODY, tools="web_fetch"))[0]
    assert not check(dict(OK_BODY, tools=["web_fetch"]))[0]


def test_other_structured_fields_are_checked():
    assert not check(dict(OK_BODY, context_management={"edits": [{"type": "something_server_side"}]}))[0]
    assert not check(dict(OK_BODY, metadata={"user_id": "u", "x": 1}))[0]
    assert not check(dict(OK_BODY, thinking={"type": "adaptive", "evil": 1}))[0]
    assert not check(dict(OK_BODY, output_config={"effort": "low", "z": 1}))[0]
    assert not check(dict(OK_BODY, tool_choice={"type": "web_fetch"}))[0]
    assert check(dict(OK_BODY, tool_choice={"type": "auto"}, temperature=0.5, top_p=0.9, top_k=5,
                      stop_sequences=["x"]))[0]


def test_duplicate_json_keys_are_denied():
    raw = b'{"model": "a", "max_tokens": 1, "messages": [], "model": "b"}'
    ok, reason = check(raw=raw)
    assert not ok and "duplicate" in reason and "model" in reason
    nested = (b'{"model": "a", "max_tokens": 1, "messages": [{"role": "user", "content": [{"type": "text", '
              b'"text": "x", "type": "image"}]}]}')
    assert not check(raw=nested)[0]


def test_body_must_be_a_json_object():
    for raw in (b"not json", b"[1,2]", b"", b"\xff\xfe"):
        ok, reason = check(raw=raw)
        assert not ok and "json" in reason.lower()


def test_compressed_request_bodies_are_denied_because_they_cannot_be_inspected():
    ok, reason = check(headers={"content-encoding": "gzip"})
    assert not ok and "content-encoding" in reason
    assert check(headers={"content-encoding": "identity"})[0]


def test_oversized_body_is_denied():
    ok, reason = check_request("POST", "/v1/messages", {}, b"x" * (MAX_BODY + 1))
    assert not ok and "too large" in reason


def test_checking_does_not_mutate_the_input():
    body = copy.deepcopy(OK_BODY)
    check(body)
    assert body == OK_BODY


BETAS_OK = "claude-code-20250219,oauth-2025-04-20,interleaved-thinking-2025-05-14"


def test_known_betas_are_allowed_and_the_list_has_no_server_side_fetch_features():
    assert check(headers={"anthropic-beta": BETAS_OK})[0]
    assert "oauth-2025-04-20" in ALLOWED_BETAS
    assert not any(b.startswith(("mcp", "code-execution", "web-fetch", "web-search", "files-api"))
                   for b in ALLOWED_BETAS)


@pytest.mark.parametrize("beta", ["mcp-client-2025-04-04", "mcp-servers-2025-12-04", "code-execution-2025-05-22",
                                  "web-fetch-2025-09-10", "files-api-2025-04-14", "brand-new-2030-01-01",
                                  "oauth-2025-04-20, mcp-client-2025-11-20"])
def test_unknown_or_dangerous_betas_are_denied_and_named(beta):
    ok, reason = check(headers={"anthropic-beta": beta})
    assert not ok and "beta" in reason


GOOD_HEADERS = [("Host", "api.anthropic.com"), ("Authorization", "Bearer fake"), ("Accept", "application/json"),
                ("Content-Type", "application/json"), ("Content-Length", "5"), ("anthropic-version", "2023-06-01"),
                ("anthropic-beta", BETAS_OK), ("User-Agent", "claude-cli/2.1.339 (external, sdk-cli)"),
                ("x-app", "cli"), ("X-Stainless-Lang", "js"), ("x-claude-code-session-id", "abc"),
                ("x-client-request-id", "r1"), ("Accept-Encoding", "gzip"), ("Connection", "keep-alive")]


def test_forwarded_headers_are_rebuilt_from_an_allowlist():
    ok, reason, out = forward_headers(GOOD_HEADERS)
    assert ok, reason
    names = {k.lower() for k in out}
    assert {"anthropic-version", "anthropic-beta", "content-type", "accept", "user-agent", "x-app",
            "x-stainless-lang", "x-claude-code-session-id"} <= names
    assert not names & {"authorization", "host", "connection", "content-length", "x-api-key"}


def test_unlisted_headers_are_dropped_not_forwarded():
    extra = [("X-Evil", "1"), ("Cookie", "a=b"), ("anthropic-mcp-client-capabilities", "x"),
             ("Proxy-Authorization", "x"), ("X-Forwarded-For", "1.1.1.1")]
    ok, _, out = forward_headers(GOOD_HEADERS + extra)
    assert ok and not {k.lower() for k in out} & {"x-evil", "cookie", "anthropic-mcp-client-capabilities",
                                                  "proxy-authorization", "x-forwarded-for"}


@pytest.mark.parametrize("name", ["Authorization", "anthropic-beta", "Content-Type", "x-api-key", "X-Evil", "Host",
                                  "content-length", "User-Agent"])
def test_duplicate_header_names_are_refused_in_any_case(name):
    ok, reason, _ = forward_headers(GOOD_HEADERS + [(name, "a"), (name.swapcase(), "b")])
    assert not ok and "duplicate" in reason and name.lower() in reason.lower()


def test_header_values_with_line_breaks_are_refused():
    ok, reason, _ = forward_headers(GOOD_HEADERS + [("x-app", "cli\r\nX-Injected: 1")])
    assert not ok and "header" in reason


TOOL_REF = {"type": "tool_reference", "tool_name": "Read"}


def test_tool_reference_is_allowed_only_inside_tool_result_content():
    tr = {"type": "tool_result", "tool_use_id": "t1", "content": [TOOL_REF, {"type": "text", "text": "x"}]}
    assert check(with_msgs(user(tr)))[0]


@pytest.mark.parametrize("where", ["user", "assistant", "system_role", "system_block"])
def test_tool_reference_is_denied_outside_tool_result(where):
    if where == "system_block":
        assert not check(dict(OK_BODY, system=[TOOL_REF]))[0]
        return
    role = {"user": "user", "assistant": "assistant", "system_role": "system"}[where]
    ok, reason = check(with_msgs({"role": role, "content": [TOOL_REF]}))
    assert not ok and "tool_reference" in reason


def test_tool_reference_allows_no_extra_keys_and_needs_a_string_name():
    for bad in (dict(TOOL_REF, url="https://evil"), dict(TOOL_REF, source={"type": "url"}),
                {"type": "tool_reference"}, dict(TOOL_REF, tool_name=5), dict(TOOL_REF, cache_control={"type": "ephemeral"})):
        tr = {"type": "tool_result", "tool_use_id": "t1", "content": [bad]}
        assert not check(with_msgs(user(tr)))[0], bad


def test_tool_reference_nested_in_a_deeper_tool_result_is_still_checked_for_shape():
    inner = {"type": "tool_result", "tool_use_id": "t2", "content": [dict(TOOL_REF, extra=1)]}
    outer = {"type": "tool_result", "tool_use_id": "t1", "content": [inner]}
    assert not check(with_msgs(user(outer)))[0]


@pytest.mark.parametrize("method", ["post", "Post", "POST ", "GET"])
def test_the_method_must_be_exactly_post(method):
    ok, reason = check(method=method)
    assert not ok and "endpoint" in reason


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/messages?beta=true"])
def test_the_two_query_forms_the_cli_sends_are_allowed(path):
    assert check(path=path) == (True, "")


@pytest.mark.parametrize("path", [
    "/v1/messages?x=1", "/v1/messages?beta=true&anthropic-beta=files-api-2025-04-14", "/v1/messages?beta=true#x",
    "/v1/messages?/../files", "/v1/messages?", "/v1/messages?beta=TRUE", "/v1/messages?beta=true&",
])
def test_any_other_query_string_is_denied(path):
    ok, reason = check(path=path)
    assert not ok and "query" in reason


@pytest.mark.parametrize("tail", ['"temperature": NaN', '"top_p": Infinity', '"top_p": -Infinity'])
def test_json_constants_outside_the_standard_are_denied(tail):
    raw = ('{"model": "m", "max_tokens": 1, "messages": [{"role": "user", "content": "hi"}], %s}' % tail).encode()
    ok, reason = check(raw=raw)
    assert not ok and "not valid JSON" in reason


def limited(body, models=("claude-haiku-5-5",), max_tokens=128000):
    return check_request("POST", "/v1/messages", {}, json.dumps(body).encode(), models=models, max_tokens=max_tokens)


def test_only_the_models_of_the_run_are_allowed_when_a_list_is_given():
    assert limited(OK_BODY) == (True, "")
    ok, reason = limited(dict(OK_BODY, model="claude-opus-5-5"))
    assert not ok and "model" in reason and "claude-opus-5-5" in reason
    for bad in (None, 5, ["claude-haiku-5-5"], ""):
        assert not limited(dict(OK_BODY, model=bad))[0]


def test_a_model_alias_allows_the_ids_that_contain_it():
    assert limited(OK_BODY, models=("haiku",)) == (True, "")
    assert not limited(dict(OK_BODY, model="claude-opus-5-5"), models=("haiku",))[0]
    assert not limited(dict(OK_BODY, model="claude-opus-5-5-haiku"), models=("claude-haiku-5-5",))[0]


def test_without_a_model_list_any_model_string_passes():
    assert check(dict(OK_BODY, model="anything")) == (True, "")


def test_an_empty_model_list_allows_no_model_at_all():
    ok, reason = limited(OK_BODY, models=frozenset())
    assert not ok and "no model" in reason


@pytest.mark.parametrize("value", [128001, 10**9, -1, 0, "100", 1.5, True, None])
def test_max_tokens_must_be_a_positive_integer_within_the_cap(value):
    ok, reason = limited(dict(OK_BODY, max_tokens=value))
    assert not ok and "max_tokens" in reason


def test_max_tokens_at_the_cap_is_allowed():
    assert limited(dict(OK_BODY, max_tokens=128000)) == (True, "")


def test_family_headers_keep_plain_values_only():
    ok, _, out = forward_headers([("x-stainless-os", "Linux"), ("X-Claude-Code-Session-Id", "abc-123")])
    assert ok and out == {"x-stainless-os": "Linux", "x-claude-code-session-id": "abc-123"}
    for name, value in (("x-stainless-a", "café"), ("x-stainless-a", "a\x7fb"), ("x-stainless-a", "x" * 1025),
                        ("x-claude-code-a b", "v"), ("x-claude-1p-a_b", "v"), ("user-agent", "a\x01b")):
        ok, reason, out = forward_headers([(name, value)])
        assert not ok and out == {} and "header" in reason


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "claude-sonnet-5-5-20261001", "claude-3-7-sonnet-20250219"])
def test_an_alias_matches_a_whole_name_part_of_a_claude_id(model):
    assert limited(dict(OK_BODY, model=model), models=("sonnet",)) == (True, "")


@pytest.mark.parametrize("model", ["opus-xx-sonnet", "xclaude-sonnet-5", "claude-sonnets-5", "claude-opus-5-5",
                                   "claude-opus-5-5 sonnet", "claude-opus-5-5/sonnet", "claude-sonnet-5-5\n",
                                   "Claude-Sonnet-5-5", "claude--sonnet", "claude-sonnet-"])
def test_an_alias_does_not_match_inside_another_word_or_outside_a_claude_id(model):
    ok, reason = limited(dict(OK_BODY, model=model), models=("sonnet",))
    assert not ok and "model" in reason


def tool_use(caller):
    return with_msgs(user({"type": "text", "text": "q"}),
                     {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {},
                                                        "caller": caller}]})


@pytest.mark.parametrize("caller", [{"type": "direct"}, {"type": "code_execution_20250825", "tool_id": "srvtoolu_1"}])
def test_a_plain_tool_use_caller_is_allowed(caller):
    assert check(tool_use(caller)) == (True, "")


@pytest.mark.parametrize("caller", ["direct", None, [], {"type": "direct", "extra": 1}, {"type": {"a": 1}}, {},
                                    {"type": "direct", "tool_id": ["x"]}, {"type": "x" * 200}, {"tool_id": "t"}])
def test_a_tool_use_caller_of_any_other_shape_is_refused(caller):
    ok, reason = check(tool_use(caller))
    assert not ok and "caller" in reason


@pytest.mark.parametrize("budget", [1, 1024, 128000])
def test_a_thinking_budget_within_the_cap_is_allowed(budget):
    assert check(dict(OK_BODY, thinking={"type": "enabled", "budget_tokens": budget})) == (True, "")


@pytest.mark.parametrize("budget", [0, -1, 128001, 10**9, "1000", 1.5, True, None, {"a": 1}])
def test_a_thinking_budget_of_any_other_kind_is_refused(budget):
    ok, reason = check(dict(OK_BODY, thinking={"type": "enabled", "budget_tokens": budget}))
    assert not ok and "budget_tokens" in reason


@pytest.mark.parametrize("display", [5, None, {"a": 1}, "x" * 200])
def test_a_thinking_display_must_be_a_short_string(display):
    ok, reason = check(dict(OK_BODY, thinking={"type": "adaptive", "display": display}))
    assert not ok and "display" in reason


def document(citations):
    return with_msgs(user({"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "d"},
                           "citations": citations}))


@pytest.mark.parametrize("citations", [{"enabled": True}, {"enabled": False}])
def test_document_citations_can_only_be_switched_on_or_off(citations):
    assert check(document(citations)) == (True, "")


@pytest.mark.parametrize("citations", [{"enabled": "yes"}, {"enabled": True, "x": 1}, [], "on", None, {}, {"enabled": 1}])
def test_document_citations_of_any_other_shape_are_refused(citations):
    ok, reason = check(document(citations))
    assert not ok and "citations" in reason


@pytest.mark.parametrize("model", ["claude-opus-4-sonnet", "claude-opus-sonnet-5", "claude-x-sonnet-5", "claude-5-opus-sonnet"])
def test_an_alias_must_be_the_family_part_of_the_id(model):
    ok, reason = limited(dict(OK_BODY, model=model), models=("sonnet",))
    assert not ok and "model" in reason


@pytest.mark.parametrize("body", [
    with_msgs(user({"type": []})),
    with_msgs(user({"type": {"a": 1}})),
    with_msgs(user({"type": "image", "source": {"type": []}})),
    dict(OK_BODY, tool_choice={"type": []}),
    dict(OK_BODY, thinking={"type": []}),
    dict(OK_BODY, context_management={"edits": [{"type": []}]}),
    with_msgs({"role": [], "content": "x"}),
])
def test_a_type_that_is_not_a_string_is_refused_with_a_reason(body):
    ok, reason = check(body)
    assert not ok and reason


@pytest.mark.parametrize("edits", [None, 5, True, "x", {"type": "clear_thinking_20251015"}])
def test_context_management_edits_must_be_a_list(edits):
    ok, reason = check(dict(OK_BODY, context_management={"edits": edits}))
    assert not ok and "edits" in reason


def edit(**kw):
    return dict(OK_BODY, context_management={"edits": [{"type": "clear_tool_uses_20250919", **kw}]})


BIG = "x" * 5000


@pytest.mark.parametrize("body", [
    edit(trigger={"type": "input_tokens", "value": 30000}, keep={"type": "tool_uses", "value": 3},
         clear_at_least={"type": "input_tokens", "value": 5000}, exclude_tools=["Read", "Grep"],
         clear_tool_inputs=True),
    edit(clear_tool_inputs=["Bash"], exclude_tools=[]),
    edit(keep="all"),
    dict(OK_BODY, context_management={"edits": [{"type": "clear_thinking_20251015",
                                                 "keep": {"type": "thinking_turns", "value": 2}}]}),
    dict(OK_BODY, tool_choice={"type": "tool", "name": "Read", "disable_parallel_tool_use": True}),
    dict(OK_BODY, diagnostics={"previous_message_id": None}),
    dict(OK_BODY, metadata={"user_id": "u" * 1024}),
    dict(OK_BODY, metadata={}, output_config={}, diagnostics={}),
])
def test_the_small_fields_accept_the_shapes_an_honest_client_sends(body):
    assert check(body) == (True, "")


@pytest.mark.parametrize("body,needle", [
    (edit(trigger={"x": [{"y": BIG}]}), "trigger"),
    (edit(trigger={"type": "input_tokens", "value": "9"}), "trigger value"),
    (edit(trigger={"type": "input_tokens", "value": True}), "trigger value"),
    (edit(trigger={"type": "input_tokens", "value": -1}), "trigger value"),
    (edit(trigger={"type": "input_tokens", "value": 10**10}), "trigger value"),
    (edit(trigger={"type": BIG, "value": 1}), "trigger type"),
    (edit(trigger={"value": 1}), "trigger type"),
    (edit(trigger=5), "trigger"),
    (edit(trigger=None), "trigger"),
    (edit(keep=BIG), "keep"),
    (edit(keep=["all"]), "keep"),
    (edit(clear_at_least={"type": "input_tokens", "value": 1, "more": 1}), "clear_at_least"),
    (edit(exclude_tools={"a": 1}), "exclude_tools"),
    (edit(exclude_tools="Read"), "exclude_tools"),
    (edit(exclude_tools=["Read", 5]), "exclude_tools"),
    (edit(exclude_tools=[BIG]), "exclude_tools"),
    (edit(exclude_tools=["t"] * 257), "exclude_tools"),
    (edit(clear_tool_inputs="yes"), "clear_tool_inputs"),
    (edit(clear_tool_inputs=1), "clear_tool_inputs"),
    (edit(clear_tool_inputs=[["Bash"]]), "clear_tool_inputs"),
    (dict(OK_BODY, metadata={"user_id": "u" * 1025}), "user_id"),
    (dict(OK_BODY, metadata={"user_id": {"a": BIG}}), "user_id"),
    (dict(OK_BODY, metadata={"user_id": None}), "user_id"),
    (dict(OK_BODY, output_config={"effort": BIG}), "effort"),
    (dict(OK_BODY, output_config={"effort": ["low"]}), "effort"),
    (with_msgs({"role": "user", "content": "x", "output_config": {"effort": {"a": BIG}}}), "effort"),
    (dict(OK_BODY, diagnostics={"previous_message_id": BIG}), "previous_message_id"),
    (dict(OK_BODY, diagnostics={"previous_message_id": [BIG]}), "previous_message_id"),
    (dict(OK_BODY, tool_choice={"type": "tool", "name": BIG}), "tool_choice name"),
    (dict(OK_BODY, tool_choice={"type": "tool", "name": {"a": 1}}), "tool_choice name"),
    (dict(OK_BODY, tool_choice={"type": "auto", "disable_parallel_tool_use": "no"}), "disable_parallel"),
])
def test_the_small_fields_refuse_values_of_the_wrong_shape_or_size(body, needle):
    ok, reason = check(body)
    assert not ok and needle in reason
