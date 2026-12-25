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