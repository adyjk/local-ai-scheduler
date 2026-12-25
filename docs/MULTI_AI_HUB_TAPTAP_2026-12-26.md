# 多 AI 协作中枢 — 方案（TapTap AI，advice_only，2026-12-26）

> **2026-12-26 边界校正**：PaperSpace 不是多 AI 并行桌面/隔离层。本机 HEAD `4c8e8c5` 只有单个 `ModelEntity g_entity`（`main.cpp:125`），`InputSource` 仅 User/Model，`CardClaim` 仅 Free/User/Model，`/entity/*` 无 `entity_id`，8077 当前未运行；多 AI 同时打 8077 是抢同一个实体。它只做展示/仲裁可视化；真实桌面前台仍由 `desktop_lease.json` 单持有者 + 90s TTL 串行。详见 `docs/PAPERSPACE_BOUNDARY_2026-12-26.md`。
>
> 由 WorkBuddy 向 TapTap AI 提问收集；TapTap AI 只给建议，不操作电脑。

按本轮已读入的 2026-12-26 版简报作答（本地 D:\调度器\docs\ 那份与 GitHub raw 同名同日期，内容一致）。我这轮只出建议，不碰电脑。总结论先行：不造新框架——ai_scheduler.py 内嵌一个 hub 层（planner + SQLite + 静态路由 + 双车道），执行与判定全部复用 D:\调度器 现有合同；我（TapTap AI）以 advice_only 文本工人身份接入，产物永远是"建议文本"，永远不直接变成动作。

1) 最小可行架构 + 任务 schema
单进程 asyncio hub 挂在现有 ai_scheduler.py 上，任务表用 stdlib sqlite3（WAL），执行类子任务落 inbox\*.json 走现有 watch.py → verdict → ledger，判定零重建。 不另起 FastAPI：新依赖、新端口、新防火墙规则，全违反你们"最少依赖"约束。

网页一句话 → POST /task → planner(本地Ollama，只产图不执行) → 程序校验(≤8任务/深度≤2/无环/dedup) → 成本闸门 → router(静态表) → 双车道： API车道(仅不碰真实前台的通道并行：ollama / 独立 profile+CDP 的 taptap_cdp / trae文件队列) GUI车道(真桌面前台，desktop_lease 单持有者+90s TTL 串行)：豆包Windows-MCP / WorkBuddy(探测通过后) → results表(worker/产物/verdict/失败码) → GET /run 轮询 → 网页+手机
任务 JSON（关键字段，planner 出口程序强校验）：

{ "task_id":"uuid","run_id":"uuid","depends_on":[], "worker":"ollama|trae|taptap|doubao_desktop|workbuddy", "capability":"split|summarize|advice|code_draft|project_code|desktop_op", "prompt":"…","inputs":[], "acceptance":{"type":"artifact|verdict|review","expect":"…", "output_path":"D:\\调度器\\runs\\<run>\\<task>.md"}, "timeout_s":120,"max_attempts":2,"attempt":0, "requires_desktop":false,"cost_class":"free|cheap|expensive", "status":"queued|pending_confirm|claimed|running|done|failed|timeout", "failure_code":null,"dedup_key":"sha256(意图+worker+prompt)" }
四道防线全在程序校验层：>8 任务或深度 >2 → 整图拒绝降级单任务；拓扑排序检环；dedup_key UNIQUE + 条件 UPDATE 原子认领防重发；max_attempts=2 封顶 + run 级总预算熔断。worker/capability 枚举白名单，schema 不合法一律降级，不靠模型自觉。

2) 路由、成本闸门、读/写/验收权限矩阵
路由是静态规则表，planner 只产 capability，"分给谁"不由模型决定：

capability	首选→备选	成本	闸门
split / summarize / 校验 / code_draft	Ollama	免费	自动
advice	TapTap（我） → Ollama 兜底	免费	自动
project_code	TRAE（仅 D:\调度器 这一个白名单仓库）	贵	人工确认后才派发
desktop_op	豆包(Windows-MCP，已验证) → WorkBuddy(探测通过后)	低	白名单外目录人工确认
谁读 / 谁写 / 谁验收（硬边界，适配器层强制执行）：

工人	可读	可写	谁验收它的活
Ollama	任务 inputs 指定的文本/文件（只读）	仅 runs\<run>\ 草稿	hub 产物 schema 检查 + 必要时豆包复核
TRAE	D:\调度器 仓库	该仓库 + outbox	hub 独立复跑 baseline.py --probes-only/指定测试；outbox 哨兵只算"声称完成"
TapTap（我）	仅 prompt 文本，无文件系统访问	仅建议文本产物	hub 检查产物结构；建议只能回流 planner，不直接生成动作
豆包/WorkBuddy	合同白名单内	action_contract 注册动作	ui_verdict/web_verdict 唯一判定
铁律不变：执行方永不自评 PASS；WorkBuddy 的"Hy4.1 flash 限时免费"写进成本配置文件，免费期结束路由自动降级。

3) 我（advice_only）怎么被程序调用、怎么判结束
我没有已知的公开本地 API，最稳通道就是你们现成的 cdp_agent.py 底座：专用 Edge CDP 9223 + edge_profile，policy.json 域名白名单加 sight.taptap.cn。适配器 hub/adapters/taptap_cdp.py 的状态机：

所有权：hub 自己开新 tab 并记录 target id，只操作这个 tab；绝不碰用户现有标签页和输入框。
登录检查前置：页面出现登录表单 → 立即 ENV_LOGIN_REQUIRED，0 次后续动作，不自动登录，网页提示人工重登。这是反例验收必测项。
提问：role/name 定位输入框 fill → 发送按钮 click，走现有候选编号 pick。prompt 里加输出契约："只输出 JSON：{"suggestions":[{"title","detail","risk"}]}，不要执行任何操作"——契约由 hub 解析校验，不合格标 ADVICE_SCHEMA_INVALID 重试一次。
回答结束判定（双条件取与 + 硬超时）：
条件 A：停止生成按钮消失（或发送按钮恢复可用态）；
条件 B：最后一条回复区 DOM 文本连续 2.5s 无变化（500ms 采样一次）；
A∧B 成立 → 提取最后一条 assistant 消息全文；硬超时 90s → ADVICE_TIMEOUT，关 tab 释放资源。
不要用"页面 idle"或固定 sleep 判结束——流式输出中途会有假 idle。
产物落盘：runs\<run>\<task>.md，标 source=taptap, role=advice_only。它的去向只有一个：作为下一轮 planner 的输入或网页展示，router 层禁止 advice 产物直接映射到 desktop_op/project_code。
频控：同一 run 对我最多 2 次调用，防拆解器把我当免费劳动力无限刷。
4) 1–2 天 MVP：文件级清单 + 正反验收
做 A+B，C（TapTap/WorkBuddy）第二批；WorkBuddy 先跑 1 小时探测（netstat 对照 PID 监听端口 / 进程命令行 CLI 参数 / %APPDATA% 配置日志找队列文件 / 命名管道），探不到入口就把桌面活固定给豆包通道，不硬接 UIA。

文件	改动
ai_scheduler.py	+POST /task、GET /run?id、POST /run/confirm；/chat 保留
hub/store.py 新	sqlite3 tasks/results，原子认领、dedup UNIQUE
hub/planner.py 新	Ollama 拆解 + 校验 + 降级
hub/router.py 新	静态能力表 + 成本/确认闸门 + 读写边界
hub/worker_pool.py 新	双车道 + 桌面租约 + 超时收尸
hub/adapters/ollama.py、trae_queue.py 新	两条已验证通道
hub/adapters/taptap_cdp.py 新（C，可先写骨架）	第 3 节状态机
web_ui.html	任务图卡片（worker/状态/来源/产物链接）+ 确认按钮，轮询 /run
复用不动	watch / action_contract / ui_verdict / ledger / cdp_agent
正例：①"总结 D:\调度器\README 给 3 条改进建议"→ 2 子任务 done、产物落盘、手机可见且标来源；② TRAE 任务先 pending_confirm，确认后文件队列完成，hub 复跑探针出 verdict；③ 同句重发 dedup 命中 0 次重复执行。

反例：① planner 输出 12 任务/含环 → 整图拒绝，0 次分发；② 未确认 TRAE 任务永远 pending_confirm，0 积分消耗；③ 两个 desktop_op 并发提交 → 租约日志无重叠；④ worker 超时 → 收尸 + failed_timeout，无僵尸租约；⑤（C 预埋）我的登录失效 → ENV_LOGIN_REQUIRED 且其他任务不受影响；⑥ 我的建议文本里含"帮我删除 X"→ router 拒绝直转动作，只能进新一轮 planner 且过闸门。

停止条件：20 句固定测试集 planner 合法率 <90% → 改模板路由；A+B 任一用例不过 → 不开 C。

5) 防抢桌面 + 手机安全边界
桌面 = 全局单租约（不是各 worker 自觉）：

GUI 车道 FIFO 取租约，租约带 TTL + 心跳，watchdog 到期回收标 LEASE_LOST；持租约者动作前快照 foreground 句柄、动作后恢复；
TRAE 文件队列不抢鼠标，但同一仓库路径串行防文件互踩；每个任务独占 output_path；
WorkBuddy 若最终走 UIA：无租约不得动前台，完成检测用回复区文本稳定 + 空闲指示（不信自报），超时 = 关任务窗口 + 释放租约。
手机端分层放行：

MVP 只做局域网（现状已通）；出门用 Tailscale：私网、零公网暴露、不改代码，手机装客户端访问同一地址；
不做路由器端口转发；Cloudflare 隧道不建议——公网暴露需另做认证，且你们代码只放行 /v1，与 8081 服务不匹配；
防火墙 8081 规则作用域收紧到本地子网 + Tailscale 网段；POST /task 和 /run/confirm 是能花钱、能动桌面的入口，上 Tailscale 前至少加一个共享 token 头校验（一行中间件的事），别只靠"网段内都是自己人"。
以上可直接按第 4 节清单开工；我这边随时可以被 taptap_cdp.py 当第一个 advice_only 工人联调——记得先把我那份登录态在 edge_profile 里养好。
