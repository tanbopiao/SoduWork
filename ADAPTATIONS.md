# 来源与适配清单（ADAPTATIONS）

本仓库为开源项目 **SoduWork**（上游：https://github.com/mdiri-ai/SoduWork ，MIT 协议，版权所有 2026 MDiRi）的独立适配版，定名**百工**。本仓库遵循 MIT 协议保留原版权声明与许可文本（见根目录 `LICENSE`）。上游自带的 `NOTICE.md` 及其引用的第三方声明继续有效。

## 与上游的关系

- **百工**是本仓库适配版的定名；上游来源为 SoduWork。本仓库为独立维护的适配版：上游的更新按需择优同步，不向上游提交任何变更。
- 上游代码原样保留的部分，版权归上游所有；本仓库新增或修改的部分，归本仓库维护者所有。

## 适配与修复台账

以下改动均为本仓库自行维护，不对应上游的任何提交或 PR：

| 日期 | 范围 | 内容 | 对应社区议题 |
| --- | --- | --- | --- |
| 2026-11-29 | `hub-backend/app/services/ingest_auth.py` 等 | 接入令牌改为哈希存储＋常量时间比对；存量明文令牌首次使用时原地升级 | 内部深扫 |
| 2026-11-29 | `hub-backend/app/services/task_acceptance_review.py` | 复核与执行同账号门禁（off/warn/enforce 三档） | #429 |
| 2026-11-29 | `hub-backend/app/services/review_nudge.py` | 验收停滞超 24 小时自动催办干系人（每任务 24 小时节流） | 内部深扫 |
| 2026-11-29 | `hub-backend/app/services/gateway_compat.py` 等 | 讯飞兼容网关适配：纯文本数组内容折叠、max_tokens 上限收敛、流式补发终止标记 | #348 |
| 2026-11-29 | `hub-backend/app/services/acceptance_evidence_refs.py` 等 | 验收报告证据引用对齐 #572 冻结格式：`checks[].evidenceRefs` 采用 `{kind, ref, fingerprint}`（可选 `note`）线格式，未知、跨任务或指纹变化的引用在写入决策前失败；上下文下发 `evidenceRefOptions`；直验重试中省略字段与空数组等价。**2026-12-06 退役**：官方实现（PR #572，合并 9a02cd95）已择优接入，本条自家实现与测试撤除，仅保留官方版 | #572 |
| 2026-11-29 | `hub-backend/app/services/run_quality.py` 等 | 运行级质量评分钩子（#295 增量 A）：冻结线格式 `soduwork.run-quality/1`，评分方提交逐项评分并对齐任务已冻结的验收标准，与人工评价并列持久化、可聚合回溯；评分标尺本身不进仓库，由部署方自接评分器 | #295 |
| 2026-11-29 | `hub-backend/app/automation_models.py` 等 | 验收决策并发竞态加固（内部深扫）：`ApprovalDecision` 增加 `(request_id, user_id)` 唯一约束（迁移 0100），多 worker SQLite 部署下同需求同人并发验收由唯一索引兜底，冲突方 rollback 后返回 duplicate；自动验收全程持有任务写锁，prior 检查、报告上下文写入与决策落库串行化 | 内部深扫 |
| 2026-11-29 | `hub-backend/app/api/plugin_publishers.py` 等 | 发布者密钥单包精准撤回（内部深扫）：新增 `GET /{row_id}/versions`（列出该密钥指纹签过的版本及信任状态）与 `POST /{row_id}/revoke-versions`（校验版本 provenance 指纹与组织范围，仅撤销 approved+enabled 版本，复用标准版本停用转换、逐版本审计并通知受影响账号）；密钥撤销与版本停用保持分离不变 | 内部深扫 |
| 2026-11-29 | `hub-backend/app/services/release_control.py` 等 | 审批单跨进程竞态加固（纪律补齐一档）：`ensure_request` 入口持任务写锁（直连调用方——工作流节点、手工提交——原先不持锁，多 worker 下可对同一版本重复开活跃门）；`ApprovalRequest` 增加部分唯一索引（迁移 0101，仅约束 pending 状态，取消/撤销单留在索引外保证后续轮次可重开），迁移先保守清重（同键保留最新一张）；合并路径既有 resource_leases 租约、候选创建既有 lock_task，维持不变 | 纪律补齐 |
| 2026-11-29 | `hub-backend/app/services/release_control.py`、`workflow_control.py` | 撤回路径事务边界收拢（纪律补齐一档·事务边界试点）：`revoke_approval` 与 `_stop_executors` 沿用仓库既有 `commit: bool = True` 关键字模式；原先 `_stop_executors` 在撤回事务中途提交，会把已撤销的审批单、产物状态回退与事件先落库，若随后 `_begin_rework` 失败即留下「已撤销但未返工」的半程状态——现撤销、执行器停止记录与返工重排共享一个事务，组合调用方传 `commit=False` 自持提交权；取消流程 `cancel_run` 默认行为不变 | 纪律补齐 |
| 2026-11-29 | `hub-backend/app/services/rbac.py` 等 | 租户判断收拢（纪律补齐二档）：组织范围断言收进 `rbac.assert_org_in_scope`（资源门：超管放行、无主资源视为全局放行、其余须在管辖子树内）与 `rbac.assert_user_in_scope`（用户门：无部门账号属公司级，部门管理员不可管理）两个统一入口，admin.py 私有助手改为薄委托；迁移六个语义完全匹配的散落判断（admin_projects 项目仓库列表、plugin_activity、identity 账号创建、reports 团队简报、work_catalog、quotas 成员额度）；查询过滤式用法与语义不同的点位（admin_schedules 无主即隐藏、mcp_management 仅全局可审）保留原样并已定性；新测试 4 例钉住两种政策 | 纪律补齐 |
| 2026-11-29 | `hub-backend/app/services/loop_guard.py`（新增）、`app/main.py` | 后台循环装后守护（纪律补齐二档）：集群模式本有监督重启，单进程模式下后台循环异常退出只记日志、等人救火——新增 loop_guard 统一守护：循环异常退出按指数退避（30s 起、300s 封顶）自动重启，正常退出（功能关闭类）不重启；/healthz 新增 loops 字段逐循环上报状态（ok/degraded/restarting/stopped）与聚合分级（ok/degraded/failing），停摆即健康页可见；新测试 5 例覆盖重启自愈、正常退出不重启、三级分级 | 纪律补齐 |
| 2026-11-29 | `hub-backend/app/services/workflow_delivery.py`、`workflow_states.py`、`workflow_schedule.py`、`workflow_executors.py`、`workflow_poll.py`（新增）、`workflow_engine.py` | 进化链路拆算子（纪律补齐三档）：2402 行的 workflow_engine.py 按五阶段纯移动拆分（每阶段独立提交、回归全绿再走下一步，只移动不改写）——阶段一解读层→workflow_delivery（097355d8）、阶段二常量状态集/调度锁/容量重试/版本节点读取→workflow_states（2b629272）、阶段三 DAG 调度核心与 outbox 认领→workflow_schedule（973eebff）、阶段四执行器族与返工→workflow_executors（660b9614）、阶段五节点执行与轮询→workflow_poll（43a33bac）；两个被外部引用的私有符号转正为公共 API（rework_evidence、merge_conflict_rework_feedback），门面保留旧名转发；workflow_engine.py 收为 294 行门面（≤450），12 个公共 API 与 8 个被外部引用私有符号全部保留可用，10 个调用方零改动；全量回归失败清单与拆分前基线（b3751e9e）逐条一致，组合回归 73 passed + 8 subtests 全绿 | 纪律补齐 |
| 2026-11-29 | `hub-backend/app/services/workflow_engine.py` | 门面补遗（拆算子收尾）：阶段五门面精简时误删 `start_from_evidence` 转发导入，plugin_client_runs 经 `workflow_engine.start_from_evidence` 访问即 500；全量回归对照基线定位后补回，并断言 12 公共 + 8 私有符号在门面全部可用 | 纪律补齐 |
| 2026-12-01 | `hub-backend/app/services/loop_guard.py`、`workflow_engine.py`、`app/main.py` | 主循环健康盲区修复（装后守护补遗）：`tick_loop` 原先在内部捕获全部异常，loop_guard 看不到其失败，引擎持续出错时 /healthz 仍显示 ok——loop_guard 新增 `note_failure`/`note_success` 上报接口（记录连续失败计数与最近错误），`tick_loop` 每轮成功/失败各上报一次，连续失败达阈值（3 轮）该循环在健康页降级为 degraded、聚合分级相应下降，恢复后自动回 ok（集群模式未 spawn 时上报同样可见）；顺带给 loop_guard 加连续重启升级告警预算（连续重启达 3 次在逐次日志之外追加人工检查升级告警）；/healthz loops 字段新增 `consecutiveFailures`/`lastTickError`/`lastTickErrorAt`；新测试 4 例（阈值降级、成功复位、无 spawn 上报可见、升级告警），组合回归 74 例全绿，健康页实测 22 循环全部上报 | 装后守护 |

新增文件（本仓库原创）：

- `hub-backend/app/services/ingest_auth.py`
- `hub-backend/app/services/review_nudge.py`
- `hub-backend/app/services/gateway_compat.py`
- `hub-backend/app/services/run_quality.py`
- `hub-backend/migrations/versions/0098_integration_ingest_token_hash.py`
- `hub-backend/migrations/versions/0099_run_quality_report.py`
- `hub-backend/migrations/versions/0100_approval_decision_actor_unique.py`
- `hub-backend/test_ingest_token_hash.py`、`test_review_heterogeneity.py`、`test_review_nudge.py`、`test_gateway_compat.py`
- `hub-backend/tests/test_acceptance_evidence_refs.py`、`hub-backend/tests/test_run_quality.py`、`hub-backend/tests/test_revoke_commit_boundary.py`、`hub-backend/tests/test_org_scope_gate.py`、`hub-backend/tests/test_loop_guard.py`、`hub-backend/app/services/loop_guard.py`
- `hub-backend/app/services/workflow_delivery.py`、`workflow_states.py`、`workflow_schedule.py`、`workflow_executors.py`、`workflow_poll.py`（进化链路拆算子，自 workflow_engine.py 纯移动拆出）

修改过的上游文件以 git 历史为准（分支 `internal/evidence-hardening` 起点的差异即本仓库全部改动）。

## 2026-12-03 上游合并（3b7f7993 → a32a0b56）

合并上游 main 107 个提交进 `internal/evidence-hardening`（合并提交 a32a0b56），只推自家 fork，对外零动作。追加记录如下（只增不覆盖）：

- 冲突解决：`workflow_engine.py` 保留五模块拆分 + 门面；上游对引擎的实质改动（轮询公平性：`_poll_candidates` 候选选取、`last_polled_at` 乐观认领、commit 后 `populate_existing` 重读）移植进门面与 `workflow_states.py`。`_poll_candidates` 放门面而非 `workflow_poll`，因上游测试 `test_workflow_poll_fairness.py` 以 `patch.multiple(workflow, ...)` 打门面模块属性。
- 迁移链合并：新增 `hub-backend/migrations/versions/0102_merge_upstream_main_20261202.py`（down_revision 元组 `("0101_approval_request_active_gate_unique", "0099_main_mcp_task_receipts")`，空 upgrade/downgrade），fork 链（0098_integration→0101）与上游链（0098_main→0099_main）自 0097 双头归一。
- 门面补面：为使上游测试可打补丁，门面补导出 `ai_exec`、`deployments`、`release_control`、`_schedule_locked`、`_version`、`_execute_ai`、`_completion_decision`、`_node_timed_out`、`_forget_ai_unreachable`、`_forget_output_settle`、`_wait_for_output_settle`。
- 上游测试适配（本仓库改动，非上游回改）：
  - `test_integrated_migration_history.py`：`CURRENT_HEAD` 改为 `0102_merge_upstream_main_20261202`，期望父表补 fork 链 0098-0101；最小夹具补 `integration`、`automation_approval_decision`、`automation_approval_request` 三表（fork 迁移 0098-0101 会改这些表，完整基线在 0001/0002/0031 创建）。
  - `test_im_primitives.py`：超 32 字符修订名白名单补 fork 链四个长名修订与 0102 合并点。
- 回归口径：适配十件套 82 例全绿；失败子集对照（合并前 67f3a4b3 vs 合并后）9 例修复、0 新增；剩余 15 例两侧共有，为拆分补丁面遗留（测试打门面属性而拆分模块内部用自身引用，如 `_event`）与环境问题（redis 依赖 78 例 error、私有部署模板 `soduwork-bugfix-149.json` 等公开仓本就不存在），非本次合并引入。

## 约定

- 本台账随每次适配持续更新；只增不覆盖。
- 涉及上游同名机制的修复，在台账中标注对应社区议题编号，便于溯源对照。
