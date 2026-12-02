"""Current and legacy Runner snapshots must retain consumption in read-only summaries."""
import time
import unittest
from types import SimpleNamespace

from handoff_test_support import HandoffFixture
from app import db, models
from app.api import usage as usage_api
from app.automation_models import ExecutionSession, RunnerNode
from app.services import execution_sessions, runner_usage_receipts, usage_stats
from sqlalchemy import select


def current_usage():
    return runner_usage_receipts.public_usage({"usageReceipts": [
        {"localOnly": False, "reportable": True, "usage": {
            "input": 120, "output": 30, "cacheRead": 20,
            "costUsd": "0.125", "turns": 2, "steps": 3}},
        {"localOnly": True, "usage": {"input": 99999, "cost": 99}},
    ]})


class UsageSummaryTests(unittest.TestCase):
    def test_current_runner_receipt_retains_tokens_and_cost_without_recounting_cache(self):
        usage = current_usage()
        self.assertEqual(usage["input_tokens"], 140)
        self.assertTrue(usage["input_includes_cache"])
        self.assertEqual(usage_stats.merge_usage({}, usage), {
            "input": 140, "output": 30, "total": 170, "cost": 0.125,
            "turns": 2, "steps": 3})

    def test_legacy_and_mixed_snapshots_keep_the_existing_summary_shape(self):
        legacy = {"input": 10, "output": 5, "total": 15,
                  "cost": 0.000003, "turns": 1, "steps": 2}
        total = usage_stats.merge_usage({}, legacy)
        self.assertEqual(total, legacy)
        self.assertEqual(usage_stats.merge_usage(total, current_usage()), {
            "input": 150, "output": 35, "total": 185, "cost": 0.125003,
            "turns": 3, "steps": 5})

    def test_legacy_string_counters_survive_aggregation_with_a_current_receipt(self):
        legacy = {"input": "10", "output": "5", "total": "15", "turns": "1", "steps": "2"}
        combined = usage_stats.merge_usage(usage_stats.merge_usage({}, current_usage()), legacy)
        self.assertEqual(combined, {"input": 150, "output": 35, "total": 185,
                                    "turns": 3, "steps": 5, "cost": 0.125})
        self.assertEqual(legacy["input"], "10")

    def test_missing_usage_does_not_invent_consumption(self):
        self.assertEqual(usage_stats.merge_usage({}, None), {})
        self.assertEqual(usage_stats.merge_usage({}, {"input": 0, "cost": 0}), {})


class PersistedUsageSummaryTests(HandoffFixture, unittest.IsolatedAsyncioTestCase):
    async def test_ingested_runner_receipt_agrees_with_task_runner_and_cli_summaries(self):
        tid, ref, rid = (self.prefix + suffix for suffix in ("-task", "-ref", "-runner"))
        runner = SimpleNamespace(id=rid, client_id=self.client_id, org_id="",
                                 host="isolated-usage", version="1")
        public = current_usage()
        async with db.SessionLocal() as session:
            session.add_all([
                models.Task(id=tid, title="Usage summary fixture", status="doing",
                            owner_client_id=self.client_id),
                ExecutionSession(task_id=tid, ref=ref, runner_id=rid,
                                 runner_client_id=self.client_id, state="running",
                                 metadata_={"round": 1}),
                RunnerNode(id=rid, client_id=self.client_id, host=runner.host),
                models.TaskEvent(task_id=tid, kind="ai.dispatched", actor="test",
                                 detail={"ref": ref, "runnerId": rid}),
            ])
            await session.commit()
            changed = await execution_sessions.ingest_runner_snapshots(session, runner, [{
                "ref": ref, "taskId": tid, "status": "running", "seq": 1, "cli": "pi",
                "usage": public, "started": time.time() - 10, "items": [],
            }])
            self.assertEqual(len(changed), 1)
            await session.commit()

        self.app.include_router(usage_api.router)
        reply = await self.http.get("/api/v1/tasks/" + tid + "/usage")
        self.assertEqual(reply.status_code, 200, reply.text)
        task = reply.json()
        self.assertEqual(task["sessions"][0]["usage"], public)
        async with db.SessionLocal() as session:
            row = await session.scalar(select(ExecutionSession).where(ExecutionSession.ref == ref))
            self.assertEqual(row.metadata_["usage"], public)
            ledger = await session.scalar(select(models.AIUsageEvent).where(models.AIUsageEvent.task_id == tid))
            self.assertEqual((ledger.total_tokens, ledger.cost_microusd), (170, 125000))
            runners = await usage_stats.runner_usage(session)
            runner = next(item for item in runners if item["runnerId"] == rid)
        expected = {"input": 140, "output": 30, "total": 170,
                    "cost": 0.125, "turns": 2, "steps": 3}
        for summary in (task["usage"], runner["usage"], runner["byCli"]["pi"]["usage"]):
            self.assertEqual(summary, expected)


if __name__ == "__main__":
    unittest.main()
