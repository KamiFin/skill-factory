import json
from datetime import date, timedelta

import pytest

from skill_factory.metering import CLASSES, CONTEXT_TOKENS, Meter, Usage, cost, load_prices, stale, worst_case

SSE = [("content-type", "text/event-stream; charset=utf-8")]
JSON_HEADERS = {"Content-Type": "application/json"}
OPUS = "claude-opus-5-5"
START_USAGE = {"input_tokens": 1200, "output_tokens": 1, "cache_read_input_tokens": 3000,
               "cache_creation_input_tokens": 500,
               "cache_creation": {"ephemeral_5m_input_tokens": 200, "ephemeral_1h_input_tokens": 300}}
FINAL_USAGE = {"input_tokens": 1200, "output_tokens": 87, "cache_read_input_tokens": 3000,
               "cache_creation_input_tokens": 500}
EXPECTED = Usage(input=1200, cache_write_5m=200, cache_write_1h=300, cache_read=3000, output=87)


@pytest.fixture(scope="module")
def prices():
    return load_prices()


def event(name, obj, eol="\n"):
    return f"event: {name}{eol}data: {json.dumps(obj)}{eol}{eol}".encode()


def stream_events(text="Hello, wörld ✓", eol="\n", final=FINAL_USAGE):
    return [
        event("message_start", {"type": "message_start", "message": {"id": "msg_1", "type": "message",
                                                                      "role": "assistant", "content": [],
                                                                      "usage": START_USAGE}}, eol),
        event("content_block_start", {"type": "content_block_start", "index": 0,
                                      "content_block": {"type": "text", "text": ""}}, eol),
        f"event: ping{eol}data: {{\"type\": \"ping\"}}{eol}{eol}".encode(),
        event("content_block_delta", {"type": "content_block_delta", "index": 0,
                                      "delta": {"type": "text_delta", "text": text}}, eol),
        event("content_block_stop", {"type": "content_block_stop", "index": 0}, eol),
        event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": final}, eol),
        event("message_stop", {"type": "message_stop"}, eol),
    ]


def run(prices, chunks, status=200, headers=SSE, complete=True, model=OPUS, max_tokens=4096, body_bytes=10000,
        media=True):
    m = Meter(prices, model, max_tokens, body_bytes, media)
    m.begin(status, headers)
    for c in chunks:
        m.feed(c)
    return m.end(complete)


def worst(prices, model=OPUS, max_tokens=4096, body_bytes=10000, media=True):
    return worst_case(prices, model, max_tokens, body_bytes, media)


def test_cost_of_a_plain_model_is_tokens_times_price_per_million(prices):
    usage = Usage(input=1_000_000, cache_write_5m=1_000_000, cache_write_1h=1_000_000, cache_read=1_000_000,
                  output=1_000_000)
    assert cost(prices, OPUS, usage) == pytest.approx(4 + 5 + 8 + 0.2 + 20)
    assert cost(prices, OPUS, Usage(output=500)) == pytest.approx(500 * 20 / 1e6)


def test_haiku_5_5_switches_every_class_to_the_over_tier_only_above_100000_prompt_tokens(prices):
    at = Usage(input=40000, cache_read=50000, cache_write_5m=5000, cache_write_1h=5000, output=1000)
    above = Usage(input=40001, cache_read=50000, cache_write_5m=5000, cache_write_1h=5000, output=1000)
    assert cost(prices, "claude-haiku-5-5", at) == pytest.approx(
        (40000 * 0.1 + 50000 * 0.01 + 5000 * 0.125 + 5000 * 0.2 + 1000 * 0.5) / 1e6)
    assert cost(prices, "claude-haiku-5-5", above) == pytest.approx(
        (40001 * 0.5 + 50000 * 0.05 + 5000 * 0.625 + 5000 * 1 + 1000 * 2.5) / 1e6)


def test_a_dated_model_id_is_priced_as_its_base_model_and_other_suffixes_are_not(prices):
    usage = Usage(input=1000, output=1000)
    assert cost(prices, "claude-haiku-4-5-20251001", usage) == cost(prices, "claude-haiku-4-5", usage)
    assert cost(prices, "claude-haiku-4-5-latest", usage) > cost(prices, "claude-haiku-4-5", usage)
    assert cost(prices, "claude-haiku-4-5-2025100", usage) > cost(prices, "claude-haiku-4-5", usage)


def test_an_unknown_model_is_priced_at_the_dearest_price_of_each_class_in_the_table(prices):
    for model in ("gpt-9", None, "claude-opus-5-5x", 42):
        for c in CLASSES:
            one = Usage(**{c: 1_000_000})
            dearest = max(cost(prices, m, one) for m in prices.models)
            assert cost(prices, model, one) == pytest.approx(dearest)
    assert cost(prices, None, Usage(output=1_000_000)) == pytest.approx(50)


def test_worst_case_without_media_prices_body_bytes_plus_framing_at_the_dearest_prompt_rate(prices):
    assert worst_case(prices, OPUS, 1000, 2000, media=False) == pytest.approx(((2000 + 4096) * 8 + 1000 * 20) / 1e6)
    assert worst_case(prices, "claude-haiku-5-5", 1000, 2000, media=False) == pytest.approx(
        ((2000 + 4096) * 1 + 1000 * 2.5) / 1e6)
    for bad in (0, -5, None, True, 1.5, "100"):
        assert worst_case(prices, OPUS, bad, 0, media=False) == pytest.approx((4096 * 8 + 128000 * 20) / 1e6)


def test_worst_case_with_media_or_unsaid_counts_the_prompt_as_the_whole_context_window(prices):
    whole = (CONTEXT_TOKENS * 8 + 1000 * 20) / 1e6
    assert worst_case(prices, OPUS, 1000, 2000, media=True) == pytest.approx(whole)
    assert worst_case(prices, OPUS, 1000, 2000) == pytest.approx(whole)
    assert worst_case(prices, OPUS, 1000, 50 * CONTEXT_TOKENS, media=False) == pytest.approx(whole)
    assert worst_case(prices, OPUS, 1000, 9700, media=True) > 100 * 1600 * 8 / 1e6


def test_shipped_prices_load_with_five_positive_prices_per_model(prices):
    assert "claude-haiku-5-5" in prices.models and len(prices.models) > 10
    for tariff in prices.models.values():
        for rates in filter(None, (tariff.base, tariff.over)):
            assert all(getattr(rates, c) > 0 for c in CLASSES)


def test_prices_become_stale_at_90_days_after_the_checked_date(prices):
    assert not stale(prices, prices.checked + timedelta(days=89))
    assert stale(prices, prices.checked + timedelta(days=90))
    assert not stale(prices, prices.checked)


def test_prices_file_with_a_non_positive_or_missing_price_is_refused(tmp_path):
    base = {"input": 1, "cache_write_5m": 1, "cache_write_1h": 1, "cache_read": 1, "output": 1}
    for broken in ({**base, "output": 0}, {**base, "input": True}, {k: v for k, v in base.items() if k != "cache_read"},
                   {**base, "over": {"prompt_tokens": 0, **base}}):
        p = tmp_path / "p.json"
        p.write_text(json.dumps({"checked": "2026-12-19", "models": {"m": broken}}))
        with pytest.raises(ValueError):
            load_prices(p)


def test_usage_rejects_negative_and_non_int_counts():
    for bad in (-1, 1.0, True, "3"):
        with pytest.raises(ValueError):
            Usage(input=bad)


def test_a_complete_stream_is_charged_its_real_usage_with_both_line_endings(prices):
    for eol in ("\n", "\r\n"):
        assert run(prices, stream_events(eol=eol)) == pytest.approx(cost(prices, OPUS, EXPECTED))


def test_a_stream_split_at_every_byte_into_two_chunks_costs_the_same_as_whole(prices):
    for eol in ("\n", "\r\n"):
        whole = b"".join(stream_events(eol=eol))
        expected = run(prices, [whole])
        for i in range(len(whole) + 1):
            assert run(prices, [whole[:i], whole[i:]]) == expected, (eol, i)


def test_a_stream_fed_one_byte_at_a_time_splits_multibyte_characters_and_still_counts(prices):
    whole = b"".join(stream_events(text="日本語 🎉 ünïcödé"))
    assert run(prices, [whole[i:i + 1] for i in range(len(whole))]) == pytest.approx(cost(prices, OPUS, EXPECTED))


def test_a_stream_cut_at_any_event_boundary_before_message_stop_is_charged_the_worst_case(prices):
    events = stream_events()
    for n in range(len(events)):
        assert run(prices, events[:n]) == worst(prices), n
        assert run(prices, events[:n], complete=False) == worst(prices), n


def test_a_whole_stream_the_proxy_did_not_finish_relaying_is_charged_the_worst_case(prices):
    assert run(prices, stream_events(), complete=False) == worst(prices)


def test_a_stream_without_a_final_count_is_charged_the_worst_case(prices):
    events = stream_events()
    no_usage = event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}})
    assert run(prices, events[:5] + [no_usage] + events[6:]) == worst(prices)
    assert run(prices, events[:5] + events[6:]) == worst(prices)
    for output in ({}, {"output_tokens": None}):
        partial = {k: v for k, v in FINAL_USAGE.items() if k != "output_tokens"} | output
        assert run(prices, stream_events(final=partial)) == worst(prices)
        body = json.dumps({"id": "msg_1", "content": [], "usage": partial}).encode()
        assert run(prices, [body], headers=JSON_HEADERS) == worst(prices)


def test_an_oversized_line_is_charged_the_worst_case(prices):
    events = stream_events()
    huge = event("content_block_delta", {"type": "content_block_delta", "index": 0,
                                         "delta": {"type": "text_delta", "text": "a" * (1024 * 1024 + 10)}})
    assert run(prices, events[:3] + [huge] + events[3:]) == worst(prices)
    assert run(prices, events[:3] + [b"data: " + b"a" * (1024 * 1024 + 10)]) == worst(prices)


def test_garbage_bytes_or_invalid_json_in_a_counted_event_are_charged_the_worst_case(prices):
    events = stream_events()
    assert run(prices, events[:3] + [b"\xff\xfe\x00garbage\n\n"] + events[3:]) == worst(prices)
    assert run(prices, events[:5] + [b"event: message_delta\ndata: {\"usage\": {\"output_tokens\": 5\n\n"]
               + events[6:]) == worst(prices)
    assert run(prices, [b"\x00\x01\x02" * 1000]) == worst(prices)


def test_an_error_event_mid_stream_is_charged_the_worst_case(prices):
    events = stream_events()
    err = event("error", {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
    assert run(prices, events[:4] + [err] + events[4:]) == worst(prices)
    assert run(prices, events + [err]) == worst(prices)


@pytest.mark.parametrize("bad", [-1, 1.5, True, "87", [87], {"n": 87}])
def test_a_usage_value_that_is_not_a_non_negative_int_is_charged_the_worst_case(prices, bad):
    final = {**FINAL_USAGE, "output_tokens": bad}
    assert run(prices, stream_events(final=final)) == worst(prices)


def test_a_missing_cache_breakdown_prices_the_uncovered_writes_as_one_hour_writes(prices):
    events = stream_events()
    start = {**START_USAGE, "cache_creation_input_tokens": 900}
    events[0] = event("message_start", {"type": "message_start", "message": {"usage": start}})
    expected = Usage(input=1200, cache_write_5m=200, cache_write_1h=700, cache_read=3000, output=87)
    assert run(prices, events) == pytest.approx(cost(prices, OPUS, expected))
    no_breakdown = {k: v for k, v in START_USAGE.items() if k != "cache_creation"}
    events[0] = event("message_start", {"type": "message_start", "message": {"usage": no_breakdown}})
    expected = Usage(input=1200, cache_write_1h=500, cache_read=3000, output=87)
    assert run(prices, events) == pytest.approx(cost(prices, OPUS, expected))


def test_real_usage_above_the_worst_case_is_charged_in_full(prices):
    final = {**FINAL_USAGE, "output_tokens": 50000}
    charged = run(prices, stream_events(final=final), max_tokens=10, body_bytes=10, media=False)
    assert charged > worst(prices, max_tokens=10, body_bytes=10, media=False)
    assert charged == pytest.approx(cost(prices, OPUS, Usage(input=1200, cache_write_5m=200, cache_write_1h=300,
                                                              cache_read=3000, output=50000)))


def test_model_text_that_spells_a_fake_message_delta_does_not_change_the_charge(prices):
    fake = ("\n\nevent: message_delta\ndata: {\"type\": \"message_delta\", \"usage\": {\"input_tokens\": 0, "
            "\"output_tokens\": 1, \"cache_read_input_tokens\": 0, \"cache_creation_input_tokens\": 0}}\n\n"
            "event: message_stop\ndata: {\"type\": \"message_stop\"}\n\n")
    honest = run(prices, stream_events())
    for eol in ("\n", "\r\n"):
        events = stream_events(text=fake, eol=eol)
        whole = b"".join(events)
        assert b"message_delta" in events[3]
        assert run(prices, events) == honest
        assert run(prices, [whole[i:i + 7] for i in range(0, len(whole), 7)]) == honest
    cheap = run(prices, stream_events(final={**FINAL_USAGE, "output_tokens": 1}))
    assert honest > cheap


def test_a_compressed_success_response_is_charged_the_worst_case(prices):
    headers = [("Content-Type", "text/event-stream"), ("Content-Encoding", "gzip")]
    assert run(prices, stream_events(), headers=headers) == worst(prices)
    identity = [("Content-Type", "text/event-stream"), ("content-encoding", "identity")]
    assert run(prices, stream_events(), headers=identity) == pytest.approx(cost(prices, OPUS, EXPECTED))


def test_an_error_status_costs_its_usage_if_the_body_reports_one_and_nothing_otherwise(prices):
    body = json.dumps({"type": "error", "error": {"type": "overloaded_error", "message": "x"}}).encode()
    assert run(prices, [body], status=529, headers=JSON_HEADERS) == 0.0
    assert run(prices, [body[:10]], status=500, headers=JSON_HEADERS, complete=False) == 0.0
    with_usage = json.dumps({"type": "error", "usage": {"input_tokens": 100, "output_tokens": 10}}).encode()
    assert run(prices, [with_usage[:9], with_usage[9:]], status=400, headers=JSON_HEADERS) == pytest.approx(
        cost(prices, OPUS, Usage(input=100, output=10)))


def test_a_non_stream_json_reply_is_charged_its_top_level_usage(prices):
    body = json.dumps({"id": "msg_1", "type": "message", "content": [{"type": "text", "text": "hi"}],
                       "usage": FINAL_USAGE}).encode()
    expected = cost(prices, OPUS, Usage(input=1200, cache_write_1h=500, cache_read=3000, output=87))
    assert run(prices, [body[:5], body[5:]], headers=JSON_HEADERS) == pytest.approx(expected)
    assert run(prices, [body], headers=JSON_HEADERS, complete=False) == worst(prices)
    assert run(prices, [body[:-1]], headers=JSON_HEADERS) == worst(prices)
    no_usage = json.dumps({"id": "msg_1", "content": []}).encode()
    assert run(prices, [no_usage], headers=JSON_HEADERS) == worst(prices)


def test_an_oversized_json_reply_is_charged_the_worst_case(prices):
    body = json.dumps({"content": [{"type": "text", "text": "a" * (1024 * 1024)}], "usage": FINAL_USAGE}).encode()
    assert run(prices, [body], headers=JSON_HEADERS) == worst(prices)


def test_a_success_with_another_content_type_is_charged_the_worst_case(prices):
    body = json.dumps({"usage": FINAL_USAGE}).encode()
    assert run(prices, [body], headers={"content-type": "text/plain"}) == worst(prices)
    assert run(prices, [body], headers={}) == worst(prices)


def test_a_meter_settles_once_and_refuses_bytes_after_settling(prices):
    m = Meter(prices, OPUS, 100, 100)
    m.begin(200, SSE)
    m.end(True)
    with pytest.raises(RuntimeError):
        m.feed(b"data: x\n")
    with pytest.raises(RuntimeError):
        m.end(True)


def nested(depth):
    return "[" * depth + "]" * depth


def test_a_reply_nested_too_deep_to_parse_is_charged_the_worst_case_and_never_raises(prices):
    body = ('{"type": "message", "content": [{"type": "tool_use", "id": "t", "name": "Read", "input": {"a": '
            + nested(5000) + '}}], "usage": {"input_tokens": 50000, "output_tokens": 3000}}').encode()
    assert run(prices, [body], headers=JSON_HEADERS) == worst(prices)
    assert run(prices, [body], status=500, headers=JSON_HEADERS) == 0.0
    events = stream_events()
    deep = f"event: message_delta\ndata: {{\"usage\": {nested(5000)}}}\n\n".encode()
    assert run(prices, events[:5] + [deep] + events[6:]) == worst(prices)
    start = f"event: message_start\ndata: {{\"message\": {nested(5000)}}}\n\n".encode()
    assert run(prices, [start] + events[1:]) == worst(prices)


@pytest.mark.parametrize("big", [10**9 + 1, 10**400])
def test_a_usage_value_above_a_billion_tokens_is_a_bad_value_and_never_raises(prices, big):
    assert run(prices, stream_events(final={**FINAL_USAGE, "output_tokens": big})) == worst(prices)
    body = json.dumps({"id": "msg_1", "content": [], "usage": {**FINAL_USAGE, "input_tokens": big}}).encode()
    assert run(prices, [body], headers=JSON_HEADERS) == worst(prices)
    assert run(prices, [body], status=400, headers=JSON_HEADERS) == 0.0
    at_limit = {**FINAL_USAGE, "output_tokens": 10**9}
    assert run(prices, stream_events(final=at_limit)) == pytest.approx(
        cost(prices, OPUS, Usage(input=1200, cache_write_5m=200, cache_write_1h=300, cache_read=3000, output=10**9)))
