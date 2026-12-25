# 多 AI 协作中枢 — 三方意见合并与本机落地方案（2026-12-26）

> 参与讨论：TRAE、TapTap AI（advice_only）、WorkBuddy；由豆包（主 Agent）合并。
> 原始意见：
> - `docs/MULTI_AI_HUB_TRAE_2026-12-26.md`
> - `docs/MULTI_AI_HUB_TAPTAP_2026-12-26.md`
> - `docs/MULTI_AI_HUB_WORKBUDDY_2026-12-26.md`
>
> **2026-12-26 边界校正**：PaperSpace 不是多 AI 并行桌面/隔离层；本机 HEAD `4c8e8c5` 只有一个 `ModelEntity g_entity`（`main.cpp:125`），`/entity/*` 无 `entity_id`，8077 当前未运行；多个 AI 同时打 8077 会抢同一个实体。PaperSpace 仅做展示/仲裁可视化；真桌面前台仍由 `desktop_lease.json` 单持有者串行。详见 `docs/PAPERSPACE_BOUNDARY_2026-12-26.md`。

## 1. 三方共识（直接采用）

1. **不让 AI 互相商量谁来做。** 分工由程序里的静态路由表决定；模型只负责“把一句话拆成任务卡”和“按 schema 填卡”。执行方永远不能给自己判 PASS。
2. **唯一通路**：网页输入 → `/task`（或 `/intake`）产卡 → 程序校验 → 静态路由 + 成本闸门 → 工人只交 `observed + artifacts` → 独立 verifier 判 `verdict` → 台账与网页展示。
3. **任务卡必须严格校验**：单 run 最多 8 个子任务、依赖深度 ≤ 2、拓扑排序检环、`dedup_key` 唯一防重、重试最多 2 次；不合法整图拒绝或降级单任务。
4. **执行方只能填一半回执**：`observed / artifacts / failure_code / cost_points_est`；`verdict` 必须为 `null`。执行方写 verdict 记 `SELF_JUDGE_ATTEMPT`，该记录作废、不进成功率。
5. **复用 `D:\调度器` 现有合同与底座**：`watch.py`、`run_task.py`、`task_card.py`、`action_contract.py`、`web_verdict.py`、`ui_verdict.py`、`ledger.csv`、`cdp_agent.py`、`mcp_client.py`（Windows-MCP 8000）全部复用；不重造执行/判定框架，不另起新端口/新依赖。
6. **桌面只能有一个全局租约**：GUI 型任务串行，API 型任务并行（仅限不碰真实桌面前台的通道；独立 profile + 独立 CDP 才算并行，不代表多个 AI 同时操作真实前台）；不把任务粘贴进用户当前正在使用的聊天窗口；TapTap AI 只用独立 Edge profile 与独立 tab；登录失效即 `ENV_LOGIN_REQUIRED`，不自动登录、不继续动作。
7. **手机端**：现有局域网地址 `http://192.168.1.10:8081/m` 已可用；不做路由器端口转发、不用 Cloudflare 隧道暴露控制台；出门再用 Tailscale。手机可以看列表/结果和输入，但高风险确认（派 TRAE、越白名单写、超预算升级）回桌面端。

## 2. 路由表与成本闸门（合并版）

| capability | 首选 → 备选 | 物理通道 | 成本 | 闸门 |
|---|---|---|---|---|
| `split / summarize / check / code_draft` | 本地 Ollama → 规则兜底 | `ollama_http` | 免费 | 自动 |
| `advice` | TapTap AI → 本地 Ollama | `taptap_cdp`（独立 tab） | 免费 | 自动；产物只是建议，不能直接转动作 |
| `project_code` | TRAE（仅 `D:\调度器`） | `trae_queue`（`D:\索引\data\queue.py`） | 高 | 必须桌面端人工确认；该队列目前注明 `operable=false`，需人在 TRAE 里发一句触发 claim |
| `desktop_op` | Windows-MCP 8000（豆包/通用桌面通道） | `win_mcp` | 低 | 白名单外目录/系统动作人工确认；GUI 全局租约 |
| 备用桌面/编码 CLI | WorkBuddy 内置 CLI（登记但默认禁用） | `workbuddy_cli` | 低 | 先健康探测；未登录即 `CHANNEL_UNAVAILABLE` 并回落 `win_mcp`，不静默改 UI 粘贴 |

### WorkBuddy 入口实查结论

- **有本地 CLI 内核**：`C:\Users\Administrator\AppData\Local\Programs\WorkBuddy\versions\5.13.2\resources\app.asar.unpacked\cli\dist\codebuddy-lite-wb.mjs`，支持 `-p/--print`、`--output-format json|stream-json`、`--json-schema`、`--tools`、`--mcp-config`、`--session-id`、`--serve`、`--acp` 等。
- **当前不可直接用**：实测 `-p --tools ""` 返回 `Authentication required. Please use /login command to sign in to your account`；`resources\...\cli\bin\codebuddy` 入口缺少 `dist/codebuddy` 主包，只有 lite 入口可运行。
- **没有公开 HTTP 任务 API，也没有任务文件收件箱**；18488/39099/39140/57826/57834/60267/62470 均为应用内部代理；`~/.workbuddy/projects/` 是会话记录，`~/.workbuddy/logs/` 只读，不是可投递队列。
- 因此 MVP 的桌面执行不依赖 WorkBuddy GUI 或 CLI，先用已过 120/120 探针的 Windows-MCP 8000；等 CLI 登录可用后再启用 `workbuddy_cli`。

## 3. 任务卡与回执（合并字段）

任务卡沿用 `task_card.py` v1，只加 5 个字段（`cost_tier / channel / lease_id` 由 dispatch/lease 填，写卡方不能填）：

- `domain`：`web | desktop | file`
- `risk`：`read | write | system`
- `cost_tier`：`0 | 1 | 2`
- `channel`：`win_mcp | workbuddy_cli | trae_queue | taptap_cdp | ollama_http`
- `lease_id`：GUI 通道租约号，API 通道为空

执行回执只允许执行方填：

```json
{
  "card_id": "...",
  "executor": "win_mcp",
  "started_at": "...",
  "ended_at": "...",
  "observed": {},
  "artifacts": [],
  "failure_code": null,
  "verdict": null,
  "cost_points_est": 0,
  "verifier": {"verdict": null, "reason": null, "checked_at": null}
}
```

其中 `verdict` 必须为 `null`，`verifier` 段只有独立 verifier 能写。

## 4. 双车道与防抢桌面

- **API 车道（可并行，仅限不碰真实桌面前台的通道）**：`ollama_http`、`taptap_cdp`（独立 Edge 9223 profile + 独立 CDP/tab，不能走真实前台键鼠）、TRAE 文件队列（同仓库串行）。并行 ≠ 多个 AI 同时操作真实前台。
- **GUI 车道（全局单租约，串行）**：`win_mcp`（及未来需要前台输入的 `workbuddy_cli`）。SQLite `leases` 表保存持有者 + TTL 90s + 心跳，条件 UPDATE 原子认领；超时回收标 `LEASE_LOST`；动作前记录前台窗口，结束后恢复。
- **预算**：单 run 示例总预算 50 点；派单前累加，超额停止并返回“需要你点头”，不自动升级到 L2；TRAE 任务始终 `pending_confirm`。

### PaperSpace 的定位（实查边界，2026-12-26 修订）

- **只做展示/仲裁可视化**：只读订阅 hub 的 `task / receipt / lease`，做高亮与回放；不做多 AI 执行或隔离层。
- **不是并行桌面**：本机 HEAD `4c8e8c5`，`8077` 当前未运行；`main.cpp:125` 只有一个 `ModelEntity g_entity`，`InputSource` 仅 `User/Model`，`CardClaim` 仅 `Free/User/Model`，`/entity/*` 没有 `entity_id`。多个 AI 同时打 8077 是抢同一个实体。
- **它只解决“单个模型在 PaperSpace 内不抢用户鼠标/视角”**：用户随时可抢回，模型只能在 `Free` 时拿卡（被拒 `phase=blocked`）；WGC 抓真实顶层窗口，指针模式 `SetForegroundWindow` 转发到真桌面，前台键鼠仍只有一份；README 自认 Chromium/Edge 的 `PostMessageW` 基本无效、管理员窗口 UIPI `err=5`、无 IME。
- **真正的并行与串行**：独立 profile + 独立 CDP 可并行；真桌面前台仍必须由 `desktop_lease.json` 单持有者 + 90s TTL 串行；动作过 `action_contract`，判定归独立 `ui_verdict/web_verdict`；PaperSpace 的 `owner/phase/blocked` 只作观察事实，不作 verdict。
- 要 N 个模型实体，需先扩 `g_entities[4]` + `entity_id` + 多维 `CardClaim`；聊天窗口输入仍走 CDP。详见 `docs/PAPERSPACE_BOUNDARY_2026-12-26.md`。

## 5. 1–2 天 MVP 推荐顺序（先不接 TapTap/WorkBuddy GUI）

1. `hub/store.py`：SQLite WAL，`tasks / results / leases` 三张表，`dedup_key UNIQUE` + 原子认领。
2. `hub/planner.py` + `hub/adapters/ollama_http.py`：本地 Ollama 只产任务图；程序做 ≤8 卡、深度 ≤2、无环、白名单字段校验。
3. `hub/router.py` + `agents.json`：静态路由表；`ollama_http` 与 `win_mcp` 先启用，其余登记 `enabled=false`。
4. `hub/adapters/win_mcp.py` + `hub/adapters/ollama_http.py`：复用 `mcp_client.py`（Windows-MCP 8000）与 `ollama`。
5. `hub/lease.py` + `hub/worker_pool.py`：双车道 + GUI 租约 + 超时收尸。
6. `receipt.py` + `verifier.py`：薄封装现有 `web_verdict / ui_verdict`；禁止执行方写 verdict。
7. `ai_scheduler.py --web`：加 `POST /task`、`GET /run?id=`、`POST /run/confirm`；前端显示任务卡列表（来源、状态、产物），手机端只读/输入，确认按钮仅桌面端显示。
8. 第二批：`taptap_cdp.py`（advice_only）→ `trae_queue.py`（人工 kick）→ `workbuddy_cli.py`（登录后启用）。

## 6. 验收与停止条件

**正例**：一句话 → Ollama 拆卡 → 路由 → `win_mcp` 执行 → 独立 verifier 判 → 台账有 `executor` 与成本；手机打开 `http://192.168.1.10:8081/m` 能看到任务与结果。

**反例必须拦住**：
- 含 `write/git/policy/selftest` 的卡派给 L0 → `REFUSED`，`queue\` 无新增文件；
- 回执里 `verdict: "PASS"` → `SELF_JUDGE_ATTEMPT`，不进成功率；
- 同卡重复派单 → 锁命中，不产生第二个队列项；
- 超预算 → 不自动升级 L2，返回需人工确认；
- `advice_only` 的 TapTap 回执 → 拒绝，不进台账统计；
- 两张 GUI 卡并发 → 一张 running 一张 queued，租约不重叠；
- 租约 90s 无心跳 → `STALE_LEASE`，释放并标 `UNVERIFIABLE`；
- WorkBuddy CLI 未登录 → `CHANNEL_UNAVAILABLE` 回落 `win_mcp`；
- TapTap 登录失效 → `ENV_LOGIN_REQUIRED`，0 次后续动作；
- TRAE 无人工 kick 超时 → `AWAITING_HUMAN_KICK`，不假报完成。

**停止条件**：`baseline.py --probes-only` 120/120、`selftest.py` 15/0、`contract_parity_test.py` 12/0、`probe_guard_test.py` 6/0 任一回归即停。