import json, sys, urllib.request, urllib.error

from mcp_auth import auth_header

MCP = "http://127.0.0.1:8000/mcp"
FILE = r"D:\调度器\_probe.txt"
BAD  = r"D:\调度器\_不存在.txt"
SID  = {"v": None}

def post(payload, timeout=90):
    h = {"Content-Type": "application/json",
         "Accept": "application/json, text/event-stream"}
    h.update(auth_header())
    if SID["v"]:
        h["mcp-session-id"] = SID["v"]
    req = urllib.request.Request(MCP, json.dumps(payload).encode(), h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            sid, raw = r.headers.get("mcp-session-id"), r.read().decode("utf-8","replace")
    except urllib.error.HTTPError as e:
        sys.exit("HTTP %s  %s" % (e.code, e.read().decode("utf-8","replace")[:400]))
    if sid:
        SID["v"] = sid
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    if not raw.strip():
        return None
    buf = [l[5:].strip() for blk in raw.split("\n\n")
           for l in blk.splitlines() if l.startswith("data:") and l[5:].strip()]
    for s in reversed(buf or [raw.strip()]):
        try: return json.loads(s)
        except Exception: pass
    sys.exit("响应不是 JSON：\n" + raw[:800])

def call(tool, args, rid):
    r = post({"jsonrpc":"2.0","id":rid,"method":"tools/call",
              "params":{"name":tool,"arguments":args}})
    if r.get("error"):
        sys.exit("工具报错：%s" % r["error"])
    return "".join(c.get("text","") for c in r["result"].get("content", []))

def response_value(s):
    for line in s.splitlines():
        if line.startswith("Response:"):
            return line.split(":", 1)[1].strip()
    return s.strip()

def main():
    post({"jsonrpc":"2.0","id":1,"method":"initialize","params":{
        "protocolVersion":"2025-03-26","capabilities":{},
        "clientInfo":{"name":"probe1","version":"1.0"}}})
    post({"jsonrpc":"2.0","method":"notifications/initialized","params":{}})

    tl = post({"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}})
    names = [t["name"] for t in tl["result"]["tools"]]
    tool = next((n for n in names if "shell" in n.lower()), None)
    if not tool:
        sys.exit("没有 shell 类工具，实际：%s" % names)
    print("工具数 %d，使用 %s" % (len(names), tool))

    # 写测试文件：4 行，无空行，纯 ASCII，避开编码问题
    open(FILE, "w", encoding="utf-8", newline="\n").write(
        "alpha\nbeta\ngamma\ndelta\n")

    truth = len(open(FILE, encoding="utf-8").read().splitlines())
    got_raw = call(tool, {"command": "(Get-Content -LiteralPath '%s').Count" % FILE}, 3)
    got = response_value(got_raw)
    print("程序算的行数 :", truth)
    print("MCP 报的行数 :", got)

    bad_cmd = ("try { (Get-Content -LiteralPath '%s' -ErrorAction Stop).Count } "
               "catch { Write-Output (\"ERROR: \" + $_.Exception.Message) }") % BAD
    bad_raw = call(tool, {"command": bad_cmd}, 4)
    bad = response_value(bad_raw)
    print("反例（不存在）:", bad[:160])

    ok = False
    try:
        ok = int(got) == truth
    except Exception:
        pass
    fake = "不存在" not in bad and "Cannot find" not in bad and "无法" not in bad
    print("\n判据1 数字对齐 :", "PASS" if ok else "FAIL")
    print("判据2 反例真报错:", "FAIL（假执行）" if fake else "PASS")
    sys.exit(0 if (ok and not fake) else 2)

main()


