# HUB_BRIDGE — 网页到各云端 AI 的接入方案（TRAE 评审，2026-12-26）

> 本文全部结论来自 2026-12-26 00:50 前后的只读检查：未修改任何代码，未启停任何进程。

## 0. 实际检查范围

**读过的文件**：`docs\hub_bridge_2026-12-26\README.md`、`source\web\ai_scheduler.py`、`source\web\web_ui.html`、`source\bridge\queue.py`、`source\bridge\dispatch.py`。
**跑过的命令**：`netstat` 只读确认 `0.0.0.0:8081 LISTENING pid 15772`。

**没能验证的**（本文中凡涉及这些，均为待验）：

- `cloud.json` 里的密钥是否真实有效（需实际发一次 HTTPS 请求）。
- 8081 的真实返回内容与页面可用性（需发请求或打开页面）。
- TRAE / WorkBuddy / TapTap 三家的通道现状（登录态、CLI 可用性）。
- `selftest.py` 需要 Windows-MCP 8000 在线，本次未跑。

## 1. 逐个云端 AI 的最短可用路径

### 1.1 DeepSeek —— 已经通了九成，只缺一个显式入口

现状：`_cloud_generate`(600) 是真实 HTTPS 调用，`requests.post(CLOUD_BASE + "/chat/completions")`(620-624)，`Authorization: Bearer CLOUD_KEY`(622)，`timeout=180`(623)，**无重试**，异常回落 `_local_generate`(637-640)。配置从 `AI_SCHEDULER_CLOUD_BASE/KEY/MODEL`(78-80) 或 `scheduler_data\cloud.json`(62-74) 读取，`_cloud_ready`(574-576) 为真。

它现在没被用起来，是因为 `intent=chat` 的简单问答在 fast(4511-4512) 和 pro(4537) 就被截走了，cloud 只出现在实体指令(4254-4257)和自检找文件(4288-4291)两处。

最短路径：**不写新客户端**。在 `Scheduler.chat` 增加 `experts` / `route_override` 参数，命中时跳过 fast/pro 判定，直接调 `_cloud_generate`；需要工具的场景才用 `_cloud_agent`(918)。

验收：同一句话不传 `experts` 时仍走 `qwen2.5:3b`(316)（台账 model 字段可证）；传 `["deepseek"]` 时走 cloud 并落一条 runs 记录。

### 1.2 TRAE —— 可以投递，不能自动触发

`queue.py add` 是文件队列 + 锁，网页后端可以直接调用。但 `operable=false` 的人工 trigger 无法由后端代劳。

最短路径：网页 `POST /chat {experts:["trae"]}` → dispatch 写 inbox → 页面显示"已投递 / 待人工触发"，轮询 `outbox\<id>.md` 取结果。

**不要**用 Windows-MCP 去点 trigger：会抢桌面，而且"点到了"不等于"任务开始了"，结果无法验证。

验收：页面状态能走 `pending → 待人工触发 → done`，且 done 时能读回 outbox 文件内容。

### 1.3 WorkBuddy —— 第一版不做自动，退路是人工

自带 CLI 未登录；复用 GUI 登录态没有官方路径。

最短路径：网页生成一段 prompt 到剪贴板，并明确提示"需手动执行 `-p`"。不做就明确显示"人工"，别假装已接入。

### 1.4 TapTap AI —— 只读抓取勉强可行，其余不可行

它是 `advice_only`，不进执行链。可行做法只有：专用 Edge profile 打开其页面，**只读取回答文本**。任何输入、点击都不可行——会抢焦点，且没有稳定选择器。

建议第一版不做；退路是"复制问题 + 人工粘贴回来"。

## 2. 数据模型与端点

不新增 `/task`（避免出现第二套派单）。改动集中在：

- `POST /chat` 增加 `experts: ["deepseek", ...]`，返回 `{job, runs:[{expert,status}]}`。
- 新增 `GET /runs?session=`（只读，页面与手机端都用它）。
- 每条专家结果落盘：`scheduler_data\runs\<session>\<expert>-<runid>.json`，字段：`expert / model / started_at / ended_at / ms / cost_est / status / answer / error`。
- `web_ui.html`：消息上加"AI 名字 + 进行中/完成/失败"标签；沿用现有 900 ms 轮询 `GET /job`(277-289)。

手机端只读：只给"提一句话 + 看列表"，不给任何批准类按钮。

## 3. 并发与"不抢桌面"

**必须串行**：一切真桌面动作（键盘注入、UIA 点击、SendKeys）、TRAE 与 WorkBuddy 的窗口操作。

**可以并行**：纯云端 API 调用、只读抓取、本地小模型问答、文件读取。

现有缺口两处：

1. `dispatch.py` 只调 `queue list`(171) 和 `queue done`(185)，**不 claim** → 两个派单方会同时抓到同一张卡。
2. `queue.py` 有 claim 锁与 `owner + claimed_at`(337-341)，但**没有心跳**，只有 `RECLAIM_SECONDS=30min`(70)。

最小方案：dispatch 改成 `claim → execute → done`，执行中每 5 秒 renew 一次 `claimed_at`；回收逻辑先看 `claimed_at` 是否在 90 秒内更新过，没有再回收。

**"绝不把任务粘进用户当前聊天窗口"的护栏**：注入前记录前台 hwnd 并在白名单里校验，不在白名单直接 `REFUSED`；注入后再核对一次 hwnd 未变，变了立即中止并记录。

## 4. 安全与成本

- 8081 现状：`0.0.0.0` 监听(5322,5331)、无 token、`Access-Control-Allow-Origin: *`(4821)；`AI_SCHEDULER_API_KEY`/`api_key.txt`(293-308) 的鉴权只用在 `/v1`(5003)。
- 必做两步：**绑定改回 `127.0.0.1`**（外部访问走 Tailscale / SSH 转发）；**把已有 API key 校验扩到 `/chat` 与 `/job`**。任选其一都不够——绑 loopback 挡不住本机其它进程，token 挡不住局域网嗅探。
- 成本：`dispatch` 已有日预算(130)与超预算异常(959-960,977)，但 **`/chat` 的 cloud 分支绕过 dispatch**，必须在 `_chat_once` 里同样记 `cost_est` 并查预算，否则"多专家会诊"能一击穿预算。
- 确认闸：写、git、越界、升级到云端、超预算 → 置 `pending-confirm`，**只允许桌面端批准**。

## 5. 1–2 天 MVP 顺序

| 时间 | 改动 | 验收 |
|---|---|---|
| D1 上午 | `ai_scheduler.py`：`/chat` 加 `experts`，`Scheduler.chat` 加 `route_override`，`_chat_once` 支持显式 cloud 并落 runs | 不传 experts 仍走 3b；传 deepseek 走 cloud 并落盘 |
| D1 上午 | `web_ui.html`：专家选择 + 状态标签 | 页面上能看到两个专家各自状态 |
| D1 下午 | `dispatch.py`：改 `claim → execute → done` | 两个 dispatch 并发，只产生一次执行 |
| D1 下午 | `queue.py`：加 `renew` 心跳（每 5 s） | 跑 40 分钟长任务不被回收；`--force` 仍能回收 |
| D2 上午 | `ai_scheduler.py`：8081 绑 `127.0.0.1` + `/chat`、`/job` 加 token 校验 | 局域网 IP 访问失败；本机无 token 401、带 token 200 |
| D2 上午 | `ai_scheduler.py`：cloud 分支接预算与成本记录 | 日预算改 0.01 后 cloud 被拒、本地仍可用 |
| D2 下午 | 回归 + 文档 | 四组基线保持 120/120、15/0、12/0、6/0 |

**回退**：每一步都能单独回退——`experts` 不传即旧行为；dispatch 改动可用 `--no-claim` 开关回到旧路径；8081 绑定改回 `0.0.0.0` 即恢复（但那是退步，不建议）。

## 6. 明确说不能做的

1. **WorkBuddy headless**：CLI 未登录、无复用 GUI 登录态的官方路径 → 不可行。退路：人工粘贴 + 明确标注"人工"。
2. **TapTap 自动提问/点击**：需要模拟输入，会抢焦点且选择器不稳 → 不可行。退路：只读抓取，或人工。
3. **Windows-MCP 自动点 TRAE trigger**：抢桌面，且"点到了"不等于"开始了" → 不可行。退路：投递 + 待人工触发。
4. **把 `/chat` 直接暴露到局域网**：无鉴权 + CORS `*`，等于把派活入口交给整个网段 → 不可行。

## 7. 基线风险

`baseline.py --probes-only`(120/120)、`selftest.py`(15/0)、`contract_parity_test.py`(12/0)、`probe_guard_test.py`(6/0) 均**不 import** `ai_scheduler` / `queue` / `dispatch`，因此改 `source\web` 与 `source\bridge` 不会直接破坏它们。

两个间接风险：

- `baseline --probes-only` 读的是真实探针数据；若顺手改了 agent 的事实字段，会连累它。**本次范围不含 agent。**
- `selftest.py` 需要 Windows-MCP 8000 在线；8000 的 Bearer token 已启用，跑前确认 token 已注入环境变量，否则会出现"改 web 层导致 selftest 红"的误判。
