# 网页接入多云端 AI — WorkBuddy 侧落地建议（2026-12-26）

> 结论先行：基于 `hub_bridge_2026-12-26` 源码快照与本机实测，**WorkBuddy 最稳入口不是 CLI 也不是 GUI 自动化，而是已过 120/120 探针的 Windows-MCP 8000 受控通道**；CLI 当前独立启动不继承 GUI 登录态，必须真机人工 `/login` 一次才可用。网页后端**不要改 `Scheduler.chat` 的本地默认分流**，在 `ai_scheduler.py` 旁挂一组新的 `/hub/*` 只读/受控接口，用 `experts` 显式点名才触发云端或桌面 AI。

## 0. 本轮实查依据（本机，非假设）

| 项 | 实测结果 |
|---|---|
| WorkBuddy CLI | `C:\Users\Administrator\AppData\Local\Programs\WorkBuddy\versions\5.13.2\resources\app.asar.unpacked\cli\bin\codebuddy`，`--version` → `2.185.0`；`-p --tools "" "只回复两个字：可用"` → `Authentication required. Please use /login command to sign in to your account` |
| CLI 凭据机制 | `cli\dist\codebuddy-lite-wb.mjs` 内有 `CODEBUDDY_AUTH_SESSION_FILE_DESCRIPTOR`、`CODEBUDDY_API_KEY_FILE_DESCRIPTOR`、`CODEBUDDY_AUTH_TOKEN_FILE_DESCRIPTOR`、`CODEBUDDY_AUTH_SNAPSHOT_PATH`（快照含 `session` 或 `authToken`），`/login` 为内置 slash 命令（"Switch Tencent Cloud … accounts"）。说明 GUI 拉起子进程时存在凭据交接，但**独立启动的 CLI 没有自动继承** |
| 监听端口 | `127.0.0.1:8000` Windows-MCP（Bearer）；`9223` 专用 Edge（当前仅 Bing）；WorkBuddy-app/daemon 18488、39099、39140、57826、57834、60267、62470 + `editor_sdk.exe` 39150：日志证实为 McpAppsHost / EditorSdkMcpProxy / EditorSdkStaticCacheProxy / Vlm 等内部代理，非内部请求一律 403/404，39150 仅 `/health` 200 `ok`，无公开 `/task`/`/chat` |
| 8081 鉴权现状 | `ai_scheduler.py:4955-4960` 仅对带 CF 头的隧道禁非 `/v1`；`4997-5028` `/v1/*` 有 `_auth_ok` Bearer；其余含 `/chat`、`/mode`、`/config`、`/restart_model` **全部无鉴权**，且 `5322` 监听 `0.0.0.0:8081` |
| 源码分流 | `Scheduler.chat` 4509-4532 简单问答→本地 `fast`（qwen2.5:3b）；4534-4546 正经问句→本地 `pro`（14b，注释"不打云端省钱"）；`_cloud_allowed()` = `_cloud_ready() and not _local_only()`；`_cloud_generate` 600、`_cloud_agent` 918、`_chat_once` 4847、`/chat` 5192、`/job` 5206 |

## 1. WorkBuddy 怎样最稳接进网页

**三条路，按稳定性排序：**

1. **首选（MVP 立即可用）：Windows-MCP 8000 通道**。网页后端不直接驱动 WorkBuddy 客户端，而是把任务卡投递到 `D:\调度器\inbox\*.json`，由 `watch.py → run_task.py → mcp_client.py`（`127.0.0.1:8000` + `.secrets\mcp_token`）执行，`action_contract.py` 白名单 + `ui_verdict.py`/`web_verdict.py` 独立判定，结果进 `done/`/`failed/`、`ledger.csv`。这条链已过 120/120 探针，且天然不碰任何聊天窗口。验证：`python -X utf8 baseline.py --probes-only`。
2. **CLI 是否复用 GUI 登录态：当前不能，必须 `/login` 一次**。确切命令（真机终端、由人执行）：
   ```
   "C:\Users\Administrator\AppData\Local\Programs\WorkBuddy\versions\5.13.2\resources\app.asar.unpacked\cli\bin\codebuddy" /login
   "...\codebuddy" -p --tools "" "只回复两个字：可用"
   ```
   登录前第二条报 `Authentication required`；登录后应返回"可用"，再验结构化输出：
   ```
   "...\codebuddy" -p --output-format json --json-schema "{\"type\":\"object\",\"properties\":{\"answer\":{\"type\":\"string\"}},\"required\":[\"answer\"]}" --tools "Read" "一句话总结 D:\调度器\README.md"
   ```
   不建议写程序去读 `~/.workbuddy/auth/workbuddy-desktop.info` 或伪造 `CODEBUDDY_AUTH_SNAPSHOT_PATH` 交接 GUI 凭据——那是 GUI 内部机制，且涉及凭据泄露。登录态打通后，`hub/adapters/workbuddy_cli.py` 才置 `enabled=true`，在此之前保持 disabled，回落通道 1。
3. **Windows-MCP 操作已登录 GUI：只作备用，不作默认**。可行但会抢前台，必须持唯一租约（见 §3），且绝不向用户当前打开的 WorkBuddy/TRAE 聊天窗口粘贴任务。

**其余 AI 最小路径（与网页对齐）**：
- **DeepSeek**：复用 `_cloud_generate`（600 行，纯文本直答、失败回落本地）作云端直答；需要只读查本机时复用 `_cloud_agent`（918 行，带只读工具，受 `_cloud_allowed()` 约束）。**不要动 `Scheduler.chat` 的 fast/pro 默认路径**，在 `_chat_once`（4847）入口处按新增 `experts` 字段显式分流。
- **TRAE**：`python D:\索引\data\queue.py add --id <id> --summary "<...>"` 可由网页后端直接调用；但 `queue.py` 文件头写明本地会话 `operable=false`，**必须有人在 TRAE 窗口发一句触发**才 `claim <id> --owner ...`，`done <id> --file ...` / `fail <id> --reason ...` 回收 outbox。不要用 Windows-MCP 自动去 TRAE 窗口发这句触发（会抢用户窗口）；网页明确显示 `awaiting_human（已投递，待在 TRAE 发一句触发）`。判定复用 `D:\tools\dispatch\dispatch.py run/check/verify-new`（已有每日 2 元预算与 `cost_log.jsonl`）。
- **TapTap AI**：专用 Edge 9223 目前只有 Bing 标签页、独立 profile 无登录态；第一版**不做自动**，网页给"复制问题"按钮由人粘贴；第二版再在 9223 登录后用 `agent/cdp_agent.py` 的 `aria_snapshot()`/`get_by_role` 做独立 tab 自动化，禁止碰用户普通 Edge 的已登录会话。

## 2. 网页后端最小接口与数据结构

**新增文件 `D:\tools\hub\`（不动 `Scheduler.chat` 和老 `/chat` 行为）**，在 `ai_scheduler.py` 的 HTTP 分发链里追加分支（放在 `5192 /chat` 之前）：

| 端点 | 用途 |
|---|---|
| `POST /hub/task` | `{prompt, session, experts: ["deepseek"\|"workbuddy"\|"trae"\|"taptap"\|"all"], confirm?: bool}` → 返回 `{run_id, runs:[...]}`；`experts` 缺省/空时**不触发任何云端 AI**，走原 `/chat` |
| `GET /hub/runs?session=` | 手机与桌面共用的只读结果列表（按 `created_at` 倒序，含每条专家的状态） |
| `GET /hub/run?id=` | 单条明细（prompt、answer、observed、artifacts、failure_code、verdict） |
| `POST /hub/run/confirm` | 仅桌面端带 token 调用，批准高风险执行/预算升级；手机端不提供此按钮 |

**持久化结构**（落 `D:\tools\scheduler_data\hub_runs.jsonl`，只追加，避免 `SESSIONS` 内存态重启即丢）：
```json
{"run_id":"...","session":"web-main","parent_msg_id":"...","expert":"deepseek",
 "status":"queued|running|awaiting_human|done|failed|refused|unverifiable",
 "prompt":"...","answer":"","observed":{},"artifacts":[],"failure_code":null,
 "verdict":null,"verifier":"","cost_points_est":0,
 "created_at":0,"updated_at":0,"source":"api|taskcard|outbox"}
```
`verdict` 恒由独立 verifier 写，执行方填 `observed`/`failure_code`，填 `verdict` 判 `SELF_JUDGE_ATTEMPT`。

**前端 `web_ui.html`**：`send()`（293-328）上方加一排专家 chips（默认全不选，仅"本地"），选中后 POST `/hub/task` 而非 `/chat`；`pollStatus()`（450-474，2s 轮询）顺带拉 `/hub/runs?session=`，每条回复渲染 `AI 名字标签 + 状态徽标（进行中/待人工触发/完成/失败）`。`/m` 与 `/` 共用同一 HTML（4961 行），在 `@media (max-width:640px)`（121-140）里隐藏专家选择与确认按钮，手机只显示结果与输入。

## 3. 桌面唯一租约 / 不打断用户窗口

- **租约文件** `D:\tools\scheduler_data\desktop_lease.json`：`{owner, pid, task_id, acquired_at, expires_at, heartbeat}`；`os.open(..., O_CREAT|O_EXCL)` 原子创建，TTL 90s + 每 20s 心跳，超时由 `hub/lease.py` 释放并标 `STALE_LEASE → UNVERIFIABLE`。
- **串行 vs 并行**：`workbuddy`（Windows-MCP 或 CLI）、TRAE 人工 kick、TapTap 浏览器自动化、任何 UIA 操作**必须持租约串行**；`deepseek`、`ollama`、Outbox 轮询**可并行**。
- **硬护栏**：禁止向用户当前 WorkBuddy / TRAE / TapTap 聊天窗口粘贴任务；GUI 型 worker 只操作专用 profile（Edge 9223）或受控桌面通道（Windows-MCP 8000 + `policy.json`）；TRAE 一律走 `queue.py add` + `awaiting_human`，不代发人为 trigger。

## 4. 8081 局域网无鉴权防误触

1. **只给新接口加 token，不动老 `/chat`**：`D:\tools\scheduler_data\hub_token`（gitignore）作为 `X-Hub-Token` / `Authorization: Bearer`，`/hub/task`、`/hub/run/confirm` 无 token 返回 401；`GET /hub/runs` 只读放行。
2. **手机默认只读**：`/m` 隐藏专家 chips 与确认按钮；手机端提交需桌面端先生成一次性配对码（或走 Tailscale 后同源访问）。
3. **同源 + 限流**：写接口校验 `Origin`/`Referer` 为 `127.0.0.1:8081` 或 `192.168.1.10:8081`；`/hub/task` 限速 1 次/分钟，并限制 `experts` 白名单与 prompt 长度；累计数点超预算即停并提示"需要你点头"（预算口径复用 `dispatch.py` 的 `DISPATCH_DAILY_BUDGET_CNY=2` + `cost_log.jsonl`）。
4. **不暴露公网**：保持现有 CF 隧道只放行 `/v1/` 的规则（4955-4960），不把 8081 映射到公网；出门用 Tailscale 组网。

## 5. 1–2 天 MVP 与验收

| 顺序 | 文件 | 最小改动 | 验收 |
|---|---|---|---|
| 1 | `D:\tools\hub\{store.py,lease.py,adapters.py,api.py}`（新增） | jsonl 存储、桌面租约、各 adapter、`/hub/*` 分发 | 单测：租约互斥、jsonl 追加、token 401 |
| 2 | `D:\tools\ai_scheduler.py`（改，仅分发链 ~60 行） | 挂 `/hub/*`；`/hub/task` 的 `deepseek` 复用 `_cloud_generate` | 老 `/chat` 简单问答仍 fast、正经问句仍 pro |
| 3 | `D:\tools\web_ui.html`（改） | 专家 chips + 状态徽标 + `/m` 隐藏高危控件 | 桌面/手机截图对照 `screenshots/*.png` |
| 4 | `D:\调度器\inbox` + `hub/adapters/workbuddy.py` | 任务卡 → `watch.py/run_task.py` → Windows-MCP 8000 → `ui_verdict.py` | 正例：网页选 WorkBuddy → 只读取证回写；反例：自判 PASS 被抓 |
| 5 | `hub/adapters/trae_queue.py` + `taptap_copy.py` | `queue.py add` + `awaiting_human` + outbox 回收；TapTap 只复制问题 | 无人工 kick 超时标 `awaiting_human`，不假报完成 |
| 6 | `tools/workbuddy_cli_probe.py`（新增） | 只读探测 `-p` 是否仍需 `/login` | 未登录回落 `win_mcp`；登录后 `--json-schema` 验证通过 |

**验收正反例**：
- 正：网页选 `deepseek` 或 `all` → 各自带 AI 标签回写，手机刷新可见；选 WorkBuddy → 经 Windows-MCP 只读取证 → 独立 verifier 判 → 台账一行。
- 负 1：未选专家直接发消息 → 仍走本地 fast/pro，不产生任何云端费用。
- 负 2：`/hub/task` 无 token → 401，不创建 run。
- 负 3：两张 GUI 卡同时到 → 一 `running`、一 `queued`，租约不重入；90s 无心跳 → `STALE_LEASE`。
- 负 4：回执含 `verdict:"PASS"` → `SELF_JUDGE_ATTEMPT`，不进成功率。
- 负 5：TRAE 卡无人工 kick → `awaiting_human` 超时，不假报完成。
- 负 6：`/local_only()` 为真时即使显式选 `deepseek` → `REFUSED`，不调云端。

**基线保护**：每步结束跑 `D:\调度器\baseline.py --probes-only` 120/120、`selftest.py` 15/0、`contract_parity_test.py` 12/0、`probe_guard_test.py` 6/0，任一回归即停并回滚该步；`hub/` 完全在 `D:\调度器` 之外，只新增不改其源码。

**明确不能做（当前离线安装环境）**：CLI 未 `/login` 不能 headless；不提取/伪造 GUI 凭据；不自动操作 TRAE 窗口发人为 trigger；9223 未登录不做 TapTap 自动提问；不做 8081 公网暴露。退路分别是 Windows-MCP 8000、`queue.py add + awaiting_human`、TapTap"复制问题"按钮、Tailscale 组网。
