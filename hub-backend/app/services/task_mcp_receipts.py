"""Persist one task and recover its launch receipt across MCP retries."""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .. import automation_models as am
from .. import models
from . import dispatch_identity, resource_leases, task_notifications, tasks

_KEY = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_Receipt = models.McpTaskCreateReceipt
_LEGACY_REPLAY_SECONDS = 120


@dataclass(frozen=True)
class Operation:
    id: str
    fingerprint: str
    legacy: bool


def _digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def identity(client: models.Client, args: dict, claims: dict, rpc_id: object) -> Operation | None:
    """Prefer a durable caller key and allow exact legacy replay within a verified ticket."""
    ticket_id = claims.get("jti") if claims.get("typ") == "device-mcp" else None
    explicit = "idempotencyKey" in args
    if explicit:
        key = args["idempotencyKey"]
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            raise ValueError("idempotencyKey 必须为 1 至 128 位字母、数字、点、下划线、冒号或连字符")
        correlator: object = ["caller", key]
    elif isinstance(ticket_id, str) and ticket_id and (
            (isinstance(rpc_id, str) and 0 < len(rpc_id) <= 128) or
            (isinstance(rpc_id, int) and not isinstance(rpc_id, bool) and abs(rpc_id) < 2**53)):
        # Older transports can change the request id, reuse it after reconnecting,
        # or share a ticket. Only deduplicate exact replays within this ticket.
        correlator = ["ticket", ticket_id, rpc_id, _digest(args)]
    else:
        return None
    fingerprint = _digest({name: value for name, value in args.items() if name != "idempotencyKey"})
    return Operation(_digest(["task_create", client.id, client.user_ref or "", correlator]),
                     fingerprint, legacy=not explicit)


def result(task_id: str, title: str) -> dict:
    return {"id": task_id, "title": title, "dispatched": False, "flowStarted": False, "warn": ""}


def _outcome(out: dict) -> dict:
    return {field: out[field] for field in ("dispatched", "flowStarted", "warn")}


def _pending(task_id: str, title: str) -> dict:
    return {**result(task_id, title), "pending": True,
            "warn": "需求已创建，执行状态待确认。请在需求详情中核对，确认未启动后可从原需求安排执行。"}


async def _direct_receipt(session: AsyncSession, task_id: str, title: str,
                          operation_id: str) -> dict | None:
    from . import ai_exec

    event = await session.scalar(select(models.TaskEvent).where(
        models.TaskEvent.task_id == task_id,
        models.TaskEvent.detail["attemptId"].as_string() == operation_id,
        models.TaskEvent.kind.in_(ai_exec.KINDS_DISPATCH_STATE),
    ).order_by(models.TaskEvent.at.desc(), models.TaskEvent.id.desc()).limit(1))
    if event is not None and event.kind == ai_exec.EV_DISPATCH_FAILED:
        return {**result(task_id, title),
                "warn": "需求已创建，但执行未开始。请在需求详情中查看原因并重试。"}
    if event is not None and event.kind in ai_exec.KINDS_DISPATCHED:
        return {**result(task_id, title), "dispatched": True}
    ref = dispatch_identity.execution_ref(operation_id)
    execution = await session.scalar(select(am.ExecutionSession.id).where(
        am.ExecutionSession.task_id == task_id, am.ExecutionSession.ref == ref).limit(1))
    if execution is not None:
        return {**result(task_id, title), "dispatched": True}
    # Managed task routing can create a workflow before any direct Runner attempt.
    run = await session.scalar(select(am.WorkflowRun.id).where(am.WorkflowRun.task_id == task_id).limit(1))
    if run is not None:
        return {**result(task_id, title), "dispatched": True}
    return _pending(task_id, title) if event is not None else None


async def create(
        session: AsyncSession, client: models.Client, operation: Operation, data: dict, title: str,
        *, launch_ai: bool, flow: str, launch: Callable[[str, str], Awaitable[dict]],
) -> dict:
    operation_id, fingerprint = operation.id, operation.fingerprint
    client_id = client.id
    new_task_id = str(uuid.uuid4())
    new_result = result(new_task_id, title) if not launch_ai else None
    factory = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    now = int(time.time())
    values = {
        "request_digest": fingerprint, "task_id": new_task_id, "direct_started": False,
        "result": _outcome(new_result) if new_result is not None else None,
        "legacy_until": now + _LEGACY_REPLAY_SECONDS if operation.legacy else None,
    }
    statement = factory(_Receipt).values(id=operation_id, **values)
    if operation.legacy:
        # Old bridges reset transport IDs on every connection. Protect a
        # short exact-replay interval without reserving their ID for the ticket's
        # whole lifetime. Incomplete operations remain fenced.
        statement = statement.on_conflict_do_update(
            index_elements=[_Receipt.id], set_=values,
            where=(_Receipt.legacy_until <= now) & _Receipt.result.is_not(None))
    else:
        statement = statement.on_conflict_do_nothing(index_elements=[_Receipt.id])
    inserted = await session.scalar(statement.returning(_Receipt.task_id))
    if inserted is not None:
        # A retry either sees task + receipt + notification, or can safely create them.
        await tasks.create_task(session, client_id, data, origin="local",
                                task_id=new_task_id, commit=False)
        task = await session.get(models.Task, new_task_id)
        assert task is not None
        task_notifications.enqueue(session, task, "task.created", assignee=task.assignee_user_id)
        await session.commit()
        if new_result is not None:
            return new_result
    receipt = await session.get(_Receipt, operation_id, populate_existing=True)
    assert receipt is not None
    if receipt.request_digest != fingerprint:
        raise ValueError("idempotencyKey 已用于不同的任务参数")
    task_id = receipt.task_id
    task = await session.get(models.Task, task_id, populate_existing=True)
    if task is None or task.owner_client_id != client_id:
        raise ValueError("该操作对应的需求已不存在或归属已变更")
    if receipt.result is not None:
        return {**result(task_id, title), **receipt.result}
    await session.commit()

    try:
        lease = await resource_leases.acquire(session, "mcp-task-create", task_id, ttl_seconds=120)
    except resource_leases.LeaseBusy:
        return _pending(task_id, title)
    try:
        return await _complete(session, operation_id, task_id, title, flow, launch)
    except BaseException:
        await session.rollback()
        raise
    finally:
        await resource_leases.release(session, lease)


async def _complete(session: AsyncSession, operation_id: str, task_id: str, title: str, flow: str,
                    launch: Callable[[str, str], Awaitable[dict]]) -> dict:
    receipt = await session.get(_Receipt, operation_id, populate_existing=True)
    assert receipt is not None
    if receipt.task_id != task_id:
        return _pending(task_id, title)
    if receipt.result is not None:
        return {**result(task_id, title), **receipt.result}
    legacy = receipt.legacy_until is not None

    if flow:
        # The workflow start service uses this same run ID inside its own start
        # lease. The poller resumes a committed run even if its caller disappears.
        run_id = dispatch_identity.execution_ref(task_id)
        out = await launch(task_id, run_id)
        if out["warn"]:
            await session.rollback()
            run = await session.get(am.WorkflowRun, run_id, populate_existing=True)
            if run is not None and run.task_id == task_id and run.binding_id == flow:
                out = {**result(task_id, title), "flowStarted": True}
    else:
        # A timeout does not prove the Runner never received the request. Once
        # claimed, later calls only reconcile the stable attempt's durable facts.
        claimed = await session.scalar(update(_Receipt).where(
            _Receipt.id == operation_id, _Receipt.task_id == task_id, _Receipt.direct_started.is_(False),
        ).values(direct_started=True).returning(_Receipt.id))
        await session.commit()
        if claimed is not None:
            out = await launch(task_id, task_id)
            if out["warn"]:
                await session.rollback()
                recovered = await _direct_receipt(session, task_id, title, task_id)
                if recovered is not None:
                    out = recovered
        else:
            out = await _direct_receipt(session, task_id, title, task_id) or _pending(task_id, title)
    if out.get("pending"):
        return out
    # A worker whose lease timed out cannot overwrite a later complete receipt.
    stored = await session.scalar(update(_Receipt).where(
        _Receipt.id == operation_id, _Receipt.task_id == task_id, _Receipt.result.is_(None),
    ).values(result=_outcome(out), legacy_until=(
        int(time.time()) + _LEGACY_REPLAY_SECONDS if legacy else None)).returning(_Receipt.id))
    if stored is None:
        receipt = await session.get(_Receipt, operation_id, populate_existing=True)
        if receipt is not None and receipt.task_id == task_id and receipt.result is not None:
            return {**result(task_id, title), **receipt.result}
    await session.commit()
    return out
