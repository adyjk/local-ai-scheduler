import json, sys, csv, os, urllib.request, urllib.error, base64, hashlib, time, ctypes
from ctypes import wintypes
from datetime import datetime

MCP = "http://127.0.0.1:8000/mcp"
BASE = os.path.dirname(os.path.abspath(__file__))
LEDGER = os.path.join(BASE, "ledger.csv")
SID = {"v": None}

def post(payload, timeout=90):
    h = {"Content-Type": "application/json",
         "Accept": "application/json, text/event-stream"}
    if SID["v"]:
        h["mcp-session-id"] = SID["v"]
    req = urllib.request.Request(MCP, json.dumps(payload).encode(), h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            sid, raw = r.headers.get("mcp-session-id"), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        sys.exit("HTTP %s %s" % (e.code, e.read().decode("utf-8", "replace")[:400]))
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
    sys.exit("响应不是 JSON：\n" + raw[:800])

def call_content(tool, args, timeout=90):
    r = post({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": tool, "arguments": args}}, timeout=timeout)
    if r.get("error"):
        sys.exit("工具报错：%s" % r["error"])
    return r["result"].get("content", [])

def call(tool, args):
    return "".join(c.get("text", "") for c in call_content(tool, args))

def resp_of(text):
    t = text.replace("\r\n", "\n")
    i = t.lower().find("response:")
    if i < 0:
        return t.strip()
    t = t[i + 9:]
    j = t.lower().find("status code")
    return (t[:j] if j >= 0 else t).strip()

# ---- 三种 check：MCP 侧命令 / 本地独立复算 / 存在性判据 ----
def ps_line_count(p):
    return ("try { (Get-Content -LiteralPath '%s' -ErrorAction Stop).Count } "
            "catch { Write-Output (\"ERROR: \" + $_.Exception.Message) }") % p

def ps_char_count(p):
    return ("try { (Get-Content -LiteralPath '%s' -Raw -ErrorAction Stop).Length } "
            "catch { Write-Output (\"ERROR: \" + $_.Exception.Message) }") % p

def ps_dir_count(p):
    return ("try { (Get-ChildItem -LiteralPath '%s' -ErrorAction Stop).Count } "
            "catch { Write-Output (\"ERROR: \" + $_.Exception.Message) }") % p

def py_line_count(p):
    return len(open(p, encoding="utf-8", errors="replace").read().splitlines())

def py_char_count(p):
    # newline='' 关闭换行归一化，和 PowerShell Get-Content -Raw 一样按磁盘原文计数
    return len(open(p, encoding="utf-8", newline="").read())

def py_dir_count(p):
    return len(os.listdir(p))

CHECKS = {
    "line_count": (ps_line_count, py_line_count, os.path.isfile),
    "char_count": (ps_char_count, py_char_count, os.path.isfile),
    "dir_count":  (ps_dir_count,  py_dir_count,  os.path.isdir),
}

def record(tid, path, truth, mcp, verdict):
    new = not os.path.exists(LEDGER)
    with open(LEDGER, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["ts", "task", "file", "truth", "mcp", "verdict"])
        w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M:%S"), tid, path,
                    truth, mcp[:60].replace("\n", " "), verdict])

POLICY = os.path.join(BASE, "policy.json")

def load_policy():
    with open(POLICY, encoding="utf-8") as f:
        return json.load(f)

def norm_path(p):
    return os.path.normcase(os.path.realpath(os.path.abspath(p)))

def within_roots(path, roots):
    target = norm_path(path)
    for root in roots:
        base = norm_path(root)
        if not base.endswith(os.sep):
            base += os.sep
        if target == base.rstrip(os.sep) or target.startswith(base):
            return True
    return False

def mcp_init():
    post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "run_task", "version": "1.0"}}})
    post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
    tools = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                  "params": {}})["result"]["tools"]
    tool = next((t["name"] for t in tools if "shell" in t["name"].lower()), None)
    if not tool:
        sys.exit("没有 shell 工具：%s" % [t["name"] for t in tools])
    return tool

def run_write(tid, path, content):
    # 护栏必须在门外：先比对 policy.json 的 allow_write 根目录，不在里面就不发任何 MCP 调用
    try:
        roots = load_policy().get("allow_write", [])
    except Exception as e:
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    : write_file")
        print("判定    : FAIL")
        print("原因    : 读取 policy.json 失败，拒绝写入：%s" % e)
        record(tid, path, "", "policy error: %s" % e, "FAIL")
        sys.exit(2)

    if not within_roots(path, roots):
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    : write_file")
        print("白名单  :", roots)
        print("MCP 调用: 0（路径越界，门内不接触执行层）")
        print("判定    : REFUSED")
        record(tid, path, "", "REFUSED: path outside allow_write", "REFUSED")
        sys.exit(3)

    expected = str(content).encode("utf-8")
    exp_hash = hashlib.sha256(expected).hexdigest()
    tool = mcp_init()
    ps_path = path.replace("'", "''")
    b64 = base64.b64encode(expected).decode("ascii")
    script = (
        "$ErrorActionPreference='Stop'; "
        "try { "
        "$p='%s'; "
        "$dir=[IO.Path]::GetDirectoryName($p); "
        "if ($dir -and -not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }; "
        "[IO.File]::WriteAllBytes($p, [Convert]::FromBase64String('%s')); "
        "Write-Output ('WROTE ' + (Get-Item -LiteralPath $p).Length) "
        "} catch { Write-Output ('ERROR: ' + $_.Exception.Message) }"
    ) % (ps_path, b64)
    reply = resp_of(call(tool, {"command": script}))

    data = None
    actual_hash = ""
    if os.path.isfile(path):
        with open(path, "rb") as f:
            data = f.read()
        actual_hash = hashlib.sha256(data).hexdigest()
    ok = data is not None and actual_hash == exp_hash and reply.startswith("WROTE")

    print("任务    :", tid)
    print("文件    :", path)
    print("校验    : write_file")
    print("写入回复:", reply[:100])
    print("读回字节:", len(data) if data is not None else "（未读到文件）")
    print("期望字节:", len(expected))
    print("SHA256  :", actual_hash or "（无）")
    print("期望HASH:", exp_hash)
    print("判定    :", "PASS" if ok else "FAIL")

    record(tid, path, len(data) if data is not None else 0, reply, "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 2)

PNG_SIG = b"\x89PNG\r\n\x1a\n"
MIN_PNG_BYTES = 10 * 1024

class _RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", _RECT),
                ("rcWork", _RECT), ("dwFlags", wintypes.DWORD)]

def monitor_sizes():
    # 先声明 DPI 感知，否则 200% 缩放的 4K 屏会被枚举成 1920x1080 虚拟坐标
    u = ctypes.windll.user32
    try:
        u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            u.SetProcessDPIAware()
        except Exception:
            pass
    found = set()
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                              ctypes.POINTER(_RECT), wintypes.LPARAM)
    def cb(hmon, hdc, lprc, lparam):
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if u.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            found.add((r.right - r.left, r.bottom - r.top))
        return True
    u.EnumDisplayMonitors(0, None, proc(cb), 0)
    return sorted(found)

def verify_png(path):
    """本地独立复算四条：>10KB、PNG 签名、IHDR 宽高 >0、宽高属于真实显示器像素集合。"""
    info = {"exists": os.path.isfile(path), "size": 0, "sig_ok": False,
            "width": 0, "height": 0, "monitors": monitor_sizes(), "reasons": []}
    if not info["exists"]:
        info["reasons"].append("文件不存在")
        return False, info
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        info["reasons"].append("读取失败: %s" % e)
        return False, info
    info["size"] = len(data)
    if info["size"] <= MIN_PNG_BYTES:
        info["reasons"].append("字节数 %d <= 10KB" % info["size"])
    info["sig_ok"] = data[:8] == PNG_SIG
    if not info["sig_ok"]:
        info["reasons"].append("PNG 签名不符")
    if len(data) >= 24 and data[12:16] == b"IHDR":
        info["width"] = int.from_bytes(data[16:20], "big")
        info["height"] = int.from_bytes(data[20:24], "big")
        if info["width"] <= 0 or info["height"] <= 0:
            info["reasons"].append("宽高必须 > 0")
        if (info["width"], info["height"]) not in info["monitors"]:
            info["reasons"].append("宽高不在真实显示器集合")
    else:
        info["reasons"].append("缺少 IHDR")
    return (not info["reasons"]), info

def verify_png_cli(path):
    ok, info = verify_png(path)
    print("文件    :", path)
    print("存在    :", info["exists"])
    print("字节数  :", info["size"])
    print("PNG 签名:", "ok" if info["sig_ok"] else "BAD")
    print("宽高    : %s x %s" % (info["width"], info["height"]))
    print("显示器  :", info["monitors"])
    if info["reasons"]:
        print("原因    :", "; ".join(info["reasons"]))
    print("判定    :", "PASS" if ok else "FAIL")
    return 0 if ok else 2

def run_screenshot(tid, path):
    # 护栏必须在门外：先比对 allow_write 根目录，不在里面就不发任何 MCP 调用
    try:
        roots = load_policy().get("allow_write", [])
    except Exception as e:
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    : screenshot")
        print("判定    : FAIL")
        print("原因    : 读取 policy.json 失败，拒绝写入：%s" % e)
        record(tid, path, "", "policy error: %s" % e, "FAIL")
        sys.exit(2)

    if not within_roots(path, roots):
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    : screenshot")
        print("白名单  :", roots)
        print("MCP 调用: 0（路径越界，门内不接触执行层）")
        print("判定    : REFUSED")
        record(tid, path, "", "REFUSED: path outside allow_write", "REFUSED")
        sys.exit(3)

    post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "run_task", "version": "1.0"}}})
    post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
    tools = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                  "params": {}})["result"]["tools"]
    shot = next((t["name"] for t in tools if t["name"].lower() == "screenshot"), None)
    if not shot:
        shot = next((t["name"] for t in tools if "screenshot" in t["name"].lower()), None)
    if not shot:
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    : screenshot")
        print("判定    : FAIL")
        print("原因    : MCP 工具表里没有 Screenshot")
        record(tid, path, "", "no Screenshot tool", "FAIL")
        sys.exit(2)

    t0 = time.time()
    content = call_content(shot, {}, timeout=180)
    elapsed = time.time() - t0
    img = next((c for c in content if c.get("type") == "image"), None)
    if not img or not img.get("data"):
        texts = "".join(c.get("text", "") for c in content)[:100]
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    : screenshot")
        print("MCP 工具:", shot)
        print("判定    : FAIL")
        print("原因    : 返回值没有 image content：%s" % (texts or "（空）"))
        record(tid, path, "", "no image content: " + texts, "FAIL")
        sys.exit(2)

    try:
        raw = base64.b64decode(img["data"], validate=True)
    except Exception as e:
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    : screenshot")
        print("判定    : FAIL")
        print("原因    : image base64 解码失败：%s" % e)
        record(tid, path, "", "base64 decode failed: %s" % e, "FAIL")
        sys.exit(2)

    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, path)

    ok, info = verify_png(path)
    print("任务    :", tid)
    print("文件    :", path)
    print("校验    : screenshot")
    print("MCP 工具:", shot)
    print("MCP 耗时: %.3f 秒" % elapsed)
    print("MCP 图片: mime=%s base64=%d 字符" % (img.get("mimeType", ""), len(img["data"])))
    print("落盘字节:", info["size"])
    print("PNG 签名:", "ok" if info["sig_ok"] else "BAD")
    print("宽高    : %s x %s" % (info["width"], info["height"]))
    print("显示器  :", info["monitors"])
    if info["reasons"]:
        print("原因    :", "; ".join(info["reasons"]))
    print("判定    :", "PASS" if ok else "FAIL")
    record(tid, path, "%dx%d %d" % (info["width"], info["height"], info["size"]),
           "mime=%s bytes=%d call=%.3fs" % (img.get("mimeType", ""), info["size"], elapsed),
           "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 2)

def main():
    spec = json.load(open(sys.argv[1], encoding="utf-8"))
    tid, path = spec["id"], spec["file"]
    check = spec.get("check", "line_count")

    if check == "write_file":
        run_write(tid, path, spec.get("content", ""))
        return

    if check == "screenshot":
        run_screenshot(tid, path)
        return

    # 未知 check 一律 unverifiable，绝不降级成 PASS
    if check not in CHECKS:
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    :", check)
        print("磁盘真值: （未知 check 类型，无法复算）")
        print("MCP 回复: （未查询，拒绝在无法复算时采信 MCP）")
        print("判定    : UNVERIFIABLE")
        record(tid, path, "", "unknown check: " + check, "unverifiable")
        sys.exit(3)

    # 读护栏：动手前先比对 policy.json 的 allow_read；越界直接 REFUSED，MCP 调用 0
    try:
        roots = load_policy().get("allow_read", [])
    except Exception as e:
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    :", check)
        print("判定    : FAIL")
        print("原因    : 读取 policy.json 失败，拒绝读取：%s" % e)
        record(tid, path, "", "policy error: %s" % e, "FAIL")
        sys.exit(2)

    if not within_roots(path, roots):
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    :", check)
        print("白名单  :", roots)
        print("MCP 调用: 0（路径越界，门内不接触执行层）")
        print("判定    : REFUSED")
        record(tid, path, "", "REFUSED: path outside allow_read", "REFUSED")
        sys.exit(3)

    ps_fn, py_fn, is_ok_path = CHECKS[check]

    post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "run_task", "version": "1.0"}}})
    post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
    tools = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                  "params": {}})["result"]["tools"]
    tool = next((t["name"] for t in tools if "shell" in t["name"].lower()), None)
    if not tool:
        sys.exit("没有 shell 工具：%s" % [t["name"] for t in tools])

    resp = resp_of(call(tool, {"command": ps_fn(path)}))

    if is_ok_path(path):
        truth = py_fn(path)                      # 本地独立复算，不采信 MCP
        try:
            got = int(resp.split()[0])
            ok = got == truth
        except Exception:
            ok = False
    else:
        truth = None
        ok = False

    print("任务    :", tid)
    print("文件    :", path)
    print("校验    :", check)
    print("磁盘真值:", truth if truth is not None else "（路径不存在）")
    print("MCP 回复:", resp[:100])
    print("判定    :", "PASS" if ok else "FAIL")

    record(tid, path, "" if truth is None else truth, resp, "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 2)

if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--verify-png":
        sys.exit(verify_png_cli(sys.argv[2]))
    main()
