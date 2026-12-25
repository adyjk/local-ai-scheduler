import json, sys, csv, os, re, subprocess, urllib.request, urllib.error, base64, hashlib, time, ctypes
from ctypes import wintypes
from datetime import datetime

from task_card import validate_card, CardError, card_sha256
from web_verdict import judge_web_facts
import failure_codes
import telemetry

MCP = "http://127.0.0.1:8000/mcp"
BASE = os.path.dirname(os.path.abspath(__file__))
LEDGER = os.path.join(BASE, "ledger.csv")
SID = {"v": None}
START = time.perf_counter()
CTX = {"task": "", "check": "", "file": "", "card_sha": "", "event_written": False}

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

def record(tid, path, truth, mcp, verdict, code=None, claimed=None, executor="run_task"):
    v = str(verdict or "").upper()
    if v != "PASS" and not code:
        code = "UNEXPECTED_ERROR"
    new = not os.path.exists(LEDGER)
    with open(LEDGER, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["ts", "task", "file", "truth", "mcp", "verdict"])
        w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M:%S"), tid, path,
                    truth, mcp[:300].replace("\n", " "), verdict])
    try:
        telemetry.emit(task=tid, file=path, check=CTX.get("check", ""), verdict=v,
                       code=code, duration_ms=telemetry.elapsed_ms(START),
                       truth=truth, detail=mcp, executor=executor,
                       claimed=claimed, card_sha=CTX.get("card_sha", ""))
    except Exception as e:
        print("埋点失败:", e)
    CTX["event_written"] = True
    meta = failure_codes.describe("OK" if v == "PASS" else code)
    print("原因码  : %s" % meta["code"])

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
        record(tid, path, "", "policy error: %s" % e, "FAIL", code="POLICY_ERROR")
        sys.exit(2)

    if not within_roots(path, roots):
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    : write_file")
        print("白名单  :", roots)
        print("MCP 调用: 0（路径越界，门内不接触执行层）")
        print("判定    : REFUSED")
        record(tid, path, "", "REFUSED: path outside allow_write", "REFUSED", code="PATH_DENIED")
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

    record(tid, path, len(data) if data is not None else 0, reply,
           "PASS" if ok else "FAIL",
           code=None if ok else "WRITE_VERIFY_MISMATCH")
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

def parse_declared_size(text):
    # MCP 降采样时打印 Screenshot Original Size: (W,H)，未降采样时打印 Screenshot Size: (W,H)
    m = re.search(r"Screenshot(?:\s+Original)?\s+Size:\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None

def wmi_display_sizes():
    # Win32_VideoController 的当前模式来自显卡驱动，Session 0 也能读，作为 4b 的跨会话真值
    ps = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    script = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
              "$ErrorActionPreference='Stop'; "
              "Get-CimInstance Win32_VideoController | ForEach-Object { "
              "$w=[int]$_.CurrentHorizontalResolution; $h=[int]$_.CurrentVerticalResolution; "
              "if ($w -gt 0 -and $h -gt 0) { Write-Output ('{0}x{1}' -f $w, $h) } }")
    try:
        r = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", script],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=20,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return []
    found = set()
    if r.returncode == 0:
        for line in (r.stdout or "").splitlines():
            m = re.match(r"^\s*(\d+)\s*x\s*(\d+)\s*$", line)
            if m:
                w, h = int(m.group(1)), int(m.group(2))
                if w > 0 and h > 0:
                    found.add((w, h))
    return sorted(found)

def format_sizes(sizes):
    return "[" + ", ".join("%dx%d" % s for s in sizes) + "]"

def verify_png(path, declared=None):
    """本地独立复算：>10KB、PNG 签名、IHDR 宽高 >0、4a IHDR==MCP自报、4b IHDR∈WMI显卡当前分辨率。
    declared（MCP 响应的 Original Size）缺失或 WMI 为空时判 UNVERIFIABLE，不猜；EnumDisplayMonitors 只作本会话参考打印。"""
    info = {"exists": os.path.isfile(path), "size": 0, "sig_ok": False,
            "width": 0, "height": 0, "declared": declared,
            "wmi": wmi_display_sizes(), "monitors": monitor_sizes(),
            "reasons": [], "unverifiable": []}
    if not info["exists"]:
        info["reasons"].append("文件不存在")
        info["verdict"] = "FAIL"
        return False, info
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        info["reasons"].append("读取失败: %s" % e)
        info["verdict"] = "FAIL"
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
        w, h = info["width"], info["height"]
        if w <= 0 or h <= 0:
            info["reasons"].append("宽高必须 > 0")
        else:
            if declared is None:
                info["unverifiable"].append("MCP 响应里没有自报尺寸 declared，4a 无法核对")
            elif (w, h) != declared:
                info["reasons"].append("IHDR %dx%d != declared %dx%d" % (w, h, declared[0], declared[1]))
            if not info["wmi"]:
                info["unverifiable"].append("WMI Win32_VideoController 分辨率集合为空，4b 无法核对")
            elif (w, h) not in info["wmi"]:
                info["reasons"].append("IHDR %dx%d 不在 WMI 显卡当前分辨率集合 %s" % (w, h, format_sizes(info["wmi"])))
    else:
        info["reasons"].append("缺少 IHDR")
    if info["reasons"]:
        info["verdict"] = "FAIL"
    elif info["unverifiable"]:
        info["verdict"] = "UNVERIFIABLE"
    else:
        info["verdict"] = "PASS"
    return (info["verdict"] == "PASS"), info

def png_failure_code(info):
    """把 PNG 校验的 FAIL/UNVERIFIABLE 映射到固定失败码。"""
    if info["verdict"] == "PASS":
        return None
    if info["verdict"] == "UNVERIFIABLE":
        return "VERIFY_UNVERIFIABLE"
    reasons = " ".join(info.get("reasons", []))
    if "declared" in reasons or "WMI" in reasons:
        return "IMAGE_SIZE_MISMATCH"
    return "IMAGE_INVALID"

def print_png_info(info):
    declared = info["declared"]
    print("MCP自报  :", "%dx%d" % declared if declared else "（未提供）")
    print("WMI 集合 :", format_sizes(info["wmi"]))
    print("本会话显示器(仅参考):", format_sizes(info["monitors"]))
    if info["reasons"]:
        print("原因    :", "; ".join(info["reasons"]))
    if info["unverifiable"]:
        print("无法核对:", "; ".join(info["unverifiable"]))

def verify_png_cli(path):
    ok, info = verify_png(path)
    print("文件    :", path)
    print("存在    :", info["exists"])
    print("字节数  :", info["size"])
    print("PNG 签名:", "ok" if info["sig_ok"] else "BAD")
    print("宽高    : %s x %s" % (info["width"], info["height"]))
    print_png_info(info)
    print("判定    :", info["verdict"])
    return 0 if info["verdict"] == "PASS" else (2 if info["verdict"] == "FAIL" else 3)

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
        record(tid, path, "", "policy error: %s" % e, "FAIL", code="POLICY_ERROR")
        sys.exit(2)

    if not within_roots(path, roots):
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    : screenshot")
        print("白名单  :", roots)
        print("MCP 调用: 0（路径越界，门内不接触执行层）")
        print("判定    : REFUSED")
        record(tid, path, "", "REFUSED: path outside allow_write", "REFUSED", code="PATH_DENIED")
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
        record(tid, path, "", "no Screenshot tool", "FAIL", code="MCP_TOOL_MISSING")
        sys.exit(2)

    t0 = time.time()
    content = call_content(shot, {}, timeout=180)
    elapsed = time.time() - t0
    img = next((c for c in content if c.get("type") == "image"), None)
    text_meta = "\n".join(c.get("text", "") for c in content if c.get("type") == "text")
    declared = parse_declared_size(text_meta)
    if not img or not img.get("data"):
        texts = "".join(c.get("text", "") for c in content)[:100]
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    : screenshot")
        print("MCP 工具:", shot)
        print("判定    : FAIL")
        print("原因    : 返回值没有 image content：%s" % (texts or "（空）"))
        record(tid, path, "", "no image content: " + texts, "FAIL", code="IMAGE_MISSING")
        sys.exit(2)

    try:
        raw = base64.b64decode(img["data"], validate=True)
    except Exception as e:
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    : screenshot")
        print("判定    : FAIL")
        print("原因    : image base64 解码失败：%s" % e)
        record(tid, path, "", "base64 decode failed: %s" % e, "FAIL", code="IMAGE_DECODE_FAILED")
        sys.exit(2)

    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, path)

    ok, info = verify_png(path, declared)
    print("任务    :", tid)
    print("文件    :", path)
    print("校验    : screenshot")
    print("MCP 工具:", shot)
    print("MCP 耗时: %.3f 秒" % elapsed)
    print("MCP 图片: mime=%s base64=%d 字符" % (img.get("mimeType", ""), len(img["data"])))
    print("落盘字节:", info["size"])
    print("PNG 签名:", "ok" if info["sig_ok"] else "BAD")
    print("宽高    : %s x %s" % (info["width"], info["height"]))
    print_png_info(info)
    print("判定    :", info["verdict"])
    record(tid, path, "%dx%d %d" % (info["width"], info["height"], info["size"]),
           "mime=%s bytes=%d call=%.3fs" % (img.get("mimeType", ""), info["size"], elapsed),
           info["verdict"], code=png_failure_code(info))
    sys.exit(0 if info["verdict"] == "PASS" else (2 if info["verdict"] == "FAIL" else 3))

def write_web_out(out, spec, data, judge_res):
    """P0-1：判定 PASS 后由 run_task 落盘 out，并读回校验，agent 不再写结果文件。"""
    target = out if os.path.isabs(out) else os.path.join(BASE, out)
    target = os.path.abspath(target)
    titles = data.get("titles")
    if not isinstance(titles, list):
        titles = judge_res["truth"].splitlines() if judge_res["truth"] else []
    titles = [str(x) for x in titles]
    payload = {
        "query": spec.get("input", ""),
        "page": 2,
        "url": data.get("final_page_url") or data.get("final_url") or "",
        "titles": titles,
        "count": len(titles),
        "ts": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
    }
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = target + ".part"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, target)
        with open(target, encoding="utf-8") as f:
            back = json.load(f)
        if back.get("titles") != titles or int(back.get("count", -1)) != len(titles):
            raise ValueError("out readback mismatch: count=%r titles=%r" % (
                back.get("count"), len(back.get("titles") or [])))
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        raise
    return target

def run_web_check(tid, spec, flag, spec_path):
    """网页感知/动作卡：同步起 agent\\cdp_agent.py 子进程，只解析 stdout 最后一行 JSON。
    flag = read / act；agent 负责 CDP+Ollama，run_task 只判三态、记台账。"""
    path = spec.get("file") or spec.get("url", "")
    expect = spec.get("expect", "")
    mode = "web_" + flag
    is_url = bool(spec.get("url"))

    # 读护栏：本地页面路径必须在 allow_read 白名单里；URL 任务交给 agent 按 allow_domains 校验
    if not is_url:
        try:
            roots = load_policy().get("allow_read", [])
        except Exception as e:
            print("任务    :", tid)
            print("文件    :", path)
            print("校验    :", mode)
            print("判定    : FAIL")
            print("原因    : 读取 policy.json 失败，拒绝执行：%s" % e)
            record(tid, path, "", "policy error: %s" % e, "FAIL", code="POLICY_ERROR")
            sys.exit(2)
        if not within_roots(path, roots):
            print("任务    :", tid)
            print("文件    :", path)
            print("校验    :", mode)
            print("白名单  :", roots)
            print("MCP 调用: 0（路径越界，门内不接触执行层）")
            print("判定    : REFUSED")
            record(tid, path, "", "REFUSED: web path outside allow_read", "REFUSED", code="PATH_DENIED")
            sys.exit(3)

    # 写护栏：out 必须在 allow_write 内；越界时连 agent 都不启动
    if spec.get("out") is not None:
        try:
            wroots = load_policy().get("allow_write", [])
        except Exception as e:
            print("任务    :", tid)
            print("文件    :", path)
            print("校验    :", mode)
            print("判定    : FAIL")
            print("原因    : 读取 policy.json 失败，拒绝写出 out：%s" % e)
            record(tid, path, "", "policy error: %s" % e, "FAIL", code="POLICY_ERROR")
            sys.exit(2)
        if not within_roots(spec.get("out"), wroots):
            print("任务    :", tid)
            print("文件    :", path)
            print("校验    :", mode)
            print("白名单  :", wroots)
            print("MCP 调用: 0（out 路径越界，门内不接触执行层）")
            print("判定    : REFUSED")
            record(tid, path, "", "REFUSED: out path outside allow_write", "REFUSED",
                   code="PATH_DENIED")
            sys.exit(3)

    agent_py = os.path.join(BASE, "agent", "cdp_agent.py")
    result_path = os.path.join(BASE, "done", tid + ".result.json")
    cmd = [sys.executable, agent_py, "--" + flag, "--spec", os.path.abspath(spec_path),
           "--result", result_path]
    print("任务    :", tid)
    print("文件    :", path)
    print("校验    :", mode)
    print("期望值  :", repr(expect))
    print("子进程  :", " ".join(cmd))
    t0 = time.time()
    try:
        r = subprocess.run(cmd, cwd=BASE, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=110)
    except subprocess.TimeoutExpired:
        print("判定    : UNVERIFIABLE")
        print("原因    : agent 超时 110s，已按超时处理（非 FAIL）")
        record(tid, path, expect, "agent timeout 110s", "UNVERIFIABLE", code="AGENT_TIMEOUT")
        sys.exit(3)
    except Exception as e:
        print("判定    : UNVERIFIABLE")
        print("原因    : 子进程启动失败：%r" % (e,))
        record(tid, path, expect, "subprocess error: %r" % (e,), "UNVERIFIABLE",
               code="AGENT_START_FAILED")
        sys.exit(3)
    elapsed = time.time() - t0
    if r.stderr.strip():
        print("--- agent stderr ---")
        print(r.stderr.strip()[:6000])
        print("--------------------")

    data = None
    lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    if lines:
        try:
            data = json.loads(lines[-1])
        except Exception:
            data = None
    if data is None:
        print("agent退出:", r.returncode, "耗时=%.2fs" % elapsed)
        print("原因    : 无法解析 agent stdout 最后一行 JSON")
        print("判定    : UNVERIFIABLE")
        record(tid, path, expect, "bad agent stdout: %s" % (r.stdout or "")[-120:],
               "UNVERIFIABLE", code="AGENT_BAD_OUTPUT")
        sys.exit(3)
    exec_status = str(data.get("exec_status") or "").upper()
    if exec_status == "REFUSED":
        print("agent退出:", r.returncode, "耗时=%.2fs" % elapsed)
        reason = str(data.get("error") or data.get("reason") or data)
        print("原因    :", reason)
        print("判定    : REFUSED")
        low = reason.lower()
        code = "DOMAIN_DENIED" if ("domain" in low or "allow_domains" in low or "blocked" in low) else "AGENT_REFUSED"
        record(tid, path, expect, reason or "REFUSED", "REFUSED", code=code, claimed="REFUSED")
        sys.exit(3)
    if exec_status == "UNVERIFIABLE":
        print("agent退出:", r.returncode, "耗时=%.2fs" % elapsed)
        reason = str(data.get("error") or data.get("reason") or data)
        print("原因    :", reason)
        print("判定    : UNVERIFIABLE")
        record(tid, path, expect, "agent UNVERIFIABLE: %s" % reason,
               "UNVERIFIABLE", code="AGENT_UNVERIFIABLE", claimed="UNVERIFIABLE")
        sys.exit(3)
    if exec_status != "OK" or r.returncode != 0:
        print("agent退出:", r.returncode, "耗时=%.2fs" % elapsed)
        print("原因    : agent 未返回合法 exec_status=OK（exec_status=%r, 退出=%s）"
              % (exec_status, r.returncode))
        print("判定    : UNVERIFIABLE")
        record(tid, path, expect,
               "invalid agent protocol: exec_status=%r exit=%s" % (exec_status, r.returncode),
               "UNVERIFIABLE", code="AGENT_BAD_OUTPUT", claimed=data.get("status"))
        sys.exit(3)

    oracle = spec.get("oracle", "structure" if (spec.get("url") and flag == "act") else "exact")
    got = data.get("hint") if flag == "read" else data.get("got")
    got = "" if got is None else str(got)
    picked = data.get("picked") or {}
    pick_txt = "pick=%s label=%s" % (picked.get("pick"), picked.get("label"))

    # P0-1：判定权在 run_task（web_verdict），agent 只回事实
    judge = judge_web_facts(spec, flag, data)
    verdict = judge["verdict"]
    reason = judge["reason"]
    if verdict == "PASS" and flag == "act" and spec.get("out"):
        try:
            out_path = write_web_out(spec["out"], spec, data, judge)
            reason = (reason + "; out=" + out_path).strip("; ")
        except Exception as e:
            verdict = "UNVERIFIABLE"
            judge["ok"] = False
            judge["code"] = "WRITE_VERIFY_MISMATCH"
            reason = "out write failed: %r" % (e,)

    print("agent读回:", repr(got))
    if oracle == "pagination":
        print("选中候选:", pick_txt, "role=", picked.get("role"))
    if oracle in ("titles", "structure", "pagination"):
        print("agent事实:", "exec_status=", exec_status,
              "stop_reason=", data.get("stop_reason"),
              "page_loaded=", data.get("page_loaded"),
              "title=", repr(data.get("page_title", "")),
              "titles=", data.get("count", len(data.get("titles") or [])))
    print("agent退出:", r.returncode, "耗时=%.2fs" % elapsed)
    print("详情    :", data.get("result") or result_path)
    print("判定    :", verdict)
    if verdict != "PASS":
        print("原因    :", reason)
    if judge.get("claimed") is not None:
        print("agent自报:", judge["claimed"], " 假绿:",
              "true" if judge.get("false_green") else "false")
    ledger_val = judge["truth"] or got
    if oracle == "pagination":
        ledger_val = "%s; %s" % (pick_txt, reason or ledger_val)
    record(tid, path, expect, ledger_val, verdict,
           code=None if verdict == "PASS" else judge["code"],
           claimed=judge.get("claimed"))
    sys.exit(0 if verdict == "PASS" else (3 if verdict == "UNVERIFIABLE" else 2))

def card_invalid_exit(raw, spec_path, msg):
    """任务卡不合规：一律 UNVERIFIABLE + CARD_INVALID，不进入执行层。"""
    if not isinstance(raw, dict):
        raw = {}
    tid = raw.get("id") if isinstance(raw.get("id"), str) and raw.get("id") else os.path.basename(spec_path)
    check = raw.get("check", "") if isinstance(raw.get("check"), str) else ""
    path = raw.get("file") or raw.get("url") or spec_path
    CTX.update(task=tid, check=check, file=path, card_sha="")
    print("任务    :", tid)
    print("文件    :", path)
    print("校验    :", check or "（未声明）")
    print("判定    : UNVERIFIABLE")
    print("原因    : 任务卡不符合 schema v1：%s" % msg)
    record(tid, path, "", "schema error: %s" % msg, "UNVERIFIABLE", code="CARD_INVALID")
    sys.exit(3)


def main():
    spec_path = sys.argv[1]
    try:
        with open(spec_path, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:
        card_invalid_exit({}, spec_path, "JSON 读取/解析失败：%s" % e)
        return
    try:
        spec = validate_card(raw)
    except CardError as e:
        card_invalid_exit(raw, spec_path, str(e))
        return

    tid, path = spec["id"], spec.get("file") or spec.get("url", "")
    check = spec["check"]
    CTX.update(task=tid, check=check, file=path, card_sha=card_sha256(spec))

    if check == "write_file":
        run_write(tid, path, spec.get("content", ""))
        return

    if check == "screenshot":
        run_screenshot(tid, path)
        return

    if check == "web_read":
        run_web_check(tid, spec, "read", sys.argv[1])
        return

    if check == "web_act":
        run_web_check(tid, spec, "act", sys.argv[1])
        return

    # 未知 check 一律 unverifiable，绝不降级成 PASS
    if check not in CHECKS:
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    :", check)
        print("磁盘真值: （未知 check 类型，无法复算）")
        print("MCP 回复: （未查询，拒绝在无法复算时采信 MCP）")
        print("判定    : UNVERIFIABLE")
        record(tid, path, "", "unknown check: " + check, "unverifiable", code="CHECK_UNKNOWN")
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
        record(tid, path, "", "policy error: %s" % e, "FAIL", code="POLICY_ERROR")
        sys.exit(2)

    if not within_roots(path, roots):
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    :", check)
        print("白名单  :", roots)
        print("MCP 调用: 0（路径越界，门内不接触执行层）")
        print("判定    : REFUSED")
        record(tid, path, "", "REFUSED: path outside allow_read", "REFUSED", code="PATH_DENIED")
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
        print("任务    :", tid)
        print("文件    :", path)
        print("校验    :", check)
        print("判定    : FAIL")
        print("原因    : 没有 shell 工具：%s" % [t["name"] for t in tools])
        record(tid, path, "", "no shell tool", "FAIL", code="MCP_TOOL_MISSING")
        sys.exit(2)

    resp = resp_of(call(tool, {"command": ps_fn(path)}))

    expected_raw = spec.get("expect")
    expected = None
    if expected_raw not in (None, ""):
        try:
            expected = int(expected_raw)
        except Exception:
            expected = str(expected_raw)

    got = None
    if is_ok_path(path):
        truth = py_fn(path)                      # 本地独立复算，不采信 MCP
        try:
            got = int(resp.split()[0])
            ok = got == truth
            if ok and expected is not None:
                ok = got == expected
        except Exception:
            ok = False
    else:
        truth = None
        ok = False

    print("任务    :", tid)
    print("文件    :", path)
    print("校验    :", check)
    if expected is not None:
        print("期望值  :", expected)
    print("磁盘真值:", truth if truth is not None else "（路径不存在）")
    print("MCP 回复:", resp[:100])
    print("判定    :", "PASS" if ok else "FAIL")
    if not ok and expected is not None and truth is not None and str(truth) != str(expected):
        print("原因    : 期望 vs 实际: 期望 %s，磁盘真值 %s，MCP %s" % (expected, truth, resp[:100]))
    elif not ok and truth is not None and got != truth:
        print("原因    : MCP 与磁盘真值不一致: 磁盘真值 %s，MCP %s" % (truth, resp[:100]))

    record(tid, path, "" if truth is None else truth, resp, "PASS" if ok else "FAIL",
           code=read_failure_code(truth, got, expected))
    sys.exit(0 if ok else 2)


def read_failure_code(truth, got, expected):
    if truth is None:
        return "TARGET_NOT_FOUND"
    if got is None:
        return "MCP_BAD_RESPONSE"
    if got != truth:
        return "BACKREAD_MISMATCH"
    if expected is not None and str(truth) != str(expected):
        return "EXPECT_MISMATCH"
    return "VERIFY_FAIL"


def judge_web_cli(spec_path, payload_path):
    """P0-1 反证入口：只跑判定器，不执行浏览器/不写台账。"""
    try:
        with open(spec_path, encoding="utf-8") as f:
            spec = validate_card(json.load(f))
        with open(payload_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print("判定    : UNVERIFIABLE")
        print("原因    : 读取 spec/payload 失败：%r" % (e,))
        print("原因码  : CARD_INVALID")
        return 3
    flag = "read" if spec.get("check") == "web_read" else "act"
    res = judge_web_facts(spec, flag, data)
    print("任务    :", spec.get("id", ""))
    print("判定    :", res["verdict"])
    print("原因    :", res["reason"])
    print("原因码  :", res["code"] or "OK")
    print("自报    :", res["claimed"] if res["claimed"] is not None else "（无）")
    fg = res.get("false_green")
    print("假绿    :", "true" if fg else ("false" if fg is False else "null"))
    return 0 if res["ok"] else (3 if res["verdict"] == "UNVERIFIABLE" else 2)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--judge-web":
        sys.exit(judge_web_cli(sys.argv[2], sys.argv[3]))
    if len(sys.argv) == 3 and sys.argv[1] == "--verify-png":
        sys.exit(verify_png_cli(sys.argv[2]))
    try:
        main()
    except SystemExit as e:
        if not CTX.get("event_written"):
            raw_code = e.code
            is_int = isinstance(raw_code, int) or raw_code is None
            verdict = "PASS" if raw_code in (0, None) else ("UNVERIFIABLE" if raw_code == 3 else "FAIL")
            msg = "" if raw_code is None else str(raw_code)
            if "HTTP" in msg or "工具报错" in msg or "响应不是 JSON" in msg:
                code = "MCP_BAD_RESPONSE"
            elif "没有 shell 工具" in msg or "MCP 工具表" in msg:
                code = "MCP_TOOL_MISSING"
            elif "超时" in msg or "timed out" in msg.lower():
                code = "MCP_TIMEOUT"
            else:
                code = "UNEXPECTED_ERROR"
            print("判定    :", verdict)
            print("原因    :", msg or "进程提前退出")
            record(CTX.get("task") or os.path.basename(sys.argv[1]), CTX.get("file", ""),
                   "", msg, verdict, code=code if verdict != "PASS" else None)
        raise
    except Exception as e:
        if not CTX.get("event_written"):
            print("判定    : FAIL")
            print("原因    : 未捕获异常：%r" % (e,))
            record(CTX.get("task") or os.path.basename(sys.argv[1]), CTX.get("file", ""),
                   "", "uncaught: %r" % (e,), "FAIL", code="UNEXPECTED_ERROR")
        raise
