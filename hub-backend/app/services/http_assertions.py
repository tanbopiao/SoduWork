"""Standard-library HTTP business assertions shared by server verification and Runner deployment."""
from __future__ import annotations

import http.client
import io
import re
import time
import urllib.error
import urllib.request

_TIMEOUT = 15
_BODY_LIMIT = 20000
_VARIABLE = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")


class _BodyDeadlineReader(io.RawIOBase):
    def __init__(self, stream, deadline: float):
        self._stream = stream
        self._deadline = deadline
        self._socket = getattr(getattr(stream, "raw", None), "_sock", None)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        if self._socket is not None:
            self._socket.settimeout(remaining)
        chunk = self._stream.read1(len(buffer))
        if time.monotonic() >= self._deadline:
            raise TimeoutError
        buffer[:len(chunk)] = chunk
        return len(chunk)

    def close(self):
        try:
            self._stream.close()
        finally:
            super().close()


def _read_body(response, deadline: float) -> bytes:
    stream = response.fp if isinstance(response, urllib.error.HTTPError) else response
    if isinstance(stream, http.client.HTTPResponse) and stream.fp is not None:
        # Keep bytes already buffered while parsing the headers. Every further
        # socket read, including chunk headers and trailers, shares one budget.
        stream.fp = io.BufferedReader(_BodyDeadlineReader(stream.fp, deadline))
    raw = response.read(_BODY_LIMIT + 1)
    if time.monotonic() >= deadline:
        raise TimeoutError
    return raw


def materialize(spec: dict, variables: dict | None = None) -> dict:
    """Expand the small, non-secret deployment context used by release assertions."""
    values = {str(key): str(value) for key, value in dict(variables or {}).items()}

    def expand(value) -> str:
        text = str(value or "")
        return _VARIABLE.sub(
            lambda match: values.get(match.group(1), match.group(0)), text)

    out = dict(spec or {})
    for key in ("url", "body", "contains", "notContains"):
        if key in out:
            out[key] = expand(out[key])
    if "headers" in out:
        out["headers"] = {
            str(key): expand(value)
            for key, value in dict(out.get("headers") or {}).items()
        }
    return out


def once(spec: dict) -> dict:
    """Execute one assertion directly, bypassing system proxies that may intercept internal
    requests.
    """
    name = str(spec.get("name") or spec.get("url") or "HTTP 断言")[:80]
    url = str(spec.get("url") or "").strip()
    if not url:
        return {"name": name, "ok": False, "detail": "没填地址"}
    want_status = int(spec.get("expectStatus") or 200)
    contains = str(spec.get("contains") or "")
    not_contains = str(spec.get("notContains") or "")
    method = str(spec.get("method") or "GET").upper()
    timeout = min(120, max(1, int(spec.get("timeoutSeconds") or _TIMEOUT)))
    data = str(spec.get("body") or "").encode("utf-8") if spec.get("body") else None
    headers = {str(k): str(v) for k, v in dict(spec.get("headers") or {}).items()}
    if data and not any(k.lower() == "content-type" for k in headers):
        headers["Content-Type"] = "application/json"
    if not any(k.lower() == "user-agent" for k in headers):
        headers["User-Agent"] = "soduwork-runtime/1"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    try:
        request = urllib.request.Request(
            url, data=data, headers=headers, method=method)
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        response = exc
    except Exception as exc:  # noqa: BLE001
        return {"name": name, "ok": False,
                "detail": "打不通（%s）" % type(exc).__name__}
    with response:
        status = response.getcode()
        if status is None:
            return {"name": name, "ok": False, "detail": "未收到 HTTP 状态码"}
        if status != want_status:
            return {"name": name, "ok": False,
                    "detail": "返回 %d，期望 %d" % (status, want_status)}
        if not contains and not not_contains:
            return {"name": name, "ok": True, "detail": "%s → HTTP %d" % (method, status)}
        # HTTPResponse accounts for HEAD, bodyless statuses and chunked framing.
        expected = getattr(response, "length", None)
        try:
            raw = _read_body(response, deadline)
        except Exception as exc:  # noqa: BLE001
            return {"name": name, "ok": False,
                    "detail": "读取响应失败（%s）" % type(exc).__name__}
    body = raw[:_BODY_LIMIT].decode("utf-8", "replace")
    if contains and contains not in body:
        return {"name": name, "ok": False,
                "detail": "响应里没有「%s」" % contains[:40]}
    if not_contains and not_contains in body:
        return {"name": name, "ok": False,
                "detail": "响应里出现了不该有的「%s」" % not_contains[:40]}
    incomplete = len(raw) > _BODY_LIMIT or (expected is not None and len(raw) < expected)
    if not_contains and incomplete:
        return {"name": name, "ok": False,
                "detail": "未读到完整响应，无法验证正文里没有「%s」" % not_contains[:40]}
    facts = []
    if contains:
        facts.append("命中「%s」" % contains[:20])
    if not_contains:
        facts.append("没有「%s」" % not_contains[:20])
    return {"name": name, "ok": True,
            "detail": "%s → HTTP %d%s" % (
                method, status, ("，" + "、".join(facts)) if facts else "")}


def probe(spec: dict, sleep=time.sleep) -> dict:
    """Apply configured retries; without retries, make exactly one attempt."""
    tries = min(10, max(0, int(spec.get("retries") or 0))) + 1
    gap = min(60, max(1, int(spec.get("intervalSeconds") or 5)))
    last = {}
    for index in range(tries):
        last = once(spec)
        if last.get("ok"):
            if index:
                last["detail"] = "%s（等了 %d 秒）" % (
                    last.get("detail") or "", index * gap)
            return last
        if index + 1 < tries:
            sleep(gap)
    if tries > 1:
        last["detail"] = "%s；重试 %d 次都没过" % (
            last.get("detail") or "", tries - 1)
    return last
