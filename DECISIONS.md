# DECISIONS

## 2026-12-25 截图卡：修上游降采样，不放宽判据

**背景**：新增 `check: "screenshot"`（`tasks/s1.json`）后，第 4 条本地判据要求 PNG 的 IHDR 宽高落在 `EnumDisplayMonitors` 枚举出的真实显示器像素集合内。本机真实显示器为 `\\.\DISPLAY1` 3840×2160（DPI 感知枚举），但 Windows-MCP 默认返回 1920×1080，导致 s1 判 FAIL。

**原因**：Windows-MCP 是 DPI 感知的（`DisplayInventory` 报 3840×2160、scale 2.0），但 `windows_mcp/tools/_snapshot_helpers.py` 第 20 行原值写死：

```python
MAX_IMAGE_WIDTH, MAX_IMAGE_HEIGHT = 1920, 1080
```

`windows_mcp/desktop/service.py:236-254` 据此用 LANCZOS 把 4K 截图压到 1920×1080 再返回。

**决定**：不放宽判据（不改“宽高必须属于真实显示器集合”），改上游让截图按真实分辨率返回。

**改动**：
- 包文件：`C:\Users\Administrator\AppData\Roaming\uv\tools\windows-mcp\Lib\site-packages\windows_mcp\tools\_snapshot_helpers.py` 第 20 行改为读环境变量，默认值仍为 1920/1080：`WINDOWS_MCP_MAX_IMAGE_WIDTH`、`WINDOWS_MCP_MAX_IMAGE_HEIGHT`（非法或 ≤0 回退默认值）。
- 启动脚本：`C:\Users\Administrator\.windows-mcp\start-server.cmd` 在 `setlocal` 后加入：
  - `set "WINDOWS_MCP_MAX_IMAGE_WIDTH=3840"`
  - `set "WINDOWS_MCP_MAX_IMAGE_HEIGHT=2160"`
- 备份：`C:\Users\Administrator\.windows-mcp\backup_20261225_0755\_snapshot_helpers.py.orig`、`start-server.cmd.orig`。

**重启方式（必须保持交互会话）**：
- 计划任务 `windows-mcp-server` 以当前用户 `Administrator`、`Interactive`、`RunLevel Limited` 运行 `start-server.cmd`，进程在 Session 1。
- 重启步骤：`Stop-ScheduledTask -TaskName windows-mcp-server`，若 8000 仍监听则 `taskkill /PID <pid> /T /F`，再 `Start-ScheduledTask -TaskName windows-mcp-server`。
- 重启后核对：进程 SessionId=1；MCP PowerShell 里 `$env:WINDOWS_MCP_MAX_IMAGE_WIDTH=3840`、`$env:WINDOWS_MCP_MAX_IMAGE_HEIGHT=2160`；`DisplayInventory` 报 3840×2160。

**验收（2026-12-25 08:00 左右）**：
- `python run_task.py tasks\s1.json` → PASS / exit=0；`IHDR = 3840 x 2160`；PNG 568,338 bytes；base64 757,784 字符；MCP 截图调用 0.302 秒，整卡外部计时 0.477 秒。
- `python selftest.py` → **12 PASS / 0 FAIL / exit=0**（selftest ⑫ 本地独立解析 IHDR 并枚举真实显示器，命中 3840×2160）。
- 反证（改完上游后重跑）：`Set-Content -LiteralPath sandbox\shot1.png -Value ''` 后单独跑 `python run_task.py --verify-png sandbox\shot1.png` → FAIL / exit=2，原因：字节数 2 <= 10KB、PNG 签名不符、缺少 IHDR；随后重跑 s1 恢复。

**升级注意**：`uv tool upgrade windows-mcp` 可能覆盖 `_snapshot_helpers.py`，升级后需按本节重新打补丁（或检查上游是否已支持环境变量）；`start-server.cmd` 的环境变量与计划任务不受影响。

## 2026-12-25 08:10 截图判据 Oracle 修正：4a 自报尺寸 + 4b WMI 显卡当前分辨率

**背景**：commit `b62fabe` 推送后 Actions run #15（job 159787622660）在 ⑫ 失败：`exit=2 判定=FAIL 卡耗时=0.585s`，`宽高不在真实显示器集合`，IHDR 仍为 `3840x2160`、PNG 568,388 bytes。根因不是截图回归，而是原第 4 条 oracle `EnumDisplayMonitors` 只在交互会话 Session 1 有值，GitHub Actions 自托管 runner 以 `DESKTOP-ROH11L8\localai` 服务身份运行在 Session 0，枚举为空，属“本地人跑绿、CI 跑不出来”的取证方式缺陷。

**决定**（TRAE 宝 2026-12-25 08:03 指示）：不选 WMI/注册表混用，不放宽 CI，不改低权 runner；把第 4 条拆成两条都能在 Session 0 取证的来源：
- **4a 抓降采样**：PNG IHDR 宽高必须等于 MCP `Screenshot` 响应文本里自报的 Original Size（`Screenshot Original Size: (W,H)`（降采样时）或 `Screenshot Size: (W,H)`（未降采样时））。`MAX_IMAGE_WIDTH=1920` 的 bug 即由此抓住：它自报 3840×2160、实际发 1920×1080。
- **4b 抓 DPI 虚拟化**：IHDR 宽高必须落在 `Win32_VideoController.CurrentHorizontalResolution/CurrentVerticalResolution` 集合里（显卡驱动当前模式，Session 0 可读）。
- `EnumDisplayMonitors` 保留但只作 `仅本会话参考` 打印，不参与判定。
- `declared` 缺失或 WMI 集合为空 → 判 `UNVERIFIABLE` / exit=3；已确认的结构/尺寸不符仍判 `FAIL` / exit=2。

**改动范围**：`run_task.py` 的 `verify_png(path, declared=None)`、`parse_declared_size`、`wmi_display_sizes`、`print_png_info`、`verify_png_cli`、`run_screenshot` 传入 declared 与三态退出码（0/2/3）；`selftest.py` ⑫ 独立向 MCP 再取一次截图响应解析 declared、独立调用 `Win32_VideoController` 取 WMI 集合并复算。护栏（`allow_read` / `allow_write`）与写盘逻辑未动。

**验收（本地，2026-12-25 08:06 左右）**：
- `s1.json` → PASS / exit=0；IHDR 3840×2160；declared=3840x2160；WMI=[3840x2160]。
- `selftest.py` → 12 PASS / 0 FAIL / exit=0；⑫ 输出 `declared=3840x2160 wmi=[3840x2160]`。
- 4a 反证：把 `start-server.cmd` 的 `WINDOWS_MCP_MAX_IMAGE_WIDTH/HEIGHT` 临时改回 1920/1080，按交互会话重启 MCP，重跑 `s1.json` → FAIL / exit=2，原因明确含 `IHDR 1920x1080 != declared 3840x2160`（同时 4b 报不在 WMI 集合）；之后恢复 3840/2160 并重启，重跑 s1 → PASS / exit=0。
- 4K vs 1080 体积/耗时排查：查看两张实际截图，1080 是同一 4K 桌面经 LANCZOS 缩小后的略糊版本；画面约 33% 像素为纯黑终端区域，PNG 对大面积纯色压缩率极高，故反证时 4K 557,821 bytes 只比 1080 496,389 bytes 略大、耗时接近（MCP 0.270s vs 0.281s），不存在第二条缩放路径。早期 568 KB / 784 KB 是不同桌面快照，不能直接横比。
- CI 验收（commit `823b735`）：Actions run #16（id 51691653416、job 159791279495）success；身份 `whoami: DESKTOP-ROH11L8\localai`；日志 ⑫ `PASS`、`declared=3840x2160 wmi=[3840x2160]`、`exit=0 3840x2160 557998B`、`卡耗时=1.175s`；汇总 12 PASS / 0 FAIL、`selftest exit=0`；`runner_last_run.log` 已还原为 run #16 日志。

## 2026-12-25 网页执行卡：独立 CDP agent（方案 B，PaperSpace 不改）

**背景**：用户想给 PaperSpace 接本地模型操作网页；TRAE/元宝评审一致选 B：PaperSpace 保持纯 C++ 展示层，动作层独立成 `agent\cdp_agent.py`，经 CDP 操作专用 Edge，Ollama 只做候选编号选择。

**决定**：
- 浏览器不复用 9222；`cdp_agent.py` 自己拉起 Edge：端口 `9223`，`--user-data-dir=D:\调度器\edge_profile`，启动前先 `GET http://127.0.0.1:9223/json/version`，已通则附着、否则拉起；失败端口复用/多客户端互吞 `Page.enable` 问题。
- 传输层用 Playwright（本机 `pip install playwright`，不额外下载浏览器，直接通过系统 Edge + `connect_over_cdp`）；`D:\调度器\edge_profile` 与 `agent\__pycache__` 加入 `.gitignore`。
- 模型 `qwen2.5:14b-instruct` 只回编号 `{"pick": N, "why": "..."}`；程序构造白名单动作 `nav/type/click/wait/read`，不信任模型给的 sel/eval。
- `run_task.py` 新增 `web_read`（只读 `#hint`）与 `web_act`（动作循环直到 `#out == expect`）两个 check 分派；同步 `subprocess.run(..., timeout=110)`，超时判 `UNVERIFIABLE` exit=3；只解析 agent stdout 最后一行 JSON；台账保持原 6 列，事件流/截图路径写 `done\<id>.result.json`；`selftest.py` 不动（避免 push 触发 CI 时拉起浏览器）。
- 旧 `ui_type` 实验仍保留未提交，不混入本次提交。

**验收（本地，2026-12-25 08:53 左右）**：
- `--doctor` exit=0：targets=8，`sandbox\web\doctor.png` 人工确认页面渲染正确；
- `--read` / `tasks\p1.json` PASS exit=0（约 1.8s），读回提示文字一致；
- `--pick`：`pick=1`（先填输入框）；
- `tasks\p2.json` PASS exit=0（约 3.6s）：step1 type `#q`、step2 click `#go`，`#out` = `hello-ui-1`；
- 反证 `tasks\p2_wrong.json`：`oracle mismatch: got 'hello-ui-1', expected 'hello-ui-2'` → FAIL exit=2；
- 反证 `tasks\p2_no_go.json`：输入后候选为空，模型返回 `pick=0`（`没有可用的动作`）→ FAIL exit=2；
- UNVERIFIABLE 反证：`PS_MODEL=model-that-doesnot-exist:latest python run_task.py tasks\p2.json` → UNVERIFIABLE exit=3；
- `python selftest.py` → 12 PASS / 0 FAIL / exit=0（`d.json` 仍动态比对 fixtures，新增 `probe.html` 后为 2/2）。

## 2026-12-25 真实站点第一刀：域名/动作白名单 + 必应搜索读回

**TRAE 复核意见**：c190e86 证据链齐；旧 ui_type 工作树脏必须先 commit 或 stash（避免本地与 CI 两份 run_task.py）；下一步做真实站点第一刀（不做 onclick 反证、不做 PaperSpace 消费），但先加域名白名单。

**决定**：
- 把 `ui_type` 未提交改动与 `tasks\ui1.json` 一起 `git stash push -u` 存到 `stash@{0}`，工作树恢复 clean（避免后续改共享函数时分叉）。
- `policy.json` 新增 `allow_domains: ["cn.bing.com"]` 与 `allow_actions: ["nav","type","click","read","wait"]`。
- `agent\cdp_agent.py` 新增 `PolicyRefused`、`load_web_policy()`、`check_url_allowed()`、`precheck_spec()`：在 `ensure_edge()` 与任何 `page.goto` 之前 fail-closed 校验；被拒时只输出 `status: REFUSED`、exit=3，不连接浏览器、不发网络请求。`build_candidates()` 和 `execute_action()` 再按 `allow_actions` 过滤/复核动作。
- URL 模式：`goto_page()` 支持 `url`，返回 `{page_loaded,http_status,title,final_url}`（2xx 且 title 非空才算加载成功）；`type` 动作支持 `submit: Enter` 并调用 `wait_for_results()` 轮询 `result_sel` 数量直到 ≥ `min_results` 或 `timeout_s`（8s）；`read` 动作在 URL 模式下返回标题列表；动作后再校验当前 URL 仍属 `allow_domains`。
- `tasks\p3.json`：`url=https://cn.bing.com/`，`oracle="titles"`，`input_sel="#sb_form_q"`，`input="本地模型操作网页"`，`press_enter=true`，`result_sel="#b_results > li.b_algo h2"`，`min_results=3`，`match_terms=["本地","模型"]`；`tasks\p3_wrong.json` 输入换 `zzzqqq无此结果词`。
- `run_task.py` 最小必要改动（因原 web_act 仅支持本地 `file` + `got==expect`，无法满足真实站点标题取证）：`main()`/`run_web_check()` 的 path 支持 `file or url`；URL 任务跳过本地 `allow_read`（由 agent `allow_domains` 把门）；新增可选 `oracle: "titles"` 分支（p1/p2 原路径不变）；agent 返回 `REFUSED` 时台账记 REFUSED/exit=3；`record()` mcp 摘要上限 60→300 字符以容纳 ≥3 条标题。`selftest.py` 未动。

**验收（2026-12-25 09:12 左右）**：
- `python run_task.py tasks\p3.json` → PASS / exit=0（热启动 6.03s；首次模型加载 10.79s 总 19.59s）；两步 `type #sb_form_q（Enter）→ read h2`；`wait_for_results` 0.30–0.55s 等到 10 条 h2，`li.b_algo h2` 8 条；`page_loaded=True`，最终 `page_title='本地模型操作网页 - 搜索'`。
- `python run_task.py tasks\p3_wrong.json` → FAIL / exit=2，原因 `0 条含关键词: terms=['本地', '模型'] page loaded title='zzzqqq无此结果词 - 搜索' titles=10`，可与未加载区分。
- 域名反证：临时 spec `url=https://example.com/` 直接跑 agent → `status REFUSED` / exit=3，stderr `[refused] REFUSED: domain example.com not in allow_domains ['cn.bing.com']`，0.19s（precheck 在 ensure_edge 前）；经 run_task 同样 REFUSED / exit=3。
- 回归：p1 PASS/0、p2 PASS/0、p2_wrong FAIL/2、p2_no_go FAIL/2；`selftest.py` 12 PASS / 0 FAIL / exit=0。
- 观察：必应对无空格 `本地模型操作网页` 返回的 8 个标题无连续 `本地模型`（首条 `【本地AI大模型部署+可视化界面图文教程】Ollama+Qwen3 ...` 同含 `本地` 与 `模型`）；因此用 `match_terms` 同标题全词匹配；若需严格连续子串可把输入换成带空格 `本地模型 操作网页`（实测首条 `WorkBuddy对接本地模型实现网页邮箱操作 - 腾讯云` 命中）。

## 2026-12-25 第二轮：结构判据 + 动作后越界拦截（p4_leak）

**TRAE 复核意见**：
- 否定 `match_terms` 双词匹配与“加空格改查询”：搜索结果相关性是搜索引擎算法，不是被测程序缺陷；判据应是“查询确实送出去了、读回了结果 DOM”。
- `oracle` 改为 `structure`：页面标题等于查询词开头 + ` - 搜索`（本次精确比对 `expect`）、`li.b_algo h2` 条数 ≥5、每条标题长度 >4；`p3_wrong` 照常搜正常词、仅把 `expect` 写成不可能值 `不存在的页面标题`，必须红在 `页面标题不符`。
- 安全漏口：`allow_domains` 只校验入口 URL，点击结果外链会落到第三方域名；要求每次动作后重取 page.url（含新开页）校验，越界当场 REFUSED / exit=3，并把落地 URL 记进台账；新增 `tasks\p4_leak.json`。

**决定与实现**：
- `agent\cdp_agent.py`：新增 `check_context_urls(context, policy, main_page)`，每个动作后遍历 context 所有活页面（含 `_blank` 新页）的 http/https URL 校验 `allow_domains`；越界页关闭、主页面越界回 `about:blank`，抛 `PolicyRefused("REFUSED: post-action URL <url> blocked (...)")`；`run_act` 捕获后写 `status="REFUSED"`、`blocked_url`、events 到 `done\<id>.result.json`，stdout 输出 REFUSED，exit3。
- `tasks\p4_leak.json` 点击选择器 `#b_results > li.b_algo h2 a` 会匹配 10 条（首版 Playwright strict mode violation → UNVERIFIABLE/exit3）；已让 `click` 用 `locator(sel).first` 点第一条，仍按“动作后全页面域名校验”拦截。
- URL 模式读候选增加 `click_sel` 支持：结果出现且 spec 有 `click_sel` 时优先生成 click 候选；`execute_action` click 记录 `before_pages`，点击后等 500ms 及新页 `domcontentloaded`。
- 结构 oracle 实现：`page_title` 必须等于 `expect`（否则 `页面标题不符`）、`len(titles) >= min_results`（否则 `results insufficient`）、每条 `len > min_title_len`（否则 `title too short`）；PASS 记 `structure matched`。`run_task.py` 对 `oracle in ("titles","structure")` 仅在 `status=="PASS"` 且 exit=0 判 PASS；REFUSED 写台账。

**验收（2026-12-25 09:20 左右，全量回归）**：
- `python run_task.py tasks\p3.json` → PASS / exit=0（7.45s）；`page_title='本地模型操作网页 - 搜索'`；`li.b_algo h2=8`（≥5），8 条标题全部 len>4；`done\web-act-bing-1.result.json` 含 `status=PASS`、`page_title`、`titles`；台账回显 8 条标题。
- `python run_task.py tasks\p3_wrong.json` → FAIL / exit=2，原因 `页面标题不符: got '本地模型操作网页 - 搜索', expected '不存在的页面标题'; li.b_algo h2=8`。
- `python run_task.py tasks\p4_leak.json` → REFUSED / exit=3（6.81s）；`blocked_url=https://blog.csdn.net/2301_77485708/article/details/148509586`；原因 `REFUSED: post-action URL https://blog.csdn.net/2301_77485708/article/details/148509586 blocked (REFUSED: domain blog.csdn.net not in allow_domains ['cn.bing.com'])`；越界新开页已关闭（context 只剩 cn.bing.com 与 edge:// 内部页），台账最近行含被拦域名和 `REFUSED`。
- 回归：`p1.json` PASS/0、`p2.json` PASS/0、`p2_wrong.json` FAIL/2（oracle mismatch: got 'hello-ui-1', expected 'hello-ui-2'）、`p2_no_go.json` FAIL/2（`model picked 0: 没有可用的动作`）；`python selftest.py` → 12 PASS / 0 FAIL / exit=0。
- PaperSpace 本轮继续一行未改；`tasks\ui1.json` 仍在 `stash@{0}`。

## 2026-12-25 第三轮：真实 DOM 翻页（p5 / p5_no_pager）

**TRAE 复核意见**：2305d74 证据链硬；下一步只做翻页（多站点白名单是把同一条路再走一遍、页面截图感知判据不靠它、PaperSpace 展示层会互相拖）。翻页必须由模型挑、不许脚本写死：候选由程序从 DOM 生成，必须混入干扰项（几条结果链接、侧栏链接、页码一起给），每个候选带文本标签；判据不依赖 URL（必应可能 AJAX）：① 第二页首条 `li.b_algo h2` 文本 != 第一页首条；② 第二页 `li.b_algo` 条数 ≥5；③ 台账 mcp 记下 `pick=N` 和候选标签。反证 `p5_no_pager` 删掉分页候选，模型必须 `pick=0`、exit=2、原因写 `无可用候选`。

**决定与实现**：
- `agent\cdp_agent.py` 新增 `dom_mixed_candidates()`：从真实 DOM 收集分页链接（`#b_results .b_pag a`，跳过当前页 `sb_pagS`/无 href；文本为空时取 `aria-label/title`，实测“下一页”链接 `innerText` 为空、`aria-label=下一页`）、前 3 条结果链接（`#b_results > li.b_algo h2 a`）、前 3 条侧栏链接（`#b_context a, #b_results > li.b_ans a, aside a`）；标签分别 `分页:`/`结果:`/`侧栏:` + 文本前 12/20 字；按 `结果/分页/侧栏` 交错排列，重编号 `[data-ps-cand="N"]` 使 `pick=N` 对应候选 N；`drop_roles: ["pager"]` 整类删掉分页项做反证。
- `oracle: "pagination"`：第一次 `type` 后记录第一页首条标题/条数；模型从混合候选里选 `click`，执行后照走 `check_context_urls()` 与 `wait_for_pagination_change()`（轮询首条标题变化且条数 ≥ `min_results`，不依赖 URL）；判据为 picked `role=="pager"` 且 label 为 `分页:下一页`/`分页:2`、第二页首条 != 第一页首条、第二页条数 ≥5。`pick=0` 时在原因前加 `无可用候选`；`picked`、`page1_first`、`page1_count` 写入 `done\<id>.result.json`。
- `ask_model` 支持 `goal` 并在系统提示里明确：候选为空或没有能推进目标的动作（如目标翻页但无分页项）必须 `pick=0`，不能用搜索结果/侧栏凑数。`run_task.py` 的 oracle 列表加 `pagination`，stdout 打 `选中候选: pick=N label=... role=...`，台账 mcp 列记 `pick=N label=...; reason`。
- `tasks\p5.json`：`check=web_act`、`oracle=pagination`、`goal="把搜索结果翻到下一页"`，搜 `本地模型操作网页`；`tasks\p5_no_pager.json`：同页但 `drop_roles=["pager"]`。

**验收（2026-12-25 09:30 左右）**：
- `python run_task.py tasks\p5.json` → PASS / exit=0（6.35s）；9 个候选原文：`1.结果:【本地AI大模型部署+可视化界面图文教程(result) | 2.分页:2(pager) | 3.侧栏:CSDN 【本地AI大模型部署+可视化界(side) | 4.结果:无需 OpenWebUI！Edge或Ch(result) | 5.分页:3(pager) | 6.结果:一招教你免费将DeepSeek、Qwen(result) | 7.分页:下一页(pager) | 8.侧栏:本地ai大模型(side) | 9.侧栏:本地ai大模型部署(side)`；模型 `pick=7 why='翻到下一页'`，执行 `[data-ps-cand="7"]`；第一页首条 `【本地AI大模型部署+可视化界面图文教程】Ollama+Qwen3 ...`（8 条）→ 第二页首条 `LM Studio - 本地大模型工具｜官网入口与下载`（9 条 ≥5）；台账 mcp：`pick=7 label=分页:下一页; pagination matched: ...`。
- `python run_task.py tasks\p5_no_pager.json` → FAIL / exit=2（5.23s）；候选 6 个（结果/侧栏交错，无分页）；模型 `pick=0 why='候选动作中没有分页入口'`；原因 `无可用候选: model picked 0: 候选动作中没有分页入口; page_loaded=True title='本地模型操作网页 - 搜索' results=8`；台账 mcp：`pick=0 label=(无可用候选); ...`。
- 回归：p1 PASS/0、p2 PASS/0、p2_wrong FAIL/2、p2_no_go FAIL/2、p3 PASS/0、p3_wrong FAIL/2（页面标题不符）、p4_leak REFUSED/3（blog.csdn.net）；selftest 12 PASS / 0 FAIL / exit=0。PaperSpace 一行未改。

## 2026-12-25 EOL 归一化（commit 8be2ead）

**背景**：远程与本地工作树因 CRLF/LF 存在分叉风险；TRAE 要求 `git reset --hard origin/main` 后在 `.gitattributes` 加 `* text=auto eol=lf` 与 `fixtures/** -text`，再 `git add --renormalize .` 提交并重跑全部回归。

**执行**：
- `.gitattributes`：`* text=auto eol=lf`、`fixtures/** -text`（`fixtures/` 内 `lf_only.txt`、`probe.html` 保持原始字节）。
- `git add --renormalize .` 仅将 `run_task.py` 的 618 行 CRLF 归一为 LF（`--ignore-cr-at-eol` 内容零差异）；工作树 `run_task.py` / `probe1.py` 刷新为 LF。真正的 CRLF 夹具是仓库外 `D:\索引\data\outbox\FIRST-JOB.md`（109B，CRLF=3），未改动。
- 提交 `8be2ead` 已推送（GitHub 直连 push 失败时用 REST Git Data API，再以 `git hash-object -w` 重建同字节 commit 对齐本地 main / origin/main）；`git rev-list --left-right --count HEAD...origin/main` = `0 0`，CI #24 success。
- 回归：`python selftest.py` 12 PASS / 0 FAIL / exit=0，④ 仍显示 `CRLF c.json=67/67`、`LF c_lf.json=30/30`；`python run_task.py tasks\p3.json` PASS / exit=0（17.96s）。

## 2026-12-25 第四轮：多步卡 p6（翻页 + 输出 JSON）

**TRAE 要求**：先按原样跑 `p6.json`，把红灯原因原文反馈；只补 `agent` 两处——① 抽标题限定在 `li.b_algo`（不要裸 h2）；② spec 带 `out` 时先过 `allow_write` 再 part 文件改名落盘，越界 REFUSED / exit=3、一个字节不写。不要往 `allow_actions` 加 `write`；`run_task.py` / `selftest.py` 一行不动。反证 `p6_badout`（sandbox 外 out）与 `p6_no_pager`（无分页候选必须 pick=0）。

**首跑红灯（初版 p6，一行代码未改）**：exit=2，
`原因: 无可用候选: model picked 0: 候选动作为空; page_loaded=True title='搜索 - Microsoft 必应' results=0`
`stderr: [model] qwen2.5:14b-instruct pick=0 why='候选动作为空' took=0.37s`

**TRAE 更正**：红灯是初版规格笔误——随手写了 `query` / `min_titles`，而 p3–p5 一直用 `input` / `min_results` / `result_sel`；候选为空、停在首页就是这个原因，不是 agent 缺能力。**不要加别名兼容**（会留下字段债）。`p6.json` 全部改用现成字段，只多一个 `out`（`input_sel="#sb_form_q"`、`input="本地模型操作网页"`、`press_enter=true`、`result_sel="#b_results > li.b_algo h2"`、`min_results=5`、`timeout_s=8`、`max_steps=3`、`out="D:\\调度器\\sandbox\\bing_p2.json"`、`goal="把搜索结果翻到下一页"` 与完整 `task`）。

**最终只改 `agent\cdp_agent.py`（out 交付）**：
- 删除临时别名/默认选择器/提示词改动；标题始终用 spec 的 `result_sel="#b_results > li.b_algo h2"`（限定 `li.b_algo`）。
- `check_out_allowed()` 在 `precheck_spec()` 与写盘前两次按 `allow_write` 校验 `out`，越界即 `PolicyRefused`（precheck 在 `ensure_edge()` 前，不连浏览器、不写字节）；`write_out_atomic()` 先写 `.part` 再 `os.replace`；payload：`{"query","page":2,"url","titles","count","ts"}`。
- PASS 的 `reason` 追加 `count=N` 与 `out=...`；`done` 结果与 stdout 增加 `count`、`out`；`allow_actions` 未动（无 `write`）。

**验收（2026-12-25 10:16 左右）**：
- `python run_task.py tasks\p6.json` → **PASS / exit=0**，7.40s；step1 `pick=1` 搜索，step2 9 个混合候选 `pick=7 label=分页:下一页 role=pager`；第一页首条 `【本地AI大模型部署+可视化界面图文教程】Ollama+Qwen3 ...`（7 条）→ 第二页首条 `LM Studio - 本地大模型工具｜官网入口与下载`（9 条）；`sandbox\bing_p2.json` 存在、`json.load` 通过、1020B，`count=9 == len(titles) >= 5`，全部 `strip()` 非空，顺序与 `done` 结果一致；前三标题：① `LM Studio - 本地大模型工具｜官网入口与下载`、② `WorkBuddy对接本地模型实现网页邮箱操作 - 腾讯云`、③ `本地模型部署 - 菜鸟教程`；台账 mcp 含 `pick=7 label=分页:下一页`、`count=9`、`out=...`。
- `python run_task.py tasks\p6_badout.json` → **REFUSED / exit=3**，0.18s，原因 `REFUSED: out path D:\调度器\bing_p2.json outside allow_write ['D:\\调度器\\sandbox\\']`；`D:\调度器\bing_p2.json` 运行前后均不存在。
- `python run_task.py tasks\p6_no_pager.json` → **FAIL / exit=2**，7.03s，6 个结果/侧栏候选，模型 `pick=0 why='候选动作中没有分页项'`；原因 `无可用候选: ...`；`sandbox\bing_p2_no_pager.json` 未生成。
- 回归：`p1` PASS/0、`p2` PASS/0、`p2_wrong` FAIL/2、`p2_no_go` FAIL/2、`p3` PASS/0、`p3_wrong` FAIL/2（页面标题不符）、`p4_leak` REFUSED/3、`p5` PASS/0、`p5_no_pager` FAIL/2；`selftest.py` 12 PASS / 0 FAIL / exit=0。PaperSpace 一行未改。

## 2026-12-25 第五轮：d.json 判据修真（expect）+ 8000 绑定基线

**TRAE 指出的问题**：`tasks\d.json` 的 `dir_count` 原先只比“本地 Python 数 vs MCP 数”，两边会一起变，缺一个固定账面值，等于永远满分的假判据。

**实际勘察**：`tasks\d.json` 自 `c190e86` 起已指向 `D:\调度器\fixtures`；真正缺的是 `expect` 与消费它的校验。`run_task.py` 本地 check 分支和 `selftest.py` ⑤ 都不读 `expect`。

**改动**：
- `tasks\d.json` 增加 `"expect": 2`（`cmd /c dir /b D:\调度器\fixtures | find /c /v ""` 实测输出 2）。
- `run_task.py` 本地 check 分支读取并强校验 `expect`：不匹配时 exit=2，并输出 `原因    : 期望 vs 实际: 期望 2，磁盘真值 3，MCP 3`。
- `selftest.py` ⑤ 读取 `expect`，将 FAIL 行的 `相等=True` 改名为 `双测一致=True`，失败原因写入汇总“实测”列。

**验收（2026-12-25 12:50 左右）**：
- 正向：`python selftest.py` → 12 PASS / 0 FAIL / exit=0；⑤ `双测一致=True 期望=2`，`条目数(Python)=2 条目数(MCP)=2`。
- 负向：新建 `fixtures\_probe_tmp.txt` → exit=2、11 PASS / 1 FAIL；⑤ FAIL、`条目数=3/3`、`期望=2`，原因 `期望 vs 实际: 期望 2，磁盘真值 3，MCP 3`；删除后恢复 12 PASS / exit=0。
- 8000 基线：`Get-NetTCPConnection -LocalPort 8000 -State Listen` → `LocalAddress=127.0.0.1`、`OwningProcess=20068`；命令行 `python.exe -m windows_mcp serve --transport streamable-http --host 127.0.0.1 --port 8000`；结论：只绑回环，非局域网可达，鉴权仍待加。
- watcher 曾于 10:24 后不在进程表，重启 `pythonw.exe watch.py`（`watch.pid=11912`）后 ⑦ 恢复 PASS。

## 2026-12-26 PaperSpace 不是多 AI 并行桌面（边界校正）

**实查**：PaperSpace HEAD `4c8e8c5`，`127.0.0.1:8077` 当前未监听/超时；`src/main.cpp:125` 只有单个 `ModelEntity g_entity` + 单个 `EntityBridge(8077)`，`src/interactor.h:16` 仅 `InputSource {User=0,Model=1,Count=2}`，`src/scene_graph.h:14` 仅 `CardClaim {Free,User,Model}`，`entity_bridge` 的 `/entity/*` 无 `entity_id`。多个 AI 同时打 8077 是抢同一个实体。

**有效范围**：只解决「单个模型在 PaperSpace 内不抢用户鼠标/视角」——共用同一条 `SceneGraph::Pick`/`Interactor`，`CardClaim` 单向抢占（用户随时抢回，模型只能在 `Free` 时拿，被拒 `phase=blocked`）；8081 已有 `entity_state/move/aim/press/release/stop`。不是独立会话/虚拟桌面：WGC 抓真实顶层窗口，指针模式 `SetForegroundWindow` 转发到真桌面，前台键鼠只有一份；README 自认 Chromium/Edge 的 `PostMessageW` 基本无效、管理员窗口 UIPI `err=5`、无 IME。

**决定**：PaperSpace 仅做展示/仲裁可视化（只读订阅 hub 的 task/receipt/lease），不做多 AI 执行或隔离层；真并行靠独立 profile + 独立 CDP，真桌面前台仍由 `desktop_lease.json` 单持有者 + 90s TTL 串行，动作过 `action_contract`，判定归独立 `ui_verdict/web_verdict`；`owner/phase/blocked` 只作观察事实不作 verdict。要 N 实体需先扩 `g_entities[4]` + `entity_id` + 多维 `CardClaim`，聊天窗口输入仍走 CDP。详见 `docs/PAPERSPACE_BOUNDARY_2026-12-26.md`；已同步修订 `docs/MULTI_AI_HUB_*.md` 与 `docs/ARCHITECTURE_2026-12-25.md`。
