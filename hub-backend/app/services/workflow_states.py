"""Shared workflow state sets, scheduling locks, and version/node readers.

Moved verbatim out of workflow_engine (move-only discipline) so the engine
facade stays small; workflow_engine re-exports these names, so existing
internal callers keep working unchanged.
"""
from __future__ import annotations

import asyncio
import weakref

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import automation_models as am
from . import resource_leases, workflow_contracts

_DONE = {"succeeded", "skipped"}
_ACTIVE = {"queued", "dispatching", "running", "waiting_human", "waiting_external"}
_RETRYABLE = {"failed", "rework"}
_SCHEDULE_LOCKS: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
_WORKFLOW_OWNER = resource_leases.default_owner("workflow")
_WORKFLOW_LEASE_SECONDS = 15 * 60
_OUTBOX_BATCH = 20
_RUN_POLL_BATCH = 100
_HUMAN_POLL_RESERVE = 20
_MACHINE_POLL_STATES = ("running", "queued", "waiting_external")
_POLL_STATES = (*_MACHINE_POLL_STATES, "waiting_human")


class _RunnerCapacityBusy(RuntimeError):
    """Temporary scheduling pressure, not a workflow/node failure."""

    def __init__(self, message: str, capacity: dict | None = None):
        super().__init__(message)
        self.capacity = dict(capacity or {})


def _capacity_retry_delay(attempts: int) -> int:
    """Short bounded backoff while a Runner slot is busy."""
    return min(30, 5 * (2 ** min(max(0, int(attempts)), 3)))


def _schedule_lock(run_id: str) -> asyncio.Lock:
    """Serialize one run in-process without retaining a lock for every historical run."""
    lock = _SCHEDULE_LOCKS.get(run_id)
    if lock is None:
        lock = asyncio.Lock()
        _SCHEDULE_LOCKS[run_id] = lock
    return lock


async def _version(session: AsyncSession, run: am.WorkflowRun) -> am.PluginVersion:
    version = await session.get(am.PluginVersion, run.plugin_version_id)
    if version is None:
        raise ValueError("插件版本已不存在")
    return version


def _nodes(version: am.PluginVersion) -> list[dict]:
    return list(dict(version.workflow or {}).get("nodes") or [])


async def _latest_nodes(session: AsyncSession, run_id: str) -> dict[str, am.NodeRun]:
    rows = list((await session.execute(select(am.NodeRun).where(
        am.NodeRun.run_id == run_id
    ).order_by(am.NodeRun.attempt, am.NodeRun.created_at))).scalars().all())
    out = {}
    for row in rows:
        out[row.node_key] = row
    return out


async def _review_material(session: AsyncSession, run: am.WorkflowRun,
                           version: am.PluginVersion, node: dict) -> tuple[list[str], str]:
    """Collect all successful upstream office outputs for one human gate."""
    latest = await _latest_nodes(session, run.id)
    upstream = set(workflow_contracts.dependency_keys(version.workflow, node))
    refs, texts = [], []
    for definition in _nodes(version):
        key = str(definition.get("key") or "")
        row = latest.get(key)
        if key not in upstream or row is None or row.state not in _DONE:
            continue
        output = dict(row.output or {})
        receipt = dict(output.get("outputReceipt") or {})
        ref = str(output.get("ref") or receipt.get("ref") or "").strip()
        text = str(receipt.get("text") or "").strip()
        if ref and ref not in refs:
            refs.append(ref)
        if text and text not in texts:
            texts.append(text)
    return refs, "\n\n".join(texts)[:20000]


def _when_matches(node: dict, latest: dict[str, am.NodeRun]) -> bool:
    when = dict(dict(node.get("config") or {}).get("when") or {})
    if not when:
        return True
    source = latest.get(str(when.get("node") or ""))
    return (source is not None and source.state == "succeeded" and "value" in (source.output or {})
            and source.output["value"] == when.get("equals"))
