"""Persistent plugin DAG engine with transactional outbox, human gates, and external-execution
polling.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .. import automation_models as am
from .. import models
from .task_access import publish_owner
from . import (ai_exec, deployments, release_control, task_events,
               workflow_contracts, workflow_control, resource_leases,
               workflow_inputs)
from .workflow_executors import (
    MANUAL_REWORK_MAX_ROUNDS,
    _begin_rework,
    _descendants,
    _execute_ai,
)
from .workflow_schedule import (
    _claim_outbox,
    _requeue_capacity_wait,
    _requeue_claimed_outbox,
    _schedule,
    _schedule_locked,
)
from .workflow_poll import (
    _execute_node,
    _forget_ai_unreachable,
    _forget_output_settle,
    _node_config,
    _poll_node,
    _restore_ai_route,
    _wait_for_output_settle,
    recover_ai_output,
    reconcile_terminal_execution,
)
from .workflow_states import (
    _OUTBOX_BATCH,
    _HUMAN_POLL_RESERVE,
    _MACHINE_POLL_STATES,
    _POLL_STATES,
    _RUN_POLL_BATCH,
    _RunnerCapacityBusy,
    _WORKFLOW_LEASE_SECONDS,
    _WORKFLOW_OWNER,
    _latest_nodes,
    _nodes,
    _version,
)
from .workflow_delivery import (
    _completion_decision,
    _node_timed_out,
    merge_conflict_rework_feedback as _merge_conflict_rework_feedback,
    rework_evidence as _rework_evidence,
)
from .workflow_contracts import stored_rework_policy
from .workflow_runs import (
    _bind_single_project_repo, _event, _ms, _now, execution_preferences, execution_route,
    list_runs, node_api, redispatch_running_gate, retry_failed_gate, retry_failed_quality,
    run_api, run_summary, start, start_from_evidence,
)

log = logging.getLogger("uvicorn.error")

# Compatibility aliases for focused tests and older internal callers.
_all_files = workflow_inputs.all_files
_requirement_manifest = workflow_inputs.requirement_manifest
_plugin_skills = workflow_inputs.plugin_skills
_validate = workflow_inputs.validate


async def _poll_candidates(session: AsyncSession, now: datetime) -> list[tuple[str, datetime | None]]:
    run, lease = am.WorkflowRun, am.ResourceLease
    query = (
        select(run.id, run.last_polled_at)
        .outerjoin(lease, and_(lease.resource_kind == "workflow-run", lease.resource_key == run.id))
        .where(or_(lease.lease_until.is_(None), lease.lease_until <= now, lease.token == ""))
        .order_by(func.coalesce(run.last_polled_at, run.created_at), run.created_at, run.id)
    )
    machine = (await session.execute(
        query.where(run.state.in_(_MACHINE_POLL_STATES)).limit(_RUN_POLL_BATCH),
    )).all()
    # Give both queues service, and let either use the other's unused budget.
    human_limit = max(_HUMAN_POLL_RESERVE, _RUN_POLL_BATCH - len(machine))
    human = (await session.execute(
        query.where(run.state == "waiting_human").limit(human_limit),
    )).all()
    candidates = [*machine[:_RUN_POLL_BATCH - len(human)], *human]
    return [(run_id, last_polled_at) for run_id, last_polled_at in candidates]


async def tick(session: AsyncSession) -> dict:
    async with workflow_control.LOCK:
        now = _now()
        stale = list((await session.execute(select(am.WorkflowOutbox).where(
            am.WorkflowOutbox.status == "processing",
            or_(am.WorkflowOutbox.lease_until.is_(None),
                am.WorkflowOutbox.lease_until < now)
        ))).scalars().all())
        for row in stale:
            row.status, row.lease_owner, row.lease_until = "pending", "", None
            nr = await session.get(am.NodeRun, row.node_run_id) if row.node_run_id else None
            if nr is not None and nr.state == "dispatching":
                nr.state, nr.started_at = "queued", None
        await session.commit()
        outbox_ids = list((await session.execute(select(am.WorkflowOutbox.id).where(
            am.WorkflowOutbox.status == "pending", am.WorkflowOutbox.available_at <= now
        ).order_by(am.WorkflowOutbox.created_at).limit(_OUTBOX_BATCH))).scalars().all())
        processed = contended = capacity_waits = 0
        for outbox_id in outbox_ids:
            outbox = await _claim_outbox(session, outbox_id)
            if outbox is None:
                contended += 1
                continue
            node_run_id, run_id = outbox.node_run_id, outbox.run_id
            lease = None
            try:
                lease = await resource_leases.acquire(
                    session, "workflow-run", run_id, owner=_WORKFLOW_OWNER,
                    ttl_seconds=_WORKFLOW_LEASE_SECONDS,
                    detail={"outboxId": outbox_id, "nodeRunId": node_run_id})
            except resource_leases.LeaseBusy:
                contended += 1
                await _requeue_claimed_outbox(session, outbox_id)
                continue
            try:
                outbox = await session.get(am.WorkflowOutbox, outbox_id)
                if outbox is None:
                    continue
                await _execute_node(session, outbox)
                processed += 1
            except Exception as e:  # noqa: BLE001
                # Roll back an aborted session after flush or commit failure before reading nodes or releasing outbox work.
                # Otherwise error handling can fail again and leave the node stuck dispatching.
                await session.rollback()
                if isinstance(e, _RunnerCapacityBusy):
                    if await _requeue_capacity_wait(
                            session, outbox_id, node_run_id, run_id, e):
                        capacity_waits += 1
                        continue
                outbox = await session.get(am.WorkflowOutbox, outbox_id)
                nr = await session.get(am.NodeRun, node_run_id)
                if nr:
                    # Classify WorkflowConfigurationError explicitly as configuration.
                    # Both rework restrictions and terminal scheduling consume that category.
                    failure_kind = str(getattr(e, "failure_kind", "") or "") if isinstance(
                        e, workflow_contracts.WorkflowContractError) else ""
                    nr.state, nr.error, nr.finished_at = "failed", str(e)[:1200], _now()
                    if failure_kind:
                        nr.output = workflow_contracts.failure_output(failure_kind)
                    _event(session, run_id, "node.failed", node_id=nr.id,
                           detail={"node": nr.node_key, "error": nr.error})
                    run = await session.get(am.WorkflowRun, run_id)
                    if run:
                        cfg = await _node_config(session, run, nr.node_key)
                        await _begin_rework(
                            session, run, nr, stored_rework_policy(cfg, "onFailure"),
                            _rework_evidence(nr))
                if outbox is not None:
                    outbox.status, outbox.error, outbox.attempts = (
                        "done", str(e)[:1000], outbox.attempts + 1)
                await session.commit()
            finally:
                if lease is not None:
                    try:
                        await resource_leases.release(session, lease)
                    except Exception as exc:  # noqa: BLE001
                        await session.rollback()
                        log.warning("release workflow lease failed: %s", type(exc).__name__)
        candidates = await _poll_candidates(session, _now())
        stalled = polled = 0
        for run_id, last_polled_at in candidates:
            lease = None
            try:
                lease = await resource_leases.acquire(
                    session, "workflow-run", run_id, owner=_WORKFLOW_OWNER,
                    ttl_seconds=_WORKFLOW_LEASE_SECONDS,
                    detail={"phase": "poll"})
            except resource_leases.LeaseBusy:
                contended += 1
                continue
            try:
                # Record an attempt before callbacks so a failing poll rotates too.
                # Keep the business timestamp used by workflow views and alerts.
                polled_at = _now()
                if last_polled_at is not None:
                    previous = last_polled_at.replace(tzinfo=last_polled_at.tzinfo or timezone.utc)
                    if polled_at <= previous:
                        polled_at = previous + timedelta(microseconds=1)
                claim = await session.execute(update(am.WorkflowRun).where(
                    am.WorkflowRun.id == run_id,
                    am.WorkflowRun.state.in_(_POLL_STATES),
                    am.WorkflowRun.last_polled_at == last_polled_at,
                ).values(
                    last_polled_at=polled_at, updated_at=am.WorkflowRun.updated_at,
                ).returning(am.WorkflowRun.id).execution_options(synchronize_session=False))
                if claim.scalar_one_or_none() is None:
                    contended += 1
                    await session.rollback()
                    continue
                await session.commit()
                polled_run = await session.get(am.WorkflowRun, run_id, populate_existing=True)
                if polled_run is None or polled_run.state not in _POLL_STATES:
                    continue
                latest = await _latest_nodes(session, polled_run.id)
                for nr in latest.values():
                    if nr.state in ("running", "waiting_human", "waiting_external"):
                        await _poll_node(session, polled_run, nr)
                await session.commit()
                await _schedule(session, polled_run)
                stalled += await _watch_stalled(session, polled_run)
                polled += 1
            except Exception:  # noqa: BLE001
                await session.rollback()
                log.exception("workflow poll failed: run=%s", run_id)
            finally:
                if lease is not None:
                    try:
                        await resource_leases.release(session, lease)
                    except Exception as exc:  # noqa: BLE001
                        await session.rollback()
                        log.warning("release workflow poll lease failed: %s",
                                    type(exc).__name__)
        return {"outbox": processed, "candidates": len(outbox_ids),
                "runs": len(candidates), "polled": polled,
                "contended": contended, "capacityWaiting": capacity_waits,
                "stalled": stalled}


# Use longer stall thresholds for human gates than machine execution.
# Machine stalls include offline executors and unavailable deployment or gate status.
STALL_HUMAN_S = 24 * 3600
STALL_MACHINE_S = 3600
_STALL_REPEAT_S = 12 * 3600      # Throttle repeated stall reminders.


async def _watch_stalled(session: AsyncSession, run: am.WorkflowRun) -> int:
    """Behavior and constraints for this operation."""
    latest = await _latest_nodes(session, run.id)
    now, notified = _now(), 0
    for nr in latest.values():
        if nr.state not in ("waiting_human", "waiting_external", "running"):
            continue
        since = nr.started_at or nr.created_at
        if since is None:
            continue
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        idle = (now - since).total_seconds()
        limit = STALL_HUMAN_S if nr.state == "waiting_human" else STALL_MACHINE_S
        if idle < limit:
            continue
        marks = dict(run.context or {}).get("stallNotified") or {}
        last = float(marks.get(nr.id) or 0)
        if last and (now.timestamp() - last) < _STALL_REPEAT_S:
            continue
        task = await session.get(models.Task, run.task_id)
        if task is None or not task.owner_client_id:
            continue
        hours = int(idle // 3600)
        if nr.state == "waiting_human":
            hint = "在人审专区处理，或在需求里结束这次流程"
        elif nr.node_type in ("deploy", "deploy_chain"):
            hint = "去环境中心看这次发布，或重发/回滚"
        else:
            hint = "看执行机在不在线，或在需求里点「重试这一关」"
        text = "⏳「%s」的「%s」已经等了 %d 小时没动静——%s" % (
            task.title or "需求", nr.node_key, max(1, hours), hint)
        context = dict(run.context or {})
        context["stallNotified"] = {**marks, nr.id: now.timestamp()}
        run.context = context
        task_events.record(session, run.task_id, "plugin.stalled", {
            "runId": run.id, "node": nr.node_key, "nodeType": nr.node_type,
            "state": nr.state, "idleHours": max(1, hours),
        }, actor="SoduWork")
        await session.commit()
        try:
            from ..realtime import hub
            await publish_owner(session, task, {
                "type": "notice", "taskId": task.id, "text": text})
        except Exception as e:  # noqa: BLE001 - Push failure must not affect persisted reminder markers.
            log.warning("推送流程停滞提醒失败：%s", type(e).__name__)
        notified += 1
    return notified


# Registered under this name in main.py; tick_loop reports each round to loop_guard so a
# persistently failing engine shows up degraded on /healthz even though it never raises.
LOOP_NAME = "plugin_workflow"


async def tick_loop() -> None:
    from ..db import SessionLocal
    from . import loop_guard
    # Startup recovery is expiry-based. Another live Hub may own a processing row,
    # so process startup is never authority to steal that lease.
    try:
        async with SessionLocal() as session:
            await reclaim_startup_leases(session)
    except Exception as e:  # noqa: BLE001
        log.warning("插件启动租约恢复失败：%s", e)
    while True:
        try:
            async with SessionLocal() as session:
                await tick(session)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("插件运行引擎异常：%s", e)
            loop_guard.note_failure(LOOP_NAME, f"{type(e).__name__}: {e}")
        else:
            loop_guard.note_success(LOOP_NAME)
        await asyncio.sleep(5)


async def reclaim_startup_leases(session: AsyncSession) -> int:
    now = _now()
    rows = list((await session.execute(select(am.WorkflowOutbox).where(
        am.WorkflowOutbox.status == "processing",
        or_(am.WorkflowOutbox.lease_until.is_(None),
            am.WorkflowOutbox.lease_until <= now),
    ))).scalars().all())
    touched = {row.id for row in rows}
    for row in rows:
        row.status, row.lease_owner, row.lease_until = "pending", "", None
        nr = await session.get(am.NodeRun, row.node_run_id) if row.node_run_id else None
        if nr is not None and nr.state == "dispatching":
            nr.state, nr.started_at = "queued", None
    # Repair legacy expired leases whose outbox is done but node remains dispatching.
    # Reuse the original outbox and return the node to a schedulable state.
    orphaned = list((await session.execute(select(am.NodeRun).where(
        am.NodeRun.state == "dispatching"
    ))).scalars().all())
    for nr in orphaned:
        row = (await session.execute(select(am.WorkflowOutbox).where(
            am.WorkflowOutbox.node_run_id == nr.id
        ).order_by(am.WorkflowOutbox.created_at.desc()).limit(1))).scalar_one_or_none()
        if row is None or row.id in touched or row.status in ("pending", "processing"):
            continue
        row.status, row.lease_owner, row.lease_until, row.error = "pending", "", None, ""
        nr.state, nr.started_at = "queued", None
        rows.append(row)
        touched.add(row.id)
    await session.commit()
    if rows:
        log.info("插件启动恢复 %d 条未完成执行租约", len(rows))
    return len(rows)
