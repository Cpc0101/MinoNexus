# Scout 过期更新恢复

## 故障边界

已知故障描述是运行 Scout 0.1.191、固定目标 v0.1.195，原维护操作 expired 且从未派发，self_update.run 持续查询原操作。尚无原始 node_id、operation_id、build_id 和线上回执，以下是源码结论，不是 Hi3d 线上恢复证明。

- Nexus `hold` 在等待截止后将 waiting_idle 改为 expired，并释放自己的 slot。资源准入和状态查询都会触发检查；worker 不再派发终态操作。因此正常 expired 本身不会继续造成 blocked_by_update。
- `request` 同编号默认只回原记录，`get` 也不会恢复安装。原来没有恢复 expired 的控制面入口。
- Agent 技能 `self_update.run` 保存本地 scout_operation；同一固定目标 expired 后仍生成 scout_update_status。即使 Nexus 不再挡任务，这个本地维护绑定也可能让 Agent 一直等升级。不能把它直接等同于 Hi3d 调度被 Nexus 拒绝。
- Scout CLI `update-recover <operation_id>` 是已安装更新的旧层恢复，不适用于从未到 Scout 的过期 Nexus 操作。不要据此启动回退、重装或替换编号。

## 原操作恢复

1. 经 Mino MCP `scout_list` 及原维护回执取得真实 node_id、operation_id；不得从版本号猜 ID。查询 `scout_update_status` 的原操作，保存完整回执。
2. 只有已确认 `state=expired`、`dispatched_at=null`、`update_hold=false` 且持久 `result.last_submit_observation.outcome=not_attempted` 时，才可显式恢复。旧行缺少历史证据或明确被 Scout busy 拒绝时服务端返回 409，不续期、不改 deadline/slot；不能仅凭 dispatched_at 为空确认从未派发。旧部署缺少 dispatched_at 或工具 schema 未包含恢复字段时，先由维护者加载本次 Nexus 修复；不要退回旧命令或另建操作。
3. 调用 MCP `scout_update`，复用相同 node_id、operation_id 及原回执 params 的全部字段（build_id、release_tag、action、rollback_of、wait_seconds、reason），另加 `resume_expired_deadline=原回执.deadline`。原参数仍需原授权，不能用当前 latest 覆盖固定目标。
4. 将返回原操作回执保存为 JSON 文件，交给原 self_update 的 `record-scout --file <原回执文件>` 命令（保留原 policy 路径），再继续查询该 operation_id。这样现有技能能够离开本地 expired 绑定，无需删本地记录或替换操作。自动 run 尚不会自行生成恢复请求；若需要自动恢复，应在 mino 技能源仓另行实现、测试并按官方安装流程发布，不能覆盖已安装技能文件。
5. 相同恢复请求重试不会再次延长窗口；如果第二次过期，应重新读取并明确决定是否使用新的 deadline 续期，不能自动循环续期。其他操作占槽、节点不在线/不支持合同、目标或账号不符均拒绝恢复。
6. waiting_idle/accepted 不代表完成。Nexus 后台等原节点空闲后才派发；只有原回执 succeeded 且 running_build_id 与目标一致、running_version_verified=true，才算运行版本已核验。安装中或派发结果未知只查询原操作，不重发安装、强停或释放隔离。

恢复仅延长同一维护操作的等待窗口；不创建、重建或修改 Hi3d 的原测试、任务、会话及固定脚本。若 expired 已无 hold 而 Hi3d 仍阻塞，应读取原任务的实际 reason_code、节点版本/能力及资源隔离，分别定位，不用清库或重跑掩盖。

## 本次离线验证

运行 `python3 tools/check_scout_maintenance.py`，仅使用 TemporaryDirectory 中的新数据库，未触碰共享业务库或运行中的 Scout。覆盖 MCP schema/路由传参、原账号和固定参数、忙节点等待、期限释放调度资格、普通重复请求不恢复、显式原编号续期、恢复 CAS 重复/迟到不再续期、另一活跃维护操作冲突、已派发操作不因等待期限过期、未知结果不能强行取消及迟到回执不覆盖已确认终态。另运行 `python3 tools/arch_report.py --check` 验证分层。

未部署、未调用线上维护写操作、未开 PR。仍需取得实际原操作和 Hi3d 任务 ID，核对部署后的 schema、运行节点能力、真实阻塞原因、原目标可获取性、原操作运行 build 核验，以及原 Hi3d 任务恢复后的实际执行证据。源码与离线回归不能充抵这些线上事实。本次无 Scout 改动、无 wire/dataclass 变更，故不改两仓协议副本。

## 后续部署回执

2026-12-08 经明确授权，Nexus 0.1.187 已按既有腾讯云发布流程部署；容器健康、公网服务与运行中的恢复参数已只读核验。详见 [部署回执](Nexus恢复契约部署-20261208.md)；未提交真实恢复或更新 Scout，前述“未部署”是修复离线验证阶段的历史状态。
