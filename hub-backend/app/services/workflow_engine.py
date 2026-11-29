"""Persistent plugin DAG engine with transactional outbox, human gates, and external-execution
polling.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .. import automation_models as am
from .. import models
from .task_access import publish_owner
from . import (agent_route_selection, ai_exec, ai_prompts, deployments, environment_service,
               execution_policy, managed_delivery_context, plugin_runtime, preflight_evidence,
               release_control,
               optional_internal_features, runner_hub, scm_support, task_events,
               task_assignment, task_code_targets, workflow_context, workflow_contracts,
               workflow_control, resource_leases,
               workflow_inputs)
from .workflow_executors import (
    _begin_rework,
    _descendants,
    _execute_ai,
    _quality_failure_kind,
    _start_quality,
    _start_script,
)
from .workflow_schedule import (
    _claim_outbox,
    _push_failed,
    _requeue_capacity_wait,
    _requeue_claimed_outbox,
    _schedule,
    _schedule_locked,
)
from .workflow_states import (
    _ACTIVE,
    _DONE,
    _OUTBOX_BATCH,
    _RETRYABLE,
    _RunnerCapacityBusy,
    _WORKFLOW_LEASE_SECONDS,
    _WORKFLOW_OWNER,
    _capacity_retry_delay,
    _latest_nodes,
    _nodes,
    _review_material,
    _schedule_lock,
    _version,
    _when_matches,
)
from .workflow_delivery import (
    _REWORK_FEEDBACK_MAX,
    _completion_decision,
    _continuation_remote_branch,
    _execution_policy_error,
    _git_delivery_pending,
    _node_event_kind,
    _node_timed_out,
    _repo_flow_context,
    _unchanged_rework_delivery,
    _verified_git_delivery,
    _workspace_base_ref,
    _workspace_guard_error,
    merge_conflict_rework_feedback as _merge_conflict_rework_feedback,
    rework_evidence as _rework_evidence,
)
from .workflow_contracts import stored_rework_policy
from .workflow_runs import (
    RETRYABLE_GATE_TYPES, _bind_single_project_repo, _event, _ms, _now, execution_preferences,
    execution_route, list_runs, node_api, redispatch_running_gate, retry_failed_gate,
    retry_failed_quality, run_api, run_summary, start, start_from_evidence,
)

log = logging.getLogger("uvicorn.error")




# Compatibility aliases for focused tests and older internal callers.
_all_files = workflow_inputs.all_files
_requirement_manifest = workflow_inputs.requirement_manifest
_plugin_skills = workflow_inputs.plugin_skills
_validate = workflow_inputs.validate










def _wants_cicd(node: dict) -> bool:
    """Delegate real-publication detection to cicd_workflow with a deferred import to avoid cycles.

    """
    from . import cicd_workflow
    return cicd_workflow.wants_cicd(node)


async def _node_config(session: AsyncSession, run: am.WorkflowRun, key: str) -> dict:
    version = await _version(session, run)
    node = next((item for item in _nodes(version) if item["key"] == key), None)
    return dict((node or {}).get("config") or {})


async def _execute_node(session: AsyncSession, outbox: am.WorkflowOutbox) -> None:
    nr = await session.get(am.NodeRun, outbox.node_run_id)
    run = await session.get(am.WorkflowRun, outbox.run_id)
    if not nr or not run or nr.state != "queued":
        outbox.status = "done"
        await session.commit()
        return
    version, task = await _version(session, run), await session.get(models.Task, run.task_id)
    node = next((x for x in _nodes(version) if x["key"] == nr.node_key), None)
    if task is None or node is None:
        raise ValueError("需求或插件节点已经不存在")
    scm_support.require_workflow(_nodes(version))
    if reason := optional_internal_features.workflow_missing_reason(_nodes(version)):
        raise optional_internal_features.InternalFeatureUnavailable(reason)
    from . import plugin_access
    await plugin_access.assert_task_use(session, run.plugin_id, task)
    nr.state, nr.started_at, outbox.status = "dispatching", _now(), "processing"
    _event(session, run.id, "node.started", node_id=nr.id,
           detail={"node": nr.node_key, "attempt": nr.attempt})
    await session.commit()
    kind = nr.node_type
    notify_close = False
    if kind in ("ai", "ai_review"):
        await _execute_ai(session, run, nr, node, task, version)
    elif kind == "validate":
        from . import deploy_verify
        nr.output = (await deploy_verify.verify(session, task, nr, node)
                     if deploy_verify.wants_deploy_verify(node)
                     else await _validate(session, task, node))




        acceptance = dict(dict(node.get("config") or {}).get("acceptance") or {})
        if acceptance.get("environmentKey"):
            env = await environment_service.environment_for_task(
                session, task, key=str(acceptance["environmentKey"]))
            artifact = await release_control.latest_artifact(
                session, task.id, stream="delivery")
            if env is None or artifact is None:
                raise workflow_contracts.WorkflowConfigurationError(
                    "上线验收环境没配好（environmentKey 对不上环境中心）")
            req = await release_control.ensure_request(
                session, task, artifact, "uat", env.id, context={
                    "summary": f"验收{env.name}本次上线的运行结果",
                    "environmentName": env.name,
                    "approvalPolicyId": env.acceptance_policy_id,
                    "workflowRunId": run.id, "nodeRunId": nr.id, "nodeKey": nr.node_key,
                    "evidenceRefs": [str(value) for value in
                                     list(dict(nr.output or {}).get("screenshots") or [])
                                     if value][:6],
                })
            if req.status == "approved":
                nr.state, nr.finished_at = "succeeded", _now()
            else:
                nr.output = {**dict(nr.output or {}), "requestId": req.id,
                             "environmentId": env.id}
                nr.state = "waiting_human"
        else:
            nr.state, nr.finished_at = "succeeded", _now()
    elif kind == "spec":
        cfg = dict(node.get("config") or {})
        manifest = await _requirement_manifest(session, task, cfg)
        artifact, _ = await release_control.ensure_requirement_candidate(
            session, task, manifest, source_ref=run.id, who="SoduWork")
        gate_context = {**cfg, "workflowRunId": run.id, "nodeRunId": nr.id,
                        "nodeKey": nr.node_key}
        req = await release_control.ensure_request(
            session, task, artifact, "baseline", context=gate_context)
        nr.state, nr.output = "waiting_human", {
            "requestId": req.id, "artifactVersionId": artifact.id,
            "acceptanceCriteria": manifest["acceptanceCriteria"],
        }
    elif kind == "human_review":
        cfg = dict(node.get("config") or {})
        action = str(cfg.get("action") or "review")
        if workflow_contracts.review_requires_code(version.workflow, node):
            from . import code_delivery
            await code_delivery.check(session, task, who="SoduWork", force=True)
            artifact = await release_control.latest_artifact(session, task.id)
            if artifact is None or artifact.kind != "code" or not artifact.commit_sha:
                raise ValueError("开发节点还没有提交可审阅的代码版本")
        else:
            refs, text = await _review_material(session, run, version, node)
            artifact, _ = await release_control.ensure_current_output(
                session, task, source_ref=run.id, workflow_run_id=run.id,
                source_refs=refs, text=text, who="SoduWork")
        gate_context = {**cfg, "workflowRunId": run.id, "nodeRunId": nr.id,
                        "nodeKey": nr.node_key}
        req = await release_control.ensure_request(
            session, task, artifact, action, context=gate_context)
        nr.state, nr.output = "waiting_human", {"requestId": req.id, "artifactVersionId": artifact.id}
    elif kind == "quality":
        await _start_quality(session, run, task, nr, node)
    elif kind == "script":
        await _start_script(session, run, task, nr, node)
    elif kind == "tool":
        from . import workflow_tools
        nr.output, nr.state, nr.finished_at = (
            await workflow_tools.execute(session, task, node), "succeeded", _now())
    elif kind == "approval":
        artifact = await release_control.latest_artifact(session, task.id)
        if artifact is None:
            raise ValueError("没有可审批的交付版本")
        cfg = dict(node.get("config") or {})
        action = str(cfg.get("action") or "merge")
        env_id = str(cfg.get("environmentId") or "")
        if not env_id and cfg.get("environmentKey"):
            env = await environment_service.environment_for_task(
                session, task, key=str(cfg["environmentKey"]))
            env_id = env.id if env else ""
        if action == "deploy" and not env_id:
            raise ValueError("发布审批节点指定的环境不存在")
        gate_context = {**cfg, "workflowRunId": run.id, "nodeRunId": nr.id,
                        "nodeKey": nr.node_key}
        req = await release_control.ensure_request(
            session, task, artifact, action, env_id, gate_context)
        nr.state, nr.output = "waiting_human", {
            "requestId": req.id, "artifactVersionId": artifact.id,
            "environmentId": env_id,
        }
    elif kind == "merge":
        from . import code_delivery
        # Recheck merge authorization against the current candidate version.
        # A new pushed commit correctly invalidates approval of the previous version.
        # Do not leave the merge node permanently blocked behind an already-completed authorization node.
        # Create a new authorization request for the new candidate and wait for human approval.
        # After approval, queue the actual merge without bypassing authorization.
        artifact, authorized = await release_control.merge_authorization(session, task.id)
        if not authorized and artifact is not None:
            ensured = await release_control.ensure_request(session, task, artifact, "merge", context={
                "workflowRunId": run.id, "nodeRunId": nr.id, "nodeKey": nr.node_key,
            })
            rid = str(getattr(ensured, "id", "") or "")
            nr.state = "waiting_human"
            nr.output = {"requestId": rid, "reason": "版本已更新，需要重新授权合并",
                         "artifactVersionId": artifact.id, "commit": artifact.commit_sha}
            task_events.record(session, task.id, "plugin.reauth_required", {
                "runId": run.id, "node": nr.node_key, "commit": artifact.commit_sha,
                "requestId": rid,
            }, actor="SoduWork")
        else:
            result = await code_delivery.merge_approved(session, task, who="SoduWork")
            if not result.get("ok"):
                nr.output = dict(result)
                raise ValueError(result.get("error") or "代码没有成功合并")
            nr.output, nr.state, nr.finished_at = result, "succeeded", _now()
    elif kind == "deploy":
        cfg = dict(node.get("config") or {})
        env_id = str(cfg.get("environmentId") or "")
        if not env_id and cfg.get("environmentKey"):
            env = await environment_service.environment_for_task(
                session, task, key=str(cfg["environmentKey"]))
            env_id = env.id if env else ""
        result = await deployments.request_environment(session, task, env_id, "SoduWork")
        if not result.get("ok"):
            message = str(result.get("error") or "部署节点没能排入环境")
            if str(result.get("failureKind") or "") == "configuration":
                raise workflow_contracts.WorkflowConfigurationError(message)
            raise ValueError(message)
        output = {**result, "environmentId": env_id}
        if result.get("pendingApproval"):
            output["requestId"] = str((result.get("request") or {}).get("id") or "")
            nr.state = "waiting_human"
        else:
            nr.state = "waiting_external"
        nr.output = output
    elif kind == "deploy_chain":
        # Development plugins declare use of the organization release chain.
        # Environment count, names, dependencies, and approvals come from environment configuration.
        await deployments.queue_automatic(session, task, "SoduWork")
        status = await deployments.chain_status(session, task)
        if not status.get("ok"):
            message = str(status.get("error") or "企业发布链尚未配置")
            if str(status.get("failureKind") or "") == "configuration":
                raise workflow_contracts.WorkflowConfigurationError(message)
            raise ValueError(message)
        if status.get("failed") and status.get("failureKind") == "escalation":
            nr.state, nr.error, nr.finished_at = "failed", status["error"], _now()
        elif status.get("failed"):
            raise ValueError(status.get("error") or "企业发布链执行失败")
        elif status.get("complete"):
            nr.state, nr.finished_at = "succeeded", _now()
        else:
            nr.state = "waiting_external"
        nr.output = status
    elif kind == "condition":
        cfg = dict(node.get("config") or {})
        value = (run.input or {}).get(str(cfg.get("inputKey") or ""))
        nr.output, nr.state, nr.finished_at = {"value": value == cfg.get("equals")}, "succeeded", _now()
    elif kind == "publish" and _wants_cicd(node):
        # Real CICD publication records deployment steps and artifact SHA evidence.
        # Do not complete the task before subsequent deployment verification.
        from . import cicd_workflow
        nr.output, nr.state, nr.finished_at = (
            await cicd_workflow.publish_cicd(session, run, task, nr, node), "succeeded", _now())
    elif kind == "publish":
        # publish records only its node result; _schedule owns run-level completion.
        # This keeps node success distinct from delivered task state.
        message = str(dict(node.get("config") or {}).get("message") or "插件流程已完成")
        task.result = message[:2000]
        nr.output, nr.state, nr.finished_at = {"message": message}, "succeeded", _now()
    else:
        raise ValueError(f"{kind} 节点需要相应的受信执行适配器，当前尚未安装")
    _event(session, run.id, _node_event_kind(nr.state), node_id=nr.id,
           detail={"node": nr.node_key, "state": nr.state})
    outbox.status = "done"
    await session.commit()
    if notify_close:
        from . import receipts
        await receipts.notify_on_close(session, task, task.owner_client_id)


def _restore_ai_route(executor: dict | None) -> tuple[str, str]:
    """Restore remote routing from persisted node facts and return the execution ref and Runner ID.

    """
    data = dict(executor or {})
    ref, runner_id = str(data.get("ref") or ""), str(data.get("runnerId") or "")
    if data.get("provider") == "runner" and ref and runner_id:
        from . import ai_remote
        ai_remote.remember(ref, runner_id)
    return ref, runner_id


async def recover_ai_output(
        session: AsyncSession, run: am.WorkflowRun, task: models.Task,
        source: am.NodeRun, status: dict, receipt: dict, actor: str = "system") -> am.NodeRun:
    """Recover validated outputs through a new successful attempt without rewriting old evidence.
    Permit only eligible failed AI nodes and rerun repository, policy, contract, and
    fixed-commit checks before accepting historical output.
    """
    ref = str(dict(source.executor or {}).get("ref") or "")
    key = f"{run.id}:{source.node_key}:recovered:{ref}"[:180]
    existing = (await session.execute(select(am.NodeRun).where(
        am.NodeRun.run_id == run.id, am.NodeRun.idempotency_key == key
    ).limit(1))).scalar_one_or_none()
    if existing is not None:
        if run.state in ("failed", "queued", "running"):
            run.state, run.error, run.finished_at = "running", "", None
            await session.commit()
            await _schedule(session, run)
        return existing

    if run.state != "failed":
        raise ValueError("只有失败的插件流程可以从历史 AI 会话恢复")
    version = await _version(session, run)
    definition = next((x for x in _nodes(version) if x.get("key") == source.node_key), None)
    if source.run_id != run.id or source.node_type not in ("ai", "ai_review") \
            or not definition or definition.get("type") != source.node_type:
        raise ValueError("这条历史会话不属于当前流程的 AI 节点")
    latest = await _latest_nodes(session, run.id)
    current = latest.get(source.node_key)
    max_attempts = int(dict(definition.get("retry") or {}).get("maxAttempts") or 1)
    terminal = bool(current and workflow_contracts.terminal_failure(current.output))
    if current is None or current.state not in _RETRYABLE \
            or (current.attempt < max_attempts and not terminal):
        raise ValueError("这个 AI 节点尚未耗尽自动重试，不能用历史产出越过当前执行")
    if any(row.state in _ACTIVE for row in latest.values()):
        raise ValueError("流程仍有节点在运行，暂时不能恢复历史产出")
    if not status.get("done") or status.get("error"):
        raise ValueError("历史 AI 会话没有正常完成")
    guard_error = _workspace_guard_error(status)
    if guard_error:
        raise ValueError("历史 AI 会话违反节点仓库边界：" + guard_error)
    policy_error = _execution_policy_error(status)
    if policy_error:
        raise ValueError("历史 AI 会话违反节点执行策略：" + policy_error)
    contract = workflow_contracts.evaluate(definition, status, receipt)
    if contract.get("missing"):
        raise ValueError("历史 AI 会话仍缺少节点约定的产出：" +
                         "、".join(contract["missing"][:8]))
    decision = await _completion_decision(session, task, source, contract)
    if decision.get("outcome") == "blocked":
        raise ValueError("历史 AI 会话已明确报告阻断，不能越过该结论恢复流程：" +
                         str(decision.get("summary") or ""))
    if receipt.get("missing") or int(status.get("artifactsDropped") or 0):
        raise ValueError("历史 AI 会话的产出仍未完整回传")
    attachments = list(status.get("attachments") or [])
    if not attachments and not status.get("artifactUrl") and not status.get("gitHead"):
        raise ValueError("历史 AI 会话没有可恢复的产出")
    try:
        git_delivery = await _verified_git_delivery(
            session, task, dict(source.executor or {}), ref, status, contract)
    except workflow_contracts.WorkflowContractError as exc:
        # Recovery is a transport-repair path, not a weaker completion path.  In
        # particular, an AI-reported branch/SHA must still resolve to a real
        # repository-backed ArtifactVersion before the DAG may continue.
        raise ValueError(str(exc)) from exc

    attempts = list((await session.execute(select(am.NodeRun).where(
        am.NodeRun.run_id == run.id, am.NodeRun.node_key == source.node_key
    ))).scalars().all())
    recovered = am.NodeRun(
        run_id=run.id, node_key=source.node_key, node_type="ai",
        attempt=max((x.attempt for x in attempts), default=0) + 1,
        state="succeeded", input={
            **dict(current.input or {}),
            "recovery": {"sourceNodeId": source.id, "sourceAttempt": source.attempt, "ref": ref},
        }, output={
            "ref": ref, "attachments": attachments,
            "artifactUrl": str(status.get("artifactUrl") or ""),
            "gitBranch": str(git_delivery.get("branch")
                             or status.get("gitBranch") or ""),
            "gitHead": str(git_delivery.get("commit")
                           or status.get("gitHead") or ""),
            "outputReceipt": contract,
            **({"gitDelivery": git_delivery} if git_delivery else {}),
            **({"decision": decision} if decision else {}),
            "recoveredFrom": {"nodeId": source.id, "attempt": source.attempt},
            "receipt": {"files": int(receipt.get("files") or 0),
                        "received": list(receipt.get("received") or [])},
        }, executor={**dict(source.executor or {}), "recoveredFromNodeId": source.id},
        idempotency_key=key, started_at=_now(), finished_at=_now())
    session.add(recovered)
    run.state, run.error, run.finished_at = "running", "", None
    await session.flush()
    _event(session, run.id, "node.recovered", node_id=recovered.id, actor=actor, detail={
        "node": recovered.node_key, "attempt": recovered.attempt,
        "sourceNodeId": source.id, "sourceAttempt": source.attempt, "ref": ref,
        "files": list(receipt.get("received") or []),
    })
    task_events.record(session, task.id, "plugin.recovered", {
        "runId": run.id, "node": recovered.node_key, "attempt": recovered.attempt,
        "sourceAttempt": source.attempt, "ref": ref,
        "files": list(receipt.get("received") or []),
    }, actor="SoduWork")
    await session.commit()
    await _schedule(session, run)
    return recovered


# Handle AI executions whose status can no longer be retrieved.
# An offline or replaced Runner must not leave a node running forever.
# Node timeout configuration alone cannot cover missing-status paths.
# Some declarations have no explicit timeout.
# A permanently running node would retain ownership of its task.
# It would also prevent retry actions that require a failed run.
# Provide a bounded failure path independent of node-specific configuration.
# Expire before the machine-stall reminder threshold.
# The suggested recovery actions must be usable when the reminder appears.
_AI_UNREACHABLE_GRACE_S = 15 * 60   # Grace interval for Runner restarts and temporary network changes.
_AI_UNREACHABLE_MIN_POLLS = 3       # Ignore isolated status misses across scheduler ticks.
# Agent exit, filesystem flush, Runner upload and workflow polling are not one
# atomic operation. A real review file arrived about two seconds after the node
# had already been failed. Give declared control files a short bounded settlement
# window; after it expires the strict output contract still fails as before.
_AI_OUTPUT_SETTLE_GRACE_S = 30
_AI_OUTPUT_SETTLE_MIN_POLLS = 2


def _unreachable_marks(run: am.WorkflowRun) -> dict:
    return dict(dict(run.context or {}).get("aiUnreachable") or {})


def _write_unreachable_marks(run: am.WorkflowRun, marks: dict) -> None:
    context = dict(run.context or {})
    context["aiUnreachable"] = marks
    run.context = context


def _forget_ai_unreachable(run: am.WorkflowRun, node_id: str) -> None:
    """Clear missing-status tracking when status becomes readable again."""
    marks = _unreachable_marks(run)
    if node_id in marks:
        marks.pop(node_id, None)
        _write_unreachable_marks(run, marks)


def _output_settle_marks(run: am.WorkflowRun) -> dict:
    return dict(dict(run.context or {}).get("aiOutputSettle") or {})


def _write_output_settle_marks(run: am.WorkflowRun, marks: dict) -> None:
    context = dict(run.context or {})
    if marks:
        context["aiOutputSettle"] = marks
    else:
        context.pop("aiOutputSettle", None)
    run.context = context


def _forget_output_settle(session: AsyncSession, run: am.WorkflowRun,
                          nr: am.NodeRun, *, recovered: bool = False) -> None:
    marks = _output_settle_marks(run)
    mark = dict(marks.pop(nr.id, {}) or {})
    if not mark:
        return
    _write_output_settle_marks(run, marks)
    if recovered:
        elapsed = max(0, int(_now().timestamp() - float(mark.get("since") or 0)))
        _event(session, run.id, "node.output_settled", node_id=nr.id, detail={
            "node": nr.node_key, "seconds": elapsed,
            "polls": int(mark.get("polls") or 0),
            "missing": list(mark.get("missing") or [])[:20],
        })


def _settle_missing(contract: dict, receipt: dict) -> list[str]:
    """Only declared file transport can be eventually consistent after exit."""
    labels = [str(item.get("label") or item.get("key") or item.get("path") or "output")
              for item in (contract.get("declared") or [])
              if item.get("kind") in {"file", "decision"}
              and item.get("required", True) and not item.get("ok")]
    labels.extend(str(value) for value in (receipt.get("missing") or []) if value)
    return list(dict.fromkeys(labels))[:20]


def _wait_for_output_settle(session: AsyncSession, run: am.WorkflowRun,
                            nr: am.NodeRun, ref: str, missing: list[str]) -> bool:
    """Persist a bounded terminal-output grace period across server workers."""
    if not missing:
        _forget_output_settle(session, run, nr, recovered=True)
        return False
    now = _now()
    marks = _output_settle_marks(run)
    mark = dict(marks.get(nr.id) or {})
    first = not mark
    since = float(mark.get("since") or now.timestamp())
    polls = int(mark.get("polls") or 0) + 1
    elapsed = max(0, int(now.timestamp() - since))
    if polls < _AI_OUTPUT_SETTLE_MIN_POLLS or elapsed < _AI_OUTPUT_SETTLE_GRACE_S:
        marks[nr.id] = {
            "since": since, "polls": polls, "missing": list(missing),
            "ref": str(ref or ""),
        }
        _write_output_settle_marks(run, marks)
        if first:
            _event(session, run.id, "node.output_settling", node_id=nr.id, detail={
                "node": nr.node_key, "graceSeconds": _AI_OUTPUT_SETTLE_GRACE_S,
                "missing": list(missing),
            })
        return True
    marks.pop(nr.id, None)
    _write_output_settle_marks(run, marks)
    _event(session, run.id, "node.output_settle_timeout", node_id=nr.id, detail={
        "node": nr.node_key, "seconds": elapsed, "polls": polls,
        "missing": list(missing),
    })
    return False


async def _ai_execution_lost(session: AsyncSession, run: am.WorkflowRun, nr: am.NodeRun,
                             ref: str, error: str) -> None:
    """Track unavailable status through a grace period, then fail as infrastructure. This blocks
    inappropriate implementation rework while enabling explicit retry or evidence recovery.
    """
    now = _now()
    marks = _unreachable_marks(run)
    mark = dict(marks.get(nr.id) or {})
    since = float(mark.get("since") or now.timestamp())
    polls = int(mark.get("polls") or 0) + 1
    elapsed = max(0, int(now.timestamp() - since))
    reason = (str(error or "").strip() or "执行机不在线")[:500]
    if polls < _AI_UNREACHABLE_MIN_POLLS or elapsed < _AI_UNREACHABLE_GRACE_S:
        marks[nr.id] = {"since": since, "polls": polls, "error": reason}
        _write_unreachable_marks(run, marks)
        return
    marks.pop(nr.id, None)
    _write_unreachable_marks(run, marks)
    _forget_output_settle(session, run, nr)
    nr.state, nr.error, nr.finished_at = "failed", (
        "这一关的执行机已经 %d 分钟读不到状态（%s），按执行机故障处理；"
        "执行机回来后可以在需求里点「重试这一关」" % (elapsed // 60, reason))[:1200], now
    nr.output = workflow_contracts.failure_output("infrastructure", executionLost={
        "seconds": elapsed, "polls": polls, "error": reason, "ref": str(ref or "")})
    cfg = await _node_config(session, run, nr.node_key)
    await _begin_rework(session, run, nr, stored_rework_policy(cfg, "onFailure"), nr.error)
    _event(session, run.id, "node.execution_lost", node_id=nr.id, detail={
        "node": nr.node_key, "seconds": elapsed, "polls": polls, "error": reason})


async def _poll_node(session: AsyncSession, run: am.WorkflowRun, nr: am.NodeRun) -> None:
    before = nr.state
    if scm_support.stop_legacy_watch(nr):
        return
    task = await session.get(models.Task, run.task_id)
    if task is None:
        nr.state, nr.error, nr.finished_at = "failed", "需求已不存在", _now()
        return
    if nr.state == "running" and nr.node_type in ("ai", "ai_review"):
        executor = dict(nr.executor or {})
        ref, _runner_id = _restore_ai_route(executor)
        # Restore provider and runnerId from persisted node state after Hub restart.
        # Avoid broadcast discovery or fallback to an unrelated global provider.
        ctx = await ai_exec.load(session)
        status = await asyncio.to_thread(ai_exec.status_sync, ctx, ref)
        if not status.get("ok"):
            # A temporary missing status may indicate Runner restart rather than lost execution.
            # Bound the grace period so tasks cannot remain locked indefinitely.
            await _ai_execution_lost(session, run, nr, ref, str(status.get("error") or ""))
            return
        _forget_ai_unreachable(run, nr.id)
        cfg = await _node_config(session, run, nr.node_key)
        timeout_seconds = int(cfg.get("timeoutSeconds") or 0)
        timed_out, elapsed_seconds = _node_timed_out(nr, timeout_seconds)
        if timed_out and not status.get("done"):
            stop_error = ""
            if status.get("running"):
                try:
                    await asyncio.to_thread(ai_exec.stop_sync, ctx, ref)
                except Exception as exc:  # noqa: BLE001 - timeout verdict remains authoritative
                    stop_error = (str(exc).strip() or type(exc).__name__)[:500]
            nr.state, nr.error, nr.finished_at = (
                "failed", f"AI 节点超过 {timeout_seconds} 秒运行上限，已停止并按本关策略处理", _now())
            nr.output = workflow_contracts.failure_output(
                "infrastructure", stopError=stop_error,
                timeout={"limitSeconds": timeout_seconds, "elapsedSeconds": elapsed_seconds})
            _forget_output_settle(session, run, nr)
            await _begin_rework(
                session, run, nr, stored_rework_policy(cfg, "onFailure"), nr.error)
            _event(session, run.id, "node.timed_out", node_id=nr.id, detail={
                "node": nr.node_key, "limitSeconds": timeout_seconds,
                "elapsedSeconds": elapsed_seconds, "stopError": stop_error,
            })
            return
        guard_error = _workspace_guard_error(status)
        policy_error = _execution_policy_error(status)
        if guard_error or policy_error:
            stop_error = ""
            if status.get("running"):
                try:
                    await asyncio.to_thread(ai_exec.stop_sync, ctx, ref)
                except Exception as exc:  # noqa: BLE001 - preserve verdict and audit stop failure
                    stop_error = (str(exc).strip() or type(exc).__name__)[:500]
            error = policy_error or guard_error
            key = "executionPolicyGuard" if policy_error else "workspaceGuard"
            nr.state, nr.error, nr.finished_at = "failed", error, _now()
            nr.output = workflow_contracts.failure_output(
                "execution_policy" if policy_error else "contract",
                stopError=stop_error,
                **{key: dict(status.get(key) or {})})
            _forget_output_settle(session, run, nr)
            cfg = await _node_config(session, run, nr.node_key)
            await _begin_rework(
                session, run, nr, stored_rework_policy(cfg, "onFailure"), nr.error)
            if nr.state != before:
                _event(session, run.id, "node.failed" if nr.state == "failed" else "node.waiting",
                       node_id=nr.id, detail={"node": nr.node_key, "state": nr.state,
                                              "error": nr.error, "stopError": stop_error})
            return
        receipt = {}
        if status.get("attachments") or status.get("artifactUrl"):
            receipt = await ai_exec.pull_artifacts(
                session, task.id, ctx, status, ref, settle=False)
        settled_contract = {}
        if (status.get("done") and not status.get("error")
                and not int(status.get("artifactsDropped") or 0)):
            version = await _version(session, run)
            definition = next((x for x in _nodes(version)
                               if x.get("key") == nr.node_key), None)
            settled_contract = workflow_contracts.evaluate(definition, status, receipt)
            settle_missing = _settle_missing(settled_contract, receipt)
            if _wait_for_output_settle(
                    session, run, nr, ref, settle_missing):
                return
            if _git_delivery_pending(status, settled_contract):
                # Git identity is collected independently from declared files.
                # Keep waiting while that non-blocking collector owns the lock.
                return
        elif status.get("done"):
            # Runtime errors and explicit truncation are authoritative terminal
            # failures; an old file-settlement mark must not delay them.
            _forget_output_settle(session, run, nr)
        if status.get("done"):
            if status.get("error"):
                nr.state, nr.error = "failed", str(status.get("error"))[:1200]
            elif receipt.get("missing") or int(status.get("artifactsDropped") or 0):
                missing = list(receipt.get("missing") or [])
                detail = ("；缺少：" + "、".join(missing[:8])) if missing else ""
                nr.state, nr.error = "failed", (
                    "AI 已完成，但产出没有完整回传到 SoduWork" + detail + "，将按节点策略重试")
            else:
                version = await _version(session, run)
                definition = next((x for x in _nodes(version)
                                   if x.get("key") == nr.node_key), None)
                contract = settled_contract or workflow_contracts.evaluate(
                    definition, status, receipt)
                if _git_delivery_pending(status, contract):
                    # A concurrent task-page/status poll is still resolving the
                    # exact remote branch and commit. This is a transient
                    # evidence state, not a missing-delivery verdict. Leave the
                    # node running; the next workflow poll will evaluate the
                    # completed, cached Git identity.
                    return
                decision = {}
                if not contract.get("missing"):
                    try:
                        decision = await _completion_decision(session, task, nr, contract)
                    except workflow_contracts.WorkflowContractError as exc:
                        nr.state, nr.error, nr.output = (
                            "failed", str(exc)[:1200],
                            workflow_contracts.failure_output(
                                exc.failure_kind, outputReceipt=contract))
                if contract.get("missing"):
                    nr.state, nr.error, nr.output = (
                        "failed",
                        "AI 已完成，但没有交付节点约定的产出：" +
                        "、".join(contract["missing"][:8]),
                        workflow_contracts.failure_output("contract", outputReceipt=contract))
                elif nr.state == "failed":
                    pass
                elif decision.get("outcome") == "blocked":
                    next_action = str(decision.get("nextAction") or "")
                    message = str(decision.get("summary") or "本关存在阻断")
                    if next_action:
                        message += "；下一步：" + next_action
                    # Use workflow_contracts.blocked_failure_kind for reasonCode classification.
                    # Unreproducible or unsafe work requires human judgment, not generic configuration repair.
                    failure_kind = workflow_contracts.blocked_failure_kind(
                        decision.get("reasonCode"))
                    nr.state, nr.error, nr.output = (
                        "failed", message[:1200],
                        workflow_contracts.failure_output(
                            failure_kind, decision=decision, outputReceipt=contract))
                else:
                    try:
                        git_delivery = await _verified_git_delivery(
                            session, task, executor, ref, status, contract)
                    except workflow_contracts.WorkflowContractError as exc:
                        nr.state, nr.error, nr.output = (
                            "failed", str(exc)[:1200],
                            workflow_contracts.failure_output(
                                exc.failure_kind, outputReceipt=contract))
                    no_progress = {}
                    if nr.state != "failed" and nr.node_type == "ai":
                        no_progress = await _unchanged_rework_delivery(
                            session, nr, git_delivery)
                    if nr.state != "failed" and no_progress:
                        nr.state, nr.error, nr.output = (
                            "failed",
                            "AI 返修已结束，但远端提交没有变化；平台不会把‘只复核未修改’"
                            "当成返修完成。请按审查意见实际修改、提交并推送后重试。",
                            workflow_contracts.failure_output(
                                "contract", outputReceipt=contract,
                                gitDelivery=git_delivery, noProgress=no_progress))
                    if nr.state != "failed":
                        nr.state, nr.output = "succeeded", {
                            "ref": ref, "attachments": status.get("attachments") or [],
                            "artifactUrl": status.get("artifactUrl") or "",
                            "gitBranch": str(git_delivery.get("branch")
                                             or status.get("gitBranch") or ""),
                            "gitHead": str(git_delivery.get("commit")
                                           or status.get("gitHead") or ""),
                            "outputReceipt": contract,
                            "executionPolicyGuard": dict(
                                status.get("executionPolicyGuard") or {}),
                            **({"gitDelivery": git_delivery} if git_delivery else {}),
                            **({"decision": decision} if decision else {})}
                    if (nr.state != "failed" and nr.node_type == "ai_review" and
                            workflow_contracts.ai_review_requires_code(version.workflow, definition)):
                        try:
                            report = await workflow_inputs.code_review_report(
                                session, task.id, nr.started_at)
                            nr.output = {**dict(nr.output or {}), "review": report}
                            if report["verdict"] == "changes_requested":
                                findings = [
                                    f"[{x['severity']}] {x['file'] or '代码'}"
                                    + (f":{x['line']}" if x.get("line") else "")
                                    + f"：{x['message']}"
                                    for x in report.get("findings") or []
                                ]
                                nr.state = "failed"
                                nr.error = (report["summary"] +
                                            ("\n" + "\n".join(findings) if findings else ""))[:1200]
                            else:
                                artifact = await release_control.latest_artifact(
                                    session, task.id, stream="delivery")
                                if artifact is None:
                                    raise ValueError("AI 代码审查找不到固定代码版本")
                                attestation = await release_control.record_ai_review(
                                    session, task, artifact, report, source={
                                        "runId": run.id, "nodeId": nr.id,
                                        "node": nr.node_key, "ref": ref,
                                        "provider": str(executor.get("provider") or ""),
                                        "runnerId": str(executor.get("runnerId") or ""),
                                    })
                                nr.output = {**dict(nr.output or {}),
                                             "artifactVersionId": artifact.id,
                                             "attestation": attestation}
                        except Exception as exc:  # noqa: BLE001
                            nr.state = "failed"
                            nr.error = str(exc)[:1200]
            nr.finished_at = _now()
    elif nr.state in ("waiting_external", "waiting_human") \
            and nr.node_type == "deploy_chain":
        status = await deployments.chain_status(session, task)
        nr.output = status
        if not status.get("ok") or status.get("failed"):
            nr.state, nr.error, nr.finished_at = (
                "failed", str(status.get("error") or "Enterprise release chain failed")[:1200],
                _now())
        elif status.get("complete"):
            nr.state, nr.error, nr.finished_at = "succeeded", "", _now()
        elif status.get("pendingAcceptance"):
            nr.state, nr.error = "waiting_human", ""
        else:
            nr.state = "waiting_external"
    elif nr.state == "waiting_human":
        req_id = str((nr.output or {}).get("requestId") or "")
        req = await session.get(am.ApprovalRequest, req_id) if req_id else None
        if req and req.status == "cancelled" and (req.context or {}).get("withdrawnBy"):
            nr.state, nr.error, nr.finished_at = "failed", "审批已撤回，继续前需要重新发起审批", _now()
            nr.output = {**(nr.output or {}), "failureKind": "escalation"}
        elif req and req.status in ("approved", "rejected", "cancelled"):
            if req.status != "approved":
                decisions = await release_control.decisions_for(session, req.id)
                feedback = next((x.note for x in reversed(decisions)
                                 if x.decision == "reject" and x.note), "人工环节未通过")
                cfg = await _node_config(session, run, nr.node_key)
                if not await _begin_rework(
                        session, run, nr, stored_rework_policy(cfg, "onReject"), feedback):
                    nr.state, nr.error, nr.finished_at = "failed", feedback[:1200], _now()
            elif nr.node_type == "deploy":
                # Approval authorizes deployment but does not prove it happened.
                # Wait for actual execution, checks, and any rollback before marking the node complete.
                env_id = str((nr.output or {}).get("environmentId") or req.environment_id or "")
                result = await deployments.request_environment(session, task, env_id, "SoduWork")
                if not result.get("ok"):
                    nr.state, nr.error, nr.finished_at = (
                        "failed", str(result.get("error") or "审批通过后部署排队失败")[:1200], _now())
                elif result.get("pendingApproval"):
                    # Keep waiting on the same version and environment until the request takes effect.
                    nr.output = {**result, "environmentId": env_id,
                                 "requestId": str((result.get("request") or {}).get("id") or req.id)}
                else:
                    nr.state, nr.output = "waiting_external", {**result, "environmentId": env_id}
            elif nr.node_type == "merge":
                # Renewed merge approval only authorizes the operation.
                # Return the node to the queue so a later tick performs the merge.
                nr.state, nr.error = "queued", ""
                session.add(am.WorkflowOutbox(
                    run_id=run.id, node_run_id=nr.id, topic="node.execute",
                    payload={"nodeKey": nr.node_key, "attempt": nr.attempt, "reauth": True}))
            else:
                nr.state, nr.error, nr.finished_at = "succeeded", "", _now()
    elif nr.state == "waiting_external" and nr.node_type in ("quality", "script"):
        # Script and quality nodes share Runner execution and status reconciliation.
        runner = runner_hub.get(str((nr.executor or {}).get("runnerId") or ""))
        if runner is None:
            nr.error = "执行这一关的 Runner 暂时离线，等待恢复"
        else:
            result = await asyncio.to_thread(
                runner_hub.call_sync, runner, "quality.status", {"runId": nr.id}, 30)
            if result.get("ok"):
                prior = dict(nr.output or {})
                quality_result = dict(result.get("result") or {})
                nr.output = {**prior, "state": result.get("state"),
                             "checks": list(quality_result.get("checks") or []),
                             "commit": quality_result.get("commit") or prior.get("commit") or "",
                             "log": str(result.get("log") or "")[-12000:]}
                nr.error = str(result.get("error") or "")[:1200]
                if result.get("state") == "succeeded":
                    nr.state, nr.finished_at = "succeeded", _now()
                elif result.get("state") == "failed":
                    nr.state, nr.finished_at = "failed", _now()
                    # Repository credential failures are configuration failures, not reasons to retry code implementation.
                    kind = str(result.get("failureKind") or
                               quality_result.get("failureKind") or "")
                    if kind not in {"configuration", "authorization", "infrastructure",
                                    "contract", "escalation"}:
                        kind = _quality_failure_kind(
                            (nr.error or "") + " " + str((nr.output or {}).get("log") or ""))
                    if kind:
                        nr.output = {
                            **dict(nr.output or {}), "failureKind": kind,
                            "failurePath": str(result.get("failurePath") or "")[:80],
                        }
            else:
                output = dict(nr.output or {})
                misses = int(output.get("statusMisses") or 0) + 1
                nr.output = {**output, "statusMisses": misses}
                nr.error = str(result.get("error") or "读取质量门禁状态失败")[:1200]
                if misses >= 4:
                    nr.state, nr.finished_at = "failed", _now()
                    # Persistent missing gate status indicates an executor or transport failure.
                    # Allow bounded same-gate infrastructure retries.
                    # Do not roll back to implementation for missing executor status.
                    nr.output = {**nr.output, "failureKind": "infrastructure"}
    elif nr.state == "waiting_external" and nr.node_type == "deploy":
        ids = [x.get("id") for x in (nr.output or {}).get("runs") or [] if x.get("id")]
        rows = [await session.get(am.DeploymentRun, x) for x in ids]
        if rows and all(x and x.state == "succeeded" for x in rows):
            nr.state, nr.finished_at = "succeeded", _now()
        elif any(x and x.state in ("failed", "rolled_back", "rollback_failed") for x in rows):
            nr.state, nr.error, nr.finished_at = "failed", "环境发布失败或已回滚", _now()
            # Failures before deployment commands begin are infrastructure failures.
            # Classify them so rework cannot rewrite code to fix a connectivity problem.
            kind = deployments._failure_kind([x for x in rows if x is not None])
            if kind:
                nr.output = {**dict(nr.output or {}), "failureKind": kind}
    if nr.state == "failed":
        cfg = await _node_config(session, run, nr.node_key)
        evidence = _rework_evidence(nr)
        await _begin_rework(
            session, run, nr, stored_rework_policy(cfg, "onFailure"), evidence)
    if nr.state != before:
        _event(session, run.id, "node.succeeded" if nr.state == "succeeded" else
               "node.failed" if nr.state == "failed" else "node.waiting",
               node_id=nr.id, detail={"node": nr.node_key, "state": nr.state,
                                      "error": nr.error or ""})


async def reconcile_terminal_execution(
        session: AsyncSession, workflow_run_id: str, node_run_id: str,
        ref: str) -> dict:
    """Advance one workflow immediately when its Runner reports a terminal session.

    Runner events are the fast path; the five-second scan remains a repair path. A
    database lease keeps this safe when several Hub instances receive the same
    terminal snapshot or race the periodic scanner.
    """
    run_id = str(workflow_run_id or "")
    node_id = str(node_run_id or "")
    execution_ref = str(ref or "")
    if not run_id or not node_id or not execution_ref:
        return {"ok": False, "retry": False, "reason": "missing-target"}

    try:
        lease = await resource_leases.acquire(
            session, "workflow-run", run_id, owner=_WORKFLOW_OWNER,
            ttl_seconds=_WORKFLOW_LEASE_SECONDS,
            detail={"phase": "terminal-event", "nodeRunId": node_id})
    except resource_leases.LeaseBusy:
        return {"ok": False, "retry": True, "reason": "workflow-busy"}

    try:
        run = await session.get(am.WorkflowRun, run_id)
        nr = await session.get(am.NodeRun, node_id)
        if run is None or nr is None or nr.run_id != run_id:
            return {"ok": True, "idempotent": True, "reason": "missing-workflow"}
        if run.state not in ("running", "queued", "waiting_human", "waiting_external"):
            return {"ok": True, "idempotent": True,
                    "runState": run.state, "nodeState": nr.state}
        if nr.state != "running" or nr.node_type not in ("ai", "ai_review"):
            return {"ok": True, "idempotent": True,
                    "runState": run.state, "nodeState": nr.state}
        stored_ref, _runner_id = _restore_ai_route(nr.executor)
        if stored_ref and stored_ref != execution_ref:
            return {"ok": True, "idempotent": True, "reason": "superseded",
                    "runState": run.state, "nodeState": nr.state}

        await _poll_node(session, run, nr)
        await session.commit()
        node_state = str(nr.state or "")
        advanced = node_state != "running"
        if advanced:
            await _schedule(session, run)
            await session.refresh(run)
        return {
            "ok": advanced,
            "retry": not advanced,
            "advanced": advanced,
            "reason": "" if advanced else "terminal-not-visible-yet",
            "runState": str(run.state or ""),
            "nodeState": node_state,
        }
    except Exception:
        await session.rollback()
        raise
    finally:
        try:
            await resource_leases.release(session, lease)
        except Exception as exc:  # noqa: BLE001 - periodic repair remains available
            await session.rollback()
            log.warning("release terminal workflow lease failed: %s", type(exc).__name__)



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
        run_ids = list((await session.execute(select(am.WorkflowRun.id).where(
            am.WorkflowRun.state.in_(("running", "queued", "waiting_human", "waiting_external"))
        ).order_by(am.WorkflowRun.created_at).limit(100))).scalars().all())
        stalled = polled = 0
        for run_id in run_ids:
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
                run = await session.get(am.WorkflowRun, run_id)
                if run is None or run.state not in (
                        "running", "queued", "waiting_human", "waiting_external"):
                    continue
                latest = await _latest_nodes(session, run.id)
                for nr in latest.values():
                    if nr.state in ("running", "waiting_human", "waiting_external"):
                        await _poll_node(session, run, nr)
                await session.commit()
                await _schedule(session, run)
                stalled += await _watch_stalled(session, run)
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
                "runs": len(run_ids), "polled": polled,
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


async def tick_loop() -> None:
    from ..db import SessionLocal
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
