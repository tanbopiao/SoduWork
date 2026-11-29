"""DAG scheduling core and transactional-outbox claiming.

Moved verbatim out of workflow_engine (move-only discipline) so the engine
facade stays small; workflow_engine re-exports these names, so existing
internal callers keep working unchanged.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .. import automation_models as am
from .. import models
from .task_access import publish_owner
from . import task_events, workflow_contracts
from .workflow_runs import RETRYABLE_GATE_TYPES, _event, _now
from .workflow_states import (
    _ACTIVE,
    _DONE,
    _RETRYABLE,
    _RunnerCapacityBusy,
    _WORKFLOW_LEASE_SECONDS,
    _WORKFLOW_OWNER,
    _capacity_retry_delay,
    _latest_nodes,
    _nodes,
    _schedule_lock,
    _version,
    _when_matches,
)

log = logging.getLogger("uvicorn.error")


async def _schedule(session: AsyncSession, run: am.WorkflowRun) -> None:
    """Advance one DAG exactly once even when API startup and the ticker overlap.

    Callers persist their preceding state before entering here.  The weak in-process lock makes
    SQLite/dev deterministic; ``FOR UPDATE`` serializes different API workers; and the database
    uniqueness constraint on ``NodeRun.idempotency_key`` is the final corruption barrier.
    """
    async with _schedule_lock(run.id):
        try:
            await _schedule_locked(session, run.id)
        except Exception:
            await session.rollback()
            raise


async def _schedule_locked(session: AsyncSession, run_id: str) -> None:
    run = (await session.execute(
        select(am.WorkflowRun).where(am.WorkflowRun.id == run_id).with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if run is None:
        await session.rollback()
        return
    if run.state not in ("running", "queued"):
        await session.commit()
        return
    version = await _version(session, run)
    nodes, latest = _nodes(version), await _latest_nodes(session, run.id)
    context = dict(run.context or {})
    rework_budget = dict(context.get("reworkAttemptBudget") or {})
    context_changed = False
    changed = True
    while changed:
        changed = False
        for node in nodes:
            key = node["key"]
            current = latest.get(key)
            if current and current.state in _DONE | _ACTIVE:
                continue
            max_attempts = int(dict(node.get("retry") or {}).get("maxAttempts") or 1)
            if current and current.state == "failed" and workflow_contracts.terminal_failure(
                    current.output):
                continue
            if current and current.state in _RETRYABLE and current.attempt >= max_attempts:
                # Automatic failure retries remain bounded by maxAttempts.
                # An explicitly authorized rework receives its own one-time allowance independent of earlier infrastructure retries.
                if current.state != "rework" or int(rework_budget.get(key) or 0) <= 0:
                    continue
            deps = [latest.get(x) for x in workflow_contracts.direct_dependencies(node)]
            if any(x is None or x.state not in _DONE for x in deps):
                continue
            attempt = (current.attempt + 1) if current else 1
            state = "queued" if _when_matches(node, latest) else "skipped"
            row = am.NodeRun(
                run_id=run.id, node_key=key, node_type=node["type"], attempt=attempt,
                state=state, input={
                    "workflowInput": run.input or {},
                    "dependencies": {x.node_key: x.output or {} for x in deps},
                    "reworkFeedback": dict((run.context or {}).get("reworkFeedback") or {}).get(key, ""),
                },
                idempotency_key=f"{run.id}:{key}:{attempt}",
                finished_at=_now() if state == "skipped" else None)
            session.add(row)
            await session.flush()
            latest[key] = row
            if current and current.state == "rework" and int(rework_budget.get(key) or 0) > 0:
                left = int(rework_budget.get(key) or 0) - 1
                if left:
                    rework_budget[key] = left
                else:
                    rework_budget.pop(key, None)
                context_changed = True
            if state == "queued":
                session.add(am.WorkflowOutbox(
                    run_id=run.id, node_run_id=row.id, topic="node.execute",
                    payload={"nodeKey": key, "attempt": attempt}))
            _event(session, run.id, "node.queued" if state == "queued" else "node.skipped",
                   node_id=row.id, detail={"node": key, "attempt": attempt})
            changed = True
        await session.flush()
    if context_changed:
        context["reworkAttemptBudget"] = rework_budget
        run.context = context
    states = {key: row.state for key, row in latest.items()}
    run.current_nodes = [key for key, state in states.items() if state in _ACTIVE]
    failed = [n for n in nodes if (latest.get(n["key"]) and latest[n["key"]].state in _RETRYABLE
                                  and (workflow_contracts.terminal_failure(
                                      latest[n["key"]].output) or
                                      latest[n["key"]].attempt >= int(
                                      dict(n.get("retry") or {}).get("maxAttempts") or 1))
                                  and not (latest[n["key"]].state == "rework"
                                           and int(rework_budget.get(n["key"]) or 0) > 0))]
    notify_failed: dict | None = None
    notify_failed_task = None
    failure_reason = ""
    if not failed and not run.current_nodes:
        # Installed versions may predate validation of implicit condition edges.
        # Surface an unsatisfiable graph instead of polling the run indefinitely.
        try:
            workflow_contracts.validate_dependency_graph(nodes)
        except ValueError as error:
            failed = [node for node in nodes if node["key"] not in latest]
            failure_reason = str(error)
    if failed:
        failed_node = failed[0]
        run.state, run.error, run.finished_at = (
            "failed", failure_reason or latest[failed_node["key"]].error or "自动返修次数已用完", _now())
        _event(session, run.id, "run.failed", detail={"error": run.error})
        # Persist workflow failures on the task timeline as well as internal engine history.
        # Push the changed state to clients.
        # Users need a visible explanation when execution stops.
        task_events.record(session, run.task_id, "plugin.failed", {
            "runId": run.id, "pluginVersionId": run.plugin_version_id,
            "node": failed_node.get("key") or "", "nodeName": failed_node.get("name") or "",
            "nodeType": failed_node.get("type") or "",
            "error": run.error,
            "canRetry": (failed_node.get("type") or "") in RETRYABLE_GATE_TYPES,
        }, actor="SoduWork")
        failed_task = await session.get(models.Task, run.task_id)
        if failed_task is not None and failed_task.status == "doing":
            from . import task_status
            if await task_status.mark(
                    session, failed_task, "todo", engine=True, why="run.failed"):
                notify_failed_task = failed_task
        notify_failed = failed_node
    notify_close = False
    if not failed and nodes and all(
            latest.get(n["key"]) and latest[n["key"]].state in _DONE for n in nodes):
        run.state, run.finished_at, run.current_nodes = "succeeded", _now(), []
        _event(session, run.id, "run.succeeded")
        task_events.record(session, run.task_id, "plugin.completed",
                           {"runId": run.id, "pluginVersionId": run.plugin_version_id}, actor="SoduWork")




        task = await session.get(models.Task, run.task_id)
        if task is not None and task.status not in ("done", "cancel"):
            from . import task_status
            notify_close = await task_status.mark(
                session, task, "done", engine=True, why="run.succeeded")
    await session.commit()
    if notify_close:
        task = await session.get(models.Task, run.task_id)
        if task is not None:
            from . import receipts
            await receipts.notify_on_close(session, task, task.owner_client_id)
    if notify_failed_task is not None and notify_failed_task.owner_client_id:
        try:
            from ..realtime import hub
            from .tasks import task_to_api_live
            await publish_owner(session, notify_failed_task, {
                "type": "task.updated",
                "task": await task_to_api_live(session, notify_failed_task),
            })
        except Exception as error:
            log.warning("推送失败任务状态失败：%s", type(error).__name__)
    if notify_failed is not None:
        await _push_failed(session, run, notify_failed)


# Delivery-related failures also use the external alert channel when configured.
# Merge, publication, or verification failures may need attention before the next client session.
_LOUD_NODES = {"publish", "validate", "deploy", "deploy_chain", "merge"}


async def _push_failed(session: AsyncSession, run: am.WorkflowRun, node: dict) -> None:
    """After committing a failure, notify all task stakeholders with the cause and available next
    action. Delivery-related gates also emit optional external alerts; notification failure must
    not roll back persisted state.
    """
    task = await session.get(models.Task, run.task_id)
    if task is None:
        return
    # Scheduled automation no longer owns a Task or workflow.  A legacy run
    # can still finish here after an upgrade, but it must not publish the old
    # "AI 干活/需求重试" notification into the ordinary conversation flow.
    if (getattr(task, "automation_schedule_id", None) or
            str(getattr(task, "origin", "") or "") == "automation" or
            str(getattr(task, "source", "") or "") == "定时派活"):
        return
    kind = str(node.get("type") or "")
    can_retry = kind in RETRYABLE_GATE_TYPES
    where = node.get("name") or node.get("key") or "某一关"
    tail = "，可以在需求里点「重试这一关」" if can_retry else "，需要人处理一下"
    text = "⚠️「%s」卡在「%s」%s" % (task.title or "需求", where, tail)
    why = str(run.error or "").strip()
    try:
        from . import notify
        if kind in _LOUD_NODES:
            # Include the cause so external alerts are understandable without opening the application.
            await notify.notify_and_alert(
                session, task, text + (("\n原因：" + why[:300]) if why else ""),
                extra={"kind": "flow_failed", "node": node.get("key") or ""})
        else:
            await notify.notify_task(session, task, text,
                                     extra={"kind": "flow_failed",
                                            "node": node.get("key") or ""})
    except Exception as e:  # noqa: BLE001
        log.warning("推送流程失败通知失败：%s", type(e).__name__)


async def _claim_outbox(session: AsyncSession, outbox_id: str, now=None):
    """Claim one due message with a compare-and-set update."""
    current = now or _now()
    result = await session.execute(update(am.WorkflowOutbox).where(
        am.WorkflowOutbox.id == outbox_id,
        am.WorkflowOutbox.status == "pending",
        am.WorkflowOutbox.available_at <= current,
    ).values(
        status="processing", lease_owner=_WORKFLOW_OWNER,
        lease_until=current + timedelta(seconds=_WORKFLOW_LEASE_SECONDS),
    ).execution_options(
        synchronize_session=False,
    ))
    await session.commit()
    if int(result.rowcount or 0) != 1:
        return None
    return await session.get(am.WorkflowOutbox, outbox_id)


async def _requeue_claimed_outbox(session: AsyncSession, outbox_id: str,
                                  delay_seconds: int = 2) -> bool:
    """Return only this process's claim; never overwrite a newer owner."""
    current = _now()
    result = await session.execute(update(am.WorkflowOutbox).where(
        am.WorkflowOutbox.id == outbox_id,
        am.WorkflowOutbox.status == "processing",
        am.WorkflowOutbox.lease_owner == _WORKFLOW_OWNER,
    ).values(
        status="pending", lease_owner="", lease_until=None,
        available_at=current + timedelta(seconds=max(0, delay_seconds)),
    ).execution_options(
        synchronize_session=False,
    ))
    await session.commit()
    return int(result.rowcount or 0) == 1


async def _requeue_capacity_wait(session: AsyncSession, outbox_id: str,
                                 node_run_id: str, run_id: str,
                                 busy: _RunnerCapacityBusy) -> bool:
    """Keep the same workflow attempt queued until an execution slot is free."""
    outbox = await session.get(am.WorkflowOutbox, outbox_id)
    nr = await session.get(am.NodeRun, node_run_id)
    if (outbox is None or nr is None or outbox.status != "processing"
            or outbox.lease_owner != _WORKFLOW_OWNER):
        return False

    attempts = int(outbox.attempts or 0)
    retry_at = _now() + timedelta(seconds=_capacity_retry_delay(attempts))
    output = dict(nr.output or {})
    previous = dict(output.get("scheduling") or {})
    output["scheduling"] = {
        "state": "waiting_capacity",
        "message": str(busy)[:1000],
        "capacity": dict(busy.capacity or {}),
        "retryAt": retry_at.isoformat(),
    }
    nr.state = "queued"
    nr.started_at = None
    nr.finished_at = None
    nr.error = ""
    nr.output = output
    outbox.status = "pending"
    outbox.error = str(busy)[:1000]
    outbox.attempts = attempts + 1
    outbox.lease_owner = ""
    outbox.lease_until = None
    outbox.available_at = retry_at
    if previous.get("state") != "waiting_capacity":
        _event(session, run_id, "node.waiting", node_id=nr.id, detail={
            "node": nr.node_key,
            "reason": "runner_capacity",
            "message": str(busy)[:1000],
            "capacity": dict(busy.capacity or {}),
            "retryAt": retry_at.isoformat(),
        })
    await session.commit()
    return True
