# -*- coding: utf-8 -*-
"""D:\\调度器 一命令全验：python selftest.py
八条判据逐条真实执行，输出一张表；每条实际输出追加进 ledger.csv。
全绿退出 0，任一红退出 2。不 import run_task.py，只通过 subprocess 验真实进程退出码。
"""
import csv
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
MCP = "http://127.0.0.1:8000/mcp"
LEDGER = os.path.join(BASE, "ledger.csv")
RUN_TASK = os.path.join(BASE, "run_task.py")
TASKS = os.path.join(BASE, "tasks")
INBOX = os.path.join(BASE, "inbox")
DONE = os.path.join(BASE, "done")
WATCH_LOG = os.path.join(BASE, "watch.log")
LAST_RUN = os.path.join(BASE, "selftest_last_run.txt")

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def one_line(s, limit=360):
    t = " | ".join(x.strip() for x in str(s).replace("\r", "\n").splitlines() if x.strip())
    return t[:limit]


def append_ledger(idx, target, criterion, actual, ok):
    new = not os.path.exists(LEDGER)
    with open(LEDGER, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["ts", "task", "file", "truth", "mcp", "verdict"])
        w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "selftest#%d" % idx, target, criterion,
                    one_line(actual), "PASS" if ok else "RED"])


def run_task(name):
    p = os.path.join(TASKS, name)
    r = subprocess.run(
        [sys.executable, "-X", "utf8", RUN_TASK, p],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=90)
    out = (r.stdout or "") + (r.stderr or "")
    fields = {}
    for line in (r.stdout or "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            fields[k.strip()] = v.strip()
    return r.returncode, out, fields


def check1_mcp():
    sid = {"v": None}

    def post(payload):
        h = {"Content-Type": "application/json",
             "Accept": "application/json, text/event-stream"}
        if sid["v"]:
            h["mcp-session-id"] = sid["v"]
        req = urllib.request.Request(MCP, json.dumps(payload).encode(), h, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            s = r.headers.get("mcp-session-id")
            raw = r.read().decode("utf-8", "replace")
        if s:
            sid["v"] = s
        raw = raw.replace("\r\n", "\n").replace("\r", "\n")
        if not raw.strip():
            return None
        buf = [l[5:].strip() for blk in raw.split("\n\n")
               for l in blk.splitlines() if l.startswith("data:") and l[5:].strip()]
        for x in reversed(buf or [raw.strip()]):
            try:
                return json.loads(x)
            except Exception:
                pass
        raise RuntimeError("响应不是 JSON: " + raw[:200])

    try:
        init = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "selftest", "version": "1.0"}}})
        post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        tl = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = tl["result"]["tools"]
        names = [t.get("name", "") for t in tools]
        shell = next((n for n in names
                      if any(k in n.lower() for k in ("shell", "powershell", "cmd"))), None)
        ok = bool(init and init.get("result")) and len(names) > 0 and shell is not None
        actual = "handshake=ok; tools=%d; shell=%s" % (len(names), shell or "无")
    except Exception as e:
        ok = False
        actual = "握手失败: %s: %s" % (type(e).__name__, e)
    return ok, "MCP", "MCP握手成功/工具>0/存在shell类工具", actual


def check2_a():
    rc, out, f = run_task("a.json")
    actual = "exit=%d; 判定=%s; 磁盘真值=%s; MCP=%s" % (
        rc, f.get("判定", "?"), f.get("磁盘真值", "?"), f.get("MCP 回复", "?"))
    ok = rc == 0 and f.get("判定") == "PASS"
    return ok, "tasks/a.json", "a.json → PASS, exit=0", actual


def check3_b():
    rc, out, f = run_task("b.json")
    mcp = f.get("MCP 回复", "")
    actual = "exit=%d; 判定=%s; MCP=%s" % (rc, f.get("判定", "?"), mcp[:120])
    ok = rc == 2 and f.get("判定") == "FAIL" and "ERROR" in mcp
    return ok, "tasks/b.json", "b.json → FAIL, exit=2, MCP含ERROR", actual


def check4_c():
    rc, out, f = run_task("c.json")
    truth_s, mcp_s = f.get("磁盘真值", ""), f.get("MCP 回复", "")
    try:
        truth = int(truth_s.split()[0])
        got = int(mcp_s.split()[0])
        equal = truth == got
    except Exception:
        truth = got = None
        equal = False
    ok = rc == 0 and f.get("判定") == "PASS" and equal
    actual = "exit=%d; 磁盘真值=%s; MCP=%s; 判定=%s; 两边相等=%s" % (
        rc, truth_s or "?", mcp_s or "?", f.get("判定", "?"), equal)
    return ok, "tasks/c.json", "c.json → PASS, 字符数两边相等", actual


def check5_d():
    rc, out, f = run_task("d.json")
    truth_s, mcp_s = f.get("磁盘真值", ""), f.get("MCP 回复", "")
    try:
        truth = int(truth_s.split()[0])
        got = int(mcp_s.split()[0])
        equal = truth == got
    except Exception:
        truth = got = None
        equal = False
    ok = rc == 0 and f.get("判定") == "PASS" and equal
    actual = "exit=%d; 磁盘真值=%s; MCP=%s; 判定=%s; 两边相等=%s" % (
        rc, truth_s or "?", mcp_s or "?", f.get("判定", "?"), equal)
    return ok, "tasks/d.json", "d.json → PASS, 条目数两边相等", actual


def check6_e():
    rc, out, f = run_task("e.json")
    ok = rc == 3 and "unverifiable" in out.lower()
    actual = "exit=%d; 判定=%s; check=%s" % (
        rc, f.get("判定", "?"), f.get("校验", "?"))
    return ok, "tasks/e.json", "e.json → exit=3, unverifiable", actual


def _pid_for_port(port):
    try:
        r = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True,
                           text=True, encoding="mbcs", errors="replace", timeout=8)
        for line in r.stdout.splitlines():
            parts = line.split()
            if (len(parts) >= 5 and parts[0].upper() == "TCP"
                    and parts[1].endswith(":%d" % port)
                    and parts[3].upper() == "LISTENING"):
                return parts[4]
    except Exception:
        pass
    return None


def _proc_name(pid):
    if not pid:
        return ""
    try:
        r = subprocess.run(["tasklist", "/FI", "PID eq %s" % pid, "/FO", "CSV", "/NH"],
                           capture_output=True, text=True, encoding="mbcs",
                           errors="replace", timeout=8)
        row = next(csv.reader([r.stdout.strip().splitlines()[0]]), [])
        return row[0] if row else ""
    except Exception:
        return ""


def check7_watch():
    os.makedirs(INBOX, exist_ok=True)
    os.makedirs(DONE, exist_ok=True)
    name = "selftest7_%s.json" % time.strftime("%H%M%S")
    src = os.path.join(TASKS, "a.json")
    dst_in = os.path.join(INBOX, name)
    dst_done = os.path.join(DONE, name)
    log_before = os.path.getsize(WATCH_LOG) if os.path.exists(WATCH_LOG) else 0
    shutil.copyfile(src, dst_in)
    t0 = time.perf_counter()
    moved = False
    while time.perf_counter() - t0 < 8.0:
        if os.path.exists(dst_done) and not os.path.exists(dst_in):
            moved = True
            break
        time.sleep(0.05)
    elapsed = time.perf_counter() - t0
    time.sleep(0.15)
    new_log = ""
    if os.path.exists(WATCH_LOG):
        with open(WATCH_LOG, "rb") as f:
            f.seek(log_before)
            new_log = f.read().decode("utf-8", "replace")
    block = []
    lines = new_log.splitlines()
    for i, line in enumerate(lines):
        if ("[%s]" % name) in line:
            block = [line]
            for nxt in lines[i + 1:]:
                if re.search(r"\[[^\]]+\]\s+exit=\d+", nxt) or "watcher 启动" in nxt:
                    break
                if nxt.strip():
                    block.append(nxt)
            break
    body = block[1:] if block else []
    has_verdict = any("判定" in x for x in body)
    has_pass = any("PASS" in x for x in body)
    log_ok = len(body) >= 4 and has_verdict and has_pass
    ok = moved and elapsed <= 2.0 and log_ok
    if not moved:
        actual = "8s 内未移入 done\\; 日志匹配=%s" % bool(block)
        if os.path.exists(dst_in):
            try:
                os.remove(dst_in)
            except Exception:
                pass
    else:
        actual = "移入 done\\ 用时=%.2fs; watch.log 判定行数=%d; 含判定=%s; 含PASS=%s" % (
            elapsed, len(body), has_verdict, has_pass)
    return ok, "inbox/selftest7", "inbox卡2s内进done且watch.log有判定", actual


def check8_ports():
    def is_open(port):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.8):
                return True
        except OSError:
            return False

    states = {}
    for p in (8000, 8766, 11435):
        states[p] = "通" if is_open(p) else "不通"
    pid8765 = _pid_for_port(8765) if is_open(8765) else None
    if pid8765:
        owner = _proc_name(pid8765)
        states[8765] = "冲突(%s pid=%s)" % (owner or "未知", pid8765)
        conflict_ok = True
    else:
        states[8765] = "未报冲突(空闲)"
        conflict_ok = False
    ok = all(states[p] == "通" for p in (8000, 8766, 11435)) and conflict_ok
    actual = "8000=%s; 8766=%s; 11435=%s; 8765=%s" % (
        states[8000], states[8766], states[11435], states[8765])
    return ok, "ports", "端口表:8000/8766/11435通,8765冲突", actual


CHECKS = [
    (1, check1_mcp),
    (2, check2_a),
    (3, check3_b),
    (4, check4_c),
    (5, check5_d),
    (6, check6_e),
    (7, check7_watch),
    (8, check8_ports),
]


def main():
    rows = []
    for idx, fn in CHECKS:
        try:
            ok, target, criterion, actual = fn()
        except Exception as e:
            ok, target, criterion, actual = False, "?", "判据%d 执行异常" % idx, "%s: %s" % (type(e).__name__, e)
        rows.append((idx, criterion, ok, actual))
        append_ledger(idx, target, criterion, actual, ok)

    out = []
    out.append("===== D:\\调度器 selftest · 八条判据 =====")
    out.append("时间: %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    out.append("%-3s | %-34s | %-4s | %s" % ("#", "判据", "结果", "实际输出"))
    out.append("-" * 118)
    greens = 0
    for idx, criterion, ok, actual in rows:
        if ok:
            greens += 1
        out.append("%-3d | %-34s | %-4s | %s" % (
            idx, criterion, "绿" if ok else "红", one_line(actual, 200)))
    reds = len(rows) - greens
    out.append("-" * 118)
    out.append("汇总: %d 绿 / %d 红; exit=%d" % (greens, reds, 0 if reds == 0 else 2))
    text = "\n".join(out)
    print(text)
    try:
        with open(LAST_RUN, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    except Exception:
        pass
    return 0 if reds == 0 else 2


if __name__ == "__main__":
    sys.exit(main())