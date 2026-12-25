# 本地 AI 调度器：建议换的开源项目怎么改（讨论资料，2026-12-25）

仓库：<https://github.com/adyjk/local-ai-scheduler>（公开，可访问）
本机代码：`D:\调度器`，分支 `main`，当前实验提交 `1a54ebd`，基线提交 `129fc52`。

## 1. 项目一句话

Windows 真桌面上的本地 AI 调度/执行/验收最小闭环：任务卡 JSON → `run_task.py` / `watch.py` → 本地执行（Windows-MCP / UIA / Edge CDP）→ 独立判定器复算 → `done|failed` + 台账 + `metrics.jsonl`。

核心原则：**执行方不能给自己发合格证**。模型只从程序给出的编号候选里挑下一步，返回 `{"pick": N, "why": "..."}`，无合适必须 `pick=0`；PASS/FAIL/UNVERIFIABLE 由独立确定性判定器算。

## 2. 当前状态（2026-12-25）

- 模型：`qwen2.5:14b-instruct`，Ollama `http://127.0.0.1:11434`。
- 真桌面：`DESKTOP-ROH11L8`，Windows；MCP 端点 `http://127.0.0.1:8000/mcp` 带 Bearer 鉴权。
- 网页：专用 Edge CDP 9223，`agent\cdp_agent.py`（Playwright 连接 + DOM 枚举候选 + 程序执行白名单动作）。
- 探针（`python baseline.py --probes-only`）：120/120 PASS（六组各 20/20）。
  - A：命令行写文件 + SHA-256 回读，正反 20/20。
  - B：必应搜索翻页（`p5.json`）与无分页反例（`p5_no_pager.json`），正反 20/20。
  - C：记事本 UIA 写文本 + UIA Value 回读，正反 20/20。
- `selftest.py` 15 PASS / 0 FAIL；`contract_parity_test.py` 12 / 0；`probe_guard_test.py` 6 / 0。
- 已有统一合同：
  - `task_card.py`：任务卡 schema v1，`domain`（web/desktop）、`action_set`、`oracle`（含 `form`）。
  - `action_contract.py`：注册动作 nav/type/fill/select/check/submit/click/scroll/read/extract/wait；未注册动作 precheck 拒绝。
  - `ui_verdict.py`：`judge(observed, expect, ...)` 是 web/desktop 唯一判定入口；`web_verdict.py` 普通路径委托它。
  - 证据守卫：evidence 去空白后长度 ≥4 且必须是所选候选 display 原文子串；B 环境前置闸：结果不足/无分页候选时模型调用 0 次，直接 `UNVERIFIABLE/ENV_INSUFFICIENT`。
  - 失败码：`ENV_INSUFFICIENT`、`MODEL_WRONG`、`MODEL_UNGROUNDED`、`ACTION_DENIED`、`EXTRACTOR_NO_SLOTS`、`VERIFY_FAIL`、`REFUSAL_UNVERIFIED` 等。
  - 不外包的护城河：任务卡 schema + 独立 verdict + 反证卡 + 守卫 + telemetry/baseline + 探针门槛 + 台账。

## 3. 刚做完的 playwright-mcp A/B 实测

依据此前 TapTap AI 推荐，先下载并测试了 `microsoft/playwright-mcp`：

- 克隆到 `tools\playwright-mcp`，git HEAD `5c51bcf`，npm 包 `0.0.88`，运行 MCP server `1.67.0-alpha-2026-12-21`，Apache-2.0，Node 22。
- 新增实验后端 `agent\pw_mcp_agent.py` + `agent\pw_mcp_client.py`：
  - stdio MCP client 启动 `node cli.js --cdp-endpoint http://127.0.0.1:9223 --isolated`；
  - `browser_snapshot` 无障碍树解析候选（分页/结果/侧栏），`browser_type` / `browser_click` 执行，`browser_evaluate` 回读 DOM 事实；
  - 仍用同一个 `policy.json`、同一个 `qwen2.5:14b-instruct` pick 提示词、同一个 `web_verdict.judge_web_facts`；实验不写 `metrics.jsonl`，不改生产 `run_task` 路径。
- 对比脚本 `pw_mcp_compare.py`，每个后端、每个条件 10 次（奇偶轮交换先后顺序），共 40 次，结果在 `experiments\pw_mcp_compare_10.json`，完整报告 `docs\PW_MCP_COMPARE_2026-12-25.md`。

| 后端 | 正例 PASS | 反例 pick=0 | 正例开销均值/P50 | 反例开销均值/P50 | 候选数（正/反） | 正例结果标题数 |
|---|---:|---:|---:|---:|---:|---:|
| cdp（现有） | 10/10 | 10/10 | 7.07s / 6.88s | 6.07s / 5.88s | 9 / 6 | 恒 9 |
| pw_mcp（实验） | 10/10 | 10/10 | 10.92s / 10.61s | 8.35s / 7.90s | 9 / 6 | 9 或 10 |

关键观察：

- 两边能力打平：正例都选 `分页:下一页`（候选编号 7/9），反例都 `pick=0`；独立 `web_verdict` 全 PASS，无假绿。
- `browser_snapshot` 本身约 0.08–0.10s（约 39k 字符），不慢；多出来的 2.3–3.9s/轮主要是每轮启动 Node stdio MCP + 多次工具往返。
- 当前结论：**暂不替换生产 cdp 后端**，保留 `pw_mcp` 作并行候选；如果正式切，需要补 20 正 + 20 反并扩到本地表单夹具/第二站点。

## 4. 此前两个 AI 的共识（供参考）

- TRAE：能力可以买/抄，判据不能；替换优先级 **决策层 > grounding > 执行层 > 校验层**；校验层绝不外包；每个候选必须拿 A/B/C 探针正反各 20 次，过 18/20 才有资格接。
- TapTap AI 推荐 12 个项目，TOP3 优先下载：
  1. `microsoft/playwright-mcp`：浏览器 a11y 枚举+执行，MCP 原生，低改造成本；
  2. `mediar-ai/terminator`：桌面确定性执行，MCP 原生（npx 接入不碰 Rust），UIA 定位器 + 工作流录制；哲学是确定性优先、AI 只做恢复；
  3. `UI-TARS-1.5-7B GGUF`：视觉 grounding fallback（非标准自绘控件），Q4+mmproj 低显存，需 llama.cpp sidecar（Ollama 直跑未证实），坐标需回算校验。
- 其他候选：`Windows-Use`（剥自主 loop 取 UIA/事件钩子）、`OpenCUA`（AgentNetBench 离线动作评测可借）、`EvoCUA`（强但部署重）、`browser-use` / `stagehand`（只取 DOM/执行/cache 思路）、`OSWorld` / `WindowsAgentArena`（借模式不搬 VM）。
- 明确不换：任务卡 schema、独立 verdict、反证卡、守卫、telemetry/baseline、探针门槛、台账；Windows-MCP 本体；`qwen2.5:14b-instruct` 文本 pick；各框架的 AI 自判成功逻辑。

## 5. 这次想讨论的问题：建议换的到底怎么改？

请基于以上真实进度和 A/B 结果回答，优先给“能直接开工的改法”，不要泛泛列项目：

1. **`playwright-mcp` 还值不值得继续投入？** 当前 A/B 正确率打平但慢 2.3–3.9s/轮。是否应该：
   - 改成常驻 MCP 服务（避免每轮启动 Node），观察开销是否降到可接受？还是
   - 只把它的 a11y 枚举当“备选/取证后端”，不接主路径？
   - 如果继续，具体改哪几个文件/接口，怎么保留 `action_contract`、`ui_verdict` 与 policy 门？
2. **`mediar-ai/terminator` 怎么接入桌面层？** 我们已有 Windows-MCP + UIA + `ui_verdict.judge`（form oracle）。是用它的 MCP 工具替换部分 Windows-MCP 执行，还是只映射它的 UIA 定位器到现有候选 schema？后台不抢光标、工作流录制→YAML 能不能生成任务卡？需要新增/修改哪些文件、怎样做反证和回读？部署/许可证/依赖风险是什么？
3. **`UI-TARS-1.5-7B GGUF` 怎么改造成视觉 fallback？** 在低显存、离线、Windows 真桌面约束下，推荐 llama.cpp sidecar 还是其它路径？如何接成“只看图输出坐标，不产动作、不产 verdict”的 adapter？坐标回算（3840×2160/200% 缩放）和候选生成怎么设计？只在 UIA 路径失败时触发，触发条件/回退链/超时怎么定？
4. **顺序和验收闸**：结合“playwright-mcp 没赢”的结果，下一步应该先改哪一个？给出 2–3 步的落地顺序、每步文件级改动、验收指标（现有 120/120、selftest 15、parity 12、B 20+20、新增桌面/视觉探针）和停止条件。
5. **哪些“开源能力”吸进来但必须剥掉哪些自带东西？** 特别是这些项目的 agent loop / 自判成功 / 云端默认配置 / telemetry，具体在哪一层切断？
6. **如果都不划算**：有没有更小的改法（比如只借某个库的 UIA 定位器、坐标换算、录制 YAML、缓存回放）比整体接项目更适合当前 `D:\调度器`？

补充约束：本地低显存离线优先；Python 优先、依赖少；Windows 真桌面；不引入强制的云 API；任何 PASS 必须能被独立判定器复算；失败必须可归因（模型错/环境不足/合同不符/执行拒绝）。