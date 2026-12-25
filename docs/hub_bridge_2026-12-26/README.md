# 网页接入多个云端 AI — 源码评审包（2026-12-26）

这次不是再要一份通用架构，而是请大家**基于本目录里的真实源码和真实本机环境**，回答：这个简化网页怎样最先、最稳地接上 DeepSeek、TRAE、TapTap AI、WorkBuddy，并且结果回写同一个网页、手机也能看。

## 1. 当前问题一句话

- 页面（`source/web/web_ui.html`，线上由 `D:\tools\ai_scheduler.py --web` 在 `0.0.0.0:8081` 提供，`/m` 是手机入口）只有一个对话输入框，后端 `POST /chat` 走 `ai_scheduler.py` 的本地多模型调度；**没有**任何 TRAE / TapTap AI / WorkBuddy 的入口、标签或回执。
- 选项“本地模型操作 / 云端”只表示**是否允许**云端模型；实测简单问答仍会路由到本地 `fast`（`qwen2.5:3b`），正经问句路由到本地 `pro`，并不会默认把消息发给 DeepSeek 或任何桌面云端 AI。
- 已有 DeepSeek 配置（`D:\tools\scheduler_data\cloud.json`：`https://api.deepseek.com/v1`，`deepseek-chat`，密钥不在本目录），但只被特定路径调用。
- 已有 `D:\索引\data\queue.py`（TRAE 文件队列）和 `D:\tools\dispatch\dispatch.py`（DeepSeek 判定 + 队列），但都没有接到这个网页。

## 2. 真实源码与关键位置

### 网页与调度器（主链路）

- `source/web/web_ui.html`（506 行，线上实际文件）
  - `/chat` 提交：约 293 行；异步轮询 `/job`：273 行；
  - `/status`：402、443 行；`/metrics`：469 行；`/history`：484 行；`/mode`：349 行；
  - “手机看”按钮和弹窗：149、175–184、385–421 行；窄屏 ≤640px 隐藏按钮。
- `source/web/ai_scheduler.py`（5366 行，线上实际文件，无密钥）
  - 云端配置 `_load_cloud_config`：65 行；`_cloud_generate`：600 行；`CLOUD_BASE/CLOUD_KEY/CLOUD_MODEL`：77–80 行；
  - 云端带工具 `_cloud_agent`：918 行；
  - 模型模式 `_model_mode / _local_only`：109–115 行；
  - 对话核心 `Scheduler.chat`：约 4440–4700 行；**简单问答 → 本地 fast**：4509–4532 行；**正经问句 → 本地 pro**：4534–4546 行（注释明确“不打云端省钱”）；
  - `_chat_once`：4847 行；HTTP 路由：`GET /`、`/m` 4961 行；`/status` 5127 行；`/chat` 5192 行；`/job` 5206 行；异步任务 `_run_chat_job`：约 4841 行起；
  - 监听：`run_web(sched, host="0.0.0.0", port=8081)` 5322 行；目前整个 8081 **没有鉴权**（仅靠局域网/Windows 防火墙规则 `Scheduler-8081` 放行）。

### 现有执行 / 验收底座（`source/scheduler/`）

- `watch.py` → `run_task.py` → Windows-MCP 8000，任务卡 JSON 进 `inbox\`，结果进 `done\`/`failed\` + `ledger.csv`；`run_task.py` 已支持 `line_count/char_count/dir_count/write_file/screenshot/web_read/web_act`。
- `task_card.py` / `action_contract.py` / `web_verdict.py` / `ui_verdict.py` / `ui_adapter.py` / `agent/cdp_agent.py`：任务卡、动作白名单、独立验收器、Edge CDP 9223 + Playwright 的网页执行器。
- 当前基线（之前已验收）：`baseline.py --probes-only` 120/120，`selftest.py` 15/0，`contract_parity_test.py` 12/0，`probe_guard_test.py` 6/0。改动不得破坏。

### 现有云端 AI / 队列桥（`source/bridge/`）

- `queue.py`（`D:\索引\data\queue.py`）：TRAE 本地会话的文件队列。`inbox.md` 追加 pending 任务，`outbox/<id>.md` 收回执，`queue.py list/claim/done/fail/add/set/gc` 命令行；文件头注释写明 **“Trae 本地会话 operable=false，外部无法直接写入，只能由人在窗口里发一句触发，然后由本工具按固定文件协议领取/完成/失败/归档任务”**。
- `dispatch.py`（`D:\tools\dispatch\dispatch.py`）：读任务书和结果摘要，用 DeepSeek 做 PASS/打回，读写 `queue.py` 的 inbox/outbox；有每日 2 元预算与成本日志。**目前没有被 `ai_scheduler.py` 或网页调用。**

## 3. 本机真实通道状态（实测）

| 通道 | 状态（2026-12-26 实测） | 可用入口 | 关键限制 |
|---|---|---|---|
| 本地 Ollama | 在线 | `127.0.0.1:11434`，qwen2.5:3b / qwen3:8b / qwen2.5-coder:14b / qwen2.5vl:3b 等 | 免费；简单问答默认走它 |
| DeepSeek 云端 API | 已配置，网页简单问答未走它 | `cloud.json` → `https://api.deepseek.com/v1`，模型 `deepseek-chat` | 只有特定 `_cloud_agent`/工具路径调用；简单问答被 `fast/pro` 分流 |
| Windows-MCP | 在线，120/120 探针通过 | `127.0.0.1:8000`（Bearer token，见 `.secrets`，不入库） | 可操作真实桌面；适合作为受控 GUI 执行通道 |
| TRAE | 应用在运行；文件队列存在 | `D:\索引\data\queue.py` + `D:\索引\data\inbox.md` | 本地会话 `operable=false`，无人发一句触发就不 claim；没有直接 HTTP API |
| WorkBuddy 5.13.2 | GUI 已登录；附带 CLI 可用但**未登录** | CLI 内核 `...\resources\app.asar.unpacked\cli\dist\codebuddy-lite-wb.mjs`（`--version` 2.185.0；支持 `-p/--print`、`--output-format json|stream-json`、`--json-schema`、`--tools`、`--mcp-config`、`--session-id`、`--serve`、`--acp`）；内置 node `...\binaries\node\versions\22.23.4-6\node.exe` | 实测 `-p` 返回 `Authentication required. Please use /login command to sign in to your account`；无公开 HTTP `/task` `/chat` API；内部监听 18488/39099/39140/57826/57834/60267/62470 只是内部代理；`~/.workbuddy/projects`、`logs`、`audit-log` 不是任务收件箱 |
| TapTap AI | 网页版，用户在普通 Edge 中已登录 | `https://sight.taptap.cn/...`（页面会话，无官方 API 文档） | 专用 Edge CDP 9223 目前只有 Bing 标签页（独立 profile 未必有 TapTap 登录）；未发现公开 HTTP 任务接口 |
| 网页 / 手机 | 在线 | 桌面 `http://127.0.0.1:8081/`，手机同一 Wi-Fi `http://192.168.1.10:8081/m`；`/status.mobile_url` 返回地址 | 8081 在局域网无鉴权；手机只应看/输入，高风险确认需桌面端 |

## 4. 网页截图 / 静态快照

- 实际页面源码：`source/web/web_ui.html`
- 离线可点的静态快照：`webpage/web_ui_snapshot.html`（mock 了 `/status`、`/history`、`/chat`，只展示界面，不发真实请求）
- 桌面和手机宽度截图：`screenshots/desktop.png`、`screenshots/mobile.png`

## 5. 请基于当前环境回答（不要泛泛而谈）

1. **每个云端 AI 的“真正可打通”最小路径是什么？**
   - WorkBuddy：当前 GUI 已登录但自带 CLI 未登录。是让用户执行一次 `/login` 后走 `-p/--print` headless，还是有办法复用 GUI 登录态？如果都不可行，是否用 Windows-MCP 自动操作已登录 GUI？请给确切命令/文件路径/验证方法。
   - TRAE：`queue.py add` 能否由网页后端直接调用？`operable=false` 的人为 trigger 能否、应否由 Windows-MCP 自动发？如果不能自动，怎样在网页上明确显示“已投递、待人工触发”，并可靠回收 outbox 结果？
   - TapTap AI：最低成本可靠方式是专用 Edge 9223 profile 登录后做 CDP 自动化、直接找网页内部 JSON 接口、还是第一版不做自动、只把问题复制到 TapTap 页面人工问？请结合源码 `agent/cdp_agent.py` 给具体做法与风险。
   - DeepSeek：希望网页上用户能**一条消息发给指定云端 AI 或全部 AI 会诊**；如何在 `ai_scheduler.py` 路由中加“云端直答/会诊”而不破坏原有本地免费默认？`_cloud_generate`、`_cloud_agent`、`_chat_once` 哪个该复用？
2. **数据模型与接口**：建议在 `ai_scheduler.py` 增加哪些端点（如 `POST /task`、`GET /run`、`POST /run/confirm` 或复用 `/chat` 加 `experts` 字段）？回复怎样持久化、怎样在 `web_ui.html` 里以“AI 名字标签 + 进行中/完成/失败”显示？手机端要能看且不增加危险操作。
3. **并发与桌面不被打断**：TRAE/WorkBuddy/TapTap/Windows-MCP 都要碰同一台真桌面时，谁必须串行、谁可并行？给出最小可用的租约/队列方案，以及“绝不把任务粘贴进用户当前聊天窗口”的护栏。
4. **安全与成本**：8081 无鉴权且手机在局域网可访问；接入云端 AI 和桌面后如何避免别人用手机/局域网触发高风险动作？DeepSeek/TRAE/WorkBuddy 的预算/人工确认闸门怎么落在现有代码里？
5. **1–2 天 MVP 具体顺序**：按真实文件列出要改的最小集合、每步验收、失败回退；必须保持既有 4 组基线测试不变绿到红。
6. **明确说不能做的**：哪条路在当前离线安装环境下目前不可行，退路是什么。

## 6. 输出方式

- 请把完整建议写成 `docs/HUB_BRIDGE_TRAE_2026-12-26.md` / `docs/HUB_BRIDGE_WORKBUDDY_2026-12-26.md`（TapTap AI 可直接回复文本，由主 Agent 落盘为 `HUB_BRIDGE_TAPTAP_2026-12-26.md`），**不要直接改动本目录的源码快照或线上代码**。
- 少写“应该引入框架”，多写“当前这台 Windows 上、这些文件、这些入口，第一步改哪里、怎么验证、失败怎么办”。