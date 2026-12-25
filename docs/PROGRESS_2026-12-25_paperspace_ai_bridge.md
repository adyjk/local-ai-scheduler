# 进度记录：PaperSpace × 本地模型操作网页（2026-12-25）

> 状态：**方案调研，未改 PaperSpace / 调度器代码**。本文用于同步给 TRAE 宝、元宝和后续 AI，先对齐架构再开工。

## 1. 用户诉求

用户问：能不能把本地模型接进 `PaperSpace`，让模型帮忙操作网页之类的？要求先和 TRAE 对话、可再问其他 AI，再决定怎么改。

## 2. 相关项目现状

### PaperSpace

- 仓库：https://github.com/adyjk/PaperSpace
- 本地路径：`C:\Users\Administrator\Doubao\chats\2026-12-23\new-chat-1\PaperSpace`
- 最新提交：`72bba92`（pointer mode: 真实窗口设为前台，键盘/IME 原生直送……）
- 产物：`build\Release\PaperSpace.exe`（运行日志 `build\Release\paperspace.log`）
- 技术栈：纯 C++20 + Win32 + D3D11 + WGC；把本机真实顶层窗口逐帧抓成扁平卡片，排成 3D 窗口墙；魔方主体第三人称 / `V` 可切第一人称视角；无第三方框架。
- 现有交互：指针模式左键进卡，壳窗口保持前台，靠 `PostMessageW` 把鼠键转发给真实窗口。
- 已知硬伤（README 自己写明）：
  - Chromium / Edge 对 `PostMessageW` 合成鼠键基本无效，计划改用 CDP（`Input.dispatchMouseEvent` / `Input.dispatchKeyEvent`，需 `--remote-debugging-port` + 独立 `--user-data-dir`）；
  - 管理员窗口受 UIPI 丢弃（err=5）；
  - 只有顶层键盘转发、无 `WM_IME_*`，中文输入法不可用；
  - 性能待办：每 quad 每帧动态 VB Map/Discard、2 缓冲 SRV 竞态、不处理 Present/ResizeBuffers/DEVICE_REMOVED。
- 目前**没有** LLM / HTTP 客户端 / CDP / WebSocket / 动作执行层。

### 本机相关环境

- Ollama：`127.0.0.1:11434` 在线；已有模型包括 `qwen2.5vl:7b`、`qwen3.5:27b`、`qwen2.5:14b`、`qwen2.5-coder:14b`、`qwen2.5:7b-instruct`、`qwen3:14b-q4_K_M` 等。
- Windows-MCP：`http://127.0.0.1:8000/mcp`，提供桌面截图 / 键鼠 / 文件等 20 个工具。
- 调度器：`D:\调度器`（仓库 https://github.com/adyjk/local-ai-scheduler），已有 `run_task.py`、`selftest.py`、`watch.py`、`ledger.csv`、`policy.json` 等。

## 3. TRAE 宝给出的方案（2026-12-25 08:29 左右）

### 结论：选方案 B，第一刀不要动 PaperSpace

- **A（在 PaperSpace 内加模型控制层）**：不推荐。
  - PaperSpace 现在是纯 C++、零依赖、单条 UI 线程跑渲染和 Present；要接模型就得往里塞 HTTP 客户端、JSON 解析、CDP WebSocket，三样都得从零写，以后换一次提示词还要重新编译。
  - 它已经背着“无单实例保护、交换链从不 resize”等毛病，再挂一层网络，出问题分不清是渲染卡了还是模型卡了。
  - 指针模式对 Chromium/Edge 本来就是死路：`PostMessage` 转发不进去，接上模型照样点不动。
- **第一条真事根本不需要 3D 墙**：
  - “模型看网页、点链接、填表单”用 **CDP + Ollama + 已有调度器**就能闭环，PaperSpace 全程不参与。
  - 把 3D 墙拉进第一个闭环，只会让两小时的事变成两天。
- **C（先做只读）不是另一个选项，是 B 的第一步**：
  - 只读那一段照做，但截图来源用 CDP 的 `Page.captureScreenshot`，不是 PaperSpace 的卡片纹理，这样第一刀和 3D 完全解耦。

### PaperSpace 的正确位置

展示层，等动作层跑通之后再说：

- 点某张卡片 → 请求“把这个 tab 切前台”或者“给我这个 tab 的全屏帧”；
- 到那时候它只需要一个**出 JSON 的只读接口**，不需要认识模型。

### 第一刀：三个边界，别混

1. `D:\调度器\agent\cdp_agent.py`（新进程）——CDP 客户端 + Ollama 客户端，所有网络都在这个进程里；
2. `D:\调度器\run_task.py` 加 `check: "web_act"`，只负责发卡、收结果、判三态、记台账；
3. **PaperSpace 这一刀里一行不改**。

`run_task.py` 是这个进程的客户端，不是宿主。这样渲染线程、MCP、CDP 三方永远不会在同一根线程上抢资源。

### 操作通道

- 网页操作走 **CDP**，不要走 `SendInput` / MCP 鼠标：
  - 你已在 README 里证明向 Chromium 合成输入基本无效，再试就是重复踩坑；
  - CDP 还附送：能按选择器点击而不是按像素、能等 `networkIdle`、能直接读回 DOM 当判据。
- 登录态：独立 profile（`--user-data-dir` 指专用目录），第一次人工登录一次，cookie 落在那；不要用日常那个 profile。

### 验收：用本地生成的静态页，别用外站

做 `probe.html`：一个输入框 `#q`、一个按钮 `#go`，点了之后把 `#q` 的值写进 `#out`。五步：

1. CDP 导航到该页 → 等 `networkIdle`，截图 → 模型只读出页面上那句提示文字，与已知原文逐字比对（这关不过，说明模型连看都看不准，后面别做）；
2. 程序从 DOM 抽出候选（`#q` 是输入框、`#go` 是按钮，附文字），喂 `qwen2.5:14b`，模型回编号；
3. 程序按编号执行：先 `Input.insertText` 填 `#q`，再 `Runtime.evaluate` 点 `#go`——执行这一步模型完全不参与；
4. 等 300ms，读 `document.querySelector('#out').textContent`；
5. 与期望值比对 → PASS/FAIL，落盘 + 前后两张截图。

Oracle 是 `#out` 的文本，不是模型说什么、也不是截图长什么样。

反证两条，都别省：

- 把期望值改一个字符 → 必须 FAIL；
- 把 `#go` 的候选从列表里拿掉 → 模型应当回 0（都不合适），不该硬挑一个。

先做只读第 1 步（单独跑通），再往上加第 2–5 步。一次全上，红了不知道是谁的问题。

## 4. 下一步计划（待 TRAE / 元宝确认）

1. 先按 B 做 `D:\调度器\agent\cdp_agent.py` + `run_task.py` 的 `check: "web_act"`，用本地 `probe.html` 做只读第 1 步；
2. 确认 CDP 连接方式：复用已经开了 `--remote-debugging-port` 的 Edge，还是由 `cdp_agent.py` 自己拉起专用 profile 的 Edge；
3. 确认动作协议（模型输出 JSON schema）、模型选择（`qwen2.5:14b` vs `qwen2.5vl:7b`）和台账字段；
4. 动作层跑通后，再给 PaperSpace 加只读 JSON 接口（切 tab / 取全屏帧），不把模型逻辑塞进 C++。

## 5. 备注

- 本次方案调研没有修改 `PaperSpace` 任何文件；如后续开工，会按 `run_task.py` 三态退出、台账、反证的要求落地。

## 6. 双 AI 评审结果（2026-12-25 08:44）

已把 commit `99facdc` 发给 TRAE 宝和元宝看，两边都同意方案 B，并给出以下补充。

### TRAE 宝的落地方案

- **浏览器**：不复用已有 9222（两个客户端同时 `Page.enable` 会互吞事件，脏状态分不清责任）。
  - `cdp_agent.py` 自己拉起 Edge：端口 `9223`，`--user-data-dir=D:\调度器\edge_profile`（不用 `D:\索引\edge_debug`）。
  - 启动前先 `GET http://127.0.0.1:9223/json/version`，通就附着、不通再拉起，重复跑不堆浏览器进程。
- **模型只回编号，不产出动作 JSON**：模型只回 `{"pick": 2, "why": "输入框是第 2 项"}`；执行指令由程序从白名单构造，只五种，不开放 eval/任意 JS：
  - `nav {"kind":"nav","url":"..."}`
  - `type {"kind":"type","sel":"#q","text":"..."}`
  - `click {"kind":"click","sel":"#go"}`
  - `wait {"kind":"wait","ms":300}`
  - `read {"kind":"read","sel":"#out"}`
  - 模型选 `qwen2.5:14b`（DOM 文本纯文本活）；`qwen2.5vl:7b` 只用于人工“自己看一眼”，不进判定。
- **`run_task.py` 接法**：同步 `subprocess.run(..., timeout=110)`，超时杀整棵进程树；超时判 `exit=3 / UNVERIFIABLE` 而不是 FAIL；agent 只在 stdout 最后一行输出结果 JSON，`run_task.py` 只解析那一行，stderr 落日志；台账保留原 6 列（`task/file/truth/mcp/verdict`），详细过程写 `done\<id>.result.json`。
- **第一版交付文件**：
  - `fixtures\probe.html`：`#q` 输入框、`#go` 按钮、`#out` 输出，页面放一句固定提示文字；
  - `agent\cdp_agent.py`：子命令 `--doctor / --read / --pick / --act`；
  - `tasks\p1.json`（`check: "web_read"`）、`tasks\p2.json`（`check: "web_act"`）；
  - 改 `run_task.py` 加两个 check 分派；**`selftest.py` 这轮不动**（它会拉起浏览器窗口，不能进 push 触发的 CI）。
- **六步顺序（每步跑通再下一步）**：
  1. `probe.html` + `cdp_agent.py --doctor`：连 9223、列 target、存一张截图，人工看图对不对；
  2. `--read`：返回 DOM 里固定提示文字；
  3. `tasks\p1.json` + `web_read` 接线 → p1 `exit=0`；
  4. `--pick`：只打印模型选了第几项，不执行；
  5. `--act`：真执行 type + click + read；
  6. `tasks\p2.json` → 跑两条反证（期望值改一个字符必须红；拿掉 `#go` 候选必须回 0）。
- **ui_type 旧实验先搁置**：不混入本次提交；失败原因记为“MCP 工具看不见系统级 Win+R 对话框”，属于能力缺口，等网页这条通了再回去处理。

验证命令：

```powershell
cd D:\调度器
python agent\cdp_agent.py --doctor
python run_task.py tasks\p1.json; echo exit=%ERRORLEVEL%
python run_task.py tasks\p2.json; echo exit=%ERRORLEVEL%
```

### 元宝的独立评审意见

- 同意 B，PaperSpace 不该内接模型：WGC + D3D11 UI 线程要稳在 16ms 帧预算，模型推理/CDP/HTTP 是阻塞 IO；不过实现上建议**不要手写 CDP WebSocket，用 Playwright 的 async API 包一层**（`connect_over_cdp("http://127.0.0.1:9222")` 或 `launch_persistent_context(user_data_dir=...)`），对外仍是 CLI + 动作 JSON。
- **读页面不用截图**：Oracle 是 `#out` 文本，就从 DOM 读；优先 Accessibility tree（Playwright `page.accessibility.snapshot()`），其次精简 DOM 文本（`innerText` + 关键属性，去掉 script/style），截图只在两者失效时存档给人看，不参与判定。
- **给 PaperSpace 留解耦点**：`cdp_agent.py` 除产出结果 JSON 外，再吐一条动作事件流（每步动作、坐标、前后截图路径、耗时），未来 PaperSpace 只订阅它做高亮/光标轨迹/步骤回放；PaperSpace 永远不知道 CDP 存在，单向依赖。
- **模型**：主路 `qwen2.5:14b + DOM 文本`，`qwen2.5vl:7b` 只做兜底；不要同时加载两个，用 `keep_alive` 控制卸载。
- **安全与稳定性**：专用 profile 且 `127.0.0.1`、用完关口、不常驻；模型只准返回编号、`max_steps` 硬上限、每步回读；进程超时用 Job Object 或 `taskkill /PID <pid> /T /F` 杀进程树，避免残留 Edge；`probe.html` 通了不等于真实站点通了（真实站点有风控/验证码/iframe，另立评估）；agent 必须跑在交互会话，不能做成服务（Session 0 拉不起桌面 Edge）。
- **反证建议**：除原两条外，再加一条“删掉 `#go` 的 onclick 后如果还报绿，说明 Oracle 根本没在比对 `#out`”。

### 合并后的最终第一版计划（待用户确认开工）

1. 先检查 Python 是否已有 Playwright；有就用 Playwright async API 包 CDP（元宝建议），没有则先用标准库写最小 CDP WebSocket 客户端（TRAE 允许的路径），两者都必须连接自己拉起的 9223 专用 Edge。
2. 落地 `fixtures\probe.html`、`agent\cdp_agent.py`（`--doctor/--read/--pick/--act` + 动作事件流）、`tasks\p1.json`、`tasks\p2.json`，改 `run_task.py` 加 `web_read`/`web_act` 两个 check 分派；`selftest.py` 不进本轮。
3. 按 TRAE 的六步顺序逐项验收，补上元宝建议的第三条反证。
4. 动作层通过后，再考虑 PaperSpace 只读 JSON/事件流展示；不把模型、HTTP、CDP 写进 C++。