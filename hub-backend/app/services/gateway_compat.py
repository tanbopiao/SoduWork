"""Adapt OpenAI-compatible gateways whose real-world behavior diverges from spec.

Community issue #348 documented three reproducible Spark (xf-yun.com) gaps: array-form
text content rejected with 400 10003, oversized max_tokens failing mid-stream with 10004,
and streams that never carry a terminal finish_reason so strict clients reconnect forever.
Each adaptation is domain-gated to the affected gateway; spec-conformant endpoints keep
the pass-through behavior unchanged.
"""
from __future__ import annotations

import json

# Spark's OpenAI-compatible endpoint lives under this domain.
SPARK_DOMAIN = "xf-yun.com"
# Spark rejects max_tokens above this cap; the failure surfaces mid-stream as 10004.
SPARK_MAX_TOKENS = 32768


def is_spark(conf: dict) -> bool:
    return SPARK_DOMAIN in str((conf or {}).get("base") or "")


def normalize_request(conf: dict, payload: dict, field: str) -> dict:
    """Return a gateway-acceptable payload; non-Spark endpoints pass through unchanged.

    Only message content is rewritten, never tool schemas or metadata. Array-form
    content made of plain text parts collapses to a string; non-text parts (images,
    audio) are untouched so the vision path is unaffected.
    """
    if not is_spark(conf):
        return payload
    payload = dict(payload)
    messages = payload.get(field)
    if field == "messages" and isinstance(messages, list):
        collapsed = []
        changed = False
        for message in messages:
            content = message.get("content") if isinstance(message, dict) else None
            if (isinstance(content, list) and content and
                    all(isinstance(part, dict) and part.get("type") == "text"
                        and isinstance(part.get("text"), str) for part in content)):
                collapsed.append({**message,
                                  "content": "".join(part["text"] for part in content)})
                changed = True
            else:
                collapsed.append(message)
        if changed:
            payload["messages"] = collapsed
    max_tokens = payload.get("max_tokens")
    if isinstance(max_tokens, int) and max_tokens > SPARK_MAX_TOKENS:
        payload["max_tokens"] = SPARK_MAX_TOKENS
    return payload


def _stamp_event(event: bytes) -> bytes:
    """Stamp finish_reason "stop" on usage-bearing data lines lacking a terminal marker."""
    lines = event.split(b"\n")
    out, changed = [], False
    for line in lines:
        candidate = None
        if line.startswith(b"data:"):
            payload = line[5:].strip()
            if payload and payload != b"[DONE]":
                try:
                    obj = json.loads(payload)
                except ValueError:
                    obj = None
                if (isinstance(obj, dict) and obj.get("usage")
                        and isinstance(obj.get("choices"), list) and obj["choices"]
                        and all(isinstance(c, dict) and not c.get("finish_reason")
                                for c in obj["choices"])):
                    candidate = {**obj, "choices": [{**c, "finish_reason": "stop"}
                                                    for c in obj["choices"]]}
        if candidate is not None:
            out.append(b"data: " + json.dumps(candidate, ensure_ascii=False).encode("utf-8"))
            changed = True
        else:
            out.append(line)
    return b"\n".join(out) if changed else event


def _event_end(buffer: bytes) -> int:
    """Return the byte length of the complete events prefix of buffer, or 0."""
    lf = buffer.rfind(b"\n\n")
    crlf = buffer.rfind(b"\r\n\r\n")
    if crlf >= 0 and crlf + 4 > lf + 2:
        return crlf + 4
    return lf + 2 if lf >= 0 else 0


def normalize_stream_chunk(buffer: bytes, chunk: bytes) -> tuple[bytes, bytes]:
    """Buffer partial SSE events; return (events_to_emit, remaining_buffer).

    Complete events are stamped before emission; a partial tail is held until its
    terminator arrives or the stream ends, so clients never see a truncated event.
    """
    buffer += chunk
    end = _event_end(buffer)
    if not end:
        return b"", buffer
    events, buffer = buffer[:end], buffer[end:]
    return _stamp_event(events), buffer


def flush_stream_tail(buffer: bytes) -> bytes:
    """Emit any held partial event at stream end, stamped like complete events."""
    return _stamp_event(buffer) if buffer else b""
