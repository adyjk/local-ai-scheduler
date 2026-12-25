# 任务卡合同 v1、失败原因码与基线统计（2026-12-25）

本轮只做“先量基线 + 把合同写死”，不对执行逻辑做加固：后续验收器隔离、patch 合入门禁、`/entity/action` 都要用这里的任务卡、失败码、指标来证明有效。

## 1. 任务卡合同（`task_card.py`）

校验入口：`validate_card(raw)`；通过返回补全 `schema_version`/`check` 的副本，失败抛 `CardError`（`run_task.py` 记 `CARD_INVALID`、`UNVERIFIABLE`、退出 3）。

- `schema_version`：可选，当前只接受 `"1.0"`。
- `id`：必填，非空字符串，≤128 字符、无控制字符。
- `check`：可选，默认 `line_count`；已支持 `line_count / char_count / dir_count / write_file / screenshot / web_read / web_act`。未知 check 不判坏卡，走 `CHECK_UNKNOWN`（`UNVERIFIABLE`）。
- `file` / `url`：至少一个；非网页 check 必须有 `file`。
- 验收判据字段：`expect`（数字或字符串）、`oracle`（`exact/titles/structure/pagination`）、`max_steps`、`min_results`、`min_title_len`、`timeout_s`。
- 网页动作字段：`task/goal/input/input_sel/click_sel/result_sel/press_enter/out/drop_selectors/drop_roles`。
- `write_file` 的 `content` 必须是字符串。
- 未知字段直接报错（抓 `expec` 之类拼写错误）；JSON Schema 常量 `TASK_CARD_SCHEMA` 同步给出。
- 事件里带 `card_sha256`（规范化 JSON 的 SHA-256），用于区分同名卡的不同版本。

实测：现有 `tasks/*.json` 22 张卡全部通过 schema（包含故意写错 check 的 `e.json`，它在运行时落 `CHECK_UNKNOWN`）。

## 2. 失败原因码（`failure_codes.py`，唯一来源）

| 码 | 层 | 可重试 | 含义 |
|---|---|---|---|
| `OK` | none | 否 | 通过 |
| `CARD_INVALID` | card | 否 | 任务卡 JSON/字段/类型不符合 schema v1 |
| `CHECK_UNKNOWN` | card | 否 | check 不在支持列表，无法验收 |
| `POLICY_ERROR` | guard | 否 | `policy.json` 读取/解析失败，fail-closed |
| `PATH_DENIED` | guard | 否 | 路径越界（allow_read / allow_write） |
| `DOMAIN_DENIED` | guard | 否 | URL 域名越界（allow_domains） |
| `TARGET_NOT_FOUND` | verify | 否 | 目标文件/目录不存在 |
| `MCP_TOOL_MISSING` | env | 否 | MCP 工具表缺 shell / Screenshot |
| `MCP_TIMEOUT` | execute | 是 | MCP 调用超时 |
| `MCP_BAD_RESPONSE` | execute | 是 | MCP 回复不可解析或格式不符 |
| `BACKREAD_MISMATCH` | verify | 否 | MCP 读回与本地独立复算不一致 |
| `EXPECT_MISMATCH` | verify | 否 | 不符合 `expect` 判据 |
| `VERIFY_FAIL` | verify | 否 | 通用校验失败（网页结构/翻页 oracle 等） |
| `WRITE_VERIFY_MISMATCH` | verify | 否 | 写后本地读回 SHA-256 或回复不符 |
| `IMAGE_MISSING` | execute | 是 | Screenshot 无 image content |
| `IMAGE_DECODE_FAILED` | execute | 是 | Screenshot base64 解码失败 |
| `IMAGE_INVALID` | verify | 否 | PNG 体积/签名/IHDR 不合法 |
| `IMAGE_SIZE_MISMATCH` | verify | 否 | PNG 尺寸与 MCP 自报或 WMI 分辨率不一致 |
| `AGENT_TIMEOUT` | execute | 是 | cdp_agent 超时 110s |
| `AGENT_START_FAILED` | env | 是 | cdp_agent 无法启动 |
| `AGENT_BAD_OUTPUT` | execute | 是 | cdp_agent stdout 最后一行不是 JSON |
| `AGENT_REFUSED` | guard | 否 | cdp_agent 因策略/动作白名单拒绝（非域名） |
| `AGENT_UNVERIFIABLE` | verify | 是 | cdp_agent 返回 UNVERIFIABLE（页面未加载等） |
| `VERIFY_UNVERIFIABLE` | verify | 否 | 校验证据缺失/无法复算（如 declared/WMI 缺失） |
| `UNEXPECTED_ERROR` | env | 是 | 未捕获异常或进程级异常退出 |

输出约定：每个任务 stdout 在 `判定` 后追加一行 `原因码  : <CODE>`；PASS 打印 `OK`，事件里 `failure_code=null`。新增码必须同时改 `failure_codes.py` 和本表。

## 3. 结构化基线埋点（`telemetry.py` → `metrics.jsonl`）

- 写入时机：`run_task.py` 的 `record()` 写完 `ledger.csv` 后追加一行 JSON；`ledger.csv` 表头保持旧 6 列不变，旧脚本不受影响。
- 事件 schema `baseline.event.v1` 字段：
  `ts, task, file, check, verdict, failure_code, layer, retryable, duration_ms, attempt, retry_count, source, executor, claimed, false_green, manual_takeover, card_sha256, truth, detail`。
- `source`：`watch` / `selftest` / `cli`（由 `watch.py`、`selftest.py` 通过 `SCHEDULER_SOURCE` 环境变量注入）；默认统计排除 `selftest` 和 `task` 以 `selftest` 开头的样本。
- `claimed` / `false_green`：**P0-1 后 `cdp_agent` 只回事实、不再返回 `status`**，正常网页任务 `claimed=null / false_green=null`。只有旧协议或反证负载仍带 `status=PASS` 时，`claimed` 才非空；若其自报 PASS 而 `run_task` 独立判定非 PASS，则 `false_green=true`（仅作反证/回归指标，不代表新执行器会自报）。其余纯本地检查这两个字段为 `null`，基线条目显示 `n/a`，不伪造 0。
- `retry_count` / `attempt`：预留由调度器在重试时通过 `SCHEDULER_RETRY_COUNT` / `SCHEDULER_ATTEMPT` 注入，当前单次执行固定 0 / 1。
- `manual_takeover`：可用 `SCHEDULER_MANUAL_TAKEOVER=1` 标记；当前默认 false。
- `metrics.jsonl` 已加入 `.gitignore`（与 `ledger.csv` 一样属运行台账，不入库）。

## 4. 基线脚本（`baseline.py`）

```powershell
python D:\调度器\baseline.py          # 人类可读：结构化事件 + 历史台账
python D:\调度器\baseline.py --json   # 机器可读（--all 包含 selftest）
```

指标定义：

- 成功率 = `PASS / 全部`；处理成功率 = `PASS / (PASS + FAIL)`；
- 假绿率 = `false_green=true / 有 claimed 的样本`，无样本显示 `n/a`；
- 人工接管率 = `manual_takeover=true / 全部`；
- 平均/P50/P95 验收耗时、平均重试次数、失败码分布、失败责任层分布、按 check 拆分。

### 改造前历史基线（`ledger.csv`，2026-12-25 16:40）

| 口径 | 样本 | PASS | FAIL | REFUSED | UNVERIFIABLE | 成功率 | 处理成功率 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 历史台账（排除 `task` 以 selftest 开头的行） | 791 | 518 | 108 | 104 | 61 | 65.49% | 82.75% |

说明：旧 `ledger.csv` 没有 source 字段，selftest 调用的真实任务卡（如 `a.json`/`b.json`）也计入上述 791 行；且历史行无失败码/耗时/假绿样本，不能反推这些指标。加固后统一以 `metrics.jsonl`（默认排除 selftest）为准。当前重新装上的埋点事件只有 selftest 调用（结构化基线默认样本数 0），下一次真实 `watch` 任务起开始累积。

## 5. P0-1 判定权收回（2026-12-25 17:17）

- 新增 `web_verdict.py`：纯判定器，只消费任务卡 + agent 事实；`structure`（兼容 `titles`）校验 `expect_title`、结果数 ≥ `min_results`、每条标题长度 > `min_title_len`；`pagination` 校验 `picked.role=="pager"`、`picked.label in ("分页:下一页","分页:2")`、第二页 `page1_first` 变化、第二页标题数与长度；`exact` 校验 `hint==expect`；`stop_reason` 为 `model_pick_zero/model_pick_bad/max_steps/unexpected_action` 时直接 FAIL。
- `agent\cdp_agent.py`：`run_read` 只回 `exec_status=OK` + `hint`；`run_act` 只回 `exec_status`（`OK/REFUSED/UNVERIFIABLE`）、`stop_reason`、`got/titles/page_title/picked/page1_first/...`，不再输出 `status=PASS/FAIL`，不再写 `out`。`returncode` 仅表示执行完成/被拒/取证缺失。
- `run_task.py`：网页卡启动 agent 后解析事实，统一调用 `judge_web_facts`；PASS 后才由 `write_web_out` 原子写 `out` 并读回；`--judge-web <spec> <payload>` 作为反证入口，只跑判定器、不碰浏览器/不写台账。
- `selftest.py`：新增 ⑮ 含 4 个用例（structure/pagination 各一组“事实不符却自报 PASS”反证 + 正例对照），反证必须 `FAIL + VERIFY_FAIL + 假绿=true`，正例必须 `PASS + 无自报`。
- 真跑验证：`p2.json` PASS；`p3.json` 因必应实测 4 条 < `min_results=5` 判 FAIL（`VERIFY_FAIL`），链路正常；`p4_leak.json` REFUSED（`DOMAIN_DENIED`, exit=3）；`p5.json` PASS；`p6.json` PASS 且 `sandbox\bing_p2.json` 由 `run_task` 写入并读回 count=9。

## 6. 本轮验收

- `selftest.py` 含 ⑬ 坏卡（未知字段）→ `CARD_INVALID` / `UNVERIFIABLE` / 退出 3；⑭ 缺文件卡 → `TARGET_NOT_FOUND`，`metrics.jsonl` 事件字段齐全且 `baseline.py --json` 可读；⑮ P0-1 判定权收回反证。
- 2026-12-25 17:17 本地实跑：**15 条判据，15 PASS，0 FAIL，exit=0**；输出另存 `selftest_last_run.txt`。
- `watch.py` 已重启加载 `SCHEDULER_SOURCE=watch`（新 PID 写入 `watch.pid`）。