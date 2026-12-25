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

- 本次方案调研没有修改 `PaperSpace` 任何文件，也没有把调度器代码推上来；如后续开工，会按 `run_task.py` 三态退出、台账、反证的要求落地。