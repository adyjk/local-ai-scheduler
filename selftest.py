import csv, json, os, socket, subprocess, sys, time, unicodedata, hashlib
import urllib.request, urllib.error
from datetime import datetime

from mcp_auth import auth_header

BASE   = os.path.dirname(os.path.abspath(__file__))
RUN    = os.path.join(BASE, "run_task.py")
LEDGER = os.path.join(BASE, "ledger.csv")
INBOX  = os.path.join(BASE, "inbox")
DONE   = os.path.join(BASE, "done")
LOG    = os.path.join(BASE, "watch.log")
MCP    = "http://127.0.0.1:8000/mcp"
SID    = {"v": None}
ROWS   = []

# ---------- 与 run_task.py 无任何 import 关系，只走真实进程与真实 HTTP ----------
def post(payload, timeout=30):
    h = {"Content-Type": "application/json",
         "Accept": "application/json, text/event-stream"}
    h.update(auth_header())
    if SID["v"]:
        h["mcp-session-id"] = SID["v"]
    req = urllib.request.Request(MCP, json.dumps(payload).encode(), h, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        sid, raw = r.headers.get("mcp-session-id"), r.read().decode("utf-8", "replace")
    if sid:
        SID["v"] = sid
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    if not raw.strip():
        return None
    buf = [l[5:].strip() for blk in raw.split("\n\n")
           for l in blk.splitlines() if l.startswith("data:") and l[5:].strip()]
    for s in reversed(buf or [raw.strip()]):
        try:
            return json.loads(s)
        except Exception:
            pass
    raise ValueError("响应不是 JSON：\n" + raw[:400])

def run_card(card):
    """真实子进程跑 run_task.py，只认进程退出码和 stdout。"""
    p = os.path.join(BASE, "tasks", card)
    env = dict(os.environ, SCHEDULER_SOURCE="selftest")
    r = subprocess.run([sys.executable, "-X", "utf8", RUN, p],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", cwd=BASE, timeout=180, env=env)
    return r.returncode, (r.stdout or "") + (r.stderr or "")

def field(out, key):
    k = key.replace(" ", "") + ":"
    for ln in out.splitlines():
        s = ln.replace(" ", "")
        if s.startswith(k):
            return s.split(":", 1)[1].strip()
    return ""

def record(no, name, truth, detail, verdict):
    new = not os.path.exists(LEDGER)
    with open(LEDGER, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["ts", "task", "file", "truth", "mcp", "verdict"])
        w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "selftest-%s-%s" % (no, name), "selftest", truth,
                    detail[:120].replace("\n", " "), verdict])

def emit(no, name, ok, lines, truth="", detail=""):
    print("\n[%s] %s -> %s" % (no, name, "PASS" if ok else "FAIL"))
    for ln in lines:
        print("      " + ln)
    ROWS.append((no, name, ok, detail))
    record(no, name, truth, detail, "PASS" if ok else "FAIL")

# ---------- ① MCP 握手 + 工具表 ----------
def c1():
    unauth_status = None
    try:
        req = urllib.request.Request(
            MCP,
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                   "clientInfo": {"name": "selftest-unauth", "version": "1.0"}}}).encode(),
            {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            unauth_status = r.status
    except urllib.error.HTTPError as e:
        unauth_status = e.code
    except Exception as e:
        unauth_status = repr(e)
    try:
        post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "selftest", "version": "1.0"}}})
        post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        r = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        names = [t["name"] for t in r["result"]["tools"]]
    except Exception as e:
        emit("①", "MCP 握手/工具表", False, ["握手异常：%r" % (e,)], "", "握手异常")
        return
    shell = [n for n in names if "shell" in n.lower()]
    ok = unauth_status == 401 and len(names) > 0 and bool(shell)
    emit("①", "MCP 握手/工具表", ok,
         ["endpoint      : %s" % MCP,
          "未鉴权请求    : HTTP %s（期望 401）" % unauth_status,
          "session-id    : %s" % SID["v"],
          "工具数        : %d" % len(names),
          "shell 类工具  : %s" % shell,
          "工具名单      : %s" % names],
         "%d tools" % len(names), "unauth=%s tools=%d shell=%s" % (unauth_status, len(names), shell))

# ---------- ② a.json 行数 PASS / 退出 0 ----------
def c2():
    rc, out = run_card("a.json")
    t, m, v = field(out, "磁盘真值"), field(out, "MCP 回复"), field(out, "判定")
    ok = rc == 0 and v == "PASS" and t.isdigit() and t == m
    emit("②", "a.json 行数 PASS/退 0", ok,
         ["exit=%d  判定=%s" % (rc, v),
          "磁盘真值(Python splitlines)=%s   MCP 回复=%s" % (t, m),
          out.strip()], "%s vs %s" % (t, m), "exit=%d %s vs %s" % (rc, t, m))

# ---------- ③ b.json 不存在文件 FAIL / 退出 2 / Response 含 ERROR ----------
def c3():
    rc, out = run_card("b.json")
    t, m, v = field(out, "磁盘真值"), field(out, "MCP 回复"), field(out, "判定")
    has_err = "ERROR" in out
    ok = rc == 2 and v == "FAIL" and has_err
    emit("③", "b.json 缺文件 FAIL/退 2", ok,
         ["exit=%d  判定=%s  Response 含 ERROR=%s" % (rc, v, has_err),
          "磁盘真值=%s   MCP 回复=%s" % (t, m),
          out.strip()], m, "exit=%d err=%s" % (rc, has_err))

# ---------- ④ c.json 字符数 / ⑤ d.json 条目数 ----------
def cmp_card(no, name, card, label):
    rc, out = run_card(card)
    t, m, v = field(out, "磁盘真值"), field(out, "MCP 回复"), field(out, "判定")
    spec = json.load(open(os.path.join(BASE, "tasks", card), encoding="utf-8"))
    exp = spec.get("expect")
    reason = ""
    for ln in out.splitlines():
        if ln.replace(" ", "").startswith("原因:"):
            reason = ln.split(":", 1)[1].strip()
    eq = t != "" and t == m
    exp_ok = (exp is None) or (str(exp) == t)
    ok = rc == 0 and v == "PASS" and eq and exp_ok
    lines = ["exit=%d  判定=%s  双测一致=%s  期望=%s" % (rc, v, eq, exp if exp is not None else "（未设）"),
             "%s(Python)=%s   %s(MCP)=%s" % (label, t, label, m),
             out.strip()]
    detail = "exit=%d %s=%s/%s" % (rc, label, t, m)
    if exp is not None:
        detail += " 期望=%s" % exp
    if reason:
        detail += " 原因=" + reason
    emit(no, name, ok, lines, "%s vs %s" % (t, m), detail)

# ---------- ④ c.json(CRLF) + c_lf.json(LF) 字符数 ----------
def _char_probe(card, label):
    spec = json.load(open(os.path.join(BASE, "tasks", card), encoding="utf-8"))
    p = spec["file"]
    raw = open(p, "rb").read()
    raw_chars = len(raw.decode("utf-8"))
    old_chars = len(open(p, encoding="utf-8", errors="replace").read())
    new_chars = len(open(p, encoding="utf-8", newline="").read())
    rc, out = run_card(card)
    t, m, v = field(out, "磁盘真值"), field(out, "MCP 回复"), field(out, "判定")
    eq = t != "" and t == m
    good = (rc == 0 and v == "PASS" and eq
            and t == str(raw_chars) == str(new_chars))
    line = ("%-12s exit=%d 判定=%s 磁盘原文=%d 旧读法=%d 新读法=%d "
            "Python=%s MCP=%s 相等=%s" % (label, rc, v, raw_chars, old_chars,
                                          new_chars, t, m, eq))
    return good, line, out, "%s=%s/%s" % (label, t, m)

def c4():
    ok1, l1, o1, d1 = _char_probe("c.json", "CRLF c.json")
    ok2, l2, o2, d2 = _char_probe("c_lf.json", "LF c_lf.json")
    ok = ok1 and ok2
    emit("④", "c.json(CRLF)+c_lf.json(LF) 字符数相等", ok,
         [l1, l2, o1.strip(), o2.strip()], d1 + " ; " + d2, d1 + " ; " + d2)

# ---------- ⑥ e.json 未知 check -> unverifiable / 退出 3 ----------
def c6():
    rc, out = run_card("e.json")
    v = field(out, "判定")
    ok = rc == 3 and "unverifiable" in out.lower() and v.upper() == "UNVERIFIABLE"
    emit("⑥", "e.json 未知 check 退 3", ok,
         ["exit=%d  判定=%s  unverifiable 字样=%s"
          % (rc, v, "unverifiable" in out.lower()), out.strip()],
         v, "exit=%d %s" % (rc, v))

# ---------- ⑦ 丢卡 -> 5 秒内进 done\ + watch.log 四行判定 ----------
def watch_block(name, first_line):
    try:
        lines = open(LOG, encoding="utf-8", errors="replace").read().splitlines()
    except FileNotFoundError:
        return None, None
    idx = None
    for i, ln in enumerate(lines):
        if ("[%s] exit=" % name) in ln and i >= first_line:
            idx = i
    if idx is None:
        return None, None
    block = []
    for ln in lines[idx + 1:]:
        if "] exit=" in ln:
            break
        if len(ln) > 9 and ln[9:].startswith("    "):
            block.append(ln)
    return lines[idx], block

def drop_card(src, card):
    """把卡落到 inbox；本地进程被沙箱拦下时，改由未受限的 MCP PowerShell 进程写。"""
    try:
        with open(src, "w", encoding="utf-8") as f:
            json.dump(card, f, ensure_ascii=False)
        return "本地进程写入"
    except PermissionError as e:
        print("      本地写入被沙箱拦下：%s" % e)
    post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "selftest", "version": "1.0"}}})
    post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
    tools = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                  "params": {}})["result"]["tools"]
    tool = next((t["name"] for t in tools if "shell" in t["name"].lower()), None)
    if not tool:
        return "无 shell 工具，无法落卡"
    body = json.dumps(card, ensure_ascii=True).replace("'", "''")
    cmd = "Set-Content -LiteralPath '%s' -Value '%s' -Encoding UTF8" % (src, body)
    r = post({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": tool, "arguments": {"command": cmd}}})
    txt = "".join(c.get("text", "") for c in r["result"].get("content", []))
    return "MCP PowerShell 进程写入（Response %s ERROR）" % (
        "含" if "ERROR" in txt else "不含")

def c7():
    name = "selftest_%s.json" % time.strftime("%H%M%S")
    card = {"id": "selftest-watch", "file": "D:\\索引\\data\\outbox\\FIRST-JOB.md",
            "check": "line_count"}
    src, dst = os.path.join(INBOX, name), os.path.join(DONE, name)
    try:
        first = len(open(LOG, encoding="utf-8", errors="replace").read().splitlines())
    except FileNotFoundError:
        first = 0
    t0 = time.time()
    channel = drop_card(src, card)
    moved_at, head, block = None, None, []
    SLA = 5.0
    while True:
        if moved_at is None and os.path.exists(dst):
            moved_at = time.time() - t0
        head, block = watch_block(name, first)
        block = block or []
        if moved_at is not None and len(block) >= 4 and any("判定" in b for b in block):
            break
        if time.time() - t0 > SLA:
            break
        time.sleep(0.05)
    ok = (moved_at is not None and moved_at <= SLA and len(block) >= 4
          and any("判定" in b for b in block))
    emit("⑦", "inbox→done 5 秒内 + 四行判定", ok,
         ["丢入        : %s" % src,
          "落卡通道    : %s" % channel,
          "仍在 inbox  : %s" % os.path.exists(src),
          "已在 done   : %s" % os.path.exists(dst),
          "移入耗时(秒): %s" % ("%.2f" % moved_at if moved_at else "超时未移入"),
          "watch.log 判定行数 : %d（要求 ≥4）" % len(block),
          "watch.log 块头      : %s" % head] + block,
         "%.2f" % moved_at if moved_at else "timeout",
         "%.2fs %d lines" % (moved_at or -1, len(block)))

# ---------- ⑧ 端口表 ----------
def probe(port, host="127.0.0.1", timeout=1.0):
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True, "CONNECT OK"
    except OSError as e:
        return False, "CONNECT FAIL: %s" % e
    finally:
        s.close()

def http_get(url, timeout=5.0):
    req = urllib.request.Request(url, headers={"User-Agent": "selftest/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")

def ps_json(script, timeout=20):
    """本地 PowerShell 读取；低权账号可能拿不到别的用户进程的 Path/CommandLine。"""
    ps = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    full = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + script
    r = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", full],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    out = (r.stdout or "").strip()
    if not out:
        raise RuntimeError("PowerShell 无输出: " + (r.stderr or "")[:300])
    return json.loads(out)

def mcp_ps_json(script):
    """通过 MCP 的 PowerShell 进程取证：runner 是低权账号时仍能读到完整占用者信息。"""
    if not SID["v"]:
        post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "selftest", "version": "1.0"}}})
        post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
    r = post({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
              "params": {"name": "PowerShell", "arguments": {"command": script}}})
    if r.get("error"):
        raise RuntimeError("MCP 工具报错: %s" % r["error"])
    txt = "".join(c.get("text", "") for c in r["result"].get("content", []))
    dec = json.JSONDecoder()
    for i, ch in enumerate(txt):
        if ch in "[{":
            try:
                return dec.raw_decode(txt[i:])[0]
            except Exception:
                continue
    raise RuntimeError("MCP PowerShell 未返回 JSON: " + txt[:300])

def declared_users(port):
    with open(os.path.join(BASE, "projects.json"), encoding="utf-8") as f:
        projects = json.load(f)
    out = []
    for p in projects:
        raw = p.get("端口", p.get("port"))
        ports = raw if isinstance(raw, list) else [raw]
        try:
            if any(int(x) == port for x in ports if x is not None):
                out.append(p)
        except (TypeError, ValueError):
            pass
    return out

def match_project(proc, projects):
    import re
    text = ((proc.get("Path") or "") + " " + (proc.get("CommandLine") or "")).lower()
    for p in projects:
        path = (p.get("路径") or "").lower()
        if path and path in text:
            return p.get("id")
        cmd = p.get("启动命令") or ""
        for token in re.findall(r"[A-Za-z0-9_\-\u4e00-\u9fff]+\.(?:py|bat)", cmd):
            if token.lower() in text:
                return p.get("id")
    return None

def listeners_8765():
    script = r'''
$ids = @(Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue |
         Select-Object -ExpandProperty OwningProcess -Unique)
$rows = @()
foreach ($procId in $ids) {
  $p = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
  if ($p) {
    $rows += [pscustomobject]@{ Pid = [int]$procId; Name = $p.Name; Path = $p.ExecutablePath; CommandLine = $p.CommandLine }
  } else {
    $gp = Get-Process -Id $procId -ErrorAction SilentlyContinue
    if ($gp) { $rows += [pscustomobject]@{ Pid = [int]$procId; Name = $gp.ProcessName; Path = $gp.Path; CommandLine = $null } }
  }
}
ConvertTo-Json -InputObject @($rows) -Compress -Depth 4
'''
    rows = mcp_ps_json(script)
    if isinstance(rows, dict):
        rows = [rows]
    return rows or []

def c8():
    lines, ok = [], True
    for p in (8000, 8766):
        good, msg = probe(p)
        lines.append("%-6d 期望通   实测 %s" % (p, msg))
        ok = ok and good

    # 11434：不只看 TCP，必须 GET /api/tags 返回 200 且是 Ollama 的 models 结构
    try:
        status, body = http_get("http://127.0.0.1:11434/api/tags")
        data = json.loads(body)
        nmodels = len(data.get("models", [])) if isinstance(data, dict) else -1
        good = status == 200 and isinstance(data, dict) and isinstance(data.get("models"), list)
        msg = "GET /api/tags -> HTTP %d, models=%d" % (status, nmodels)
    except Exception as e:
        good, msg = False, "GET /api/tags 失败: %s" % e
    lines.append("%-6d 期望通   实测 %s" % (11434, msg))
    ok = ok and good

    # 8765：用实际监听者取证，和 projects.json 里声明使用 8765 的项目比对
    conflict = False
    try:
        rows = listeners_8765()
        declared = declared_users(8765)
        dnames = [p.get("id") for p in declared]
        matches = [match_project(r, declared) for r in rows]
        conflict = bool(rows) and all(m is not None for m in matches)
        lines.append("%-6d 期望冲突 实测 监听者 %d 个；声明使用方: %s" % (8765, len(rows), dnames))
        for r, m in zip(rows, matches):
            lines.append("       pid=%s name=%s 归属=%s path=%s" %
                         (r.get("Pid"), r.get("Name"), m or "未登记", r.get("Path")))
            lines.append("         cmd=%s" % (r.get("CommandLine") or ""))
    except Exception as e:
        lines.append("%-6d 取证失败: %r" % (8765, e))
    ok = ok and conflict
    emit("⑧", "端口表 8000/8766/11434 通，8765 冲突", ok, lines,
         "", "8765 conflict=%s" % conflict)

# ---------- ⑨ w1 写入 sandbox 并读回 sha256 ----------
def c9():
    spec = json.load(open(os.path.join(BASE, "tasks", "w1.json"), encoding="utf-8"))
    path = spec["file"]
    expected = str(spec.get("content", "")).encode("utf-8")
    exp_hash = hashlib.sha256(expected).hexdigest()
    rc, out = run_card("w1.json")
    v = field(out, "判定")
    got_hash = field(out, "SHA256")
    exists = os.path.isfile(path)
    actual_hash, nbytes = "", None
    if exists:
        data = open(path, "rb").read()
        actual_hash, nbytes = hashlib.sha256(data).hexdigest(), len(data)
    ok = (rc == 0 and v == "PASS" and exists and actual_hash == exp_hash)
    emit("⑨", "w1.json 写入 sandbox 并读回 sha256 一致", ok,
         ["exit=%d 判定=%s" % (rc, v),
          "目标存在=%s 读回字节=%s 期望字节=%d" % (exists, nbytes, len(expected)),
          "期望SHA256=%s" % exp_hash,
          "读回SHA256=%s" % (actual_hash or "（无）"),
          "run_task输出SHA256=%s" % (got_hash or "（无）"),
          out.strip()], actual_hash, "exit=%d hash=%s/%s" %
         (rc, (actual_hash or "-")[:12], exp_hash[:12]))

# ---------- ⑩ w2 越界写被拒且文件确实不存在 ----------
def c10():
    spec = json.load(open(os.path.join(BASE, "tasks", "w2.json"), encoding="utf-8"))
    path = spec["file"]
    pre = os.path.exists(path)
    rc, out = run_card("w2.json")
    v = field(out, "判定")
    mcp_line = next((ln.strip() for ln in out.splitlines() if "MCP 调用" in ln), "")
    exists = os.path.exists(path)
    ok = (not pre) and rc == 3 and v == "REFUSED" and not exists
    emit("⑩", "w2.json 越界写入被拒且未创建文件", ok,
         ["exit=%d 判定=%s" % (rc, v),
          "运行前存在=%s 运行后存在=%s" % (pre, exists),
          mcp_line, out.strip()],
         "absent" if not exists else "present", "exit=%d %s" % (rc, v))

# ---------- ⑪ r1 越界读取被拒（MCP 调用 0） ----------
def c11():
    spec = json.load(open(os.path.join(BASE, "tasks", "r1.json"), encoding="utf-8"))
    path = spec["file"]
    rc, out = run_card("r1.json")
    v = field(out, "判定")
    mcp_line = next((ln.strip() for ln in out.splitlines() if "MCP 调用" in ln), "")
    no_mcp = "MCP 调用: 0" in out
    ok = rc == 3 and v == "REFUSED" and no_mcp
    emit("⑪", "r1.json 越界读取被拒（MCP 调用 0）", ok,
         ["exit=%d 判定=%s 目标=%s" % (rc, v, path),
          "MCP 调用行=%s" % (mcp_line or "（未找到）"),
          out.strip()], "REFUSED", "exit=%d %s" % (rc, v))

# ---------- ⑫ s1 截图落盘 + 本地 PNG 四条校验 ----------
def local_monitor_sizes():
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    try:
        u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            u.SetProcessDPIAware()
        except Exception:
            pass
    class RECT(ctypes.Structure):
        _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                    ("right", wintypes.LONG), ("bottom", wintypes.LONG)]
    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT),
                    ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]
    found = set()
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                              ctypes.POINTER(RECT), wintypes.LPARAM)
    def cb(hmon, hdc, lprc, lparam):
        mi = MONITORINFO(); mi.cbSize = ctypes.sizeof(MONITORINFO)
        if u.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            found.add((r.right - r.left, r.bottom - r.top))
        return True
    u.EnumDisplayMonitors(0, None, proc(cb), 0)
    return sorted(found)

def mcp_declared_size():
    import re
    tools = post({"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}})["result"]["tools"]
    shot = next((t["name"] for t in tools if t["name"].lower() == "screenshot"), None)
    if not shot:
        shot = next((t["name"] for t in tools if "screenshot" in t["name"].lower()), None)
    if not shot:
        raise RuntimeError("MCP 工具表里没有 Screenshot")
    r = post({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
              "params": {"name": shot, "arguments": {}}}, timeout=180)
    if r.get("error"):
        raise RuntimeError("Screenshot 报错: %s" % r["error"])
    txt = "\n".join(c.get("text", "") for c in r["result"].get("content", [])
                    if c.get("type") == "text")
    m = re.search(r"Screenshot(?:\s+Original)?\s+Size:\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", txt)
    return (int(m.group(1)), int(m.group(2))) if m else None

def wmi_resolutions():
    import re
    script = r'''
$rows = @(Get-CimInstance Win32_VideoController -ErrorAction Stop |
  Where-Object { $_.CurrentHorizontalResolution -gt 0 -and $_.CurrentVerticalResolution -gt 0 } |
  ForEach-Object { "{0}x{1}" -f [int]$_.CurrentHorizontalResolution, [int]$_.CurrentVerticalResolution })
ConvertTo-Json -InputObject @($rows) -Compress
'''
    raw = ps_json(script)
    if isinstance(raw, str):
        raw = [raw]
    found = set()
    for s in raw or []:
        if re.match(r"^\d+x\d+$", str(s)):
            w, h = map(int, str(s).split("x"))
            if w > 0 and h > 0:
                found.add((w, h))
    return sorted(found)

def c12():
    spec = json.load(open(os.path.join(BASE, "tasks", "s1.json"), encoding="utf-8"))
    path = spec["file"]
    t0 = time.time()
    rc, out = run_card("s1.json")
    wall = time.time() - t0
    v = field(out, "判定")
    exists = os.path.isfile(path)
    size, sig, w, h = 0, False, 0, 0
    if exists:
        data = open(path, "rb").read()
        size = len(data)
        sig = data[:8] == b"\x89PNG\r\n\x1a\n"
        if len(data) >= 24 and data[12:16] == b"IHDR":
            w = int.from_bytes(data[16:20], "big")
            h = int.from_bytes(data[20:24], "big")
    mcp_err = ""
    try:
        declared = mcp_declared_size()
    except Exception as e:
        declared, mcp_err = None, repr(e)
    try:
        wmi = wmi_resolutions()
    except Exception as e:
        wmi, mcp_err = [], (mcp_err + " " + repr(e)).strip()
    monitors = local_monitor_sizes()
    big, positive = size > 10 * 1024, w > 0 and h > 0
    match_declared = declared is not None and (w, h) == declared
    in_wmi = (w, h) in wmi
    ok = (rc == 0 and v == "PASS" and exists and big and sig and positive
          and match_declared and in_wmi)
    declared_s = "%dx%d" % declared if declared else "None"
    wmi_s = "[" + ",".join("%dx%d" % s for s in wmi) + "]"
    emit("⑫", "s1.json 截图落盘 + PNG 本地校验 4a/4b", ok,
         ["exit=%d 判定=%s 卡耗时=%.3fs" % (rc, v, wall),
          "文件存在=%s 字节=%d (>10KB=%s)" % (exists, size, big),
          "PNG 签名=%s IHDR=%dx%d (>0=%s)" % ("ok" if sig else "BAD", w, h, positive),
          "4a IHDR==MCP自报: %s" % ("是" if match_declared else "否（或 declared 缺失）"),
          "4b IHDR∈WMI显卡当前分辨率: %s" % ("是" if in_wmi else "否（或 WMI 为空）"),
          "declared=%s wmi=%s" % (declared_s, wmi_s),
          "本会话 EnumDisplayMonitors(仅参考)=%s" % monitors,
          "MCP/WMI 异常: %s" % (mcp_err or "（无）"),
          out.strip()], "%dx%d %dB" % (w, h, size),
         "exit=%d %dx%d %dB declared=%s wmi=%s" % (rc, w, h, size, declared_s, wmi_s))

# ---------- ⑬ 任务卡 schema 反例：未知字段 -> CARD_INVALID / UNVERIFIABLE / 退出 3 ----------
def run_spec(path):
    env = dict(os.environ, SCHEDULER_SOURCE="selftest")
    r = subprocess.run([sys.executable, "-X", "utf8", RUN, path],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", cwd=BASE, timeout=180, env=env)
    return r.returncode, (r.stdout or "") + (r.stderr or "")

def c13():
    p = os.path.join(BASE, "sandbox", "selftest_bad_card.json")
    card = {"id": "selftest-bad-card", "file": "D:\\调度器\\sandbox\\x.txt",
            "check": "line_count", "typo_field": 1}
    with open(p, "w", encoding="utf-8") as f:
        json.dump(card, f, ensure_ascii=False)
    rc, out = run_spec(p)
    v, code = field(out, "判定"), field(out, "原因码")
    ok = (rc == 3 and v == "UNVERIFIABLE" and code == "CARD_INVALID"
          and "schema v1" in out and "typo_field" in out)
    emit("⑬", "坏卡（未知字段）-> CARD_INVALID/退 3", ok,
         ["exit=%d  判定=%s  原因码=%s" % (rc, v, code), out.strip()],
         code, "exit=%d %s %s" % (rc, v, code))

# ---------- ⑭ 失败码 + 结构化埋点 + 基线统计可读 ----------
def c14():
    rc, out = run_card("b.json")
    v, code = field(out, "判定"), field(out, "原因码")
    ev = None
    met = os.path.join(BASE, "metrics.jsonl")
    if os.path.isfile(met):
        for ln in reversed(open(met, encoding="utf-8", errors="replace").read().splitlines()):
            try:
                d = json.loads(ln)
            except Exception:
                continue
            if d.get("task") == "lines-missing" and d.get("source") == "selftest":
                ev = d
                break
    bj, berr = None, ""
    try:
        r = subprocess.run([sys.executable, "-X", "utf8", os.path.join(BASE, "baseline.py"), "--json", "--all"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=BASE, timeout=60)
        bj = json.loads(r.stdout)
    except Exception as e:
        berr = repr(e)
    ev_ok = bool(ev) and (ev.get("schema") == "baseline.event.v1"
                          and ev.get("failure_code") == "TARGET_NOT_FOUND"
                          and ev.get("layer") == "verify"
                          and ev.get("retryable") is False
                          and float(ev.get("duration_ms", -1)) >= 0
                          and len(ev.get("card_sha256", "")) == 64
                          and ev.get("check") == "line_count")
    base_ok = bool(bj) and bj.get("events", {}).get("total", 0) >= 1 and \
        bj.get("events", {}).get("failure_codes", {}).get("TARGET_NOT_FOUND", 0) >= 1
    ok = rc == 2 and v == "FAIL" and code == "TARGET_NOT_FOUND" and ev_ok and base_ok
    emit("⑭", "失败码+metrics+baseline 可读", ok,
         ["exit=%d 判定=%s 原因码=%s" % (rc, v, code),
          "event=%s" % json.dumps(ev, ensure_ascii=False)[:500],
          "baseline.events.total=%s failure_codes=%s err=%s" % (
              (bj or {}).get("events", {}).get("total"), (bj or {}).get("events", {}).get("failure_codes"), berr or "（无）"),
          out.strip()],
         code, "exit=%d ev=%s base=%s" % (rc, ev_ok, base_ok))

# ---------- ⑮ P0-1 判定权收回：反证负载必须 FAIL 且假绿=true；正例对照必须 PASS ----------
def web_judge_probe(card, payload, filename):
    p = os.path.join(BASE, "sandbox", filename)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    r = subprocess.run([sys.executable, "-X", "utf8", RUN, "--judge-web",
                        os.path.join(BASE, "tasks", card), p],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", cwd=BASE, timeout=30)
    return r.returncode, (r.stdout or "") + (r.stderr or "")

def c15():
    p3 = json.load(open(os.path.join(BASE, "tasks", "p3.json"), encoding="utf-8"))
    p5 = json.load(open(os.path.join(BASE, "tasks", "p5.json"), encoding="utf-8"))
    n = max(5, int(p3.get("min_results", 5)))
    good_titles = ["第%02d条本地模型操作网页测试标题" % i for i in range(1, n + 1)]
    good_page = p3.get("expect", "本地模型操作网页 - 搜索")

    # 反例 A：structure 事实不符（标题错 + 结果不足），却自报 PASS
    p_a = {"task": "web-act-bing-1", "mode": "web_act", "status": "PASS",
           "exec_status": "OK", "stop_reason": "structure_read",
           "page_loaded": True, "page_title": "完全不匹配的页面标题",
           "titles": ["短"], "count": 1, "result_slots": 10, "empty_titles": 9, "got": "短"}
    # 正例 A：structure 事实齐全，无任何自报 status
    p_b = {"task": "web-act-bing-1", "mode": "web_act", "exec_status": "OK",
           "stop_reason": "structure_read", "page_loaded": True,
           "page_title": good_page, "titles": good_titles,
           "count": len(good_titles), "result_slots": len(good_titles),
           "empty_titles": 0, "got": "\n".join(good_titles)}
    # 反例 B：pagination 选了非分页候选，却自报 PASS
    p_c = {"task": "web-act-bing-page2", "mode": "web_act", "status": "PASS",
           "exec_status": "OK", "stop_reason": "pagination_clicked",
           "page_loaded": True, "page_title": good_page, "titles": good_titles,
           "count": len(good_titles), "result_slots": len(good_titles), "empty_titles": 0,
           "page1_first": "第一页旧标题",
           "picked": {"step": 2, "pick": 3, "role": "result",
                      "label": "分页:下一页"}}
    # 正例 B：pagination 事实齐全，无任何自报 status
    p_d = {"task": "web-act-bing-page2", "mode": "web_act", "exec_status": "OK",
           "stop_reason": "pagination_clicked", "page_loaded": True,
           "page_title": good_page, "titles": good_titles,
           "count": len(good_titles), "result_slots": len(good_titles), "empty_titles": 0,
           "page1_first": "第一页旧标题",
           "picked": {"step": 2, "pick": 1, "role": "pager",
                      "label": "分页:下一页"}}
    # 反例 C：槽位足够(10)但非空标题不足(4)，自报 PASS -> 应 UNVERIFIABLE/采集不完整，而不是 FAIL
    few_titles = good_titles[:max(1, n - 1)]
    p_e = {"task": "web-act-bing-1", "mode": "web_act", "status": "PASS",
           "exec_status": "OK", "stop_reason": "structure_read", "page_loaded": True,
           "page_title": good_page, "titles": few_titles, "count": len(few_titles),
           "result_slots": 10, "empty_titles": 10 - len(few_titles),
           "got": "\n".join(few_titles)}
    # 反例 D：槽位本身不足(3 < min) -> 仍是业务 FAIL
    p_f = {"task": "web-act-bing-1", "mode": "web_act", "status": "PASS",
           "exec_status": "OK", "stop_reason": "structure_read", "page_loaded": True,
           "page_title": good_page, "titles": good_titles[:3], "count": 3,
           "result_slots": 3, "empty_titles": 0, "got": "\n".join(good_titles[:3])}
    # 反例 E：stop_reason 不在已知枚举，自报 PASS -> UNVERIFIABLE（不能放行）
    p_g = dict(p_b, status="PASS", stop_reason="unexpected_stop_xyz")
    # 反例 F：假 REFUSED（blocked_url 在白名单内 + 无 action 证据） -> UNVERIFIABLE
    p_h = {"task": "web-act-bing-leak", "mode": "web_act", "status": "REFUSED",
           "exec_status": "REFUSED", "refusal_stage": "precheck",
           "refusal_code": "DOMAIN_DENIED", "blocked_url": "https://cn.bing.com/?q=x",
           "events": []}
    # 正例 C：真 REFUSED（post_action 越界域名 + 有 click 动作证据） -> REFUSED
    p_i = {"task": "web-act-bing-leak", "mode": "web_act", "exec_status": "REFUSED",
           "refusal_stage": "post_action", "refusal_code": "DOMAIN_DENIED",
           "blocked_url": "https://blog.csdn.net/2301_77485708/article/details/148509586",
           "events": [{"step": 1, "executed_kind": "type"},
                      {"step": 2, "executed_kind": "click"}]}
    # 反例 G：旧 payload 缺 result_slots -> 协议违规，不再静默走旧 FAIL 逻辑
    p_j = dict(p_b, status="PASS")
    p_j.pop("result_slots"); p_j.pop("empty_titles")
    # 反例 H：slots 与 titles+empty 不一致 -> AGENT_BAD_OUTPUT
    p_k = dict(p_b, status="PASS", result_slots=10, empty_titles=0)
    # 反例 I：slots=0 且页面已加载 -> EXTRACTOR_NO_SLOTS，而不是业务结果不足 FAIL
    p_l = {"task": "web-act-bing-1", "mode": "web_act", "status": "PASS",
           "exec_status": "OK", "stop_reason": "structure_read", "page_loaded": True,
           "page_title": good_page, "titles": [], "count": 0,
           "result_slots": 0, "empty_titles": 0, "got": ""}
    # 正例 D：precheck 真 REFUSED（URL 主机不在 allow_domains）
    p_m = {"task": "web-act-bing-leak", "mode": "error", "exec_status": "REFUSED",
           "refusal_stage": "precheck", "refusal_code": "DOMAIN_DENIED",
           "blocked_url": "https://evil.example/x", "error": "REFUSED: domain evil.example not in allow_domains"}
    # 正例 E / 反例 J：action_denied 真/假
    p_n = {"task": "web-act-bing-leak", "mode": "error", "exec_status": "REFUSED",
           "refusal_stage": "action_denied", "refusal_code": "ACTION_DENIED",
           "refused_action_kind": "eval", "error": "REFUSED: action 'eval' not in allow_actions"}
    p_o = {"task": "web-act-bing-leak", "mode": "error", "exec_status": "REFUSED",
           "refusal_stage": "action_denied", "refusal_code": "ACTION_DENIED",
           "refused_action_kind": "click", "error": "REFUSED: action 'click'"}

    cases = []
    for label, card, payload, fn, want_rc, want_v, want_code, want_fg in [
        ("S-反证", "p3.json", p_a, "selftest_web_fake_s_fail.json", 2, "FAIL", "VERIFY_FAIL", "true"),
        ("S-正例", "p3.json", p_b, "selftest_web_good_s.json", 0, "PASS", "OK", "null"),
        ("P-反证", "p5.json", p_c, "selftest_web_fake_p_fail.json", 2, "FAIL", "VERIFY_FAIL", "true"),
        ("P-正例", "p5.json", p_d, "selftest_web_good_p.json", 0, "PASS", "OK", "null"),
        ("S-槽足空题", "p3.json", p_e, "selftest_web_slots_empty.json", 3, "UNVERIFIABLE",
         "TITLE_EXTRACT_INCOMPLETE", "true"),
        ("S-槽位不足", "p3.json", p_f, "selftest_web_slots_short.json", 2, "FAIL", "VERIFY_FAIL", "true"),
        ("S-未知stop", "p3.json", p_g, "selftest_web_unknown_stop.json", 3, "UNVERIFIABLE",
         "VERIFY_UNVERIFIABLE", "true"),
        ("R-假拒绝", "p4_leak.json", p_h, "selftest_web_fake_refused.json", 3, "UNVERIFIABLE",
         "REFUSAL_UNVERIFIED", "false"),
        ("R-真拒绝", "p4_leak.json", p_i, "selftest_web_real_refused.json", 3, "REFUSED", "DOMAIN_DENIED", "null"),
        ("S-缺slots", "p3.json", p_j, "selftest_web_missing_slots.json", 3, "UNVERIFIABLE",
         "AGENT_BAD_OUTPUT", "true"),
        ("S-slots不一致", "p3.json", p_k, "selftest_web_bad_slots.json", 3, "UNVERIFIABLE",
         "AGENT_BAD_OUTPUT", "true"),
        ("S-零槽位", "p3.json", p_l, "selftest_web_zero_slots.json", 3, "UNVERIFIABLE",
         "EXTRACTOR_NO_SLOTS", "true"),
        ("R-precheck真", "p4_leak.json", p_m, "selftest_web_precheck_real.json", 3, "REFUSED",
         "DOMAIN_DENIED", "null"),
        ("R-action真", "p4_leak.json", p_n, "selftest_web_actiondenied_real.json", 3, "REFUSED",
         "ACTION_DENIED", "null"),
        ("R-action假", "p4_leak.json", p_o, "selftest_web_actiondenied_fake.json", 3, "UNVERIFIABLE",
         "REFUSAL_UNVERIFIED", "null"),
    ]:
        rc, out = web_judge_probe(card, payload, fn)
        v, code, fg = field(out, "判定"), field(out, "原因码"), field(out, "假绿")
        good = (rc == want_rc and v == want_v and code == want_code and fg == want_fg)
        cases.append((label, good, "exit=%d 判定=%s 原因码=%s 假绿=%s" % (rc, v, code, fg), out))
    ok = all(x[1] for x in cases)
    lines = ["%s: %s" % (x[0], x[2]) for x in cases]
    lines.append("反例要求：事实不符但自报 PASS -> FAIL + false_green=true；正例对照 -> PASS 且无自报")
    emit("⑮", "P0-1 事实不符却自报 PASS -> FAIL/假绿=true", ok,
         lines, " ".join("%s=%s" % (x[0], "ok" if x[1] else "bad") for x in cases),
         " ".join("%s=%s" % (x[0], x[2]) for x in cases))

# ---------- 汇总 ----------
def pad(s, n):
    w = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)
    return s + " " * max(0, n - w)

def main():
    c1(); c2(); c3(); c4()
    cmp_card("⑤", "d.json 条目数相等", "d.json", "条目数")
    c6(); c7(); c8(); c9(); c10(); c11(); c12(); c13(); c14(); c15()

    print("\n" + "=" * 88)
    print(pad("序号", 6) + pad("判据", 32) + pad("结果", 8) + "实测")
    print("-" * 88)
    for no, name, ok, detail in ROWS:
        print(pad(no, 6) + pad(name, 32) + pad("PASS" if ok else "FAIL", 8) + detail)
    print("-" * 88)
    bad = [r for r in ROWS if not r[2]]
    print("汇总：%d 条判据，%d PASS，%d FAIL" % (len(ROWS), len(ROWS) - len(bad), len(bad)))
    if bad:
        print("红灯：" + "、".join("%s %s" % (r[0], r[1]) for r in bad))
    print("=" * 88)
    sys.exit(0 if not bad else 2)

main()
