"""Workflow executors and rework entry points.

Moved verbatim out of workflow_engine (move-only discipline) so the engine
facade stays small; workflow_engine re-exports these names, so existing
internal callers keep working unchanged.
"""
from __future__ import annotations

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import automation_models as am
from .. import models
from . import (agent_route_selection, ai_exec, ai_prompts, environment_service,
               execution_policy, managed_delivery_context, plugin_runtime, preflight_evidence,
               release_control,
               optional_internal_features, runner_hub,
               task_assignment, task_code_targets, task_events, workflow_context,
               workflow_contracts, workflow_inputs)
from .runner_quality import _CONFIGURATION_HINTS as _GIT_AUTH_HINTS  # noqa: E402
from .runner_quality import _INFRASTRUCTURE_HINTS as _QUALITY_INFRA_HINTS  # noqa: E402
from .workflow_delivery import (
    _REWORK_FEEDBACK_MAX,
    _continuation_remote_branch,
    _repo_flow_context,
    _workspace_base_ref,
)
from .workflow_runs import _event, _now, execution_route
from .workflow_states import (
    _RunnerCapacityBusy,
    _latest_nodes,
    _nodes,
    _version,
)

# Compatibility aliases for focused tests and older internal callers.
_all_files = workflow_inputs.all_files
_plugin_skills = workflow_inputs.plugin_skills


async def _execute_ai(session: AsyncSession, run: am.WorkflowRun, nr: am.NodeRun,
                      node: dict, task: models.Task, version: am.PluginVersion) -> None:
    cfg = dict(node.get("config") or {})
    code_review = (nr.node_type == "ai_review" and
                   workflow_contracts.ai_review_requires_code(version.workflow, node))
    if nr.node_type == "ai_review" and not code_review and not any(
            output.get('kind') == 'decision' and output.get('required', True)
            for output in workflow_contracts.outputs_of(node)):
        raise workflow_contracts.WorkflowContractError(
            '文件复核节点必须声明必交的 decision 结论，不能仅凭文字报告自动通过')
    selected_capabilities = plugin_runtime.node_capabilities(
        node, dict(version.capability_report or {}))
    ctx = await ai_exec.load(session, force=True)
    ctx = ai_exec.with_client_runner_scope(ctx, str(task.owner_client_id or ""))
    ctx = await ai_exec.with_task_git(session, ctx, task)
    binding = await session.get(am.PluginBinding, run.binding_id)
    bind_cfg = dict((binding.config if binding else {}) or {})
    project_defaults = await task_assignment.project_route(session, task.project_id)
    bind_cfg = task_assignment.apply_project_agent_default(
        bind_cfg, project_defaults, nr.node_key)
    route = execution_route(run.context or {}, bind_cfg, cfg, nr.node_key)
    kind = route["agentKind"]
    from . import agent_execution_options, model_catalog
    gateway_model = route.get("modelSource") == "catalog" and kind in agent_execution_options.GATEWAY_MODEL_KINDS
    if gateway_model:
        llm = await model_catalog.resolve(session, None, route["model"])
        if not llm:
            raise workflow_contracts.WorkflowConfigurationError(
                f"模型「{route['model']}」当前不可用，请重新选择可用模型")
        ctx = ai_exec.with_llm(ctx, llm)
    # Prefer the previous executor for rework to retain workspace, credentials, and toolchain continuity.
    # Honor an explicit executor change instead of pinning back to the old machine.
    sticky = None if route.get("manual") else await _same_runner_as_ai(session, run)
    required = ai_exec.required_capabilities(task, {
        "requiredAgentCapabilities": selected_capabilities["runtime"],
    })
    runner_tags = list(route.get("runnerTags") or [])
    selection = await asyncio.to_thread(
        agent_route_selection.resolve_sync, ctx, kind, task.owner_client_id or "",
        sticky.id if sticky is not None else "", required, runner_tags,
        route.get("fallbackMode") or "best-effort", route.get("model") or "", gateway_model=gateway_model)
    picked = selection.get("agent")
    fallback_kind = str(selection.get("fallbackKind") or "")
    relaxed_tags = [str(x) for x in (selection.get("relaxedTags") or [])]
    if picked is None:
        model_errors = list(selection.get("modelErrors") or [])
        if model_errors:
            raise workflow_contracts.WorkflowConfigurationError(model_errors[0])
        suffix = ("（需要标签：" + "、".join(runner_tags) + "）") if runner_tags else ""
        raise ValueError(
            "没有满足本关要求的 AI 执行机" + suffix +
            "；请让具备本关能力的 Runner 上线，或调整节点的 Agent、标签和降级策略")
    if route["model"]:
        ctx = ai_exec.with_model(ctx, route["model"])
    extra = await ai_exec.collect_task_context(session, task.id)
    feedback = str((nr.input or {}).get("reworkFeedback") or "").strip()
    prompt = str(cfg.get("prompt") or "")[:12000] + "\n\n【插件输入】\n" + str(run.input or {})
    handoff = workflow_context.dependency_handoff(
        nr.input or {}, list(node.get("inputs") or []))
    if handoff["prompt"]:
        prompt += "\n\n" + handoff["prompt"]
    nr.input = {**dict(nr.input or {}),
                "resolvedInputs": handoff["resolvedInputs"],
                "contextSnapshot": handoff["snapshot"]}
    instruction = str(dict(run.context or {}).get("instruction") or "").strip()
    if instruction:
        prompt += "\n\n【本次补充要求】\n" + instruction
    readiness_prompt = managed_delivery_context.prompt(
        dict(run.context or {}).get("deliveryReadiness"))
    if readiness_prompt:
        prompt += "\n\n" + readiness_prompt
    evidence_prompt = preflight_evidence.prompt(cfg.get("preflightEvidenceMode"))
    if evidence_prompt:
        prompt += "\n\n" + evidence_prompt
    if feedback:
        prompt += ("\n\n【自动返修要求 · 必须逐条解决】\n" + feedback +
                   "\n继续使用当前工程目录，不要重新初始化项目，不要向用户提问。")
    if feedback:
        prompt += (
            "\n\n【返修提交约束 · 平台会按远端提交强制校验】\n"
            "只要审查反馈要求修改代码，就必须实际修改文件、提交并推送新的提交；"
            "不得仅复核旧实现后原样交付。先完成全部修改再收口，完整验证交给后续质量节点。"
            "不得把 DSML、tool XML、工具调用参数或‘正在修改’之类旁白当成交付结果。"
        )
    policy = execution_policy.normalize(cfg.get("executionPolicy"), nr.node_key)
    if policy:
        prompt += "\n\n" + execution_policy.prompt(policy)
    runtime_secrets = await plugin_runtime.resolve_secret_sources(
        session, binding, selected_capabilities["secrets"])
    extra.update({
        "brief": prompt,
        "pluginRunId": run.id, "pluginNode": nr.node_key,
        "skills": await _plugin_skills(session, version, selected_capabilities["skills"]),
        "networkAllowed": selected_capabilities["network"],
        "requiredAgentCapabilities": selected_capabilities["runtime"],
    })
    extra["agentExecution"] = agent_execution_options.runtime_options(
        selection["resolvedKind"] if gateway_model else kind,
        route.get("model") or "", route.get("reasoningEffort") or "")

    extra['bindingId'] = run.binding_id
    if runtime_secrets:
        extra["runtimeSecrets"] = runtime_secrets
    required_mcp = selected_capabilities["mcpServers"]
    tool_grants = plugin_runtime.required_mcp_tools(binding, required_mcp) \
        if required_mcp else {}
    nr.input = {**dict(nr.input or {}), "capabilitySnapshot": {
        "skills": selected_capabilities["skills"],
        "mcpServers": selected_capabilities["mcpServers"],
        "mcpTools": tool_grants,
        "secrets": selected_capabilities["secrets"],
        "runtime": selected_capabilities["runtime"],
        "network": selected_capabilities["network"],
    }}
    if policy:
        extra["executionPolicy"] = policy
    if required_mcp:
        from . import mcp_servers
        _, payload = await mcp_servers.runtime_for_dispatch(
            session, required_mcp, scope=version.id, materialize=False)
        extra["mcpConfig"] = plugin_runtime.apply_mcp_tools(payload, tool_grants)
    repo = await task_code_targets.repo_view(session, task)
    delivery_mode = workflow_contracts.delivery_mode(node, bool(repo))
    extra["deliveryMode"] = delivery_mode
    if repo:
        dev_flow = await ai_prompts.resolve(session, repo) \
            if delivery_mode in ("git", "mixed") else {}
        extra["repo"] = {"id": repo.id, "name": repo.name, "localDir": repo.local_dir,
                         "gitUrl": repo.git_url, "branch": repo.default_branch,
                         "path": repo.ai_work_dir or repo.server_dir or "",
                         # Use Gerrit-specific refs/for instructions and change tracking where configured.
                         "scm": getattr(repo, "scm", "") or "",
                         "gerritBase": getattr(repo, "gerrit_base", "") or "",
                         **_repo_flow_context(delivery_mode, dev_flow)}
    continuation = {}
    if repo and feedback and delivery_mode in ("git", "mixed"):
        artifact = await release_control.latest_artifact(session, task.id, stream="delivery")
        if artifact is not None and artifact.kind == "code" and artifact.commit_sha:
            continuation_branch, continuation_target = _continuation_remote_branch(
                artifact, repo, task.id, dev_flow)
            continuation = {
                "artifactVersionId": artifact.id,
                "commit": str(artifact.commit_sha),
                "branch": continuation_branch,
                "target": continuation_target,
            }
            extra["codeContinuation"] = continuation
    if code_review:
        artifact = await release_control.latest_artifact(session, task.id, stream="delivery")
        if artifact is None or artifact.kind != "code" or not artifact.commit_sha:
            raise ValueError("AI 代码审查找不到开发节点提交的固定代码版本")
        extra["codeReviewTarget"] = {
            "artifactVersionId": artifact.id, "checksum": artifact.checksum,
            "commit": artifact.commit_sha, "branch": artifact.branch,
            "target": artifact.target,
        }
        extra["brief"] += (
            "\n\n【本次代码审查锁定版本】\n"
            f"只审查提交 {artifact.commit_sha}（{artifact.branch} → {artifact.target}）。"
            "不得修改、提交或合并代码；结论必须写入本轮新的 code-review.json。"
        )
    extra["expectedOutputs"] = workflow_contracts.outputs_of(node)
    decision_instructions = workflow_contracts.decision_prompt(node)
    if decision_instructions:
        extra["brief"] += "\n\n" + decision_instructions
    if nr.node_type == 'ai_review' and not code_review:
        extra["brief"] += ('\n这是独立文件复核，不是代码审查。不修改上游成果，'
                           '请实际读取原始材料和上游产出，只写本关结论；人工验收留给后续确认卡。')
    extra["pluginNodeName"] = str(node.get("name") or nr.node_key)
    if repo:
        # Every AI workflow node gets a task-attempt-local worktree.  File-delivery nodes
        # additionally receive an outputs-only mutation contract enforced by the Runner.
        base_ref = _workspace_base_ref(
            repo, extra.get("codeReviewTarget"), continuation)
        extra["workspacePolicy"] = {
            "isolated": True,
            "isolationKey": f"{run.id}:{nr.node_key}:{nr.attempt}",
            "baseRef": base_ref,
            "mutation": ("outputs-only" if extra["deliveryMode"] == "files" else "write"),
        }
    # Historical workflow outputs remain append-only for audit, but they must not
    # all be replayed into the next model turn. A reviewer must produce a fresh
    # report, and rework already receives current findings as structured context;
    # replaying every old code-review.json exhausted Pi before it could commit.
    input_exclusions = ({"code-review.json"}
                        if nr.node_type in {"ai", "ai_review"} else set())
    extra = await ai_exec.with_project_context(session, extra, task, repo)
    dispatch_files = await _all_files(
        session, task.id, exclude_names=input_exclusions)
    result = await asyncio.to_thread(
        ai_exec.dispatch_sync, ctx, task, dispatch_files, picked, extra)
    if not result.get("ok"):
        if str(result.get("code") or "") == "RUNNER_AT_CAPACITY":
            raise _RunnerCapacityBusy(
                str(result.get("error") or "Runner is at capacity"),
                result.get("capacity"))
        error = str(result.get("error") or "AI 节点没能启动")
        # Repository preparation failures are configuration or access problems, not reasons to rewrite code.
        if _quality_failure_kind(error) or "代码账号或令牌不对" in error:
            raise workflow_contracts.WorkflowConfigurationError(error)
        raise ValueError(error)
    output = dict(nr.output or {})
    output.pop("scheduling", None)
    nr.output = output
    nr.state, nr.started_at = "running", _now()
    resolved_kind = ("local:" + str(result.get("assigneeCli") or "")) \
        if result.get("assigneeCli") else (fallback_kind or kind)
    requested = {"agentKind": kind, "model": route.get("model") or "",
                 "reasoningEffort": route.get("reasoningEffort") or "",
                 "runnerTags": runner_tags, "fallbackMode": route.get("fallbackMode")}
    resolved = {"agentKind": resolved_kind,
                "model": result.get("model") or route.get("model") or "",
                "assigneeId": result.get("assigneeId") or "",
                "reasoningEffort": (result.get("reasoningEffort")
                                    or route.get("reasoningEffort") or ""),
                "runnerId": result.get("runnerId") or "", "host": result.get("host") or ""}
    nr.executor = {"kind": "ai", "ref": result.get("issueId") or "",
                   "provider": result.get("provider") or "", "runnerId": result.get("runnerId") or "",
                   "host": result.get("host") or "", "assignee": result.get("assigneeName") or kind,
                   "requested": requested, "resolved": resolved,
                   **({"fallbackReason": "指定底座不可用，按节点策略自动替换"}
                      if fallback_kind else {}),
                   # Record fallback from declared preferred tags so execution provenance remains auditable.
                   **({"relaxedTags": relaxed_tags,
                       "relaxedReason": "没有带声明标签的在线执行机，已放宽到满足能力的执行机"}
                      if relaxed_tags else {})}
    _record_ai_dispatch(session, task, run, nr, result, kind)
    from . import execution_sessions
    await execution_sessions.record_dispatch(
        session, task, result, workflow_run_id=run.id, node_run_id=nr.id)
    task_events.record(session, task.id, "plugin.node_started",
                       {"runId": run.id, "node": nr.node_key, **nr.executor}, actor="SoduWork")


def _record_ai_dispatch(session: AsyncSession, task: models.Task, run: am.WorkflowRun,
                        nr: am.NodeRun, result: dict, kind: str) -> None:
    """Record plugin dispatch through the shared AI timeline so consoles, terminals, and output
    ingestion recognize the session.
    """
    task_events.record(session, task.id, ai_exec.EV_DISPATCHED, {
        "ref": result.get("issueId") or "", "issueId": result.get("issueId") or "",
        "identifier": result.get("identifier") or "", "url": result.get("url") or "",
        "by": "SoduWork 插件", "provider": result.get("provider") or "",
        "runnerId": result.get("runnerId") or "", "host": result.get("host") or "",
        "assigneeId": result.get("assigneeId") or kind,
        "assigneeType": result.get("assigneeType") or "agent",
        "assigneeName": result.get("assigneeName") or kind,
        "assigneeCli": result.get("assigneeCli") or "", "files": result.get("files") or 0,
        "model": result.get("model") or "",
        "reasoningEffort": result.get("reasoningEffort") or "",
        "plugin": {"runId": run.id, "nodeId": nr.id, "node": nr.node_key},
    }, actor="SoduWork")


async def _same_runner_as_ai(session: AsyncSession, run: am.WorkflowRun):
    """Prefer the implementation node's online executor for quality and script gates, avoiding
    unnecessary clones and mismatched credentials or toolchains.
    """
    rows = list((await session.execute(select(am.NodeRun).where(
        am.NodeRun.run_id == run.id, am.NodeRun.node_type.in_(("ai", "ai_review"))
    ).order_by(am.NodeRun.created_at.desc()).limit(6))).scalars().all())
    for row in rows:
        rid = str(dict(row.executor or {}).get("runnerId") or "")
        if rid:
            runner = runner_hub.get(rid)
            if runner is not None:
                return runner
    return None


# Reuse runner_quality's failure classification instead of duplicating it in the engine.
# Separate classification tables can diverge when runtime diagnostics change.
# Preserve infrastructure classification instead of incorrectly triggering code rework.
from .runner_quality import _CONFIGURATION_HINTS as _GIT_AUTH_HINTS  # noqa: E402
from .runner_quality import _INFRASTRUCTURE_HINTS as _QUALITY_INFRA_HINTS  # noqa: E402


def _quality_failure_kind(text: str) -> str:
    low = (text or "").lower()
    if any(x in low for x in _GIT_AUTH_HINTS):
        return "configuration"
    if any(x in low for x in _QUALITY_INFRA_HINTS):
        return "infrastructure"
    return ""


def _workflow_runner_tags(version: am.PluginVersion | None) -> list[str]:
    """Return the stable deduplicated union of runnerTags declared by AI nodes in the workflow."""
    out: list[str] = []
    for node in _nodes(version) if version is not None else []:
        if str(node.get("type") or "") not in ("ai", "ai_review"):
            continue
        for tag in list(dict(node.get("config") or {}).get("runnerTags") or []):
            tag = str(tag or "").strip().lower()
            if tag and tag not in out:
                out.append(tag)
    return out


async def _start_quality(session: AsyncSession, run: am.WorkflowRun, task: models.Task,
                         nr: am.NodeRun, node: dict) -> None:
    hygiene = optional_internal_features.hygiene_requested(node.get("config"))
    repo = await task_code_targets.repo_view(session, task)
    if repo is None:
        raise ValueError("质量门禁需要需求绑定代码工程")
    artifact = await release_control.latest_artifact(session, task.id, stream="delivery")
    if artifact is None or artifact.kind != "code" or not artifact.commit_sha:
        # Missing repository URL or target branch is a configuration failure.
        # Only a configured repository without an immutable output indicates missing implementation delivery.
        # server_dir is optional; the normal path uses a Runner's clean workspace.
        from . import code_delivery
        if await code_delivery.repo_for(session, task) is None:
            raise workflow_contracts.WorkflowConfigurationError(
                "工程还没配好代码仓库地址和目标分支，质量门禁认不到代码交付；"
                "在管理端补配后从这一关重试即可，不需要重跑开发")
        raise ValueError("质量门禁找不到开发节点交付的固定代码版本")
    if not (repo.git_url or "").strip() or not (artifact.branch or "").strip():
        raise ValueError("固定代码版本缺少仓库地址或工作分支，无法做隔离验证")
    allowed_clients = await environment_service.task_runner_clients(session, task)
    allowed_orgs = await environment_service.task_runner_orgs(session, task)
    quality_required = ["repository", "terminal"]





    preferred_tags = _workflow_runner_tags(await _version(session, run))
    runner = None
    if preferred_tags:
        runner = runner_hub.pick_by_tags(
            preferred_tags, task.owner_client_id or "", allowed_clients,
            quality_required, allowed_org_ids=allowed_orgs)
    sticky_runner = await _same_runner_as_ai(session, run)
    if runner is None:
        runner = (sticky_runner if sticky_runner is not None and
                  runner_hub.in_scope(sticky_runner, allowed_clients, allowed_orgs) and
                  runner_hub.supports_capabilities(sticky_runner, quality_required) else None)
    runner = runner or runner_hub.pick_for(
        task.owner_client_id or "", allowed_client_ids=allowed_clients,
        required_capabilities=quality_required, allowed_org_ids=allowed_orgs)
    if runner is None:
        raise ValueError("没有可用的 Runner 执行质量门禁")
    binding = await session.get(am.PluginBinding, run.binding_id)
    binding_commands = list(dict((binding.config if binding else {}) or {}).get(
        "qualityCommands") or [])
    owner = await session.get(models.Client, str(task.owner_client_id or ""))
    from . import code_creds
    spec = {
        "runId": nr.id,
        "repository": {
            "gitUrl": repo.git_url, "branch": artifact.branch,
            "target": artifact.target or repo.merge_branch or repo.default_branch,
            "commit": artifact.commit_sha, "taskId": task.id,
            # Keep credentials in Runner memory for this RPC; runner_quality does not persist the spec.
            "git": code_creds.for_repo(owner, repo.git_url) if owner else {},
        },
        "commands": binding_commands or list(dict(node.get("config") or {}).get("commands") or []),
        # Enable change hygiene by default for quality nodes; an explicit hygiene=False can disable it.
        # Script nodes use their separate start path without this implicit quality check.
        "hygiene": hygiene,
    }
    result = await asyncio.to_thread(
        runner_hub.call_sync, runner, "quality.start", {"spec": spec}, 45)
    if not result.get("ok"):
        error = str(result.get("error") or "Runner 没能启动质量门禁")
        # start is idempotent; an RPC timeout does not prove the Runner missed the request.
        # The request may be queued behind artifact traffic or already executing.
        # Reconcile status before classifying transport delay as a code failure.
        if "没回话" in error or "timeout" in error.lower() or "超时" in error:
            nr.state = "waiting_external"
            nr.executor = {"kind": "quality", "runnerId": runner.id,
                           "host": runner.host, "ref": nr.id}
            nr.output = {"state": "starting", "checks": [], "statusMisses": 0}
            nr.error = "质量门禁启动回执延迟，正在向 Runner 核对实际状态"
            return
        raise ValueError(error)
    nr.state = "waiting_external"
    nr.executor = {"kind": "quality", "runnerId": runner.id, "host": runner.host,
                   "ref": nr.id}
    nr.output = {"state": result.get("state") or "queued", "checks": [],
                 "commit": artifact.commit_sha, "artifactVersionId": artifact.id}


async def _start_script(session: AsyncSession, run: am.WorkflowRun, task: models.Task,
                        nr: am.NodeRun, node: dict) -> None:
    """Run script-node command sequences in isolated fixed-version clones through the shared
    quality RPC channel. Commands come only from trusted approved plugin versions, not binding
    overrides. Repository-free lightweight actions use registered tool nodes.
    """
    commands = [x for x in (dict(node.get("config") or {}).get("commands") or [])
                if isinstance(x, dict) and x.get("argv")]
    if not commands:
        raise workflow_contracts.WorkflowConfigurationError(
            "script 节点没有声明任何命令（config.commands）")
    repo = await task_code_targets.repo_view(session, task)
    if repo is None:
        raise workflow_contracts.WorkflowConfigurationError(
            "script 节点当前需要需求绑定代码工程（无仓库的轻动作请用 tool 节点）")
    artifact = await release_control.latest_artifact(session, task.id, stream="delivery")
    if artifact is None or artifact.kind != "code" or not artifact.commit_sha:
        from . import code_delivery
        if await code_delivery.repo_for(session, task) is None:
            raise workflow_contracts.WorkflowConfigurationError(
                "工程还没配好代码仓库地址和目标分支，script 节点认不到代码版本")
        raise ValueError("script 节点找不到已交付的固定代码版本")
    allowed_clients = await environment_service.task_runner_clients(session, task)
    allowed_orgs = await environment_service.task_runner_orgs(session, task)
    runner = runner_hub.pick_for(
        task.owner_client_id or "", allowed_client_ids=allowed_clients,
        required_capabilities=["repository", "terminal"],
        allowed_org_ids=allowed_orgs)
    if runner is None:
        raise ValueError("没有可用的 Runner 执行脚本")
    owner = await session.get(models.Client, str(task.owner_client_id or ""))
    from . import code_creds
    spec = {
        "runId": nr.id,
        "repository": {
            "gitUrl": repo.git_url, "branch": artifact.branch,
            "target": artifact.target or repo.merge_branch or repo.default_branch,
            "commit": artifact.commit_sha, "taskId": task.id,
            "git": code_creds.for_repo(owner, repo.git_url) if owner else {},
        },
        "commands": commands,
    }
    result = await asyncio.to_thread(
        runner_hub.call_sync, runner, "quality.start", {"spec": spec}, 45)
    if not result.get("ok"):
        error = str(result.get("error") or "Runner 没能启动脚本")
        if "没回话" in error or "timeout" in error.lower() or "超时" in error:
            nr.state = "waiting_external"
            nr.executor = {"kind": "script", "runnerId": runner.id,
                           "host": runner.host, "ref": nr.id}
            nr.output = {"state": "starting", "checks": [], "statusMisses": 0}
            nr.error = "脚本启动回执延迟，正在向 Runner 核对实际状态"
            return
        raise ValueError(error)
    nr.state = "waiting_external"
    nr.executor = {"kind": "script", "runnerId": runner.id, "host": runner.host,
                   "ref": nr.id}
    nr.output = {"state": result.get("state") or "queued", "checks": [],
                 "commit": artifact.commit_sha, "artifactVersionId": artifact.id}


def _descendants(nodes: list[dict], root: str) -> set[str]:
    affected, changed = {root}, True
    while changed:
        changed = False
        for node in nodes:
            if node["key"] not in affected and affected.intersection(workflow_contracts.direct_dependencies(node)):
                affected.add(node["key"])
                changed = True
    return affected


AUTO_REWORK_MAX_ROUNDS = 5
MANUAL_REWORK_MAX_ROUNDS = 8


async def _begin_rework(session: AsyncSession, run: am.WorkflowRun, source: am.NodeRun,
                        policy: dict, feedback: str, *,
                        manual_max_rounds: int = 0) -> bool:
    """Rework from the selected node while retaining prior evidence and increasing attempt numbers.

    """
    retry_from = str(policy.get("retryFrom") or "")
    if not retry_from:
        return False
    if workflow_contracts.rework_forbidden(source.output):
        # Block rewinds for configuration, authorization, and infrastructure failures: repair belongs
        # in environment configuration, approvals, or the runner, even if the plugin declares onFailure.retryFrom.
        # A missing deployment target, for example, must not trigger an extra implementation attempt.
        # Keep the node failed, preserve the original error on the run, and indicate whether retry is available.
        _event(session, run.id, "rework.suppressed", node_id=source.id, detail={
            "from": source.node_key, "retryFrom": retry_from,
            "failureKind": str(dict(source.output or {}).get("failureKind") or ""),
        })
        return False
    max_rounds = min(
        AUTO_REWORK_MAX_ROUNDS,
        max(1, int(policy.get("maxRounds") or 2)),
    )
    if manual_max_rounds:
        # Automatic workflow policy remains capped at five rounds.  An
        # authenticated, audited operator action may grant exactly the next
        # round, with a separate hard ceiling, so a newly discovered blocker
        # does not force the whole delivery to start over.
        manual_limit = min(
            MANUAL_REWORK_MAX_ROUNDS,
            max(AUTO_REWORK_MAX_ROUNDS, int(manual_max_rounds)),
        )
        max_rounds = max(max_rounds, manual_limit)
    context = dict(run.context or {})
    adoption = dict(context.get("adoption") or {})
    adopted_keys = {
        str(item.get("key") or "") for item in adoption.get("nodes") or []
        if isinstance(item, dict)
    }
    # An adopted node represents immutable, already-audited evidence from a
    # previous run. A deployment/configuration failure must stay at the
    # failing technical gate; it may never rewind into that trusted prefix.
    if retry_from in adopted_keys:
        return False
    rounds = dict(context.get("reworkRounds") or {})
    count = int(rounds.get(source.node_key) or 0) + 1
    if count > max_rounds:
        return False
    nodes = _nodes(await _version(session, run))
    if retry_from not in {node["key"] for node in nodes}:
        return False
    latest = await _latest_nodes(session, run.id)
    affected = _descendants(nodes, retry_from)
    for key in affected:
        row = latest.get(key)
        if row and row.state not in ("queued", "dispatching", "running"):
            row.state, row.finished_at = "rework", row.finished_at or _now()
    rounds[source.node_key] = count
    # Give each affected previously executed node one continuation allowance per rework round.
    # maxRounds still bounds recovery and prevents unlimited retries.
    attempt_budget = dict(context.get("reworkAttemptBudget") or {})
    for key in affected:
        if latest.get(key) is not None:
            attempt_budget[key] = int(attempt_budget.get(key) or 0) + 1
    feedback_by_node = dict(context.get("reworkFeedback") or {})
    feedback_by_node[retry_from] = str(
        feedback or "上一轮没有通过，请根据证据修复后重试")[:_REWORK_FEEDBACK_MAX]
    context.update({"reworkRounds": rounds, "reworkFeedback": feedback_by_node,
                    "reworkAttemptBudget": attempt_budget})
    run.context, run.state, run.error, run.finished_at = context, "running", "", None
    _event(session, run.id, "run.rework", node_id=source.id, detail={
        "from": source.node_key, "retryFrom": retry_from, "round": count,
        "feedback": feedback_by_node[retry_from],
    })
    task_events.record(session, run.task_id, "plugin.rework", {
        "runId": run.id, "from": source.node_key, "retryFrom": retry_from,
        "round": count, "feedback": feedback_by_node[retry_from][:500],
    }, actor="SoduWork")
    await session.flush()
    return True
