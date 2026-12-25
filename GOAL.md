# GOAL

## 1. 大目标

机器收到一个 json 任务，就自己看（感知）、自己做（执行）、自己验（验收），并把证据写进台账；人只核对台账里的两行（一条 PASS、一条 FAIL）。判据只有一条：**换一件同类的活，不改代码**。

## 2. 分层与归属

| 层 | 归属 | 说明 |
| --- | --- | --- |
| 入口 / 调度 | `D:\调度器` | 收 `inbox\*.json`，调 `run_task.py`，按退出码把任务文件移入 `done\` / `failed\`，写 `ledger.csv`、`watch.log` |
| 感知 | `D:\索引`（优先）→ Windows-MCP（其次）→ `D:\电脑操控`（再次） | 一级：`app\ui_tools.py`、`tools\uia_explorer.py` 的控件树/窗口枚举（只读，注明「不写 index.db」）；二级：Windows-MCP 的 `Screenshot` / `Snapshot`；三级：`D:\电脑操控\vcap.py`、`mc_eyes.py` 的 DXGI 抓帧 |
| 执行 | Windows-MCP（高层）→ `D:\电脑操控\winin.py`（底层回落） | 高层走 20 个 MCP 工具；底层走 SendInput 直接注入 |
| 记忆 | 三级：`index.db` 文件级 / `mem0-local` 对话级 / `DECISIONS.md` 决策级 | 文件级 `D:\索引\index.db`（约 1.3 GB）；对话级 `D:\mem0-local`（mem0 + qdrant，collection `aicore_memory`）；决策级尚未建文件 |
| 验收 | `D:\索引\tools\dispatcher.py` + `regress_pick.py` + `eval` 目录 | 纪律：**验收挂在调度之下，不挂在执行之下**。执行方不能给自己发合格证；`eval` 目录尚未建（`D:\索引`、`D:\` 下均无 eval/验收 目录，实测） |

## 3. 现状：已通过的四段

1. **链路自检** — `D:\调度器\probe1.py`（SHA256 `A88F7F85…FEC414`）
   - 判据 1「数字对齐」：本地 Python 复算行数 == MCP PowerShell 报的行数（4 行）。
   - 判据 2「反例真报错」：文件不存在时 MCP 的 Response 必须出现 ERROR，否则判「假执行」。
   - 输出：标准输出 + `probe1_last_run.txt`。
2. **单任务判定** — `D:\调度器\run_task.py`（SHA256 `1C54D4EB…C8A19E`）+ `tasks\a.json` / `tasks\b.json`
   - a（真实文件 `D:\索引\data\outbox\FIRST-JOB.md`，磁盘真值 3 行）→ 判定 PASS，退出码 0。
   - b（`D:\调度器\_不存在.txt`）→ MCP 回 `ERROR: 找不到路径…`，判定 FAIL，退出码 2。
   - 同一脚本、两次运行之间脚本 SHA256 未变；输出追加 `ledger.csv`。
3. **常驻调度** — `D:\调度器\watch.py`（SHA256 `B117995C…230BE3`）
   - 轮询 `inbox\*.json`（mtime < 1 s 视为还在写，跳过本轮），`subprocess` 调 `run_task.py`，返回 0 → `done\`，非 0 → `failed\`。
   - 过程逐行写 `watch.log`；常驻进程 pid 22440（记录在 `watch.pid`），支持 `--once` 单轮。
4. **台账** — `D:\调度器\ledger.csv`
   - 表头 `ts,task,file,truth,mcp,verdict`，现有 4 行 = 2 轮 × 2 任务，PASS / FAIL 各 2 条。
   - 台账是唯一验收证据来源；口头 PASS 不算。

**工程约束（实测，勿改）**：MCP 外层 `Status Code` 恒为 0，唯一可信判定源是 Response 字段；`run_task.py` 的 `resp_of()` 已按此解析。

## 4. 缺口

1. **感知层部分接入（2026-12-25）**：`run_task.py` 新增 `check: "screenshot"`，经 MCP `Screenshot` 取回真实 3840×2160 PNG 落盘（先过 `allow_write` 护栏），并由本地 `verify_png()` 独立复算：>10KB、PNG 签名、IHDR>0、4a IHDR==MCP 自报 Original Size、4b IHDR∈WMI `Win32_VideoController` 当前分辨率集合（可在 Session 0 取证）；`declared` 缺失或 WMI 空判 UNVERIFIABLE；`selftest` ⑫ 验收 12 绿，写/读/截图越界与 4a 降采样反证齐全。尚未完成：先用 `D:\索引` 控件树或 MCP `Snapshot` 做「对象是否存在」的前置确认，再接窗口/控件级感知。
2. **记忆层未接入**：`index.db` / `mem0-local` / `DECISIONS.md` 三级都还没被调度器读写；每件活都是零记忆冷启动，同类活无法复用上次结论。
3. **权限分级（部分落地，2026-12-25）**：`projects.json` 已标 read/write/danger；调度器新增 `policy.json` 的 `allow_write` / `allow_read` 路径白名单，`write_file` 与 `line_count`/`char_count`/`dir_count` 都在任何 MCP 调用前拦截越界路径（REFUSED exit=3、`MCP 调用: 0`），由 selftest ⑨/⑩/⑪ 验收并做放宽白名单反证。尚未完成：按 `projects.json` 的 danger 级别做项目级调用准入（Windows-MCP 仍可被直接调用）。

## 5. 已知缺陷

1. **端口 8765 多占**（实测）：`D:\video-finder`（`config.json` 的 `server.host=0.0.0.0`、`port=8765`，当前实际占用者 pid 16876）与 `D:\电脑操控\mc_eyes.py`（默认 `--port 8765`）撞车；`D:\点状图` 的 viewer 默认也是 8765（`run_pipeline.py`、`run.py`）。同一批还有 `D:\点状图\run_spacetime.py` 默认 8766，撞 `D:\索引` 的 HTTP 8766。
2. **`run_task.py` 支持面已扩展（2026-12-25）**：现有 `line_count` / `char_count` / `dir_count` / `write_file` / `screenshot` 五类检查与 `allow_read` / `allow_write` 路径护栏，181 张真实 md 卡零改代码跑通（总耗时 114.85 秒、单卡 0.635 秒、全 PASS）。仍未做：MCP 会话复用（每张卡仍重新握手）、按 `projects.json` 的 danger 级别做项目级准入。

## 6. 下一步判据

1. **第二类任务零代码改动**：同一份 `run_task.py` 不改代码，能跑通第二类检查（读文件内容复算字符数，或列目录比对条目数）；只允许任务 json 增字段（如 `type`），不允许改脚本。
2. **验收必须能产 FAIL**：新检查类型必须配一个必然失败的反例（不存在路径 / 空目录），在 `ledger.csv` 留下 FAIL 行；只产 PASS 的验收视为未完成。
3. 上述两条同时成立，才允许把「换一件同类的活不改代码」这句话从目标降级为事实。
