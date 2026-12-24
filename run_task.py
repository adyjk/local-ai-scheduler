import json, sys, csv, os, urllib.request, urllib.error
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

def main():
    spec = json.load(open(sys.argv[1], encoding="utf-8"))
    tid, path = spec["id"], spec["file"]
    check = spec.get("check", "line_count")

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
