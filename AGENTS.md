# AGENTS.md — MinoNexus

给在本仓工作的任何人和 agent。**写代码前先读这里。** 这里只记录现状约束。

---

## 0. 本仓库是什么

Mino 的云端控制与资产中枢（FastAPI + SQLite + 腾讯云 COS / S3）：
- 持有项目、应用、环境、测试账号池与租约、需求/用例/质量资产、MCP OAuth 与 Agent 任务/工作流状态；
- 通过 **CCG Fabric**（AES-GCM E2EE RPC，`resources/ccg_fabric.py`）派发无状态 **`mino-runner`** 执行原生 Playwright / Appium 脚本（Web / iOS / Android / Desktop）；
- 集中托管测试产物（COS 预签名直传或服务端代理，`resources/s3_store.py` + `resources/artifact_store.py`），并推送飞书结果卡片；
- 唯一前端是 [MinoWorkbench](../MinoWorkbench)，在自己的仓库构建并独立部署；Nexus wheel 和容器不得包含、构建或托管 Workbench。

旧版常驻执行节点 **MinoScout 已清退归档**，本仓不再包含 `/ws/node`、导航图谱（`navigation/`）、能力目录（`catalog/`）、动作空间（`action_space/`）或旧版 `case_runner` 派单链路。

---

## 1. 硬约束

| # | 约束 | 为什么 | 守门 |
|---|---|---|---|
| 1 | **不碰设备** —— 不 import `adbutils` / `uiautomator2` / `playwright` / `facebook-wda` / `appium` / `pywinauto`，不 `subprocess` 调 `adb` | 设备控制全部经 CCG Fabric 委托给 `mino-runner` 执行，Nexus 保持纯云端控制面 | code review + 依赖清单 |
| 2 | **不含图像算法依赖** —— 不 import `torch` / `open_clip` / `paddleocr` / `ultralytics` / `cv2` | 保持云端镜像轻量 | `pyproject.toml` 依赖审查 |
| 3 | **不引入 Scout 遗留依赖** | `MinoScout` 已归档，禁止恢复 `/ws/node`、导航图谱、流块或旧 `case_runner` | `tools/arch_report.py --check` |
| 4 | **不写单元测试** —— 禁止新增 / 修改 `tests/test_*.py`，禁止为「验证修复」跑 pytest | 验证使用 `tools/check_*.py` 独立契约脚本（如 `tools/check_fabric_runs.py`、`tools/check_artifact_storage.py`）和独立临时 `MINO_NEXUS_DEV_DATA_DIR` | CI + `tools/check_*.py` |
| 5 | **不碰业务库** —— 调试时禁止对真实 `mino.db` 增删改 | 本机库常等同团队测试真源，不是沙箱 | — |

---

## 2. 核心原则

### 2.1 执行在 CCG Fabric + `mino-runner`，Nexus 只做准入、派发、存证与结算

- `rFabricRuns.py` + `loop/fabric_dispatch.py`（门面，按职责拆分为 `fabric_params.py` 参数与租约、`fabric_lifecycle.py` CCG 派发/回调/共享对账状态机、`fabric_settlement.py` 回执结算与通知）负责参数归一化、幂等准入、账号租约锁定、向 CCG Fabric E2EE 派发 `mino-runner` 任务、回调推送 + 轻量共享对账兜底、回执解析、用例结果回写（`ProjectCase.extra["last_fabric_run"]`）与飞书通知。
- **Nexus 不读、不修改脚本仓库，不决定下一步点哪里。**
- 接单成功不得计为测试通过；仅完整终态回执 + 真实断言 + 集中存证证明 PASS。

### 2.2 目录与分层

根上只准 `app.py` / `cli.py` / `startup.py`。包按层号严格单向依赖（**只允许 import 层号更小的包**）：

```
core/ contract/ models/   0   地基、纯契约、ORM
records/                  1   事件账本
platform/                 2   身份 / 凭证 / OAuth / 设置 / LLM 适配
resources/                3   CCG Fabric / COS 存证 / 项目 / 账号池 / 环境 / 资产
knowledge/                5   质量记忆 / 文档版本
runtime/                  6   会话闸门
ai/                       8   角色与技能存储
casework/                 9   Fabric 运行索引 / 用例 / 导入 / 质量基线
assistant/               10   MCP 工具编排 / Agent 任务与工作流
loop/                    11   fabric_dispatch（门面） / fabric_params / fabric_lifecycle / fabric_settlement
api/                     12   HTTP `r*.py` · WS `ws/observers.py`（UI）
<root>                   13   装配根（app.py / cli.py / startup.py）
```

`python3 tools/arch_report.py --check` 强制校验（扫描函数体内延迟 import）；`tools/check_lazy_imports.py`、`tools/check_globals.py`、`tools/check_calls.py`、`tools/check_returns.py` 守门。

`prompts/` 是数据目录（启动时 `platform.llm.repo.load_all()` 校验，引用不存在的工具会拒绝启动）。业务状态进 SQLite，**禁止加 JSON 真源**。

---

## 3. FastAPI 装配的两个坑

1. **请求模型 / WebSocket 注解必须在模块级**：`app.py` 有 `from __future__ import annotations`，函数体内的 `BaseModel` 子类在 `eval` 时会 `NameError`。
2. **fastapi 版本上界是必须的**：`pyproject.toml` 钉 `fastapi>=0.124,<0.130`（0.141.1 起 `include_router(APIRouter(prefix=...))` 会把路由路径解析成空串）。

---

## 4. 模型配置的归属

- `platform/settings_store.py` 是唯一真源（`settings.id = ai-user:<uid>`），`platform/settings.py` 只按执行账号转发，不回退管理员或全局环境 Key。
- 后台任务创建时捕获身份，缺归属拒绝模型调用；请求体 `user_id` 不能决定归属。

---

## 5. Workbench

改 [MinoWorkbench](../MinoWorkbench) 时遵守：
1. 保持轻量、无多余标语与说明文字；
2. 保持独立构建与部署，Nexus 不打包前端或托管前端静态路由。
