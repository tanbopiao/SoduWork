# -*- coding: utf-8 -*-
"""Real HTTP-service regression tests for Runner post-deployment business assertions."""
import io
import json
import os
import shutil
import tempfile
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

ROOT = tempfile.mkdtemp(prefix="soduwork-runner-http-")
os.environ["SODUWORK_DATA_ROOT"] = ROOT

from app.services import runner_deploy  # noqa: E402

ok = fail = 0
flaky = {"left": 1}


def chk(name, condition, extra=""):
    global ok, fail
    if condition:
        ok += 1
        print("  PASS  " + name)
    else:
        fail += 1
        print("  FAIL  " + name + ("  << " + str(extra)[:200] if extra else ""))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def send(self, code, body):
        raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/flaky" and flaky["left"]:
            flaky["left"] -= 1
            self.send(503, '{"state":"starting"}')
        elif self.path == "/flaky":
            self.send(200, '{"state":"ready","version":"v2"}')
        elif self.path == "/version":
            self.send(200, '{"state":"ready","version":"v2"}')
        elif self.path in {"/large", "/large-error"}:
            self.send(500 if self.path == "/large-error" else 200, "ready" + "x" * 20000 + "forbidden")
        elif self.path in {"/short", "/short-error"}:
            self.send_response(500 if self.path == "/short-error" else 200)
            self.send_header("Content-Length", "177")
            self.end_headers()
            self.wfile.write(b"ready")
        elif self.path == "/broken-chunks":
            self.send_response(500)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"5\r\nready\r\n")
        elif self.path == "/exact-limit":
            self.send(200, "x" * 20000)
        elif self.path == "/error":
            self.send(500, '{"error":"known-safe-error"}')
        elif self.path == "/chunks":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"2;test=yes\r\nok\r\n2\r\nay\r\n0\r\nX-Test: done\r\n\r\n")
        elif self.path in {"/slow-chunk-header", "/slow-chunk-end", "/slow-chunk-trailer"}:
            self.send_response(500 if self.path == "/slow-chunk-trailer" else 200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            before, slow, after, delay = {
                "/slow-chunk-header": (b"", b"4;ok\r\n", b"okay\r\n0\r\n\r\n", 0.3),
                "/slow-chunk-end": (b"4\r\nokay", b"\r\n", b"0\r\n\r\n", 0.8),
                "/slow-chunk-trailer": (b"4\r\nokay\r\n0\r\n", b"X:a\r\n\r\n", b"", 0.3),
            }[self.path]
            try:
                self.wfile.write(before)
                self.wfile.flush()
                for byte in slow:
                    time.sleep(delay)
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                self.wfile.write(after)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
        elif self.path in {"/slow", "/slow-error", "/slow-chunks"}:
            self.send_response(500 if self.path == "/slow-error" else 200)
            chunked = self.path == "/slow-chunks"
            self.send_header("Transfer-Encoding" if chunked else "Content-Length",
                             "chunked" if chunked else "4")
            self.end_headers()
            try:
                for byte in b"okay":
                    time.sleep(0.4)
                    self.wfile.write(b"1\r\n" + bytes([byte]) + b"\r\n" if chunked else bytes([byte]))
                    self.wfile.flush()
                if chunked:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
        else:
            self.send(404, "{}")

    def do_POST(self):
        size = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(size).decode("utf-8") if size else ""
        if self.headers.get("Authorization") != "Bearer runner-secret":
            self.send(401, '{"error":"unauthorized"}')
            return
        self.send(200, json.dumps({"received": json.loads(body)}, ensure_ascii=False))


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % server.server_port
run_id = "runner-http-smoke"
runner_deploy._save({"id": run_id, "state": "running"})

try:
    passed, detail = runner_deploy._check({
        "type": "http", "name": "认证业务检查", "url": base + "/echo",
        "method": "POST", "headers": {"Authorization": "Bearer runner-secret"},
        "body": '{"id":7}', "contains": '"id": 7', "notContains": "traceback",
        "expectStatus": 200,
    }, ROOT, dict(os.environ), run_id)
    chk("Runner 真正执行 POST、请求头、请求体与内容断言",
        passed and "POST" in detail and "命中" in detail, detail)

    passed, detail = runner_deploy._check({
        "type": "http", "name": "错误正文可判定", "url": base + "/error",
        "expectStatus": 500, "contains": "known-safe-error",
    }, ROOT, dict(os.environ), run_id)
    chk("4xx/5xx 响应正文也参与断言", passed and "命中" in detail, detail)

    passed, detail = runner_deploy._check({
        "type": "http", "name": "固定发布版本", "url": base + "/version",
        "expectStatus": 200, "contains": "${DEPLOY_COMMIT_SHORT}",
    }, ROOT, dict(os.environ), run_id, {
        "DEPLOY_COMMIT": "v2-full-commit", "DEPLOY_COMMIT_SHORT": "v2"})
    chk("Runner 用本次提交展开版本断言",
        passed and "v2" in detail and "DEPLOY_COMMIT" not in detail, detail)

    passed, detail = runner_deploy._check({
        "type": "http", "name": "等待服务就绪", "url": base + "/flaky",
        "expectStatus": 200, "contains": '"version":"v2"',
        "retries": 2, "intervalSeconds": 1,
    }, ROOT, dict(os.environ), run_id)
    chk("Runner 按配置重试并留下等待时长", passed and "等了 1 秒" in detail, detail)

    passed, detail = runner_deploy._check({
        "type": "http", "name": "禁止旧版本", "url": base + "/flaky",
        "expectStatus": 200, "notContains": "v2",
    }, ROOT, dict(os.environ), run_id)
    chk("notContains 失败不会假绿", not passed and "不该有" in detail, detail)

    for path, status in (("/large", 200), ("/large-error", 500)):
        passed, detail = runner_deploy._check({
            "type": "http", "name": "完整正文否定断言", "url": base + path,
            "expectStatus": status, "notContains": "forbidden",
        }, ROOT, dict(os.environ), run_id)
        chk("截断的 %d 响应不能证明 forbidden 不存在" % status,
            not passed and "完整" in detail, detail)

    passed, detail = runner_deploy._check({
        "type": "http", "name": "边界完整正文", "url": base + "/exact-limit",
        "notContains": "forbidden",
    }, ROOT, dict(os.environ), run_id)
    chk("恰好达到正文上限的完整响应仍可断言", passed, detail)

    for extra in ({}, {"contains": "ready"}):
        passed, detail = runner_deploy._check({
            "type": "http", "name": "大型响应可观察事实", "url": base + "/large",
            **extra,
        }, ROOT, dict(os.environ), run_id)
        chk("大响应的状态或已读命中断言继续可用", passed, detail)

    for path, status in (("/short", 200), ("/short-error", 500)):
        passed, detail = runner_deploy._check({
            "type": "http", "url": base + path, "expectStatus": status,
            "notContains": "forbidden",
        }, ROOT, dict(os.environ), run_id)
        chk("提前断开的 %d 响应不能证明正文完整" % status, not passed and "完整" in detail, detail)

    passed, detail = runner_deploy._check({
        "type": "http", "url": base + "/broken-chunks", "expectStatus": 500,
    }, ROOT, dict(os.environ), run_id)
    chk("只检查状态码时不依赖正文读取", passed, detail)

    passed, detail = runner_deploy._check({
        "type": "http", "url": base + "/chunks",
        "contains": "okay", "notContains": "forbidden", "timeoutSeconds": 1,
    }, ROOT, dict(os.environ), run_id)
    chk("预算内的 chunk 扩展和 trailer 不影响完整正文断言", passed, detail)

    # Pre-fill the real response buffer before once() takes ownership, so wrapping
    # the stream cannot discard bytes received together with the response headers.
    fixture_opener = runner_deploy.http_assertions.urllib.request.build_opener(
        runner_deploy.http_assertions.urllib.request.ProxyHandler({}))
    for path, status, text in (("/version", 200, '{"state":"ready","version":"v2"}'),
                               ("/error", 500, '{"error":"known-safe-error"}')):
        try:
            reply = fixture_opener.open(base + path, timeout=1)
        except urllib.error.HTTPError as exc:
            reply = exc
        stream = reply.fp if isinstance(reply, urllib.error.HTTPError) else reply
        original_buffer = stream.fp
        buffered = original_buffer.peek(1)
        opener = Mock(open=Mock(side_effect=reply) if status == 500 else Mock(return_value=reply))
        with patch.object(runner_deploy.http_assertions.urllib.request, "build_opener", return_value=opener):
            result = runner_deploy.http_assertions.once({
                "url": base + path, "expectStatus": status, "contains": text, "timeoutSeconds": 1,
            })
        chk("保留已缓存的 %d 正文字节并关闭原始流" % status,
            buffered and result["ok"] and original_buffer.closed and stream.isclosed(), result)

    for path, status in (("/slow", 200), ("/slow-error", 500), ("/slow-chunks", 200),
                         ("/slow-chunk-header", 200), ("/slow-chunk-end", 200),
                         ("/slow-chunk-trailer", 500)):
        started = time.monotonic()
        passed, detail = runner_deploy._check({
            "type": "http", "url": base + path, "expectStatus": status,
            "contains": "okay", "timeoutSeconds": 1,
        }, ROOT, dict(os.environ), run_id)
        elapsed = time.monotonic() - started
        chk("持续到达的 %d 正文不能延长读取预算 %s" % (status, path),
            not passed and "TimeoutError" in detail and elapsed < 1.5, (elapsed, detail))

    passed, detail = runner_deploy._check({
        "type": "http", "url": base + "/slow", "expectStatus": 200,
        "notContains": "forbidden", "timeoutSeconds": 1,
    }, ROOT, dict(os.environ), run_id)
    chk("读取预算耗尽不能证明正文没有词语",
        not passed and "TimeoutError" in detail, detail)

    try:
        fixture_opener.open(base + "/slow-error", timeout=1)
    except urllib.error.HTTPError as exc:
        timeout_reply = exc
    timeout_stream = timeout_reply.fp
    timeout_buffer = timeout_stream.fp
    with patch.object(runner_deploy.http_assertions.urllib.request, "build_opener",
                      return_value=Mock(open=Mock(side_effect=timeout_reply))):
        result = runner_deploy.http_assertions.once({
            "url": base + "/slow-error", "expectStatus": 500, "contains": "okay", "timeoutSeconds": 1,
        })
    chk("正文超时后关闭 HTTPError 包装的原始流",
        not result["ok"] and "TimeoutError" in result["detail"]
        and timeout_buffer.closed and timeout_stream.isclosed(), result)

    for raw, assertion in ((b"", {"notContains": "forbidden"}),
                           (b"x" * 20001, {"contains": "x"})):
        clock = Mock(return_value=0.0)

        class DeadlineBody(io.BytesIO):
            def read(self, *args):
                clock.return_value = 1.0
                return super().read(*args)

        deadline_body = DeadlineBody(raw)
        deadline_reply = urllib.error.HTTPError(base + "/error", 500, "Fixture", {}, deadline_body)
        with patch.object(runner_deploy.http_assertions.time, "monotonic", clock), \
                patch.object(runner_deploy.http_assertions.urllib.request, "build_opener",
                             return_value=Mock(open=Mock(side_effect=deadline_reply))):
            result = runner_deploy.http_assertions.once({
                "url": base + "/error", "expectStatus": 500, "timeoutSeconds": 1, **assertion,
            })
        chk("最后一次读取达到截止时间仍失败（%d 字节）" % len(raw),
            not result["ok"] and "TimeoutError" in result["detail"] and deadline_body.closed, result)

    class BrokenBody(io.BytesIO):
        def read(self, *_args):
            raise OSError("incomplete fixture response")

    broken_body = BrokenBody(b"unavailable")
    broken_reply = urllib.error.HTTPError(base + "/error", 500, "Fixture", {}, broken_body)
    with patch.object(runner_deploy.http_assertions.urllib.request, "build_opener",
                      return_value=Mock(open=Mock(side_effect=broken_reply))):
        passed, detail = runner_deploy._check({
            "type": "http", "name": "正文读取失败", "url": base + "/error",
            "expectStatus": 500, "notContains": "forbidden",
        }, ROOT, dict(os.environ), run_id)
    chk("错误正文读取失败不证明词语不存在，并关闭响应",
        not passed and "读取响应失败" in detail and broken_body.closed, detail)

    log = runner_deploy.status(run_id).get("log") or ""
    chk("日志只记检查事实，不泄露认证头和请求体",
        "runner-secret" not in log and '"id":7' not in log, log)

    secret_run = "runner-secret-proof"
    runner_deploy._save({"id": secret_run, "state": "running"})
    runner_deploy._REDACT[secret_run] = ["ultra-secret-value"]
    old_probe = runner_deploy.http_assertions.probe
    try:
        runner_deploy.http_assertions.probe = lambda _item: {
            "ok": False, "detail": "响应意外包含 ultra-secret-value",
        }
        passed, detail = runner_deploy._check({
            "type": "http", "name": "敏感响应", "url": base + "/version",
        }, ROOT, dict(os.environ), secret_run)
        chk("结构化检查证据与日志使用同一脱敏规则",
            not passed and "ultra-secret-value" not in detail and "***" in detail, detail)
    finally:
        runner_deploy.http_assertions.probe = old_probe
        runner_deploy._REDACT.pop(secret_run, None)

    snapshots, advances = runner_deploy.snapshots({}, 20)
    first_revs = dict(advances)
    runner_deploy._save({"id": secret_run, "state": "running", "stage": "check"})
    changed, changed_advances = runner_deploy.snapshots(first_revs, 20)
    chk("Runner 发布快照按保存水位增量上报，不在 0.5 秒通道重复发送",
        any(item.get("id") == secret_run and item.get("stage") == "check" for item in changed)
        and dict(changed_advances).get(secret_run, 0) > first_revs.get(secret_run, 0),
        (changed, changed_advances))

    old_prepare, old_run, old_check = runner_deploy._prepare, runner_deploy._run, runner_deploy._check
    try:
        runner_deploy._prepare = lambda *_args: ROOT
        runner_deploy._run = lambda _argv, _cwd, _env, _timeout, _rid, _label: (0, "ok")
        runner_deploy._check = lambda *_args, **_kwargs: (False, "HTTP 503，服务未就绪")
        failed_run = "runner-proof-smoke"
        runner_deploy._save({"id": failed_run, "state": "queued"})
        runner_deploy._worker({
            "runId": failed_run, "repoId": "repo", "environmentKey": "production",
            "argv": ["deploy"], "checks": [{"type": "http", "name": "首页可访问"}],
            "rollback": {"mode": "automatic", "argv": ["rollback"]},
            "secrets": [], "git": {},
        }, ROOT, [])
        proof = runner_deploy.status(failed_run)
        result = proof.get("result") or {}
        chk("失败的上线检查在自动回滚后仍保留，不被回滚结果覆盖",
            proof.get("state") == "rolled_back"
            and (result.get("checks") or [{}])[0].get("detail") == "HTTP 503，服务未就绪"
            and (result.get("checks") or [{}])[0].get("ok") is False
            and dict(result.get("rollback") or {}).get("ok") is True,
            proof)
    finally:
        runner_deploy._prepare, runner_deploy._run, runner_deploy._check = (
            old_prepare, old_run, old_check)
finally:
    server.shutdown()
    server.server_close()
    shutil.rmtree(ROOT, ignore_errors=True)

print("\nrunner HTTP assertions: %d passed, %d failed" % (ok, fail))
raise SystemExit(1 if fail else 0)
