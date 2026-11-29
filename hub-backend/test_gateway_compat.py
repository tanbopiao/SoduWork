"""Gateway compatibility adaptations for divergent OpenAI-compatible endpoints.

Covers the three reproducible Spark gaps from community issue #348: array-form text
content rejected with 400 10003, oversized max_tokens failing mid-stream, and streams
without a terminal finish_reason. All adaptations are domain-gated to xf-yun.com.
"""
import json
import unittest

from app.api import ai_proxy
from app.services import gateway_compat
from model_test_support import FakeResponse

SPARK_CONF = {"base": "https://spark-api-open.xf-yun.com/v1", "kind": "openai-compat"}
OTHER_CONF = {"base": "https://api.example.com/v1", "kind": "openai-compat"}


def _event(obj) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


class RequestNormalizationTests(unittest.TestCase):
    def test_non_spark_payload_passes_through(self):
        payload = {"messages": [{"role": "user", "content": [{"type": "text", "text": "你好"}]}],
                   "max_tokens": 65536}
        self.assertEqual(gateway_compat.normalize_request(OTHER_CONF, payload, "messages"),
                         payload)

    def test_text_only_array_content_collapses_to_string(self):
        payload = {"messages": [
            {"role": "system", "content": [{"type": "text", "text": "规则"}, {"type": "text", "text": "A"}]},
            {"role": "user", "content": [{"type": "text", "text": "你好"}]},
        ]}
        result = gateway_compat.normalize_request(SPARK_CONF, payload, "messages")
        self.assertEqual(result["messages"][0]["content"], "规则A")
        self.assertEqual(result["messages"][1]["content"], "你好")

    def test_non_text_parts_are_untouched(self):
        image_part = {"type": "image_url", "image_url": {"url": "data:image/png;base64,xxx"}}
        payload = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "这是什么"}, image_part]}]}
        result = gateway_compat.normalize_request(SPARK_CONF, payload, "messages")
        self.assertEqual(result["messages"][0]["content"], payload["messages"][0]["content"])

    def test_max_tokens_clamped_to_spark_cap(self):
        payload = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 65536}
        result = gateway_compat.normalize_request(SPARK_CONF, payload, "messages")
        self.assertEqual(result["max_tokens"], gateway_compat.SPARK_MAX_TOKENS)
        within = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 1024}
        self.assertEqual(gateway_compat.normalize_request(SPARK_CONF, within, "messages"),
                         within)

    def test_original_payload_not_mutated(self):
        payload = {"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]}
        gateway_compat.normalize_request(SPARK_CONF, payload, "messages")
        self.assertIsInstance(payload["messages"][0]["content"], list)


class StreamNormalizationTests(unittest.TestCase):
    def test_usage_bearing_event_without_finish_reason_is_stamped(self):
        event = _event({"choices": [{"delta": {}, "finish_reason": None}],
                        "usage": {"total_tokens": 12}})
        stamped = gateway_compat._stamp_event(event)
        obj = json.loads(stamped.split(b"data: ", 1)[1])
        self.assertEqual(obj["choices"][0]["finish_reason"], "stop")

    def test_terminal_marker_and_done_are_untouched(self):
        done = _event({"choices": [{"delta": {}, "finish_reason": "stop"}],
                       "usage": {"total_tokens": 12}})
        self.assertEqual(gateway_compat._stamp_event(done), done)
        self.assertEqual(gateway_compat._stamp_event(b"data: [DONE]\n\n"), b"data: [DONE]\n\n")
        self.assertEqual(gateway_compat._stamp_event(b"data: not-json\n\n"), b"data: not-json\n\n")

    def test_partial_events_are_held_until_complete(self):
        first = _event({"choices": [{"delta": {"content": "你"}}]})
        second = _event({"choices": [{"delta": {}, "finish_reason": None}],
                         "usage": {"total_tokens": 3}})
        stream = first + second
        # Split mid-event: nothing incomplete may reach the client.
        out = b""
        buffer = b""
        for piece in (stream[:20], stream[20:70], stream[70:]):
            events, buffer = gateway_compat.normalize_stream_chunk(buffer, piece)
            out += events
        out += gateway_compat.flush_stream_tail(buffer)
        self.assertEqual(out, first + gateway_compat._stamp_event(second))

    def test_tail_without_terminator_is_flushed(self):
        tail = b"data: " + json.dumps({"choices": [{"delta": {}}], "usage": {"total_tokens": 1}}).encode()
        events, buffer = gateway_compat.normalize_stream_chunk(b"", tail)
        self.assertEqual(events, b"")
        self.assertEqual(gateway_compat.flush_stream_tail(buffer),
                         gateway_compat._stamp_event(tail + b"\n\n").replace(b"\n\n", b""))


class StreamProxyIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def _drain(self, chunks, *, sse_compat):
        resp = FakeResponse(b"".join(chunks))
        outcome = {}
        body = b"".join([c async for c in ai_proxy._stream_upstream_response(
            resp, outcome, sse_compat=sse_compat)])
        return body, outcome

    async def test_spark_stream_is_stamped_and_complete(self):
        first = _event({"choices": [{"delta": {"content": "答案"}}]})
        second = _event({"choices": [{"delta": {}, "finish_reason": None}],
                         "usage": {"total_tokens": 9}})
        chunks = [first[:15], first[15:] + second[:30], second[30:]]
        body, _ = await self._drain(chunks, sse_compat=True)
        frames = [json.loads(line[6:]) for line in body.split(b"\n") if line.startswith(b"data: ")]
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[1]["choices"][0]["finish_reason"], "stop")

    async def test_non_spark_stream_forwards_unchanged(self):
        first = _event({"choices": [{"delta": {"content": "答案"}}]})
        second = _event({"choices": [{"delta": {}, "finish_reason": None}],
                         "usage": {"total_tokens": 9}})
        body, _ = await self._drain([first, second], sse_compat=False)
        self.assertEqual(body, first + second)


if __name__ == "__main__":
    unittest.main()
