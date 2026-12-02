"""Small in-process regression fixtures for the desktop delivery form."""
import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import APIRouter, FastAPI, File, Form, UploadFile
from starlette.requests import ClientDisconnect

from app.api import conversation_upload as uploads


class ConversationUploadLimitsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.spools = []
        app = FastAPI()
        router = APIRouter(route_class=uploads.DeliveryUploadRoute)

        @router.post("/fixture")
        async def receive(files: list[UploadFile] = File(), paths: list[str] = Form()):
            self.calls.append(paths)
            return [file.size for file in files]

        app.include_router(router)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture")
        self.addAsyncCleanup(self.client.aclose)
        self.enterContext(patch.object(uploads, "MAX_BATCH_BYTES", 8))
        self.enterContext(patch.object(uploads, "MAX_DELIVERY_FILES", 2))
        self.enterContext(patch.object(uploads, "get_settings", return_value=SimpleNamespace(attach_max_mb=4 / 2**20)))

        def spool(*args, **kwargs):
            self.spools.append(tempfile.SpooledTemporaryFile(*args, **kwargs))
            return self.spools[-1]

        self.enterContext(patch("starlette.formparsers.SpooledTemporaryFile", side_effect=spool))

    async def upload(self, sizes):
        files = [("files", (f"part-{index}.txt", b"a" * size)) for index, size in enumerate(sizes)]
        paths = [file[0] for _, file in files]
        return await self.client.post("/fixture", files=files, data={"paths": paths})

    async def test_exact_limits_bind_and_close_all_files(self):
        response = await self.upload([4, 4])
        self.assertEqual(response.json(), [4, 4])
        self.assertEqual(self.calls, [["part-0.txt", "part-1.txt"]])
        self.assertTrue(all(file.closed for file in self.spools))

    async def test_rejects_whole_batch_and_closes_files(self):
        for sizes in ([1, 5], [1, 1, 1], [4, 4]):
            with self.subTest(sizes=sizes), patch.object(uploads, "MAX_BATCH_BYTES", 7):
                response = await self.upload(sizes)
                self.assertEqual(response.status_code, 413)
                self.assertFalse(self.calls)
                self.assertTrue(self.spools and all(file.closed for file in self.spools))

    async def test_declared_length_is_rejected_before_any_file_is_opened(self):
        with patch.object(uploads, "FORM_OVERHEAD_BYTES", 8):
            response = await self.upload([1])
        self.assertEqual(response.status_code, 413)
        self.assertFalse(self.spools)
        self.assertFalse(self.calls)

    async def test_task_delivery_router_enforces_limits_before_ingestion(self):
        from app.api import tasks

        app = FastAPI()
        app.include_router(tasks.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
            response = await client.post("/api/v1/tasks/fixture/conversation-delivery",
                                         files=[("files", ("first.txt", b"a")), ("files", ("second.txt", b"12345"))])
        self.assertEqual(response.status_code, 413)
        self.assertTrue(self.spools and all(file.closed for file in self.spools))

    async def test_streamed_form_enforces_wire_and_metadata_limits(self):
        request = self.client.build_request("POST", "/fixture", files={"files": ("file.txt", b"a")},
                                            data={"paths": "file.txt"})
        body = await request.aread()
        for batch_limit in (8, len(body) * 2):
            with self.subTest(batch_limit=batch_limit), patch.object(uploads, "MAX_BATCH_BYTES", batch_limit), \
                    patch.object(uploads, "FORM_OVERHEAD_BYTES", len(body) - 16):
                async def chunks():
                    yield body[:-24]
                    yield body[-24:]

                response = await self.client.post("/fixture", content=chunks(),
                                                  headers={"content-type": request.headers["content-type"]})
                self.assertEqual(response.status_code, 413)
                self.assertFalse(self.calls)
                self.assertTrue(self.spools and all(file.closed for file in self.spools))

    async def test_unfinished_multipart_never_binds_partial_delivery_or_leaves_open_files(self):
        with patch.object(uploads, "MAX_BATCH_BYTES", 1024 * 1024), patch.object(
                uploads, "get_settings", return_value=SimpleNamespace(attach_max_mb=1)):
            request = self.client.build_request("POST", "/fixture", files=[
                ("paths", (None, "report.txt")), ("files", ("report.txt", b"a" * 70000)),
                ("outcome", (None, "incomplete"))])
            body = await request.aread()
            cuts = (body.index(b"aaaaa") + 69000, body.index(b"incomplete") + 3, len(body) - 4)
            for cut in cuts:
                for streamed in (False, True):
                    with self.subTest(cut=cut, streamed=streamed):
                        opened = len(self.spools)
                        async def chunks():
                            for start in range(0, cut, 4093):
                                yield body[start:min(start + 4093, cut)]
                        try:
                            response = await self.client.post("/fixture", content=chunks() if streamed else body[:cut],
                                headers={"content-type": request.headers["content-type"]})
                            self.assertEqual(response.status_code, 400, response.text)
                            self.assertFalse(self.calls, "unfinished delivery metadata must not reach the handler")
                            partial = self.spools[opened:]
                            self.assertTrue(partial and all(file.closed for file in partial))
                            self.assertTrue(any(file._rolled for file in partial), "exercise disk-backed upload cleanup")
                        finally:
                            for file in self.spools[opened:]:
                                file.close()
                            self.calls.clear()

            for complete in (body, body[:-2]):  # The closing marker does not require a trailing CRLF.
                async def complete_chunks():
                    for start in range(0, len(complete), 4093):
                        yield complete[start:start + 4093]
                response = await self.client.post("/fixture", content=complete_chunks(),
                    headers={"content-type": request.headers["content-type"]})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), [70000])
            self.assertEqual(self.calls, [["report.txt"], ["report.txt"]])
            self.assertTrue(all(file.closed for file in self.spools))

    async def test_task_delivery_rejects_unfinished_form_before_authentication_or_ingestion(self):
        from app.api import tasks

        app = FastAPI()
        app.include_router(tasks.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
            request = client.build_request("POST", "/api/v1/tasks/fixture/conversation-delivery",
                files=[("paths", (None, "file.txt")), ("files", ("file.txt", b"a")),
                       ("outcome", (None, "incomplete"))])
            body = await request.aread()
            response = await client.post(request.url, content=body[:body.index(b"incomplete") + 3],
                headers={"content-type": request.headers["content-type"]})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertTrue(self.spools and all(file.closed for file in self.spools))

    async def test_interrupted_upload_preserves_failure_and_closes_rolled_files(self):
        with patch.object(uploads, "MAX_BATCH_BYTES", 1024 * 1024), patch.object(
                uploads, "get_settings", return_value=SimpleNamespace(attach_max_mb=1)):
            request = self.client.build_request("POST", "/fixture", files=[
                ("paths", (None, "report.txt")), ("files", ("report.txt", b"a" * 70000))])
            body = await request.aread()
            for failure in (ClientDisconnect, asyncio.CancelledError):
                with self.subTest(failure=failure.__name__):
                    opened = len(self.spools)
                    async def interrupted():
                        yield body[:body.index(b"aaaaa") + 69000]
                        raise failure()
                    with self.assertRaises(failure):
                        await self.client.post("/fixture", content=interrupted(),
                            headers={"content-type": request.headers["content-type"]})
                    self.assertFalse(self.calls)
                    self.assertTrue(self.spools[opened:] and all(file.closed for file in self.spools[opened:]))
