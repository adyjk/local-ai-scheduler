# 多 AI 协作调度中枢：讨论简报（2026-12-26）

> 2026-12-26 边界校正：PaperSpace 本机 HEAD `4c8e8c5`、8077 当前未运行；`main.cpp:125` 只有一个 `ModelEntity g_entity`，`InputSource` 仅 User/Model，`CardClaim` 仅 Free/User/Model，`/entity/*` 无 `entity_id`。多 AI 同时打 8077 是抢同一个实体；它只解决「单个模型在 PaperSpace 内不抢用户鼠标/视角」，不是多 AI 并行桌面或隔离层。真实桌面前台仍用 `desktop_lease.json` 单持有者串行。详见 `docs/PAPERSPACE_BOUNDARY_2026-12-26.md`。

## 1. 用户想要什么

在原来“星空剧场”简化后的单输入框网页（`D:\tools\web_ui.html`，`http://192.168.1.10:8081/`）里只说一句话，程序自动：

1. 拆解任务、判断需要哪些能力；
2. 把子任务分配给本机可用的多个 AI；
3. 各 AI 各自执行，进度和结果回写到同一个网页；
4. 手机浏览器也能打开同一个地址查看/输入；
5. 默认优先本地/离线；需要桌面操作时才用有电脑权限的 AI，并避免多个 AI 抢鼠标键盘。

用户原话：> “怎么搞个程序让工作效率提升，比如我只在 ai 剧场那个网页说，你们就自己分配，然后就分别做事。”

用户补充的成本/角色约束：> “有 tap ai（给些建议不能操作电脑），trea（可以操作电脑，但积分消耗高，只跟进项目）, 豆包和你（操作电脑积分消耗少）。”（“你”指 WorkBuddy）

## 2. 本机现状（请基于这些事实回答，不要假设已有能力）

### 2.1 入口网页与调度器

- 前端：`D:\tools\web_ui.html`，标题 `AI 调度 · 对话`；极简单输入框，已带 `viewport` 与 `<640px` 移动端样式；旧的 3D “星空剧场”备份在 `web_ui.html.bak_theater_20261225`。
- 服务：`D:\tools\ai_scheduler.py --web`，监听 `0.0.0.0:8081`，Windows 防火墙已有 `Scheduler-8081` 入站允许规则；本机 WLAN IP 为 `192.168.1.10`，局域网访问已验证返回 200。
- 已存在接口：`/chat`（`async:true` 返回 job）、`/job?id=...`、`/status`、`/mode`（local/cloud）、`/metrics`、`/history`、`/events`、`/log` 等；任务结果通过轮询取回。
- 现有模型：Ollama `127.0.0.1:11434`，角色模型包括 `qwen2.5-coder-tools:14b`、`qwen2.5:14b-instruct`、`qwen3.5:27b` 等；当前是“一问一答 + 简单桌面工具调度”，没有多 AI 分发、任务图、工人池、结果聚合。
- 另有 PaperSpace 本机回环 `8077` 与视频筛选器 `8765`。PaperSpace 当前 8077 未运行，且只有一个 `ModelEntity g_entity`（无 `entity_id`）；它只做展示/仲裁可视化，**不是多 AI 并行桌面/隔离层**，不用于解决抢桌面。详见 `docs/PAPERSPACE_BOUNDARY_2026-12-26.md`。

### 2.2 已有“能操作电脑”的 AI 和通道

| AI | 形态/入口 | 目前能做什么 | 对接方式候选 |
|---|---|---|---|
| Doubao（我，主 Agent） | 本机桌面/云侧编排 | 读写文件、跑命令、操作桌面/浏览器、调度工具 | 由主 Agent 直接承担 orchestrator/验收；或把程序做成工具供我调用 |
| TapTap AI | Edge 网页会话 `sight.taptap.cn` | 聊天、读网页、给方案；无桌面操作权 | 浏览器 CDP/Playwright 适配器，发送问题、等完成、取回答；需防登录失效/页面漂移；定位为“只给建议，不操作电脑” |
| TRAE CN | 真桌面客户端，当前已开 `D:\调度器` | 改代码、跑终端、读项目；`D:\索引\data\queue.py` 已有文件任务队列（`inbox.md` / `claim --owner` / `outbox` 报告） | 复用文件队列/CLI；不要靠抢 GUI 输入；用户偏好：积分消耗高，**只跟进项目/代码任务**，不拿来做泛杂活 |
| WorkBuddy 5.13.2 | 真桌面客户端，已绑定 `D:\调度器` 分组、完全访问 | 扫描磁盘、跑命令、真桌面操作（Hy4.1 flash，限时免费）；可操作其他窗口 | 研究其本地任务/配置/日志是否有可调用入口；无入口时只能 UI 自动化，需独立工作区避免抢前台；用户定位：**操作电脑、成本低** |
| 本地 Ollama 模型 | HTTP `127.0.0.1:11434` | 文本拆分、分类、总结、代码生成、候选编号 pick | 作为“低成本工人”，直接 HTTP 调用，不走 GUI |

### 2.3 已有可靠底座（不要重新造轮子）

- `D:\调度器`：`watch.py` 监听 `inbox\*.json` → `run_task.py` → `action_contract.py` 白名单 → 执行 → `ui_verdict.py`/`web_verdict.py` 独立判定 → `ledger.csv`/`metrics.jsonl`。
- 网页执行：`agent\cdp_agent.py`（Playwright + 专用 Edge CDP `9223` + `D:\调度器\edge_profile`），模型只做候选编号 pick；`policy.json` 限制域名/动作/写目录。
- 桌面执行：Windows-MCP `127.0.0.1:8000`（Bearer token）+ UIA `ui_adapter.py`；统一合同与探针已过（`baseline.py --probes-only` 120/120、`selftest.py` 15/0、`contract_parity_test.py` 12/0、`probe_guard_test.py` 6/0，代码 HEAD `3856af3`）。
- 关键约束：Windows 真桌面 4K@200%，Python 为主最少依赖；执行方不能自报 PASS/FAIL；外来框架的 success/thought/自评丢弃；不把云端 `.claude`/`.codex` 的 DeepSeek 配置混入 `D:\调度器`。

## 3. 想请你们回答的问题

请按“能直接开工”的程度回答，不要泛泛谈多 Agent 概念：

1. **整体架构**：这个“网页一句话 → 自动拆解 → 分给多个 AI → 回写结果”的程序，最小可行架构应该是什么？是一个本地 FastAPI/asyncio 调度进程 + SQLite/JSON 任务表 + 每 AI 一个 adapter，还是直接扩展现有 `ai_scheduler.py`？为什么？
2. **任务协议**：planner 输出什么 JSON schema 才能稳定分发？至少包含哪些字段（`task_id`、`parent_id`、`worker`、`capability`、`prompt`、`depends_on`、`acceptance`、`timeout`、`output_path`、`status`）？如何防拆解过大、循环依赖、重复执行、无限重试？
3. **各 AI 的 adapter 怎么做最稳**：
   - TRAE：走 `D:\索引\data\queue.py` 文件队列、CLI、还是其他本地接口？给最小协议。
   - WorkBuddy：有没有本地可调用的 CLI/API/任务文件入口？如果只能 UIA/截图操作，怎样保证不抢用户光标、可检测完成、超时收尸？
   - TapTap AI：Edge CDP 自动化网页会话是否可行？如何判定回答结束、如何隔离登录/profile？
   - 本地 Ollama：哪些活交给它最划算？
4. **路由规则**：什么样的任务分给谁？给一个“能力矩阵 + 成本优先级”的例子（写代码/改仓库/跟进项目 → TRAE，但积分贵，只在项目任务用；整机扫描/桌面操作/临时电脑活 → WorkBuddy 或豆包，成本低；网页资料/方案问答/只给建议 → TapTap AI，不能操作电脑；拆分/摘要/校验 → 本地 qwen 免费；跨 AI 仲裁/最终验收 → Doubao 或独立 verdict）。是否需要“人工确认后再执行”的闸门？
5. **并发与防打架**：多个 AI 同时做事时，桌面只有一个鼠标/键盘；如何设计队列（GUI 型 worker 串行 + 纯 API worker 并行）？任务结果如何汇总、去重、标记来源、失败归因？
6. **MVP 范围**：1–2 天内能验收的最小版本做什么？请给文件级改动清单、接口、验收用例（正例/反例）和停止条件。建议优先级是否应为：
   - A. 网页单入口 + 任务队列 + 本地 qwen 拆解 + 本地 Ollama 工人 + 结果回写；
   - B. 接 TRAE 文件队列；
   - C. 接 TapTap AI / WorkBuddy 浏览器或桌面适配器；
   - D. 手机端只读/输入优化与安全访问。
7. **手机端访问**：现有 `http://192.168.1.10:8081/` 已经能局域网访问且有移动样式；如果用户出门也要看，是否建议 Tailscale 组网、Cloudflare 隧道（当前代码只放行 `/v1`），还是只做局域网？安全边界怎么设？

## 4. 请避免的建议

- 不要建议直接让多个模型共享同一个物理鼠标/键盘去抢桌面；
- 不要建议把任务通过把文字粘贴进当前用户正在用的聊天窗口来完成（除非有独立 profile/窗口与明确所有权）；
- 不要建议把独立判定/验收交给执行任务的同一个 AI；
- 不需要重写 `D:\调度器` 的统一合同与探针体系，优先复用。