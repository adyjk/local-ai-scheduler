# PaperSpace 能力边界实查（2026-12-26）

> 适用对象：所有多 AI 协作 / HUB / 桌面执行方案。**不要把 PaperSpace 当成「多 AI 并行桌面、互不抢桌面」的手段。**

## 1. 本机实查（只读）

- PaperSpace 本地仓库 HEAD：`4c8e8c5`（`refactor: model entity reuses user pick/hover/drag interactor`）。
- `127.0.0.1:8077` 当前未监听/超时（PaperSpace 当前未运行）。
- `src/main.cpp:125` 只有 **一个** `ModelEntity g_entity;` 和 **一个** `EntityBridge g_entityBridge;`（8077）。
- `src/interactor.h:16`：`InputSource` 仅有 `User = 0`、`Model = 1`（`Count = 2`）。
- `src/scene_graph.h:14`：`CardClaim` 仅有 `{ Free, User, Model }`。
- `src/entity_bridge.h:6-13` / `entity_bridge.cpp:271-374`：`/entity/state|move|aim|owner|press|release|stop|reset` **没有 `entity_id` 参数**。
- 结论：**多个 AI 同时打 8077，是在抢同一个模型实体，不是各操纵一个实体。**

## 2. 它真正解决的是什么

- 在 PaperSpace 内部，模型与用户共用同一条 `SceneGraph::Pick` 与 `Interactor` 状态机，但各自有独立状态槽。
- `CardClaim` 是单向抢占：**用户随时可以抢回；模型只能在 `Free` 时拿到卡；被拒时 `phase=blocked`**。
- 因此它有效的是：**单个模型在 PaperSpace 3D 场景里不与用户抢鼠标/视角/卡片所有权**，并可做展示与仲裁可视化。
- 8081 已有工具：`entity_state / entity_move / entity_aim / entity_press / entity_release / entity_stop`（配合 8077；当前 8077 未运行）。

## 3. 它不是什么

- **不是独立会话 / 虚拟桌面 / 多 AI 隔离层**：
  - WGC 抓的是本机真实顶层窗口，不是独立虚拟桌面；
  - 指针模式通过 `SetForegroundWindow` 把键鼠转发到真实窗口，系统前台键鼠仍然只有一份；
  - README 自认：对 Chromium/Edge 的 `PostMessageW` 合成输入基本无效；管理员窗口触发 UIPI（`err=5`）；没有 IME 转发（中文输入法不可用）。
- 所以：**PaperSpace 内的「模型不抢用户」≠「多个 AI 不互抢真实桌面」。**

## 4. 本方案定界

1. **PaperSpace 只做展示 / 仲裁可视化**：只读订阅 hub 的 `task / receipt / lease` 事件，做高亮与回放；不做多 AI 执行或隔离层。
2. **真正并行**：靠独立 profile + 独立 CDP 会话（如 TapTap / 专用 Edge 9223），以及不碰前台的 API / 文件队列。
3. **真实桌面前台**：仍必须由 `desktop_lease.json` **单持有者 + 90s TTL** 串行；动作仍过 `action_contract`，判定仍由独立 `ui_verdict` / `web_verdict` 负责。
4. **观察事实 ≠ 判定**：PaperSpace 的 `owner / phase / blocked` 只能作为观察事实写入回执/展示，**不参与 verdict**。
5. **要 N 个实体**：先扩 `g_entities[4]` + `entity_id` + 多维 `CardClaim`；聊天窗口输入仍要走 CDP，不能指望 PaperSpace `PostMessageW`。

## 5. 已按此边界修订的文档

- `docs/MULTI_AI_HUB_BRIEF_2026-12-26.md`
- `docs/MULTI_AI_HUB_PLAN_2026-12-26.md`
- `docs/MULTI_AI_HUB_TRAE_2026-12-26.md`
- `docs/MULTI_AI_HUB_WORKBUDDY_2026-12-26.md`
- `docs/MULTI_AI_HUB_TAPTAP_2026-12-26.md`
- `docs/ARCHITECTURE_2026-12-25.md`（顶部边界校正）
- `DECISIONS.md`（2026-12-26 决策记录）