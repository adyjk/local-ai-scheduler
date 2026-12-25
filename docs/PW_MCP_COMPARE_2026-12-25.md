# playwright-mcp 并行后端 A/B 初测（2026-12-25）

## 测试范围

- 候选轮子：`microsoft/playwright-mcp`，git 克隆到 `tools\playwright-mcp`，HEAD `5c51bcf`，npm 版本 `0.0.88`（运行输出 MCP server `1.67.0-alpha-2026-12-21`），Apache-2.0，Node 22。
- 对照组：现有 `agent\cdp_agent.py`（Playwright 直连 Edge 9223 + DOM 枚举）。
- 实验组：新增 `agent\pw_mcp_agent.py` + `agent\pw_mcp_client.py`，通过 stdio MCP 调用 `playwright-mcp`；用 `browser_snapshot` 无障碍树枚举候选、`browser_type`/`browser_click` 执行、`browser_evaluate` 回读事实。
- 保持不变：同一份任务卡、同一 `policy.json`、同一 `qwen2.5:14b-instruct` pick 提示词、同一 `web_verdict.judge_web_facts` 独立判定、同一动作合同；`pw_mcp` 只写实验记录，不写 `metrics.jsonl`，不改生产 `run_task` 路径。
- 任务：B 探针 `tasks\p5.json`（正例，必须翻到下一页并 PASS）与 `tasks\p5_no_pager.json`（反例，必须模型自己 `pick=0`）。
- 样本：每个后端、每个条件各 10 次，奇偶轮交换先后顺序；记录于 `experiments\pw_mcp_compare_10.json`。

## 结果

| 后端 | 正例 PASS | 反例 pick=0 | 正例耗时开销 均值/P50 | 反例耗时开销 均值/P50 | 正例候选数（搜索步） | 反例候选数（搜索步） | 正例结果标题数 |
|---|---:|---:|---:|---:|---:|---:|---:|
| cdp（现有） | 10/10 | 10/10 | 7.07s / 6.88s | 6.07s / 5.88s | 9 | 6 | 恒 9 |
| pw_mcp（实验） | 10/10 | 10/10 | 10.92s / 10.61s | 8.35s / 7.90s | 9 | 6 | 9 或 10 |

说明：耗时开销 = 总墙钟耗时 − 模型调用耗时，包含进程/MCP 启动、浏览器连接、页面加载、候选枚举/快照、动作与回读；模型自身耗时在两组间波动较大（0.6s~23s），所以用开销对比更接近后端差异。`playwright-mcp` 的 `browser_snapshot` 本身约 0.08~0.10s、快照约 39k 字符，不是主要瓶颈；主要增量是每轮启动 Node stdio MCP 服务和多次 MCP 工具往返。

## 决策判断

1. **B 探针能力打平**：正例全部选 `分页:下一页`（候选编号 7/9），反例全部 `pick=0`；独立 `web_verdict` 均 PASS，未出现假绿。无障碍树枚举出的候选角色/数量与 DOM 枚举一致（正例 3 结果 + 3 分页 + 3 侧栏，反例去掉分页后 3+3）。
2. **现有 cdp 后端更快**：每轮多出的 MCP 开销约 2.3~3.9s（正例相对 +54%，反例 +38%），在本机串行低配场景是实打实的延迟成本。
3. **暂不替换生产后端**：`playwright-mcp` 的价值是标准化 MCP 工具层和 a11y 树，而不是在这张已经稳定的 Bing 分页卡上更准。当前没有正确率收益支撑切主路径。
4. **保留为候选/后续用途**：若遇到 DOM 选择器脆弱、无障碍语义更完整的站点，可作为 `ui_act` 并行后端按同一合同再验；若要正式切换，按项目门槛补足 20 正 + 20 反，并扩到本地表单夹具与第二站点，不应仅凭本初测切生产。

## 复现

```powershell
cd D:\调度器
# 已克隆并 npm ci --omit=dev 到 tools\playwright-mcp
python -X utf8 pw_mcp_compare.py --trials 10 --out experiments\pw_mcp_compare_10.json
# 单跑实验后端：
python -X utf8 agent\pw_mcp_agent.py --act --spec tasks\p5.json --result sandbox\pw_p5_result.json
```