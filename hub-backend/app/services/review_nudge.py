"""Nudge stakeholders when an acceptance review stalls without a decision.

Tasks marked done still require a review decision; requirement_review_access has no
staleness logic of its own, so delivered work can sit unreviewed indefinitely. This
sweep finds pending review requests older than the stale threshold, skips tasks
already reviewed or archived, and sends one throttled notice per task to its
stakeholders. Notices are advisory only: no state changes, no reassignment.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from .. import automation_models as am
from .. import models
from ..db import SessionLocal

log = logging.getLogger("uvicorn.error")

# A review pending longer than this counts as stalled.
STALE_SECONDS = 24 * 3600
# One notice per task per interval, regardless of how many requests are pending.
NOTICE_INTERVAL_SECONDS = 24 * 3600
SWEEP_SECONDS = 3600

_last_sent: dict[str, float] = {}


def _due(task_id: str, now: float | None = None, *,
         store: dict[str, float] | None = None,
         interval: int = NOTICE_INTERVAL_SECONDS) -> bool:
    bucket = _last_sent if store is None else store
    moment = time.time() if now is None else now
    previous = bucket.get(task_id)
    if previous is not None and moment - previous < interval:
        return False
    bucket[task_id] = moment
    return True


def reset_for_test() -> None:
    _last_sent.clear()


def stalled_message(title: str, hours: float) -> str:
    return ("任务「%s」已交付超过 %d 小时仍未验收，请及时复核确认结果。"
            % (title, max(1, int(hours))))


async def stalled_reviews(session, *, now: datetime | None = None,
                          stale_seconds: int = STALE_SECONDS, limit: int = 50):
    """Return (request, task) pairs awaiting review past the stale threshold."""
    moment = now or datetime.now(timezone.utc)
    threshold = moment - timedelta(seconds=stale_seconds)
    rows = (await session.execute(
        select(am.ApprovalRequest, models.Task)
        .join(models.Task, models.Task.id == am.ApprovalRequest.task_id)
        .where(
            am.ApprovalRequest.action == "review",
            am.ApprovalRequest.status == "pending",
            am.ApprovalRequest.created_at < threshold,
            models.Task.status == "done",
            models.Task.reviewed_at.is_(None),
            models.Task.archived_at.is_(None),
        )
        .order_by(am.ApprovalRequest.created_at)
        .limit(limit))).all()
    # Several requests may target the same task; keep the oldest per task.
    seen: dict[str, tuple] = {}
    for request, task in rows:
        seen.setdefault(str(task.id), (request, task))
    return list(seen.values())


async def nudge_once(*, now: datetime | None = None,
                     stale_seconds: int = STALE_SECONDS,
                     store: dict[str, float] | None = None) -> dict[str, int]:
    """Run one bounded sweep and return counters without raising."""
    from . import notify
    counts = {"stalled": 0, "notified": 0, "throttled": 0, "errors": 0}
    try:
        async with SessionLocal() as session:
            pairs = await stalled_reviews(session, now=now, stale_seconds=stale_seconds)
            for request, task in pairs:
                counts["stalled"] += 1
                moment = now or datetime.now(timezone.utc)
                created = request.created_at
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                hours = (moment - created).total_seconds() / 3600
                if not _due(str(task.id), store=store):
                    counts["throttled"] += 1
                    continue
                try:
                    delivered = await notify.notify_task(
                        session, task, stalled_message(task.title, hours),
                        extra={"kind": "review_nudge", "approvalId": request.id})
                    if delivered:
                        counts["notified"] += 1
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # noqa: BLE001 - one task must not stop the sweep
                    counts["errors"] += 1
                    log.warning("验收催办推送失败 task=%s error=%s",
                                str(task.id)[:8], type(error).__name__)
    except asyncio.CancelledError:
        raise
    except Exception as error:  # noqa: BLE001 - sweep failures must not kill the loop
        counts["errors"] += 1
        log.warning("验收催办巡检异常: %s: %s", type(error).__name__, error)
    return counts


async def tick_loop() -> None:
    """Background loop shared by single- and multi-Hub deployments."""
    while True:
        try:
            result = await nudge_once()
            if result["notified"]:
                log.info("验收催办：停滞 %d，已提醒 %d", result["stalled"], result["notified"])
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            log.warning("验收催办循环异常: %s: %s", type(error).__name__, error)
        await asyncio.sleep(SWEEP_SECONDS)
