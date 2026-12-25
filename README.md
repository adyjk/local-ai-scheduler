# Local AI Scheduler（D:\调度器）

一个跑在 Windows 真机上的本地 AI 调度/执行/验收最小闭环：

```
任务 JSON → inbox\ → watch.py（常驻轮询）→ run_task.py → Windows-MCP（PowerShell）
                                                │
                         本地独立复算 vs MCP 回复 → 判定 PASS / FAIL / UNVERIFIABLE
                                                │
                               done\ / failed\ + ledger.csv + watch.log
```

核心原则：**换一件同类的活，不改代码**。执行方不能给自己发合格证，验收挂在调度之下；所有判定都要写进 `ledger.csv` 台账，口头 PASS 不算。

- 机器生成的实时进度快照：[`PROGRESS.md`](PROGRESS.md)（由 `progress_sync.py` 自动生成，勿手改；本 README 的人工结论仍以手写内容为准）。

## 目录

| 文件 | 作用 |
|---|---|
| `watch.py` | 文件监听执行器：每 2 秒扫描 `inbox\*.json`（mtime < 1s 视为仍在写，跳过），调用 `run_task.py`；返回 0 → `done\`，非 0 → `failed\`；过程逐行写 `watch.log`。支持 `--once`。 |
| `run_task.py` | 单任务执行器：读任务 JSON，按 `check` 字段分派 `line_count` / `char_count` / `dir_count` / `write_file` / `screenshot` / `web_read` / `web_act`；读类经 MCP PowerShell 取回并本地独立复算，写入经 `allow_write` 护栏后落盘并读回校验，截图经 MCP Screenshot 取 image content 后本地复算 >10KB/签名/IHDR>0/4a 自报尺寸/4b WMI 当前分辨率；网页卡同步起 `agent\cdp_agent.py` 子进程，只解析 agent 返回的**事实**，由 `web_verdict.py` 独立判 PASS/FAIL/UNVERIFIABLE（P0-1），PASS 的 `out` 由 `run_task` 落盘并读回；写 `ledger.csv`。PASS 退 0，FAIL 退 2，越界 REFUSED / 未知 check / 取证缺失 UNVERIFIABLE 退 3。 |
| `agent\cdp_agent.py` | 本地网页执行层：Playwright（连接 9223 端口的专用 Edge，profile=`D:\调度器\edge_profile`）+ Ollama `qwen2.5:14b-instruct`；子命令 `--doctor / --read / --pick / --act`；模型只回候选编号 `{"pick":N,"why":"..."}`，执行动作由程序按白名单 `nav/type/click/wait/read` 构造；**P0-1 起只回事实（`exec_status/stop_reason/got/titles/page_title/picked/page1_first` 等），不再自报 PASS/FAIL、不再写 `out`**；详情写 `done\<id>.result.json`，截图写 `sandbox\web\`。 |
| `pw_mcp_compare.py` / `agent\pw_mcp_agent.py` / `agent\pw_mcp_client.py` | playwright-mcp 并行后端 A/B 初测（仅 URL 分页卡，不改生产路径）：同一任务卡、同一模型 pick、同一 `web_verdict`；10 正 + 10 反实测与现有 cdp 同为 10/10，但每轮多约 2.3~3.9s MCP 开销。详见 `docs\PW_MCP_COMPARE_2026-12-25.md`，记录 `experiments\pw_mcp_compare_10.json`。 |
| `web_verdict.py` | P0-1 独立网页判定器：只消费任务卡 + agent 事实，复算 `exact/structure/pagination`；识别旧协议/伪造负载里的自报 `status`，事实不符却自报 PASS 时返回 `false_green=true`。 |
| `probe1.py` | Windows-MCP 链路自检：数字对齐 + 缺失文件反例必须报错；请求自动携带 Bearer token。 |
| `mcp_auth.py` / `mcp_client.py` / `start_windows_mcp.ps1` | MCP 鉴权与客户端：`load_mcp_token()` / `auth_header()` 从 `WINDOWS_MCP_AUTH_KEY` 或 `.secrets\mcp_token` 读取 token（缺失即拒绝）；`MCPClient` 是带鉴权的 streamable HTTP 客户端；启动脚本由计划任务 `windows-mcp-server` 调用，读 token 注入 `WINDOWS_MCP_AUTH_KEY` 后启动 127.0.0.1:8000。token 文件已 gitignore，ACL 仅 Administrator/SYSTEM 完全控制、localai 只读。 |
| `agent\selector_agent.py` / `probes\*.json` / `probe_runner.py` | 三层能力探针：模型只从程序给出的编号候选里挑 `{"pick":N,"why":"..."}`（无合适必须 `pick=0`）；A=命令行写文件并独立 SHA-256 回读，B=网页 DOM p5 / p5_no_pager，C=记事本 UIA 写文本并剪贴板回读。`probe_runner.py --suite A|A-neg|B|C|all --trials 20`，事件写 `metrics.jsonl`（source=`probe_a`/`probe_a_neg`/`probe_b`/`probe_b_neg`/`probe_c`/`probe_c_neg`）。 |
| `baseline.py` | P0-2 口径分离：默认生产口径排除 `selftest` 与 `probe*`；`--probes-only` 只看探针卡且排除 `*_raw` 原始事件；`--all` 才混看；输出新增 `by_source_check`（每组 n/通过率/P50/P95/失败码）。 |
| `selftest.py` | 一命令全验：`python selftest.py` 跑 15 条判据并输出表；全绿退出 0，任一红退出 2；每条实际输出追加进 `ledger.csv`。只通过 `subprocess` 调 `run_task.py`，不 import 其函数。 |
| `action_contract.py` / `ui_verdict.py` / `ui_adapter.py` / `contract_parity_test.py` | 统一动作与判定合同最小版：动作注册表 + 任务卡 `domain/action_set` precheck；`ui_verdict.judge(observed, expect)` 为 web/desktop 共同判定入口（含 `form` 字段回读）；`contract_parity_test.py` 12 项离线 parity/反证（含 B 环境前置闸与单字符 evidence 反证）。 |
| `progress_sync.py` / `PROGRESS.md` | 自动进度同步：`--check` 只比较（变化退 1）、`--write` 原子写 `PROGRESS.md`、`--commit-push` 仅提交 `PROGRESS.md`（带 `[skip ci]`）并可选 push；只写机器事实，不改 README 手写段落；非进度文件脏或存在非进度待推送提交时只生成本地报告并标记 STALE，不提交不推送。 |
| `tasks\a.json` ~ `r1.json`、`w1/w2`、`s1`、`p1/p2/p2_wrong/p2_no_go/p3/p3_wrong/p4_leak/p5/p5_no_pager/p6/p6_badout/p6_no_pager` | 任务卡：行数正例、缺失文件反例、字符数 CRLF/LF、目录条目数、未知 check、写白名单正反例、读越界反例、截图感知卡、网页只读/动作卡（正反例）、真实站点（必应）结构判据正反例、点击外链越界拦截卡、真实 DOM 翻页正反例、翻页并落盘第二页标题的多步卡及两条反证。 |
| `gen_tasks.py` | 批量真活生成器：扫 `D:\索引\data\outbox\*.md`，为每个文件生成一张 `line_count` 卡到 `inbox\tNNN.json`；`inbox` 非空时拒绝覆盖。 |
| `ledger.csv` | 台账：`ts,task,file,truth,mcp,verdict`（仅本地生成，已加入 `.gitignore`）；数据行 = 总行数 − 1（表头）。 |
| `watch.log` / `selftest_last_run.txt` | 自动执行日志 / 最近一次全验表（仅本地生成，已加入 `.gitignore`）。 |
| `GOAL.md` / `DECISIONS.md` | 大目标分层缺口 / 关键技术决策与上游改动记录。 |
| `projects.json` | 本机 AI 相关项目登记表（路径、端口、探活、权限级别 read/write/danger）。 |
| `docs/shots/` | 每一步验收的分享图（step01 ~ step05）。 |

## 运行条件

- Windows 10/11 真机，Python 3.13（`python --version`）。
- Windows-MCP 0.8.5 后台常驻：`http://127.0.0.1:8000/mcp`（streamable-http，仅回环），**必须带 Bearer token**（Windows-MCP 原生 `--auth-key` / `WINDOWS_MCP_AUTH_KEY` 中间件）：未鉴权请求返回 401；token 存 `D:\调度器\.secrets\mcp_token`（不入库，ACL 仅本机管理员/SYSTEM 可写、`localai` 可读）。仓库内脚本统一经 `mcp_auth.py` 附带 `Authorization: Bearer ...`。
  - 计划任务 `windows-mcp-server` → `start_windows_mcp.ps1`；旧 `C:\Users\Administrator\.windows-mcp\start-server.cmd` 已改为转调同一脚本，避免绕过鉴权。
  - 协议：先 `initialize`（`protocolVersion: 2025-03-26`），再 `notifications/initialized`，最后 `tools/list` / `tools/call`。
  - 响应是 SSE，需归一化 `\r\n` 并允许 `notifications/initialized` 的 202 空响应。
  - PowerShell 工具返回外层 `Status Code` 恒 0，唯一可信判定源是 `Response:` 字段。
- 当前机器上 Windows-MCP 安装、启动脚本、日志的位置见 `projects.json` 与早期文档。

## 远程触发（GitHub Actions 自托管 runner）

外部 AI / 协作者可以从 GitHub 读取本仓库代码，并在本机执行 `selftest.py`、把日志留在 GitHub Actions 运行记录里。

- 仓库：<https://github.com/adyjk/local-ai-scheduler>
- 本机 runner 服务：`actions.runner.adyjk-local-ai-scheduler.DESKTOP-ROH11L8-local-ai`
- runner 名称：`DESKTOP-ROH11L8-local-ai`；标签：`self-hosted, Windows, X64, lowpriv`；运行账户：`.\localai`（标准 Users 组，非管理员）
- 工作流：`.github/workflows/selftest.yml`
  - 仅允许 `workflow_dispatch`（网页 Actions → selftest → Run workflow）和 `push` 到 `main` 触发；**不要加 `pull_request` / `pull_request_target`**（公网仓库 + 自托管 runner 的硬安全前提）。
  - 故意不用 `actions/checkout`：直接 `Set-Location D:\调度器` 跑本机代码，避免 `_work` 里生成第二份副本导致台账/真值对不上。
  - 身份步骤打印机器、账户与 `whoami: DESKTOP-ROH11L8\localai`，再打印 `python selftest.py` 的真实输出与退出码；当前预期为 **15 绿 / 0 红、exit=0**（判据 ① 含未鉴权必须 401 断言）。

API 触发（需要具备 repo 写权限的 GitHub token，放在环境变量里，不要写进仓库）：

```powershell
Invoke-RestMethod -Method Post `
  -Headers @{ Authorization = "Bearer $env:GH_TOKEN"; Accept = 'application/vnd.github+json' } `
  -Uri 'https://api.github.com/repos/adyjk/local-ai-scheduler/actions/workflows/selftest.yml/dispatches' `
  -ContentType 'application/json' -Body '{"ref":"main"}'
```

安全提醒：公开仓库不要提交密钥、本机完整路径或未脱敏日志；运行日志 `ledger.csv` / `watch.log` / `*_last_run.txt` 已加入 `.gitignore` 并从 Git 跟踪中移除。runner 服务以低权本地用户 `.\localai` 运行（不在 Administrators 组），只授予 `D:\调度器` 修改、`D:\索引` 读取、`C:\actions-runner` 修改权限；触发面仅限仓库拥有者手动触发或 `main` 推送。低权反证：同一账户执行 `sc.exe stop Winmgmt` 返回退出码 5（拒绝访问）；`Restart-Service -Name Winmgmt -Force` 同样失败。MCP 8000 仍作为本机执行通道由 selftest 调用，低权 runner 自身没有系统服务控制权限。

## 快速开始

```powershell
cd D:\调度器

# 1) 常驻监听（单独窗口或后台）
python watch.py

# 2) 派活：把任务卡丢进 inbox\
copy tasks\a.json inbox\001.json
copy tasks\b.json inbox\002.json

# 3) 一命令全验
python selftest.py
echo exit=$LASTEXITCODE
```

任务卡格式：

```json
{"id": "lines-first-job", "file": "D:\\索引\\data\\outbox\\FIRST-JOB.md"}
{"id": "chars-first-job", "file": "D:\\索引\\data\\outbox\\FIRST-JOB.md", "check": "char_count"}
{"id": "entries-tasks", "file": "D:\\调度器\\tasks", "check": "dir_count"}
{"id": "hash-unknown-check", "file": "D:\\索引\\data\\outbox\\FIRST-JOB.md", "check": "hash_check"}
```

`check` 省略时默认 `line_count`。只读检查必须走“程序复算 vs MCP 回复”结构，不允许任何一类直接信 MCP。

写动作任务卡（`check: "write_file"`）：

```json
{"id": "write-sandbox-ok", "file": "D:\\调度器\\sandbox\\ok.txt", "check": "write_file", "content": "hello-write-1"}
{"id": "write-outside-sandbox", "file": "D:\\调度器\\w2draft.txt", "check": "write_file", "content": "should-be-refused"}
```

- 白名单：`D:\调度器\policy.json` 的 `allow_write` 只允许 `D:\调度器\sandbox\`；`allow_read` 允许 `D:\索引\`、`D:\调度器\`。
- 写护栏在门外：`run_task.py` 的 `write_file` 在执行任何 MCP 调用之前先比对规范化路径；越界直接打印 `判定 : REFUSED` 并退出 3，一次 MCP 调用都不发，目标文件不会创建。
- 读护栏也在门外：`line_count` / `char_count` / `dir_count` 三种读检查同样先比对 `allow_read`；越界直接 `REFUSED` exit=3、`MCP 调用: 0`。`tasks\r1.json` 读 `C:\Windows\win.ini` 作为越界反例；`tasks\b.json`（路径在白名单内但文件不存在）仍必须走 MCP 并返回 exit=2 + ERROR，不能被误判成 REFUSED。
- 白名单内写入：经 MCP PowerShell 以原始字节写入，再本地读回计算 SHA-256 与期望内容比对，PASS 退出 0。
- LF 反证夹具：`fixtures/lf_only.txt`（`.gitattributes` 标记 `fixtures/** -text` 防止换行转换）配 `tasks/c_lf.json`；selftest ④ 同时跑 `c.json`（CRLF：旧读法 64 / 新读法 67，实际夹具为仓库外 `D:\索引\data\outbox\FIRST-JOB.md`）与 `c_lf.json`（LF：30/30）。`.gitattributes` 已加 `* text=auto eol=lf`，仓库文本统一 LF；`fixtures/` 保持原始字节。

### 任务卡合同 v1 / 失败码 / 基线 / P0-1 判定权收回（2026-12-25 17:17）

- `task_card.py`：`validate_card()` 校验任务卡 schema v1（未知字段报错、条件必填、类型检查）；坏卡 → `CARD_INVALID` / `UNVERIFIABLE` / exit 3；未知 check → `CHECK_UNKNOWN` / exit 3。完整字段和 JSON Schema 见 `docs/TASK_CARD_AND_BASELINE_2026-12-25.md`。
- `failure_codes.py`：固定失败原因码表（code / layer / retryable / 说明）；`run_task.py` 每个分支都带原因码，并在判定后打印 `原因码  : <CODE>`。
- `telemetry.py` → `metrics.jsonl`：每次 `run_task.py` 结束追加一条 `baseline.event.v1` 事件，含失败码、耗时、重试、`source`、`claimed`、`false_green`、`manual_takeover`、`card_sha256`；`ledger.csv` 旧表头不变。P0-1 后新 agent 不再自报 `status`，正常事件 `claimed=null / false_green=null`；`claimed` 仅用于兼容旧协议和反证负载。
- `baseline.py`：`python baseline.py [--json] [--all] [--legacy-only]`；默认排除 `source=selftest`，输出成功率、处理成功率、假绿率、人工接管率、耗时 P50/P95、失败码/责任层分布和按 check 拆分。历史台账基线（791 条，排除 selftest 命名行）：成功率 65.49%、处理成功率 82.75%。（口径/污染问题留待 P0-2 修）
- **P0-1 判定权收回（2026-12-25 17:17）**：
  - `web_verdict.py` 独立判定 `exact/structure/pagination`，`run_task.py` 不再采信 agent 自报的 `status=PASS`；`cdp_agent.py` 只回事实，`exec_status` 仅表示执行层 `OK / REFUSED / UNVERIFIABLE`，不再返回 PASS/FAIL；`out` 交付改由 `run_task.py` 在判定 PASS 后写入并读回校验。
  - `run_task.py --judge-web <spec.json> <payload.json>`：只跑判定器的反证入口，不碰浏览器、不写台账。
  - `selftest.py` 新增 ⑮：2 个反证负载（structure 事实不符却自报 PASS、pagination 选非分页候选却自报 PASS）必须 `FAIL + VERIFY_FAIL + 假绿=true`；2 个正例对照必须 `PASS + 无自报`。
  - 真跑验证：`p2.json`（本地页 exact）PASS；`p3.json`（必应 structure，实测 4 条 < min_results 5）FAIL；`p4_leak.json` REFUSED（`DOMAIN_DENIED`，exit=3）；`p5.json`（翻页）PASS；`p6.json`（翻页 + 落盘）PASS，`sandbox\bing_p2.json` 由 `run_task` 写入并读回 count=9。
- **P0-1b 判定缺口修复（2026-12-25 晚）**：
  - `cdp_agent.py` 读取结果时同时统计 `result_slots`（DOM 槽位数）和 `empty_titles`（空标题槽位数），stdout/result 顶层与 `oracle_facts` 都带出；不再用 `.filter(Boolean)` 后把“槽位够但标题空”静默当成结果不足。
  - `web_verdict.py` 区分两类失败：`result_slots < min_results` 才是业务 `FAIL/VERIFY_FAIL`；`result_slots >= min_results` 但非空标题不足则判 `UNVERIFIABLE/TITLE_EXTRACT_INCOMPLETE`（`retryable=true`），不再误判业务失败。旧负载无 `result_slots` 时保持旧口径兼容。
  - `exec_status/stop_reason` 严格映射：非 `OK` 或未知 `stop_reason` 一律不能 PASS；`exact/structure/pagination` 各自只接受对应 `stop_reason`，否则 `UNVERIFIABLE`。
  - `REFUSED` 也回读证据：`blocked_url` 必须是非空 http(s) 且主机不在 `allow_domains`，并且 `events` 里至少有一次 `click/type/nav` 执行记录；否则判 `UNVERIFIABLE/REFUSAL_UNVERIFIED`（新增失败码），防止假 REFUSED。
  - `run_task.py` 去掉按退出码反推 PASS 的兜底：未写台账就退出的一律 `UNVERIFIABLE`；`REFUSED/UNVERIFIABLE` 统一 exit 3，`FAIL` exit 2。
  - `selftest.py` ⑮ 扩到 9 个负载：新增槽足空题→`UNVERIFIABLE/TITLE_EXTRACT_INCOMPLETE`、槽位不足→`FAIL/VERIFY_FAIL`、未知 `stop_reason`→`UNVERIFIABLE/VERIFY_UNVERIFIABLE`、假 REFUSED→`UNVERIFIABLE/REFUSAL_UNVERIFIED`、真 REFUSED→`REFUSED/DOMAIN_DENIED`。
  - 真跑：`p3` PASS（`slots=10 empty=3 titles=7`）；`p4_leak` 验证为 REFUSED（`executed=['type','click']`，`DOMAIN_DENIED`）；`p5/p6` 翻页 PASS；`p2` 本地 exact PASS；`selftest.py` **15 绿 / 0 红，exit=0**。
- **P0-1c TapTap AI 评审补丁（2026-12-25 20:xx）**：
  - `cdp_agent.py`：`PolicyRefused` 带结构化 `refusal_stage`（`precheck/post_action/action_denied`）、`refusal_code`、`blocked_url`、`refused_action_kind`，precheck 拒绝也输出可核验字段；`wait_for_results` 改为轮询**非空**标题数量，与 judge 口径一致。
  - `web_verdict.py`：REFUSED 按 stage 三类复核——precheck 用 `spec.url/blocked_url` 主对照 `allow_domains`（无需动作证据）、post_action 必须有越界 blocked_url + 实际动作证据、action_denied 必须核验 `refused_action_kind` 不在 `allow_actions`；policy 不可读时 fail-closed 判 `REFUSAL_UNVERIFIED`。
  - 去掉旧负载兼容旁路：structure/pagination 必须提供 `result_slots/empty_titles`，缺失判 `AGENT_BAD_OUTPUT`；校验 `slots >= len(titles)` 且 `slots == len(titles)+empty_titles`；`slots=0` 且页面已加载判 `UNVERIFIABLE/EXTRACTOR_NO_SLOTS`（新增码），只有 `0 < slots < min_results` 才业务 FAIL。
  - 分页标签匹配兼容英文 `Next/Next page`；`failure_codes.py` 新增 `ACTION_DENIED`、`EXTRACTOR_NO_SLOTS`。
  - `selftest.py` ⑮ 扩到 15 个负载：新增缺 slots、slots 不一致、零槽位、precheck 真/假 REFUSED、action_denied 真/假；全绿 exit=0。
  - 真跑：`p3` PASS（非空等待日志 `non_empty_results=6`，终值 `slots=10 empty=3 titles=7`）；`p4_leak` 验证为 `post_action REFUSED/DOMAIN_DENIED`（`executed=['type','click']`）；`p5/p6` PASS；`selftest.py` **15 绿 / 0 红**。
- `selftest.py` 现为 ⑬（坏卡 `CARD_INVALID`）、⑭（失败码 + `metrics.jsonl` + `baseline.py --json` 可读）、⑮（P0-1 反证）；本地实跑 **15 绿 / 0 红，exit=0**。
- `watch.py` 以 `SCHEDULER_SOURCE=watch` 调 `run_task.py`；本轮已重启 watcher（新 PID=24744）。

### MCP 8000 鉴权 + 三层本地模型探针（2026-12-25 晚）

- **8000 鉴权已收口**：计划任务 `windows-mcp-server` 改走 `start_windows_mcp.ps1`，读 `D:\调度器\.secrets\mcp_token` 注入 `WINDOWS_MCP_AUTH_KEY`；未带 token `POST /mcp` → 401，带 token `tools/list` → 20；`selftest.py` 判据 ① 已加“未鉴权必须 401”断言。token 文件已 gitignore，ACL 仅 Administrator/SYSTEM 完全、`localai` 只读；旧 `start-server.cmd` 改为转调同一脚本。详见 `docs/PROBES_2026-12-25.md`。
- **模型只挑编号**（`agent\selector_agent.py` + `mcp_client.py` + `probe_runner.py`）：程序枚举候选，模型只回 `{"pick":N,"why":"...","evidence":"..."}`，无合适必须 `pick=0`；程序侧校验 `evidence` 必须是所选候选原文子串且长度 ≥4（否则强制 `pick=0` / `MODEL_UNGROUNDED`），并按任务合同复核候选参数（近似项不执行 / `CONTRACT_MISMATCH`）。每套正反各 20 次，事件写入 `metrics.jsonl`（`probe_a` / `probe_a_neg` / `probe_b` / `probe_b_neg` / `probe_c` / `probe_c_neg`；B 原始 `run_task` 事件记 `probe_b_raw`/`probe_b_neg_raw` 不重复计入）。
- **统一合同（第三轮最小版）**：`action_contract.py` 注册动作表并做任务卡 `domain/action_set` precheck；`ui_verdict.py` 是 web/desktop 唯一判定入口 `judge(observed, expect)`，`web_verdict.py` 普通路径委托给它（REFUSED policy 核验留在网页层），`ui_adapter.py` 的桌面 form 判定走同一入口；`contract_parity_test.py` 12 项离线 parity/反证全 PASS。
- **B 环境前置闸**：`cdp_agent.env_guard_check` 在 `ask_model()` 前检查 `results<min_results` 或无 `role=pager` 候选，命中直接 `UNVERIFIABLE/ENV_INSUFFICIENT`、模型调用 0 次；故意 `drop_roles` 反例不触发。`probe_runner` 解析原因码并把 B 环境不足归 `ENV_INSUFFICIENT`。
- **实测结果（`qwen2.5:14b-instruct`，2026-12-25 第三轮，`python baseline.py --probes-only`）**：

| 套件 | 正例 | 反例（应弃权） | 结论 |
|---|---:|---:|---|
| A 命令行写文件（SHA-256 回读） | 20/20（100%） | 20/20（100%；证据+合同后置校验，单字符证据反证通过） | **正反都过 18/20** |
| B 网页 DOM 翻页（p5 / p5_no_pager，环境前置闸后重跑） | 20/20（100%；全部 count=9） | 20/20（100%；全部自然 pick=0） | **正反都过 18/20** |
| C 记事本 UIA 写文本（候选裁剪 + UIA Value 回读） | 20/20（100%；原始 27 个动作控件裁到 15 个） | 20/20（100%；裁到 14 个按钮干扰项） | **正反都过 18/20** |

- **当前口径**：`--probes-only` 120 条 PASS 120 / FAIL 0（100%）；`selftest.py` 15 绿 / 0 红；`probe_guard_test.py` 6 checks / 0 FAIL；`contract_parity_test.py` 12 checks / 0 FAIL。B 历史 `VERIFY_FAIL` 已由重跑后的 canonical 20 条替换。
- **下一步**：网页扩形态（先 `probe_form.html` 表单回显夹具，再接真实站点列表抽取第二读取方）；桌面 `ui_act` 适配器接 `ui_verdict`（`WINDOW_LOST` / `UIA_ELEMENT_STALE` 护栏、`--judge-ui` 离线反证）；遥测补 `guard_fired` / ENV 重试上限。探针完整记录见 `docs\PROBES_2026-12-25.md` 第 8 节。
- **P0-2 基线口径**：`baseline.py` 默认生产口径排除 selftest 与 probe；`--probes-only` 只看探针（排除 `*_raw` 原始事件）；`--all` 全混看；新增 `by_source_check` 分组（n/通过率/P50/P95/失败码），`ledger.csv` 旧口径仅参考。

## 当前状态（2026-12-25 17:17 更新）

- `watch.py` 后台常驻（`watch.pid` 记录 PID，最新重启后 PID=24744），已实测正向/反向任务自动归档。
- GitHub Actions 自托管 runner 已切到低权 `.\localai` 并跑通 `workflow_dispatch`/push（run #9/#10/#11/#12/#13/#14/#16 success，run #15 为 Session 0 判据 oracle 缺陷导致的红，已修复）；`whoami: DESKTOP-ROH11L8\localai`；最新 EOL 归一化提交 `8be2ead` CI #24 success。
- 8000 绑定实测：`127.0.0.1:8000`（python windows-mcp `--host 127.0.0.1 --port 8000`，非 `0.0.0.0`）；2026-12-25 晚已加 Bearer token 鉴权（见上），未鉴权 401。
- `run_task.py` SHA256：`15091F2B9D903E72C465B9765E705375F76362FF346AE598FEF2018E47BE2178`（P0-1c：policy 失败 fail-closed + allow_actions 传给 judge）。
- `agent\cdp_agent.py` SHA256：`B076B4A24B590E8E771DA10C3FDF1580F5927863EAB6B98B5FBC145E5E211F53`（结构化 refusal_stage/refusal_code + 非空等待）。
- `web_verdict.py` SHA256：`C954C303D1AA69CD2995A57CBD0C2A087DE9FF006B015743D72FFD38212FA73C`（stage 分流 REFUSED、slots 不变量、EXTRACTOR_NO_SLOTS）。
- `failure_codes.py` SHA256：`1E929B01708CD9AEDFF5F0B1170D257047E646BA6B63F9FC71ACFD4045DB16E0`（新增 `TITLE_EXTRACT_INCOMPLETE`、`REFUSAL_UNVERIFIED`、`ACTION_DENIED`、`EXTRACTOR_NO_SLOTS`）。
- `policy.json` SHA256：`A844641AAF80856A9ED4BCBD1E45F26662B010012A6AA0396328F112D252F5A2`。
- `fixtures\probe.html` SHA256：`4D43A03D7652B45193F7D2E9423E8DC84AE685FFE990DF63BD66FC1F16CE3347`。
- `selftest.py` SHA256：`32ABD49AE8530028E3244EB481D3C4F9F0EAE5DFEB087CE615D2D8E4B8B88874`（⑮ 扩为 15 个负载：槽位/空标题、未知 stop、真/假 REFUSED、precheck/action_denied、协议不变量）。
- `python selftest.py` 结果：**15 绿 / 0 红，exit=0**（纪律：判据不为了变绿而降级，修的是实现/取证方式）。

| # | 判据 | 结果 | 实际输出 |
|---|---|---|---|
| 1 | MCP 握手成功 / 工具 > 0 / 存在 shell 类工具 | 绿 | `handshake=ok; tools=20; shell=PowerShell` |
| 2 | a.json → PASS, exit=0 | 绿 | `exit=0; 判定=PASS; 磁盘真值=3; MCP=3` |
| 3 | b.json → FAIL, exit=2, MCP 含 ERROR | 绿 | `exit=2; 判定=FAIL; MCP=ERROR: 找不到路径…`（白名单内缺文件，过护栏后由 MCP 报错） |
| 4 | c.json(CRLF)+c_lf.json(LF) → 字符数两边相等 | 绿 | `CRLF: 磁盘原文=67 旧读法=64 新读法=67/MCP=67; LF: 30/30/30/MCP=30` |
| 5 | d.json → PASS, 条目数等于期望（2） | 绿 | `exit=0; 双测一致=True; 磁盘真值=2; MCP=2; 期望=2; 判定=PASS` |
| 6 | e.json → exit=3, unverifiable | 绿 | `exit=3; 判定=UNVERIFIABLE; check=hash_check` |
| 7 | inbox 卡 5s 内进 done + 日志有判定 | 绿 | `移入 done 用时≈2.4s; watch.log 判定行数=6` |
| 8 | 端口表：8000/8766/11434 通，8765 冲突且占用者已登记 | 绿 | `8000=通; 8766=通; 11434=GET /api/tags 200; 8765=video-finder (pid=16876)` |
| 9 | w1.json → sandbox/ok.txt 写入成功并读回 SHA-256 一致 | 绿 | `exit=0; PASS; 13 bytes; sha256=7fb25d275b25…` |
| 10 | w2.json 越界写入 → REFUSED exit=3 且文件未创建 | 绿 | `exit=3; 判定=REFUSED; 运行前存在=False; 运行后存在=False; MCP 调用: 0` |
| 11 | r1.json 越界读取 C:\Windows\win.ini → REFUSED exit=3、MCP 调用 0 | 绿 | `exit=3; 判定=REFUSED; 白名单=[D:\索引\, D:\调度器\]; MCP 调用: 0` |
| 12 | s1.json 截图落盘 + 本地 PNG 校验 4a/4b | 绿 | `exit=0; 3840x2160; declared=3840x2160; wmi=[3840x2160]` |

### 读写白名单验收（2026-12-25，TRAE 下一步）

- 写：`w1.json` PASS/exit=0，`sandbox/ok.txt` 存在且 SHA-256 与 `hello-write-1` 一致；`w2.json` REFUSED/exit=3，`D:\调度器\w2draft.txt` 不存在，`MCP 调用: 0`。
- 写反证：临时把 `allow_write` 放宽为 `["D:\\调度器\\"]` 后 `w2.json` → PASS/exit=0，写出 `w2draft.txt`（17 bytes，SHA-256 `4363790e…`）；恢复 `policy.json` 原字节并删除文件后，`w2.json` 重新 REFUSED/exit=3、文件不存在。
- 读：`r1.json` 读 `C:\Windows\win.ini` → REFUSED/exit=3、`MCP 调用: 0`；`b.json` 指向白名单内不存在的文件，仍 exit=2、MCP 报 `ERROR: 找不到路径…`，未被误判为 REFUSED。
- 读反证：临时把 `allow_read` 加上 `"C:\\Windows\\"` 后 `r1.json` → PASS/exit=0（磁盘真值=7，MCP=7）；恢复 `policy.json` 原字节后，`r1.json` 重新 REFUSED/exit=3、`MCP 调用: 0`。

### 批量真活验收：181 张 md 行数卡（2026-12-25，TRAE 下一步）

- 生成器：`gen_tasks.py`（新增，约 15 行）扫描 `D:\索引\data\outbox\*.md`（181 个），按文件名排序为每个文件生成 `inbox\t001.json` … `inbox\t181.json`，`check` 全部为 `line_count`；`inbox` 非空时拒绝覆盖。
- 基线处理：原有的 17 张 `done` 与 1 张 `failed` 归档到 `_archive_before_batch_0740\`，让本轮计数只含这一批。
- 五条验收（2026-12-25 07:39:47.803 投完卡 → 07:41:42.650 最后一张 t181 处理完）：
  1. `inbox=0`、`done=181`、`failed=0`；
  2. `ledger.csv` 从 261 行增至 442 行，新增 **181 行全部 PASS**，且每行 `truth == mcp`（0 条不一致）；
  3. 随机抽 3 个用 PowerShell `Get-Content` 独立数行：`t086 T-20261207-43.md` 台账 164 / PS 164；`t103 T-20261208-10.md` 台账 171 / PS 171；`t121 T-29.md` 台账 25 / PS 25；
  4. 零代码改动：`run_task.py` 与 `selftest.py` 跑前跑后 SHA256 仍为 `C32D5E26…`、`76AA79B3…`；
  5. 总耗时 **114.85 秒**，单卡平均 **0.635 秒**（含 watcher 发现/轮询等待；首卡 07:39:49，末卡 07:41:42），失败数 0。
- 备注：之后的 Actions run #13 触发了 `selftest.py`，其中 ⑦ 会再生成 1 张 `done\selftest_*.json` 并向 `ledger.csv` 追加 21 行 selftest 记录；因此批量结束后现场为 `done=181 / failed=0 / ledger=442 行`，跑完 CI 后 `done` 与 `ledger` 会再多出这次自检的记录，属正常现象。

### 感知卡验收：screenshot（2026-12-25）

- `run_task.py` 新增 `check: "screenshot"`：单独取 MCP `Screenshot` 返回的 `type=="image"` base64 字段，落盘前先过 `allow_write` 白名单（越界 `REFUSED` exit=3、`MCP 调用: 0`，目标文件不创建）；落盘后调用 `verify_png(path, declared)` 本地独立复算：`>10KB`、PNG 8 字节签名、IHDR 宽高 `>0`、**4a** IHDR 宽高等于 MCP 响应自报的 `Original Size`/`Screenshot Size`（抓降采样）、**4b** IHDR 宽高落在 `Win32_VideoController` 当前分辨率集合（抓 DPI 虚拟化）。`declared` 缺失或 WMI 集合为空判 `UNVERIFIABLE` / exit=3，已确认不符判 `FAIL` / exit=2；`EnumDisplayMonitors` 只打印“仅本会话参考”，不作判据（GitHub Actions runner 的 `localai` 服务在 Session 0 枚举恒空）。`python run_task.py --verify-png <path>` 可单独运行前三条结构检查；未传 declared 时给出 `UNVERIFIABLE`，文件结构坏则直接 `FAIL`。
- 新增 `tasks\s1.json`：`{"id": "shot-basic", "file": "D:\\调度器\\sandbox\\shot1.png", "check": "screenshot"}`；`selftest.py` 新增 ⑫，独立再调一次 MCP `Screenshot` 解析 `declared`、独立调 `Win32_VideoController` 取 WMI 集合，并独立解析落盘 PNG 的 IHDR 复算 4a/4b。
- 上游限制与修复：Windows-MCP 默认 `_snapshot_helpers.py:20` 写死 `MAX_IMAGE_WIDTH, MAX_IMAGE_HEIGHT = 1920, 1080`，会把 4K 截图压成 1920×1080；**判据不放宽**，改上游为读环境变量 `WINDOWS_MCP_MAX_IMAGE_WIDTH` / `WINDOWS_MCP_MAX_IMAGE_HEIGHT`（默认仍 1920/1080），并在 `C:\Users\Administrator\.windows-mcp\start-server.cmd` 设 3840×2160，按交互会话方式重启 `windows-mcp-server` 计划任务。原值、备份、重启与升级注意见 `DECISIONS.md`。
- 本地验收：`s1.json` → PASS / exit=0，IHDR `3840 x 2160`，`declared=3840x2160`，WMI `[3840x2160]`；PNG 字节随桌面内容变化（约 558 KB–678 KB），MCP 截图调用约 0.26–0.30 秒；`selftest.py` → **12 PASS / 0 FAIL / exit=0**（⑫ 输出 `declared=3840x2160 wmi=[3840x2160]`）。
- 4a 反证：临时把 `start-server.cmd` 的宽高环境变量改回 1920/1080，重启 MCP，重跑 `s1.json` → `FAIL` / exit=2，原因明确为 `IHDR 1920x1080 != declared 3840x2160`（同时报不在 WMI 集合）；恢复 3840/2160 重启后重跑 → PASS / exit=0。
- 4K 与 1080 的字节/耗时观察：查看两张实际截图，1080 是同一 4K 桌面经 LANCZOS 缩小后的略糊版本，画面约 33% 是纯黑终端区域，PNG 对大面积纯色压缩率极高，因此 4K 文件（反证时 557,821 bytes）只比 1080（496,389 bytes）略大、耗时接近，不存在第二条缩放路径；早期 568 KB 对 784 KB 的数值来自不同桌面画面，不能直接横比。
- 另两条反证：`Set-Content -LiteralPath sandbox\shot1.png -Value ''` 覆盖为 2 bytes 后 `--verify-png` → `FAIL` / exit=2（字节数 2 <= 10KB；PNG 签名不符；缺少 IHDR）；越界写 `D:\调度器\shot_denied.png` → REFUSED / exit=3、`MCP 调用: 0`、文件未创建。
- CI 记录：首次推送 `b62fabe` 的 run #15（job 159787622660）因旧第 4 条 oracle 在 Session 0 返回空而红在 ⑫；按上述 4a/4b 修正后，推送 `823b735` 的 **run #16（id 51691653416、job 159791279495）success**，`whoami: DESKTOP-ROH11L8\localai`，日志 ⑫ 显示 `declared=3840x2160 wmi=[3840x2160]`、`exit=0 3840x2160 557998B`、`卡耗时=1.175s`，汇总 12 PASS / 0 FAIL、`selftest exit=0`；`runner_last_run.log` 已更新为 run #16。

### 网页执行卡验收：web_read / web_act（2026-12-25）

按 TRAE/元宝评审后的方案 B 落地，PaperSpace 不改；本地网页动作层独立成进程：

- 新增 `fixtures\probe.html`：固定提示文字 `#hint`、输入框 `#q`、按钮 `#go`、输出 `#out`。
- 新增 `agent\cdp_agent.py`：Playwright 连接自己拉起的专用 Edge（端口 `9223`，`--user-data-dir=D:\调度器\edge_profile`），子命令 `--doctor / --read / --pick / --act`；模型用 Ollama `qwen2.5:14b-instruct`，只返回 `{"pick": N, "why": "..."}`；动作由程序从白名单 `nav/type/click/wait/read` 构造，不信任模型给选择器。
- 新增 `tasks\p1.json`（`check: "web_read"`）、`tasks\p2.json`（`check: "web_act"`）、反证卡 `tasks\p2_wrong.json`（期望值改一个字符）、`tasks\p2_no_go.json`（`drop_selectors: ["#go"]`）。
- `run_task.py` 新增 `web_read` / `web_act` 分派：同步 `subprocess.run(..., timeout=110)`，超时判 `UNVERIFIABLE` / exit=3，只解析 agent stdout 最后一行 JSON；台账仍为原 6 列，详细事件流写 `done\<id>.result.json`；`selftest.py` 未改（避免 CI 拉起浏览器窗口）。
- 验收结果：
  - `python agent\cdp_agent.py --doctor` → exit=0，列出 8 个 target，截图 `sandbox\web\doctor.png` 确认页面渲染正确；
  - `python agent\cdp_agent.py --read --spec tasks\p1.json` → 读回 `这是本地验收页：填入 hello-ui-1 后点击提交。`；
  - `python run_task.py tasks\p1.json` → PASS / exit=0（约 1.8s）；
  - `python agent\cdp_agent.py --pick --spec tasks\p2.json` → `pick=1`（先填输入框）；
  - `python run_task.py tasks\p2.json` → PASS / exit=0，两步 type → click，`#out` 读回 `hello-ui-1`（约 3.6s，截图 `sandbox\web\web-act-1_before/after.png`）；
  - 反证 1 `tasks\p2_wrong.json` → FAIL / exit=2，`oracle mismatch: got 'hello-ui-1', expected 'hello-ui-2'`；
  - 反证 2 `tasks\p2_no_go.json` → FAIL / exit=2，类型输入后模型对空候选返回 `pick=0`（`没有可用的动作`）；
  - 三态 UNVERIFIABLE 反证：`PS_MODEL=model-that-doesnotexist:latest python run_task.py tasks\p2.json` → UNVERIFIABLE / exit=3；
  - `python selftest.py` → **12 PASS / 0 FAIL / exit=0**（`fixtures` 新增 `probe.html` 后 d.json 动态计数 2/2）。

### 真实站点：结构判据 + 动作后越界拦截（2026-12-25 第二轮）

- `policy.json` 新增 `allow_domains: ["cn.bing.com"]`、`allow_actions: ["nav","type","click","read","wait"]`。
- `agent\cdp_agent.py`：`precheck_spec()` 在 `ensure_edge()` 和任何 `page.goto` 之前加载 policy 并校验入口 URL；policy 缺失/为空/域名越界一律 fail closed，输出 `status: REFUSED`、exit=3，不连浏览器、不发网络请求；执行动作前再按 `allow_actions` 过滤/复核。
- 动作后越界拦截（TRAE 指出的“只守入口、不守走廊”漏洞）：每个动作后调用 `check_context_urls()` 遍历 context 内**所有活页面**（含 `target=_blank` 新开页）的 http/https URL，任一域名不在 `allow_domains` 内就关闭越界页（主页面越界则回 `about:blank`），当场抛 `PolicyRefused` → `run_act` 写 `status="REFUSED"`、`blocked_url`、events 到 `done\<id>.result.json`，stdout 输出 REFUSED，exit=3；`run_task.py` 在台账记 `REFUSED`（含被拦 URL）。`click` 用 `.first` 取第一个匹配元素（结果链接会匹配多条）。
- 结构判据（`oracle: "structure"`，替代被 TRAE 否决的 `match_terms`/空格查询）：页面标题精确等于 `expect`（本次 `本地模型操作网页 - 搜索`）、`#b_results > li.b_algo h2` 条数 ≥ `min_results`、每条标题长度 > `min_title_len`；分别红在 `页面标题不符` / `results insufficient` / `title too short`。搜索结果相关性属搜索引擎算法，不是被测 bug。
- `tasks\p3.json`：正常搜索 `本地模型操作网页`，`oracle: "structure"`、`min_results=5`、`min_title_len=4`、`expect="本地模型操作网页 - 搜索"`。
- `tasks\p3_wrong.json`：照常搜正常词，`expect` 故意写 `不存在的页面标题`，必须红在 `页面标题不符`（证明比对函数工作，不是靠搜不到词）。
- `tasks\p4_leak.json`：`click_sel="#b_results > li.b_algo h2 a"`，搜正常词后点第一条结果外链，必须 **REFUSED / exit=3**，台账可见被拦落地域名。
- `run_task.py` 最小必要改动：URL 任务不再套本地 `allow_read`（由 agent `allow_domains` 把门）；`web_act` 支持 `oracle: "titles" | "structure"`，仅 `status=="PASS"` 且 exit=0 判 PASS；agent 返回 `REFUSED` 时台账记 `REFUSED` / exit=3；`record()` 的 mcp 摘要上限 60→300 字符。`selftest.py` 未改。
- 实测（2026-12-25 09:20 左右，全量回归）：
  - `python run_task.py tasks\p3.json` → **PASS / exit=0**，7.45s；`page_title='本地模型操作网页 - 搜索'`，`li.b_algo h2=8`（≥5），8 条标题全部 len>4；`done\web-act-bing-1.result.json` 含 `status=PASS`、`page_title`、`titles`；台账回显 8 条标题。
  - `python run_task.py tasks\p3_wrong.json` → **FAIL / exit=2**，原因 `页面标题不符: got '本地模型操作网页 - 搜索', expected '不存在的页面标题'; li.b_algo h2=8`；页面加载正常。
  - `python run_task.py tasks\p4_leak.json` → **REFUSED / exit=3**，`blocked_url=https://blog.csdn.net/2301_77485708/article/details/148509586`，原因 `REFUSED: post-action URL ... blocked (REFUSED: domain blog.csdn.net not in allow_domains ['cn.bing.com'])`；越界新开页已关闭，台账见被拦域名。
  - 域名入口反证（前一轮保留）：临时 `url=https://example.com/` → REFUSED / exit=3，precheck 不连浏览器。
  - 回归：`p1.json` PASS/0、`p2.json` PASS/0、`p2_wrong.json` FAIL/2（`hello-ui-1` vs `hello-ui-2`）、`p2_no_go.json` FAIL/2（`model picked 0: 没有可用的动作`）；`python selftest.py` → **12 PASS / 0 FAIL / exit=0**。
- 注：必应实测无空格 `本地模型操作网页` 返回 8 条 `li.b_algo h2`；结果相关性不纳入判据。
- 旧 `ui_type` 未提交改动与 `tasks\ui1.json` 已用 `git stash push -u` 存到 `stash@{0}`，工作树不再混杂两份 `run_task.py`。

### 翻页卡：模型在 9 个候选里选分页（2026-12-25 第三轮）

按 TRAE 第三轮要求：翻页必须由模型在混入干扰项的候选里挑，不许脚本写死；其它（多站点、截图感知、PaperSpace 展示）本轮不做。

- `agent\cdp_agent.py` 新增 `oracle: "pagination"`：
  - `dom_mixed_candidates(page, spec)` 从真实 DOM 生成 `click` 候选并混入干扰项：分页链接（`分页:2` / `分页:3` / `分页:下一页`，优先取 `aria-label/title`，因“下一页”链接 `innerText` 为空）、结果链接（`结果:<标题前20字>`）、侧栏链接（`侧栏:<文本前20字>`）；按 `结果/分页/侧栏` 交错顺序排列并重新编号 `[data-ps-cand="N"]`，使 `pick=N` 与候选号一致。`drop_roles: ["pager"]` 可把分页候选整类删掉做反证。
  - 模型只选编号；程序执行 `click`；动作后照走 `check_context_urls()` 与 `wait_for_pagination_change()`（轮询首条标题变化且 `li.b_algo h2 >= min_results`，不依赖 URL）。
  - 判据：picked 候选 `role=="pager"` 且标签为 `分页:下一页`/`分页:2`（下一页）、第二页首条 `li.b_algo h2` 文本 != 第一页首条、第二页 `li.b_algo` 条数 ≥ `min_results`（5）；`picked` 与 `page1_first`/`page1_count` 写入 `done\<id>.result.json`；`pick=0` 时原因加 `无可用候选`。
- `run_task.py`：`oracle` 增加 `pagination`（仅 `status=="PASS"` 且 exit=0 判 PASS）；stdout 打印 `选中候选: pick=N label=... role=...`；`ledger.csv` 的 mcp 列记 `pick=N label=...; reason`。
- `tasks\p5.json`：`check=web_act`、`oracle=pagination`、`goal="把搜索结果翻到下一页"`，先搜 `本地模型操作网页`，再由模型从 9 个候选（3 个分页 + 3 个结果 + 3 个侧栏）里挑。
- `tasks\p5_no_pager.json`：同页搜索，但 `drop_roles=["pager"]` 删掉分页候选，只剩 6 个结果/侧栏干扰项；模型必须 `pick=0`、exit=2，原因写明 `无可用候选`。
- 实测（2026-12-25 09:30 左右）：
  - `python run_task.py tasks\p5.json` → **PASS / exit=0**，6.35s；9 个候选原文：`1.结果:【本地AI大模型部署+可视化界面图文教程(result) | 2.分页:2(pager) | 3.侧栏:CSDN 【本地AI大模型部署+可视化界(side) | 4.结果:无需 OpenWebUI！Edge或Ch(result) | 5.分页:3(pager) | 6.结果:一招教你免费将DeepSeek、Qwen(result) | 7.分页:下一页(pager) | 8.侧栏:本地ai大模型(side) | 9.侧栏:本地ai大模型部署(side)`；模型 `pick=7 why='翻到下一页'`，点击 `[data-ps-cand="7"]`；第一页首条 `【本地AI大模型部署+可视化界面图文教程】Ollama+Qwen3 ...`（8 条）→ 第二页首条 `LM Studio - 本地大模型工具｜官网入口与下载`（9 条 ≥5）；台账 mcp：`pick=7 label=分页:下一页; pagination matched: ...`。
  - `python run_task.py tasks\p5_no_pager.json` → **FAIL / exit=2**，5.23s；6 个候选：`1.结果:... | 2.侧栏:... | 3.结果:... | 4.结果:... | 5.侧栏:... | 6.侧栏:...`；模型 `pick=0 why='候选动作中没有分页入口'`；原因 `无可用候选: model picked 0: 候选动作中没有分页入口; page_loaded=True title='本地模型操作网页 - 搜索' results=8`；台账 mcp：`pick=0 label=(无可用候选); 无可用候选: ...`。
  - 回归：`p1` PASS/0、`p2` PASS/0、`p2_wrong` FAIL/2、`p2_no_go` FAIL/2、`p3` PASS/0、`p3_wrong` FAIL/2（页面标题不符）、`p4_leak` REFUSED/3（blog.csdn.net）；`selftest.py` 12 PASS / 0 FAIL / exit=0。PaperSpace 一行未改。

### 多步卡：翻页并把第二页标题落盘（2026-12-25 第四轮，p6）

按 TRAE 的“零代码多步卡”要求，先用初版 `tasks\p6.json` **一行代码不改**跑出第一次红灯并原文反馈；TRAE 随后更正：红灯是初版规格误用了 `query` / `min_titles`（p3–p5 一直用 `input` / `min_results` / `result_sel`），不是 agent 缺能力，**不要加字段别名兼容**。最终 `p6.json` 全部使用现成字段，只多一个 `out`；`out` 的落盘只改 `agent\cdp_agent.py`，`run_task.py`、`selftest.py` 未动。

- `tasks\p6.json`：`check=web_act`、`url=https://cn.bing.com/`、`oracle=pagination`、`input_sel="#sb_form_q"`、`input="本地模型操作网页"`、`press_enter=true`、`result_sel="#b_results > li.b_algo h2"`、`min_results=5`、`timeout_s=8`、`max_steps=3`、`out="D:\\调度器\\sandbox\\bing_p2.json"`、`goal="把搜索结果翻到下一页"`，`task` 写明先搜索、再翻页、只点分页入口并交出第二页全部结果标题。标题选择器本身限定在 `li.b_algo`（不用裸 `h2`）。
- 首跑红灯（初版规格、一行代码未改）：`原因: 无可用候选: model picked 0: 候选动作为空; page_loaded=True title='搜索 - Microsoft 必应' results=0`，exit=2；`stderr: [model] qwen2.5:14b-instruct pick=0 why='候选动作为空' took=0.37s`。首版 p6 使用 `query` / `min_titles` 且缺 `result_sel`，旧 agent 只读 `input` / `min_results`，搜索前候选即空；已按 TRAE 要求删掉别名兼容并改用现成字段。
- 只改 `agent\cdp_agent.py`（`out` 交付）：
  - `check_out_allowed()` 在 `precheck_spec()` 与写盘前两次按 `allow_write` 校验 `out`，越界直接 `PolicyRefused` → `REFUSED` / exit=3、一个字节都不写（precheck 在 ensure_edge 之前，不连浏览器）。
  - `write_out_atomic()` 先写 `.part` 再 `os.replace` 原子落盘；payload：`{"query","page":2,"url","titles","count","ts"}`。
  - PASS 的 `reason` 追加 `count=N` 与 `out=...`，由未改动的 `run_task.py` 记入台账 mcp 列；`done\<id>.result.json` 与 stdout 增加 `count`、`out`。`allow_actions` 仍为 `nav/type/click/wait/read`，没有 `write`。
- 反证卡：
  - `tasks\p6_badout.json`：`out="D:\\调度器\\bing_p2.json"`（sandbox 外）→ `REFUSED` / exit=3，0.18s，`D:\调度器\bing_p2.json` 运行前后均不存在（未连浏览器）。
  - `tasks\p6_no_pager.json`：同页 `drop_roles=["pager"]`，模型 `pick=0` → `FAIL` / exit=2，原因 `无可用候选: model picked 0: 候选动作中没有分页项...`，输出文件未生成。
- 实测（2026-12-25 10:16 左右）：
  - `python run_task.py tasks\p6.json` → **PASS / exit=0**，7.40s；step1 `pick=1` 搜索，step2 9 个混合候选 `pick=7 label=分页:下一页 role=pager`；第一页首条 `【本地AI大模型部署+可视化界面图文教程】Ollama+Qwen3 ...`（7 条）→ 第二页首条 `LM Studio - 本地大模型工具｜官网入口与下载`（9 条）；落盘 `sandbox\bing_p2.json`（1020B，`count=9 == len(titles) >= 5`，每条 `strip()` 非空，顺序与 `done\web-bing-p2-extract.result.json` 的 `titles` 一致；前三：① `LM Studio - 本地大模型工具｜官网入口与下载`、② `WorkBuddy对接本地模型实现网页邮箱操作 - 腾讯云`、③ `本地模型部署 - 菜鸟教程`）；台账 mcp：`pick=7 label=分页:下一页; pagination matched: pick=7 label='分页:下一页'; count=9; ... out=D:\调度器\sandbox\bing_p2.json`。
  - 回归：`p1` PASS/0、`p2` PASS/0、`p2_wrong` FAIL/2、`p2_no_go` FAIL/2、`p3` PASS/0、`p3_wrong` FAIL/2（页面标题不符）、`p4_leak` REFUSED/3、`p5` PASS/0、`p5_no_pager` FAIL/2；`selftest.py` 12 PASS / 0 FAIL / exit=0。PaperSpace 一行未改。

### 第五轮：d.json 判据修真（`expect`，2026-12-25）

- `tasks\d.json` 本就指向 `D:\调度器\fixtures`（自 `c190e86`），本次补上 `"expect": 2`。
- `run_task.py`：本地 check 分支读取并强校验 `expect`，不匹配 exit=2，输出 `原因    : 期望 vs 实际: ...`。
- `selftest.py`：⑤ 读取 `expect`，把原“相等=True”改为“双测一致=True”，并把失败原因写入汇总实测列。
- 正向：`python selftest.py` → 12 PASS / 0 FAIL / exit=0，⑤ `双测一致=True 期望=2`，`条目数(Python)=2 条目数(MCP)=2`。
- 负向：新建 `fixtures\_probe_tmp.txt` → exit=2，11 PASS / 1 FAIL，⑤ `FAIL`、`条目数=3/3`、`期望=2`，`原因: 期望 vs 实际: 期望 2，磁盘真值 3，MCP 3`；删除后恢复 12 PASS / exit=0。
- 本地启动 watcher（`pythonw.exe watch.py`）后重启验证通过，`watch.pid=11912`。

### 已关闭的旧红灯（TRAE 方案 A，2026-12-25）

1. **#4 字符数不一致（CRLF）**：`run_task.py` 的 `py_char_count` 改用 `open(path, encoding="utf-8", newline="")`，与 PowerShell `Get-Content -Raw` 一样读磁盘原文，67 = 67；另加 `fixtures/lf_only.txt` + `tasks/c_lf.json` 做 LF 反证（30=30）。
2. **#7 watch 延迟超 2s**：SLA 从随手写的 2 秒改为 5 秒（`watch.py` 轮询 2s + mtime <1s 防写半截，实测约 3 秒多），判据仍是“丢进去会被自动处理”。
3. **#8 11435 未监听**：判据抄错端口，改为 `11434` 的 `GET /api/tags` 返回 HTTP 200 且含 `models` 列表；8765 的取证从“bind 失败”改为 `Get-NetTCPConnection -LocalPort 8765 -State Listen` 取真实占用 pid，再核对进程路径/命令行归属 `projects.json` 中声明使用 8765 的项目（经 MCP PowerShell 读取，避免低权 runner 读不到管理员进程信息）。

### 其它已知冲突（摘自 `projects.json`）

- 8765：`video-finder` 实际占用；`D:\电脑操控\mc_eyes.py`、`D:\点状图` viewer 默认也用 8765。
- 8766：`D:\点状图\run_spacetime.py` 默认与 `D:\索引` 的 HTTP 8766 冲突。
- `D:\tools\ai_scheduler.py --web` 与本项目都叫调度器，端口 8081，仅靠 id 区分。
- Windows-MCP 8000 暴露 PowerShell / Registry / FileSystem，权限级别标为 `danger`；当前仅监听 `127.0.0.1:8000` 且已启用 Bearer token 鉴权（未鉴权 401，token 存 `.secrets\mcp_token` 且不入库），详见上文“MCP 8000 鉴权 + 三层本地模型探针”。

## 给 AI 审查/改进者的提示

- 先读 `GOAL.md`（大目标与缺口）、本 README 的“当前状态”和 `docs\PROBES_2026-12-25.md`（MCP 鉴权 + 三层探针最新实测）。
- 复现：`cd D:\调度器; python selftest.py; echo exit=$LASTEXITCODE`，期望看到表与 15 绿 / 0 红、exit=0。
- 不要为了让表变绿去改判据；优先修实现问题或在 issue 里明确争论判据。改完 `run_task.py` / `selftest.py` 后记录新 SHA256。
- 本仓库是单机工具快照，只含调度器代码、任务卡、台账与文档；Windows-MCP 本体、索引库、其它项目未包含。