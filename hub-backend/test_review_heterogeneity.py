"""Acceptance review independence: the executor account must not decide its own acceptance.

The gate is configurable (off | warn | enforce); enforce rejects same-account acceptance
decisions, warn logs, off keeps the legacy behavior.
"""
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from app import models
from app.services import task_acceptance_review


def _settings(mode: str):
    return patch("app.config.get_settings",
                 return_value=SimpleNamespace(review_heterogeneity_mode=mode))


class ReviewHeterogeneityTests(unittest.TestCase):
    def setUp(self):
        self.task = models.Task(id="t1", title="写作文", assignee_user_id="executor")
        self.executor = models.User(id="executor", username="executor", display_name="执行者")
        self.reviewer = models.User(id="reviewer", username="reviewer", display_name="复核者")

    def test_off_allows_same_account(self):
        with _settings("off"):
            task_acceptance_review.heterogeneity_gate(self.task, self.executor)

    def test_warn_allows_but_logs_same_account(self):
        with _settings("warn"), self.assertLogs("uvicorn.error", level="WARNING") as captured:
            task_acceptance_review.heterogeneity_gate(self.task, self.executor)
        self.assertTrue(any("t1" in line for line in captured.output))

    def test_enforce_rejects_same_account(self):
        with _settings("enforce"):
            with self.assertRaises(HTTPException) as caught:
                task_acceptance_review.heterogeneity_gate(self.task, self.executor)
        self.assertEqual(caught.exception.status_code, 409)

    def test_enforce_allows_different_account(self):
        with _settings("enforce"):
            task_acceptance_review.heterogeneity_gate(self.task, self.reviewer)

    def test_unassigned_task_allows_any_account(self):
        task = models.Task(id="t2", title="写作文", assignee_user_id=None)
        with _settings("enforce"):
            task_acceptance_review.heterogeneity_gate(task, self.executor)


if __name__ == "__main__":
    unittest.main()
