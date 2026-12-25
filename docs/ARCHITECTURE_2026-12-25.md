# 当前架构与能力边界（2026-12-25，供 TRAE / 元宝评审）

> 2026-12-26 边界校正：PaperSpace 本机 HEAD 已到 `4c8e8c5`，但仍是**单模型实体**（`main.cpp:125` 只有 `g_entity`）、8077 当前未运行；`InputSource` 仅 User/Model、`CardClaim` 仅 Free/User/Model、`/entity/*` 无 `entity_id`。6.4 的双 source/claim 只解决「单个模型在 PaperSpace 内不抢用户鼠标/视角」，**不是多 AI 并行桌面或虚拟桌面**；WGC 抓真实窗口，指针模式仍把键鼠转发到真实前台。真实桌面多 AI 仍须 `desktop_lease.json` 单持有者串行。详见 `docs/PAPERSPACE_BOUNDARY_2026-12-26.md`。
>
> 目的：同步“本地模型到底能操作什么、哪一层负责什么、当前卡在哪”，请 TRAE 宝和元宝判断下一步是补 `ai_scheduler` 的桌面工具层，还是把网页/多浏览器操作统一收口到 `agent\cdp_agent.py`。

## 1. 三条链路（目前互相独立）

### A. PaperSpace（纯展示/3D 窗口墙，不含模型）

- 仓库：<https://github.com/adyjk/PaperSpace>，最新 `61b5899`（已推送 `main`）
- 技术栈：C++20 + Win32 + D3D11 + WGC；纯 UI 线程渲染，无 HTTP/JSON/CDP/LLM 依赖。
- 已完成：
  - 顶层窗口逐帧 WGC 抓帧为 3D 平面卡片；
  - 魔方主体第三人称 / `V` 切第一人称；
  - 左键长按拖卡：卡片在视平面跟手移动，同时保留主体/视角前后俯仰与左右转头（`61b5899`，实测 pitch -7.2°→+2.4° 且卡片中心位移）；
  - 指针模式：壳保持前台、系统光标、输入转发到真实窗口；Chromium/Edge 的 `PostMessage` 鼠键转发仍基本不可靠，需走 CDP 才是正路。
- 定位：**展示层**；不应把模型/网络/CDP 塞进 C++ 渲染线程。

### B. `D:\tools\ai_scheduler.py`（聊天 + 轻量桌面工具调度，端口 8081）

- 网页：`D:\tools\web_ui.html`（2026-12-25 已重写为极简对话页，标题 `AI 调度 · 对话`；旧版备份 `web_ui.html.bak_theater_20261225`）。
- 模型：Ollama `127.0.0.1:11434`，角色模型里 `qwen2.5-coder-tools:14b` / `qwen2.5:14b-instruct` / `qwen3.5:27b` 等。
- 工具调度（`_understand_tool` + `_execute_tool`）：
  - 先用本地模型把用户话解析成 JSON：`launch / close / open_url / hotkey / type / none`；
  - 白名单 `apps.json`：记事本、计算器、画图、资源管理器、任务管理器、cmd、**浏览器→msedge.exe**、设置、截图工具、微信、QQ 等；
  - `launch` 后若要输入文字：等 1.8s → 用**窗口标题关键词**（`_window_keywords`: 中文名 + exe 名，如 `浏览器`、`msedge`）调 `_activate_window` → 确认前台 `_foreground_matches` 后才 `SendInput` 输入；
  - `open_url` 只用默认浏览器 `os.startfile(url)`；**没有按浏览器指定打开、没有新窗口、没有键鼠坐标/截图闭环、没有 DOM 读取**。

#### 已实际暴露的失败（截图）

用户请求大意：新窗口打开某网页，B 站用夸克浏览器，抖音用 Edge。模型调用 `launch 浏览器 + text` 后返回：

> 已打开「浏览器」；但没能切换到它的窗口，怕输错地方，文字先没输入。

代码层原因（已核对 `ai_scheduler.py` 2035–2460 行）：

1. `_window_keywords("浏览器")` 只产生 `["浏览器", "msedge"]`，而 Edge 实际窗口标题是 `AI 调度 · 对话 和另外 2 个页面 - 个人 - Microsoft​ Edge` —— 两个关键词都不在标题里，`_foreground_matches` 恒 False，`_activate_window` 按标题枚举也找不到；
2. 根因是**按窗口标题而不是进程/AUMID 认窗口**：标题由网页标题决定，和程序身份无关；
3. 工具 schema 只有单一 `open_url`，没有“指定浏览器/新建窗口”；`apps.json` 白名单里 `浏览器` 写死 `msedge.exe`，没有夸克；
4. 单句里“打开两个站点 + 不同浏览器 + 新窗口”被压成一个 `launch + text`，模型没有多步计划/逐步骤验证；
5. 这说明的是**桌面工具层与验收不可靠**，不能直接推导成“本地模型完全不能操作”。

### C. `D:\调度器` + `agent\cdp_agent.py`（本地模型操作网页的已验证闭环）

- 仓库：<https://github.com/adyjk/local-ai-scheduler>，最新 `b87f2d3`（与 `origin/main` 对齐）。
- 调度：`watch.py` 监听 `inbox\*.json` → `run_task.py` → 三态判定 PASS/FAIL/UNVERIFIABLE 或 REFUSED，全部写 `ledger.csv`。
- 网页动作层：`agent\cdp_agent.py`（Playwright + 专用 Edge CDP `9223` + `D:\调度器\edge_profile` + Ollama `qwen2.5:14b-instruct`）：
  - 模型只做**候选编号选择** `{"pick": N, "why": "..."}`；动作只允许程序构造的 `nav / type / click / wait / read`，不信任模型给选择器/JS；
  - `policy.json`：`allow_domains: ["cn.bing.com"]`、`allow_actions: ["nav","type","click","read","wait"]`、`allow_write: ["D:\\调度器\\sandbox\\"]`；
  - 动作后遍历所有页面校验域名，越界页关闭并 REFUSED / exit=3；
  - 已完成并实测：`probe.html` 表单填写、真实必应搜索读标题、模型在混合 DOM 候选中选“下一页”、翻页并把第二页标题原子落盘 `sandbox\bing_p2.json`；反例（错期望/删候选/越界域名/越界输出）全部真红/REFUSED。
- 边界：目前只开放 `cn.bing.com`，只走自己拉起的专用 Edge，**尚未接多浏览器（夸克/默认 Edge）、桌面窗口切换、截图视觉闭环或 PaperSpace 展示**。

## 3. 用户补充的目标架构（2026-12-25 13:56 明确）

> 不是让模型去抢物理鼠标操作桌面，而是在 **PaperSpace 的 3D 程序环境**里增加一个独立的“模型实体/化身”：

- 用户实体：自己的鼠标 + 视角，始终归用户本人；不因模型操作被抢占、跳动或接管。
- 模型实体：场景中的第二个主体/代理，由**本地模型**驱动（移动、选卡、指向/在卡内执行动作）；**云端模型可随时接管**这个实体。
- 因此需要拆开两套控制权：用户输入 → 用户实体；模型动作 → 模型实体；两者在场景中并存，不共用同一个光标/相机。
- 待评审：实体如何表示（代理光标/机器人/第二魔方？是否独立相机？）、本地与云端接管协议、C++ 与外部模型进程的边界（避免把网络/推理塞进渲染线程）、最小可验收闭环（先实体移动和指向卡片，再卡内操作？）。

## 4. 需要两位帮忙判断的问题

1. 用户看到“已打开浏览器但没能切换窗口”，实际模型能操作吗？按目前代码，应该怎样向用户准确定义“能操作”的边界（受控网页自动化 ≠ 任意桌面操作）？
2. 修 `ai_scheduler` 工具层是否值得先做这几件：
   - 用进程 ID / 可执行文件 / AUMID 认窗口，而不是标题关键词；
   - `open_url` 支持指定浏览器（Edge / 夸克）+ 新建窗口参数；
   - `launch/type` 改成“动作 + 观察（截图或 UIA）→ 验证前台标题/进程 → 再输入”的闭环；
   - 多意图拆步骤、逐步汇报。
3. 还是应该改成**路由**：凡“网页/表单/搜索/登录后抓数据”统一交给 `D:\调度器\agent\cdp_agent.py`（扩多站点 profile），`ai_scheduler` 只负责聊天和展示进度；桌面 App 操作再另做 UIA/截图通道？
4. 近期最小可验收目标建议选哪一个：
   - a) 让 `ai_scheduler` 能“按指定浏览器打开指定网址并核实窗口”；
   - b) 把 CDP agent 扩到 2 个站点/2 个浏览器 profile，并在 8081 页面显示 job 进度；
   - c) PaperSpace 只读展示层（订阅 `done\<id>.result.json` / 事件流做高亮与回放）。

## 5. 可复现证据

- PaperSpace：`git log --oneline -3` → `61b5899` / `4636e53` / `72bba92`；运行进程 `PaperSpace.exe`，日志 `build\Release\paperspace.log`。
- 本地服务：`127.0.0.1:11434` Ollama；`127.0.0.1:8000` Windows-MCP；`0.0.0.0:8081` `ai_scheduler.py --web`；`127.0.0.1:9223` 专用 Edge CDP。
- 已验证网页卡：`tasks\p1.json`/`p2.json`/`p3.json`/`p5.json`/`p6.json` → PASS；`p2_wrong`/`p3_wrong`/`p5_no_pager`/`p6_no_pager` → FAIL；`p4_leak`/`p6_badout` → REFUSED。
## 6. 已落地（2026-12-25 下午）

### 6.1 模型操作模式开关（8081 网页）
- 新增 `scheduler_data/model_mode.json`：`cloud`（默认，不点亮按钮）= 允许云端；`local`（点亮按钮）= 纯本地，所有云端入口硬关闭。
- 新增接口：`GET /mode` 返回 `{mode, local, cloud_ready, cloud_model}`；`POST /mode {"mode":"local|cloud"}` 持久化并写事件日志；`/status` 同步带 `model_mode/cloud_ready/cloud_model`，前端 2s 轮询自动对齐多设备状态。
- `web_ui.html` 头部新增开关按钮「本地模型操作 · 云端/纯本地」：点亮 = 纯本地（绿色），不点亮 = 云端；点击即 `POST /mode`。
- 纯本地硬约束：`_cloud_allowed()` 为假；`_is_cloud_model` 恒 False；`_ollama_generate` 遇 `cloud:` 模型名回落 `qwen3:8b`；`_cloud_generate` 直接走本地；`_cloud_agent` 直接返回空；`_should_use_cloud` 返回 False；`_chat_once` 强制 dispatcher 回落本地模型，结果带 `model_mode`。
- 后续模型实体租约可直接读取该模式作为 `owner` 初值（local/cloud），网页开关就是实体归属切换入口。

### 6.2 桌面窗口识别修复（8081“没能切换到窗口”）
- 根因：`_foreground_matches` / `_activate_window` 只匹配窗口标题；Edge 标题是网页标题，不含「浏览器/msedge」，导致前台判断恒 False。
- 修复：新增 `_window_identity_text(hwnd)` 采集 **标题 + 窗口类名 + 进程 exe 名**；`_activate_window` 与 `_foreground_matches` 改为按身份串匹配，并补齐 ctypes 64 位 `HWND/HANDLE` 的 argtypes/restype。
- 实测：Edge 任意标题窗口 `_activate_window(['浏览器','msedge'])` 返回 True，前台匹配 True；记事本关键词对 Edge 返回 False（防误输入）；`activate_window` 后前台确为 Edge。
- 未做：`open_url` 指定浏览器（夸克/Edge 新窗口）与多意图拆步，仍待后续。

### 6.3 模型实体第一刀已落地并实测（2026-12-25 下午）

- PaperSpace 新增 `src/entity_bridge.h/.cpp`：后台 Winsock 线程监听 `127.0.0.1:8077`，只碰互斥量保护的命令队列/状态快照；渲染线程每帧排空命令并发布快照（不把网络/推理塞进渲染线程）。
- API：`GET /entity/state`；`POST /entity/move`（世界坐标或 `card` + `u/v/standoff/duration`）；`POST /entity/aim`（`card`/`hwnd`，`card=-1` 清除）；`POST /entity/owner`（local/cloud/none）；`POST /entity/stop`、`POST /entity/reset`。
- 视觉与规则：面向相机的菱形主体（本地青蓝 / 云端紫 / 无主灰）+ 指向焦点卡的射线 + 焦点卡脉动描边；用户悬停蓝/拖动橙描边保留。实体目标点夹在默认视野内（`x∈[-1.08,1.08], y∈[-0.35,0.95]`），避免最左/最右列飞出去。
- 8081 开关联动：`POST /mode` 立即推 `owner`（约 0.5~0.9s 生效）；`GET /status` 节流重试；纯本地硬约束不变。
- 模型操作闭环：`ai_scheduler.py` 新增 `entity_state / entity_move / entity_aim / entity_stop` 工具。云端模式走 `_cloud_agent`（DeepSeek 标准 function calling）；纯本地模式走本地意图模型 `_understand_tool`（qwen3:8b），绝不触发云端。
- 实测：
  - 视觉：`--entity-selftest` 固定相机截图确认——local 青色实体 + 青色焦点框；切 cloud 后紫色实体 + 指向 #6 的紫色光束 + 紫色焦点框。
  - 本地模式：`POST /chat {"prompt":"让模型实体飞到抖音那张卡片并指向它"}` 11.6s 返回 `plan=工具调度：entity_move`，实体 `owner=local, focus=1「抖音…Edge」`。
  - 云端模式：切 cloud 后 `POST /chat` 5.1s 返回 `plan=云端大脑驱动模型实体`，实体 `owner=cloud, focus=6「AI 调度…Edge」`，答案明确说明未动用户鼠标/视角。
- 尚未做：实体在卡内执行动作（`act`，如点击/输入/滚动，需与 CDP/桌面执行层对接）、租约 TTL/抢占（claim/lease）、实体互斥；当前同一时刻只有一个模型实体，`owner` 只是归属标记与配色，本地/云端同时调用时后到者覆盖。

### 6.4 模型实体改为复用用户交互逻辑（2026-12-25 晚，替代 6.3 的表演式实现）

- 根因：6.3 的模型实体是独立脚本——`/entity/aim` 直接按卡片索引 `EntitySetFocus` 赋焦点，没有射线、没有平面求交、没有遮挡；移动是独立 smoothstep + 竖向 `0.07*sin` 弧线；指向射线只是 `main.cpp` 里画的一条装饰四边形。用户侧 hover/drag 状态散在 `wWinMain` 帧循环和全局 `g_drag` 里，模型无法复用。
- 改造（按 TRAE《PAPERSPACE_INTERACTOR_2026-12-25.md》世界空间射线方案 + 元宝双 source/单写闸门意见）：
  - 新增 `src/interactor.h/.cpp`：`InputSource::User / Model` 两套独立 hover/pressed/拖动状态槽，每帧固定 `BeginFrame → Submit(User) → Submit(Model) → EndFrame`；所有输入都归一化成 `PointerSample`，走同一条 `SceneGraph::Pick`。
  - 模型按下：`POST /entity/press` 冻结按下瞬间的指针方向；随后 `POST /entity/move {"x","y","z"}` 平移实体本身，射线跟着平移，与拖动平面命中点 1:1 跟手；`POST /entity/release` 松开。移动过 = 放下卡片，共用用户同一套 `Grab`/视平面求交/阈值/`FaceAnchor`/`TrySetCenter/Basis/Pinned` 写入；没移动 = 单击（模型单击目前只记日志，不注入窗口）。
  - `scene_graph.h/.cpp`：`CardClaim{Free,User,Model}` 所有权闸门；`Card` 增加 `hoverBy[2]` 和 `claim`，用户可无条件抢占，模型只能在 Free 时拿到；用户持有期间模型按下被拒（`[claim] deny card=N by=model reason=user-held`，`phase=blocked`，松键即清）；`g_scene.Update` 只由 `Interactor::EndFrame` 调用。
  - `main.cpp`：删除 `DragState/g_drag/EntitySetFocus` 与竖向弧线；用户按下/拖动/松开改由 `Submit(userSample)` 处理，单击由 `TakeClick(User)` 消费（进指针模式/激活窗口）；`focused_*` 改为从模型源真实 Pick 的 hover 投影派生；phase 增 `acting/blocked`；去掉旧 `entityFocused` 加宽/呼吸渲染，双源描边各自按来源着色，射线终点 = 真实 `pick.point`。
  - 桥与工具：`entity_bridge` 增加 `POST /entity/press`、`POST /entity/release`；`ai_scheduler.py` 工具增 `entity_press / entity_release`，`_ENTITY_SIGNALS` 增「按住/松开」。
- 实测（Release 构建，`--no-front` 或正常模式 + 真实鼠标事件）：
  - 模型拖动：`move card=4` → (1.080,0.950,1.980)；`press` → `[claim] hold card=4 by=model`、`[press] src=model`、phase=acting；`move entity → (0.730,0.730,1.980)` → card4 从 (1.257,1.099,2.400) 实移到 (1.014,0.960,2.551)；`release` → `[drag] dropped center=(1.014,0.960,2.551) by=model`，phase 回 aiming。
  - 用户拖动回归：合成真实左键按下+移动 → `[claim] hold card=7 by=user`、`[press] src=user`，card7 (0,0.454,2.400)→(0.322,0.238,2.373)，`[drag] dropped … by=user`；用户单击卡 7 正常进入指针模式（`[pointer] enter card…`），ESC 正常回 3D 准星。
  - 双源：默认布局下用户悬停 card7（蓝框）与模型悬停 card4（紫框，cloud）同屏同时亮；selftest 日志同时出现 `[pick] src=user card=7` 与 `[pick] src=model card=0`。
  - 抢占：用户按住 card7 时模型 `/entity/aim 7` + `/entity/press` → `[claim] deny card=7 by=model reason=user-held`、phase=blocked，模型再移动自身到 (0.830,0.950,1.950) 时 card7 坐标保持 (0.322,0.238,2.373) 不变；模型 release 后 phase 回 aiming。
- 仍未做：模型单击/双击/滚动/键入等卡内动作（`act`）未接入真实窗口（需 CDP/PostMessage 分流）；指针模式仍保留第二处 `SceneGraph::Pick` 调用（给卡内窗口转发鼠标坐标，非交互状态机）；指针模式 Ctrl+滚轮缩放未走 `TrySetScale` 闸门。

## 7. 任务卡合同 v1、失败原因码与基线埋点（2026-12-25 16:40）

- 目的：按 TRAE/元宝会诊定下的顺序，先补可验证性的地基——任务卡 schema、固定失败码、改造前基线；本轮不做验收器隔离/patch 门禁/checkout 动作。
- 新增 `task_card.py`：`validate_card()` + `TASK_CARD_SCHEMA`（v1）。旧卡默认 `schema_version=1.0`、`check=line_count`；未知字段/类型错误/缺必填 → `CARD_INVALID`（UNVERIFIABLE/exit 3）；未知 check → `CHECK_UNKNOWN`（UNVERIFIABLE/exit 3）。现有 22 张卡全部通过 schema。
- 新增 `failure_codes.py`：25 个固定原因码，带 `layer(card/guard/execute/verify/env)` 与 `retryable`；`run_task.py` 所有退出分支写码并打印 `原因码 : <CODE>`。
- 新增 `telemetry.py`：`record()` 写 `ledger.csv` 后追加 `metrics.jsonl` 一行 `baseline.event.v1`，字段含 `failure_code/layer/retryable/duration_ms/attempt/retry_count/source/claimed/false_green/manual_takeover/card_sha256`。`ledger.csv` 保持旧表头。
- 新增 `baseline.py`：读 `metrics.jsonl` + 历史 `ledger.csv`；默认排除 `selftest`；输出成功率、处理成功率、假绿率、人工接管率、平均/P50/P95 耗时、平均重试、失败码/层分布、按 check 拆分；`--json` 供机器读。
- 历史基线（`ledger.csv` 排除 selftest 命名行，791 条）：PASS 518 / FAIL 108 / REFUSED 104 / UNVERIFIABLE 61，成功率 65.49%，处理成功率 82.75%；旧台账无 source/失败码/耗时/假绿，结构化基线从下一次真实 watch 任务开始累积。
- 接入：`watch.py` 子进程注入 `SCHEDULER_SOURCE=watch`（已重启，PID 24744）；`selftest.py` 注入 `SCHEDULER_SOURCE=selftest`，新增 ⑬ 坏卡、⑭ 失败码+metrics+baseline 两条判据。实跑 **14 PASS / 0 FAIL / exit=0**。
- 文档：`docs/TASK_CARD_AND_BASELINE_2026-12-25.md`（字段表、失败码表、事件字段、指标口径、历史基线）。

## 8. P0-1 判定权收回（2026-12-25 17:17）

- 动机：旧 `run_task.py` 对网页卡直接采信 `cdp_agent` 返回的 `status == "PASS"`，同时把同一个 `status` 写成 `claimed`，导致 `claimed=PASS` 必然 `ok=True`，自证与 `false_green` 同时失效。这是上一轮评审列的第一硬伤。
- 执行层 `agent\cdp_agent.py`：只回事实，`exec_status` 仅取 `OK / REFUSED / UNVERIFIABLE`；`stop_reason` 记录 `structure_read / pagination_clicked / exact_clicked / model_pick_zero / model_pick_bad / max_steps / unexpected_action`；返回 `page_loaded/page_title/titles/got/picked/page1_first/...`。不再输出 PASS/FAIL，不再写 `out`。
- 判定层 `web_verdict.py`：`judge_web_facts(spec, flag, data)` 只消费任务卡 + 事实，复算 `exact/structure/pagination`；识别旧协议/伪造负载里的自报 `status`，事实不符却自报 PASS → `FAIL + false_green=true`。
- `run_task.py`：`run_web_check()` 统一调用判定器，agent 退出码只表示执行完成/被拒/取证缺失；`write_web_out()` 仅在 PASS 后原子写 `out` 并读回；新增 `--judge-web <spec> <payload>` 离线反证入口。
- `selftest.py`：新增 ⑮（4 个用例），实跑 **15 PASS / 0 FAIL / exit=0**；真跑 `p2/p5/p6` PASS、`p3` 因线上结果数不足 FAIL、`p4_leak` REFUSED。
- 下一棒（未做）：P0-2 卡分型 + 基线重定口径（排除 selftest 子任务、反例卡分组）、P0-3 验收器外置 + hash 锁。
