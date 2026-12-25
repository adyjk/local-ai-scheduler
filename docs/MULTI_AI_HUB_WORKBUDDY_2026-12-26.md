# 多 AI 协作中枢 — WorkBuddy 侧评审（2026-12-26）

> **2026-12-26 边界校正**：PaperSpace 不是多 AI 并行桌面/隔离层。本机 HEAD `4c8e8c5` 只有单个 `ModelEntity g_entity`（`main.cpp:125`），`InputSource` 仅 User/Model，`CardClaim` 仅 Free/User/Model，`/entity/*` 无 `entity_id`，8077 当前未运行；多 AI 同时打 8077 是抢同一个实体。它只做展示/仲裁可视化；真实桌面前台仍由 `desktop_lease.json` 单持有者 + 90s TTL 串行。详见 `docs/PAPERSPACE_BOUNDARY_2026-12-26.md`。
>
> 结论先行：TRAE 文档定的「静态路由、执行方只交 observed、verdict 禁写、唯一通路」全部沿用，不重复。本文只写 WorkBuddy 侧实查结论与差异：**WorkBuddy 有 CLI，但没有公开的 HTTP 任务 API 和任务文件收件箱；MVP 里低成本桌面能力先由已验证的 Windows-MCP 8000 通道承担，CLI 打通后再替换。**

## ① WorkBuddy 本地入口实查（有 / 没有）

| 入口 | 结论 | 依据 |
|---|---|---|
| 本地 CLI | **有，但当前不可用** | `C:\Users\Administrator\AppData\Local\Programs\WorkBuddy\versions\5.13.2\resources\app.asar.unpacked\cli\bin\codebuddy`（别名 `cbc`），支持 `-p/--print`、`--output-format json\|stream-json`、`--json-schema`、`--tools`/`--allowedTools`/`--disallowedTools`、`--mcp-config`、`--session-id`、`-y`。实测 `codebuddy -p --tools ""` 返回 `Authentication required. Please use /login command to sign in to your account`；启动辅助进程 `reg.exe` 被本机安全策略拦（`PROGRAM BLOCKED BY SECURITY POLICY`），`--help` 另有 `fetch config failed`。 |
| 本地 HTTP 任务 API | **没有** | WorkBuddy-app.exe / daemon 监听 18488、39099、39140、57826、57834、60267、62470；日志证实分别为 McpAppsHost、EditorSdkMcpProxy、EditorSdkStaticCacheProxy、Vlm 等内部代理，非内部请求一律 403/404，无 `/task`/`/run`/`/chat` 投递端点。`.editor-sdk-recent-port.json` 指向 39150（`editor_sdk.exe`），仅 `/health` 返回 200 `ok`，其余 401。 |
| 任务文件收件箱 | **没有** | `~/.workbuddy/projects/D-调度器/` 是会话记录（`*.jsonl`、`*.acp-session.json`、回滚文件），`audit-log/spool/` 是审计日志，`~/.workbuddy/logs/` 是运行日志；均无「投一份 JSON 即执行」的队列。内部 `LocalAutomationScheduler`（tick 30s，concurrency 3）只由应用内定时任务配置驱动。 |
| 日志 | **有，只读** | `~/.workbuddy/logs/{daemon,main,renderer,automation}.log` 等，可做完成/故障旁证，不可投递任务。 |

**因此与 TRAE 文档的最大分歧**：TRAE 把「L0 = WorkBuddy」当作可直接派单的执行方；实际 L0 应定义为**一条受控通道**，第一版 instantiation 是 `mcp_client.py → Windows-MCP 127.0.0.1:8000`（Bearer token，20 工具，已过 120/120 探针），而不是 WorkBuddy 客户端本身。`workbuddy_cli` 登记但 `enabled=false`。

## ② 架构与任务 JSON 的增量（不重复 TRAE 部分）

- 唯一通路、静态路由、回执半填、`verdict: null`、agents.json 权限模型均按 TRAE 文档。
- 卡在 TRAE 的 `domain/risk/cost_tier` 之上**只加两字段**（均由 dispatch/lease 填，写卡方不得填）：
  - `channel`：`win_mcp | workbuddy_cli | trae_queue | taptap_cdp | ollama_http` —— 同一执行方有多条物理通道，能力/鉴权不同，必须显式区分；
  - `lease_id`：GUI 型执行时由租约分配，用于防重入与超时收尸。
- 第一版允许 **≤8 卡 DAG**（`depends_on` + 拓扑检环），理由：本地 Ollama 拆卡成本为 0，单卡发挥不出多 AI 优势；执行仍按 TRAE 的单卡顺序推进，不做多执行方并行。

## ③ 路由 / 成本闸门、防抢桌面、MVP 与验收（差异项）

**成本闸门**：TRAE 的 50 点预算保留，但点数按用户积分 realign：`ollama_http=0`、`win_mcp/workbuddy_cli=低`、`trae_queue=高（仅 D:\调度器）`、`taptap_cdp=0 且 advice_only`。增加 **CLI 健康闸**：派 `workbuddy_cli` 前先跑只读探测，未通过登录态与策略检查即 `CHANNEL_UNAVAILABLE`，自动回落 `win_mcp`，**绝不静默改用 UI 粘贴**。

**防抢桌面**：`hub/lease.py` —— SQLite `leases` 表单持有者 + TTL 90s + 条件 UPDATE 认领；只有 GUI 型（`win_mcp`、`workbuddy_cli`、TRAE 的人工 kick）需租约，API 型（Ollama、独立 profile+CDP 的 TapTap 独立 tab）并行——**这里并行仅指不碰真实桌面前台的通道，不代表多个 AI 同时操作真实前台**。硬禁令：**不把任务粘贴进用户当前正在用的 WorkBuddy / TRAE 聊天窗口**；TapTap 只用独立 profile 与独立 tab，遇登录表单即 `ENV_LOGIN_REQUIRED` 且 0 次后续动作。

**MVP 增量文件清单**（TRAE 已列的 `agents.json / intake.py / dispatch.py / receipt.py / verifier.py` 不重复；仅在 agents.json 增 `channel`、`enabled` 探测态）：

| 文件 | 职责 |
|---|---|
| `hub/adapters/win_mcp.py` | 封装 `mcp_client.py`，唯一启用的 L0 通道 |
| `hub/adapters/ollama_http.py` | 拆卡/摘要/校验，并行、零成本 |
| `hub/adapters/workbuddy_cli.py` | `codebuddy -p --output-format json --tools ...`，默认 disabled |
| `hub/adapters/trae_queue.py` | 对接 `D:\索引\data\queue.py`；注意其注释写明 TRAE 会话 `operable=false`，需人发一句触发才 claim |
| `hub/lease.py` | GUI 租约、心跳、超时收尸 |

**验收补充（TRAE 的一正五负之外）**：
1. **正**：一句话 → Ollama 拆卡 → `win_mcp` 执行 → 独立 verifier → 台账，全程不碰用户当前聊天窗口。
2. **负 A**：CLI 未登录时派 `workbuddy_cli` → `CHANNEL_UNAVAILABLE`，回落 `win_mcp`，不弹登录框。
3. **负 B**：两张 GUI 卡同时到达 → 一 `running`、一 `queued`，租约不重入。
4. **负 C**：租约持有者 90s 无心跳 → `STALE_LEASE`，释放并标 `UNVERIFIABLE`，不假报 PASS。
5. **负 D**：TRAE 卡无人工 kick 超时 → `AWAITING_HUMAN_KICK`，不假报完成。

停止条件沿用 `D:\调度器\baseline.py --probes-only` 120/120、selftest 15/0、parity 12/0、guard 6/0，任一回归即停。本轮未改代码。
