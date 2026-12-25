# 多窗口派单下一步：验收矩阵与分工（2026-12-26）

> 定位：本文只定下一轮“怎么验、怎么分、什么算通过”，不改 `D:\tools\ai_scheduler.py / web_ui.html / hub_bridge.py / hub_windows.py`（这四个文件当前由主开发在改）。PaperSpace 只做展示/仲裁可视化，不当并行桌面；详见 `docs/PAPERSPACE_BOUNDARY_2026-12-26.md`。

## 1. 当前只读观察（仅事实，非 verdict）

- 基线：15 条判据，15 PASS / 0 FAIL；样本 15，成功率 66.67%，处理成功率 90.91%，假绿率 0.0%。
- `/hub/events` 可读：最近事件已包含 `hub_submit / hub_window_begin / hub_window_send / hub_result / hub_verdict / hub_synthesis`。
- `/hub/tasks` 可读：当前任务带 `status=done_observed / queued / READBACK_UNCONFIRMED` 等状态；`verdict` 仍独立于 observed。
- 已观察到的风险样例：
  1. `window:taptap` 一条任务状态为 `done_observed`，但内容为 `Cursor Position: (3839, 914) / RMX5080 ...`，明显不是对该条提示的回答——读回串窗/读错内容不能算完成。
  2. 早期 `window:trae` / `window:doubao` 出现过 `READBACK_UNCONFIRMED：抓到的是用户问题原文，不是回复`；同轮重试后出现 `PASS：已读回与本次任务对应的新回复`——说明“问题/回复区分”需要成为固定判据。
  3. 一条 `cloud_deepseek` 任务回复“无法访问 `http://192.168.1.10:8081/m`（局域网私有地址）”——**云端 AI 不能靠本地 `/m` 链接读取背景；共享背景必须随任务正文注入或由调度器取好再发**。
  4. 当前批次里仍有 `queued`（doubao / trae / workbuddy）；`done_observed` 只代表抓到了窗口文本，不代表验收通过。

## 2. 下一轮必须过的验收卡

| 编号 | 验收点 | 正例 | 反例（必须拦住） | 证据 |
|---|---|---|---|---|
| A1 | 共享背景注入 | 云端与本地 worker 收到的任务正文都带同一版背景（`context_version` / 摘要哈希），回复能引用其中最新一条 | 只给本地 URL；云端回复“打不开 `/m`” | 派单正文快照 + 各 worker 回复 |
| A2 | 窗口枚举 | 只列出真实运行中的 AI 窗口：豆包、TRAE、TapTap、WorkBuddy；勾选与派单对应 | 把终端/其他窗口识别成 AI；漏掉真实窗口 | 窗口清单与标题对照 |
| A3 | 读回绑定 | 提示“只回复：判定链路已通3” → 读回正好是“判定链路已通3”，且不是用户问题原文 | 读回问题原文、串到别的窗口、读到无关内容（如 Cursor Position） | 读屏原文 + 匹配结果 |
| A4 | 读回失败处理 | 找不到对应回复时标 `READBACK_UNCONFIRMED`，允许有限重试；重试后成功可 PASS | 空内容/错内容仍写 `done_observed` 甚至 `PASS` | 状态流转记录 |
| A5 | 多窗并发 | 两窗同时派不同提示，各自读回对应答案，无交换；重复 3 次稳定 | 同一剪贴板内容被另一窗取走；两个窗口都粘成同一条 | 两窗原文 + 任务号对应 |
| A6 | 真桌面串行 | 剪贴板粘贴/前台键鼠/UIA 同一时刻只一个持有者；API/独立 profile+CDP 可并行 | 两个 GUI worker 同时抢前台/剪贴板 | 租约时间线 |
| A7 | 汇总表 | WorkBuddy 汇总所有 AI 输出：任务号、窗口/AI、输入上下文版本、回复原文、状态、证据、独立 verdict | 缺条、重复、把 observed 写成 PASS | 统一总表/看板 |
| A8 | 独立验收 | 执行方只交 observed/artifacts；verdict 只由独立验收方写 | 执行方自报 PASS；`owner/phase/blocked` 直接被当 verdict | 台账中 verdict 字段来源 |
| A9 | 基线保护 | 15 条判据仍 15 PASS / 0 FAIL；假绿率 0% | 改 `/m` 派单后旧基线回归 | 基线运行结果 |

## 3. 建议的下一步顺序

1. **先修“读错也算完成”**：针对 A3/A4，把“读回必须与本次 prompt 绑定”设为硬门槛；TaTap 那条 Cursor Position 例子应进入反例集。
2. **云端背景改为随单下发**：针对 A1，派给 DeepSeek 等云端模型时，由调度器把背景摘要直接放进任务正文，不能只给 `192.168.1.10` 链接。
3. **多窗并发补资源串行证据**：针对 A5/A6，明确剪贴板锁/单租约；并发跑多个窗口时，记录每个窗口拿到内容的 hash，防粘贴互换。
4. **WorkBuddy 汇总总表**：针对 A7，从 `/hub/tasks` 与 `/hub/events` 归集所有 AI 输出，先出只读总表；不要把汇总文本当成 verdict。
5. **最后跑全量反例**：A9 基线 + 3 次重复并发 + 1 次超时/空回复，全过才算下一阶段完成。

## 4. 分工建议（待各自确认，不代其他窗口报完成）

- **主开发（你）**：只改四个 hub 文件；优先处理 A3/A4（taptap 错读）、A5/A6（剪贴板/租约）与 A1（云端背景随单注入）。
- **WorkBuddy**：负责 A7 的统一汇总表/看板；按任务号整理所有 AI 输出，标清 observed 与 verdict。
- **TRAE**：对验收卡和现有仓库做审查/补测试（仅项目仓库，走人工触发，不参与多窗前台操作）。
- **TapTap AI**：只给方案建议，不执行、不产 verdict。
- **豆包（我）**：维护本验收矩阵和边界文档、做只读复核；不修改那四个文件。