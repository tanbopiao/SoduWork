"""Run-level quality reports persist against the frozen standard without embedding a rubric.

The wire schema (soduwork.run-quality/1) is validated here; the scoring rubric stays with
the deployment's scorer, so these tests only pin the hook contract.
"""
import unittest
import uuid

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import automation_models as am, models
from app.services import run_quality, task_evolution
from test_unified_requirements import _schema_template


class RunQualityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite://")
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda sync: am.Base.metadata.create_all(sync))
            await conn.run_sync(lambda sync: models.Base.metadata.create_all(sync))
        self.addAsyncCleanup(self.engine.dispose)
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)()
        self.addAsyncCleanup(self.session.close)
        self.task = models.Task(id="quality-task", title="写作文", status="done",
                                acceptance_criteria=["包含主题", "字数达标"])
        self.session.add(self.task)
        await self.session.commit()

    def body(self, **extra):
        value = {"criteria": [{"label": "包含主题", "score": 90},
                              {"label": "字数达标", "score": 80, "note": "统计正文汉字"}],
                 "summary": "自动评分"}
        value.update(extra)
        return value

    async def test_submit_persists_report_and_computes_overall(self):
        result = await run_quality.submit(self.session, self.task, self.body(),
                                          scorer_id="scorer-a", scorer_name="内核评分器")
        self.assertEqual(result["aggregate"]["count"], 1)
        self.assertEqual(result["aggregate"]["latestOverall"], 85)
        report = result["reports"][0]
        self.assertEqual(report["schemaVersion"], "soduwork.run-quality/1")
        self.assertEqual(report["scorerId"], "scorer-a")
        self.assertEqual(report["criteria"][1]["note"], "统计正文汉字")

    async def test_resubmit_updates_same_scorer_projection_with_revision(self):
        await run_quality.submit(self.session, self.task, self.body(),
                                 scorer_id="scorer-a", scorer_name="内核评分器")
        result = await run_quality.submit(self.session, self.task, self.body(
            criteria=[{"label": "包含主题", "score": 70}, {"label": "字数达标", "score": 60}]),
            scorer_id="scorer-a", scorer_name="内核评分器")
        self.assertEqual(result["aggregate"]["count"], 1)
        self.assertEqual(result["aggregate"]["latestOverall"], 65)
        self.assertEqual(result["reports"][0]["revision"], 2)

    async def test_report_must_cover_the_frozen_acceptance_standard(self):
        with self.assertRaises(ValueError) as caught:
            await run_quality.submit(self.session, self.task, self.body(
                criteria=[{"label": "包含主题", "score": 90}]),
                scorer_id="scorer-a", scorer_name="内核评分器")
        self.assertIn("字数达标", str(caught.exception))

    async def test_score_bounds_and_duplicates_are_rejected(self):
        for criteria in ([{"label": "包含主题", "score": 101}, {"label": "字数达标", "score": 50}],
                         [{"label": "包含主题", "score": 50}, {"label": "包含主题", "score": 50}],
                         [{"label": "包含主题", "score": "high"}, {"label": "字数达标", "score": 50}]):
            with self.assertRaises(ValueError):
                await run_quality.submit(self.session, self.task, self.body(criteria=criteria),
                                         scorer_id="scorer-a", scorer_name="内核评分器")

    async def test_only_completed_tasks_can_be_scored(self):
        self.task.status = "in_progress"
        with self.assertRaises(ValueError):
            await run_quality.submit(self.session, self.task, self.body(),
                                     scorer_id="scorer-a", scorer_name="内核评分器")

    async def test_view_aggregates_multiple_scorers_for_regression_tracking(self):
        await run_quality.submit(self.session, self.task, self.body(),
                                 scorer_id="scorer-a", scorer_name="评分器甲")
        await run_quality.submit(self.session, self.task, self.body(
            criteria=[{"label": "包含主题", "score": 60}, {"label": "字数达标", "score": 40}]),
            scorer_id="scorer-b", scorer_name="评分器乙")
        result = await run_quality.view(self.session, self.task)
        self.assertEqual(result["aggregate"]["count"], 2)
        self.assertEqual(result["aggregate"]["meanOverall"], 68)
        self.assertEqual({row["scorerId"] for row in result["reports"]}, {"scorer-b", "scorer-a"})

    async def test_evaluation_view_stays_untangled_from_quality_reports(self):
        await run_quality.submit(self.session, self.task, self.body(),
                                 scorer_id="scorer-a", scorer_name="内核评分器")
        state = await task_evolution.view(self.session, self.task)
        self.assertEqual(state["state"], "awaiting_evaluation")
        self.assertIsNone(state["evaluation"])


if __name__ == "__main__":
    unittest.main()
