import json, sys, csv, os, urllib.request, urllib.error, base64, hashlib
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

def call(tool, args):
    r = post({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": tool, "arguments": args}})
    if r.get("error"):
        sys.exit("工具报错：%s" % r["error"])
    return "".join(c.get("text", "") for c in r["result"].get("content", []))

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

def main():
    spec = json.load(open(sys.argv[1], encoding="utf-8"))
    tid, path = spec["id"], spec["file"]
    check = spec.get("check", "line_count")

    if check == "write_file":
        run_write(tid, path, spec.get("content", ""))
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

main()
