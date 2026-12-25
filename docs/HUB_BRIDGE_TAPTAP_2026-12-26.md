# 网页接入多云端 AI — TapTap AI 评审（2026-12-26）

> 来源：TapTap AI 网页会话，基于 GitHub commit a2e3a0d 的源码评审包；以下为回答原文。

已读完评审包：README 全文（含 §5 六问与 §3 实测通道表）、ai_scheduler.py 头部（imports/云配置/模型模式）、queue.py 协议与解析、dispatch.py 判定与预算、web_ui.html 的 send()/pollJob()/makeRow()/mode/mobile 全部 JS。后端 232K 字符的深层路由区按 README 的行号地图定位（读取器强制顺序读，无法跳读，下面凡引深层行号均标注"README 地图"）。我只给建议，不改文件、不碰电脑；按 README §6，这份文本可由主 Agent 落盘为 HUB_BRIDGE_TAPTAP_2026-12-26.md。

总结论（可行性排序）：DeepSeek（配置+_cloud_generate 已存在，纯 HTTP、零桌面、零登录阻塞）→ TRAE（queue.py 协议完整，后端可 add，但 operable=false 需人工触发）→ WorkBuddy（CLI 差一次 /login，登录后 -p headless 可用）→ TapTap（专用 CDP profile 未登录，最脆，放最后）。默认本地免费路径一行不动，所有新能力走"新增分支/新增端点/新增模块"，不碰合同与判定。

① 四条最短可用路径 + 先后顺序

DeepSeek（第 1，半天）

复用 _cloud_generate（README 地图 :600）做"云端直答"，_cloud_agent（:918）只在需要工具时走，_chat_once（:4847）是本地单轮入口、不要改它。
在 Scheduler.chat（:4440–4700）的 fast/pro 分流（:4509–4532 / :4534–4546，注释"不打云端省钱"）之前插一个显式分支：请求带 experts 且 not _local_only()（:109–115，已读）→ 按专家扇出；不带 experts → 原 fast/pro 逻辑原样。这样"本地免费默认"零回归。
会诊 = asyncio.gather 对每个云端专家各调一次 _cloud_generate，各自一条气泡。预算复用 dispatch.py 的 cost_log.jsonl + 每日 2 元闸（已读 record_cost/spent_today）。
验证：cloud.json 的 key 有效；无 key/超时 → 回退本地并标注，不阻塞。

TRAE（第 2，半天）

后端能直接调 queue.py add：照 dispatch.py 的 queue_list/queue_done 子进程封装（已读，subprocess.run([sys.executable, QUEUE_PY, ...])）加一个 queue_add。add 只写 cards/summary 两字段（已读 ADD_FIELDS=INBOX_FIELDS[6:8]），id 须匹配 ID_RE。
operable=false（已读文件头）= 没人在 TRAE 窗口发一句就不 claim。MVP 不要用 Windows-MCP 自动发触发句（抢桌面、脆）；网页明确显示"已投递·待人工触发"。
回收：轮询 outbox/<id>.md（复用 dispatch.read_result，已读），文件出现且含 REQUIRED_RESULT（id/status/started_at/finished_at/owner/changed/verify/open）→ 调 dispatch.py check <id> --apply 做 DeepSeek 判定（证据只认验收段，已读）。
验证：queue.py list 看到 pending；人工触发后 outbox 落盘；check 出 verdict。

WorkBuddy（第 3，登录闸通过后）

实测 -p 返回 Authentication required（README §3）。最短路径：让用户在 WorkBuddy 里执行一次 /login，然后 headless：
"<安装>\resources\app.asar.unpacked\cli\dist\codebuddy-lite-wb.mjs" 用内置 "<安装>\binaries\node\versions\22.23.4-6\node.exe" 跑，参数 -p "<prompt>" --output-format json（可选 --json-schema 约束输出、--session-id 续会话）。
能否复用 GUI 登录态：未知，必须实测——CLI 与 GUI 可能不共享 token。先跑一次 -p 看是否仍要登录；仍要 → 退路是 Windows-MCP 操作已登录 GUI（持桌面租约）。--serve/--acp 是内部代理（README 实测 18488 等端口非任务收件箱），不要当公开 HTTP API 用。
验证：-p 返回合法 JSON 而非 Authentication required；失败 → 标 WB_AUTH_REQUIRED，转 GUI 或缓接。

TapTap（第 4，最脆）

专用 Edge CDP 9223 目前只有 Bing 标签、未必登录（README §3）。三选一：
(a) 推荐：先人工在 9223 专用 profile 登录一次 sight.taptap.cn（cookie 落 edge_profile），再复用 agent/cdp_agent.py 的 Playwright 底座做 fill/click/抽取；
(b) 逆向网页内部 JSON 接口：无文档、易碎、有 ToS 风险，不做；
(c) MVP 退路：网页只把问题复制过去人工问，第一版不自动。
结束判定：停止生成按钮消失 ∧ 回复区 DOM 文本连续 2.5s 无变化，硬超时 90s；登录表单出现 → ENV_LOGIN_REQUIRED，0 次后续动作。
定位死守：我只产建议文本，capability=advice，产物只能回流 planner，绝不直接映射成桌面动作。
② 具体改哪些函数/接口/数据结构（文件·函数·行）
文件	位置	改动
ai_scheduler.py	/chat 处理 :5192（README 地图）	请求体加可选 experts:[...]；解析后传入 chat
同上	Scheduler.chat :4509 前（README 地图）	新增 experts 分支，_local_only() 闸门；默认路径不动
同上	复用 _cloud_generate :600	云端直答/会诊扇出（签名以源码为准，复用前核对）
同上	路由分发 ~:4961–5206 / run_web :5322	新增 POST /task、GET /run?id、POST /run/confirm；/job :5206 保留给 chat
同上	请求入口（单点）	加 token 鉴权（见④）。已读 imports 无任何 web 框架（无 aiohttp/fastapi/flask/http.server），是 asyncio+socket 手写服务→ 在唯一解析请求行/头的入口加校验
同上	scheduler.db（已读 DB_PATH）	新表 runs(run_id,kind,status,created)、expert_replies(run_id,expert,status,text,failure_code,ts)；stdlib sqlite3，零新依赖
web_ui.html	makeRow()（已读，avatar 硬编码 'AI'）	改为接收 expert 名渲染头像/标签
同上	send()（已读，POST {prompt,session,async}）	加专家选择器，body 带 experts；按专家渲染多气泡 + 进行中/完成/失败 chip
同上	新增任务面板	轮询 /run，TRAE 显示"待人工触发"，桌面任务显示确认按钮
同上	/m 移动样式（已读 ≤640px）	隐藏确认按钮，高风险确认仅桌面端
新增 hub/ 模块	planner/router/lease/adapters	被 ai_scheduler.py import，不改 watch/run_task/合同/verdict
桥接	复用 queue.py/dispatch.py	子进程/import 复用（照 dispatch 已读封装），不另写队列格式

数据结构：任务 JSON 沿用上一轮 schema（task_id/run_id/worker/capability/acceptance/timeout_s/max_attempts/requires_desktop/cost_class/status/failure_code/dedup_key），落 runs+expert_replies，执行类仍落 inbox\*.json 走现有 verdict。

③ 桌面唯一租约 + 防抢
双车道：API 车道（DeepSeek/Ollama/TapTap CDP）asyncio 并行（Ollama 显存并发设 1）；GUI 车道（TRAE 触发/WorkBuddy GUI/Windows-MCP）全局单租约串行。
租约：scheduler_data/desktop.lease 文件锁，照 queue.py 已读的 O_CREAT|O_EXCL 原子创建；TTL+心跳，watchdog 到期回收标 LEASE_LOST（复用 RECLAIM_SECONDS=30min 思路）。
护栏：持租约者动作前快照 foreground 句柄、动作后恢复；绝不把任务粘贴进用户当前聊天窗口——GUI adapter 只操作自己创建/核验过的窗口（ typing 前校验窗口句柄+标题所有权）。
文件防踩：每任务独占 output_path；TRAE 同一仓库路径串行。
④ 8081 鉴权 + 局域网/手机边界
现状（README §2/§3）：8081 无鉴权，仅防火墙规则 Scheduler-8081。手写服务 → 在唯一请求入口加 Authorization: Bearer <token> 校验，token 存 scheduler_data（比照 Windows-MCP 的 .secrets，不入库）；前端 localStorage 存 token、fetch 带头。
分层：局域网放行；手机只读 /status、/run、/history；/task(desktop_op)、/run/confirm、TRAE 派发必须 token + 桌面端（校验来源/桌面会话标志），手机不渲染确认按钮。
出门用 Tailscale 私网，不做路由器端口转发；防火墙作用域收紧到本地子网+Tailscale 网段。
成本闸落代码：DeepSeek 复用 dispatch.py 每日预算+cost_log（已读）；TRAE 永远人工确认（/run/confirm）；WorkBuddy 每日调用上限。
⑤ 1–2 天 MVP 顺序 + 验收 + 回退
步	内容	验收	回退
1 上午	DeepSeek 直答+会诊（experts 分支）+ makeRow 专家标签 + token 鉴权	默认 chat 仍本地免费；选 DeepSeek 出云端答案带标签；会诊多气泡；无 token 401	云 key 失败→回退本地+提示
1 下午	/task→queue.py add（TRAE）+/run 轮询+"待人工触发"+outbox 回收+dispatch check --apply	add 出 pending；人工触发后 outbox 落盘；check 出 verdict；网页回显	无 outbox→标 stale，不杀 GUI
2 上午	WorkBuddy /login 后 -p headless adapter + 桌面租约	-p 出 JSON；租约日志无重叠	仍要登录→转 GUI 或缓接
2 下午	TapTap CDP（profile 登录后）或人工退路	登录→抽到建议文本；失效→ENV_LOGIN_REQUIRED	未登录→人工复制

每步前后跑全量 baseline.py --probes-only，任一组红→立即停。

⑥ 保护基线 120/120 · 15/0 · 12/0 · 6/0
只增不改默认路径：无 experts 的 /chat 走原 fast/pro（:4509–4546 不动）；新端点独立；Scheduler.chat 核心不改。
新代码进 hub/ 新模块，import 接入；不碰 task_card.py / action_contract.py / ui_verdict.py / web_verdict.py / watch.py / run_task.py。
桥接复用不重写：queue.py 协议（字段/状态/原子写/锁）与 dispatch.py 判定（证据只认验收段、RED_FLAGS）原样，子进程/import 调用——重写必漂移。
新探针只增不改：为 hub 加新探针组（experts 路由/租约/鉴权/TRAE 回收），既有 120+15+12+6 探针不动。
每步前后全量基线，红即停；新路径挂 feature flag，可一键禁用回旧行为。
判定唯一入口仍是 ui_verdict/web_verdict；TRAE 的 outbox 哨兵只算"声称完成"，PASS 由 dispatch check/探针独立复跑——执行方永不自评。

明确不能做/退路：WorkBuddy 无公开 HTTP 收件箱（内部端口是代理），退路=/login+-p 或 Windows-MCP GUI；TRAE 无 HTTP API 且 operable=false，退路=人工触发+文件回收；TapTap 无公开 API、CDP 未登录，退路=人工复制；DeepSeek 无 key 则全程本地。以上都不阻塞 MVP 第 1 步。