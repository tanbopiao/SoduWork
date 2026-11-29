"""Run-level quality reports against the frozen acceptance standard (#295 increment A).

The wire schema is frozen as ``soduwork.run-quality/1``: a scorer submits per-criterion
scores bound to the acceptance standard already frozen on the task, and the report is
persisted alongside human evaluations for regression tracking. The scoring rubric itself
is deliberately not part of this repository: deployments plug their own scorer, so the
hook carries results without embedding a rubric.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import automation_models as am
from .. import models
from ..schemas import _ms
from . import task_events

SCHEMA_VERSION = "soduwork.run-quality/1"
MAX_CRITERIA = 30
MAX_PER_REPORT = 200


def _text(value, limit: int) -> str:
    return str(value or "").strip()[:limit]


def report_api(row: am.RunQualityReport | None) -> dict | None:
    if row is None:
        return None
    return {
        "id": row.id, "taskId": row.task_id,
        "artifactVersionId": row.artifact_version_id,
        "scorerId": row.scorer_id, "scorerName": row.scorer_name,
        "schemaVersion": row.schema_version, "criteria": row.criteria,
        "overall": row.overall, "summary": row.summary, "revision": row.revision,
        "createdAt": _ms(row.created_at), "updatedAt": _ms(row.updated_at),
    }


def frozen_criteria(task: models.Task) -> list[str]:
    """The acceptance standard frozen on the task, as plain labels."""
    labels = []
    for value in task.acceptance_criteria if isinstance(task.acceptance_criteria, list) else []:
        label = str(value.get("label") or value.get("name") or "") \
            if isinstance(value, dict) else str(value or "")
        if label.strip() and label.strip() not in labels:
            labels.append(label.strip())
    return labels


def validate(task: models.Task, body: dict) -> dict:
    """Validate a submitted report against the frozen wire schema and the task's standard."""
    criteria = body.get("criteria")
    if not isinstance(criteria, list) or not criteria or len(criteria) > MAX_CRITERIA:
        raise ValueError("质量报告必须逐项给出 1 到 30 条标准评分")
    frozen = frozen_criteria(task)
    normalized, labels = [], []
    for item in criteria:
        if not isinstance(item, dict):
            raise ValueError("质量报告评分项格式不正确")
        label = _text(item.get("label"), 200)
        if not label or label in labels:
            raise ValueError("质量报告评分项缺少有效标签或存在重复")
        try:
            score = int(item.get("score"))
        except (TypeError, ValueError):
            raise ValueError("每条标准评分只能是 0 到 100 的整数") from None
        if score < 0 or score > 100:
            raise ValueError("每条标准评分只能是 0 到 100 的整数")
        entry = {"label": label, "score": score}
        if item.get("id") is not None:
            entry["id"] = _text(item.get("id"), 80)
        if "note" in item:
            entry["note"] = _text(item.get("note"), 1000)
        labels.append(label)
        normalized.append(entry)
    missing = [label for label in frozen if label not in labels]
    if missing:
        raise ValueError("质量报告必须覆盖已冻结的验收标准：" + "、".join(missing[:5]))
    try:
        overall = int(body.get("overall"))
    except (TypeError, ValueError):
        overall = round(sum(item["score"] for item in normalized) / len(normalized))
    if overall < 0 or overall > 100:
        raise ValueError("总分只能是 0 到 100 的整数")
    return {"criteria": normalized, "overall": overall,
            "summary": _text(body.get("summary"), 4000),
            "artifact_version_id": _text(body.get("artifactVersionId"), 36)}


async def submit(session: AsyncSession, task: models.Task, body: dict, *,
                 scorer_id: str, scorer_name: str) -> dict:
    """Create or update this scorer's current report and return the evolution view."""
    if task.status != "done":
        raise ValueError("需求完成后才能记录质量评分；现在先把交付与验收走完")
    scorer_id = _text(scorer_id, 120)
    if not scorer_id:
        raise ValueError("质量报告必须标明评分方")
    values = validate(task, body)
    row = (await session.execute(select(am.RunQualityReport).where(
        am.RunQualityReport.task_id == task.id,
        am.RunQualityReport.scorer_id == scorer_id,
    ).limit(1))).scalar_one_or_none()
    if row is None:
        row = am.RunQualityReport(task_id=task.id, scorer_id=scorer_id, revision=1, **values)
        session.add(row)
    else:
        for key, value in values.items():
            setattr(row, key, value)
        row.revision = int(row.revision or 0) + 1
    await session.flush()
    task_events.record(session, task.id, "task.quality_scored", {
        "reportId": row.id, "scorerId": scorer_id, "overall": row.overall,
        "revision": row.revision,
    }, actor=_text(scorer_name, 80) or scorer_id)
    await session.commit()
    return await view(session, task)


async def view(session: AsyncSession, task: models.Task) -> dict:
    """Latest reports plus a per-task aggregate that regression tracking can build on."""
    rows = list((await session.execute(select(am.RunQualityReport).where(
        am.RunQualityReport.task_id == task.id
    ).order_by(am.RunQualityReport.updated_at.desc()).limit(MAX_PER_REPORT))).scalars().all())
    overalls = [row.overall for row in rows]
    return {
        "schemaVersion": SCHEMA_VERSION,
        "reports": [report_api(row) for row in rows],
        "aggregate": {"count": len(rows),
                      "latestOverall": overalls[0] if overalls else None,
                      "meanOverall": round(sum(overalls) / len(overalls)) if overalls else None},
    }
