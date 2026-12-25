#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""调度员（最小闭环）：读任务书 → 读结果 → 判定通过 / 打回。

约束：
  - 队列状态管理复用 D:\\索引\\data\\queue.py（import 其解析函数 + 子进程调用其命令），不另写一套。
  - 判定只看任务书（inbox block）与结果摘要（outbox/<id>.md），不读任何源码文件。
  - 判定用便宜云端模型（默认 deepseek-chat）；云端不可用 / 预算用尽时退化为规则路由，不阻塞。

命令：
  python dispatch.py run [--stream NAME] [--id ID]
  python dispatch.py check <ID> [--apply] [--verbose]
  python dispatch.py verify-new [--apply]
  python dispatch.py cost [--day YYYY-MM-DD]

check / verify-new 默认只读；只有加 --apply 才写队列状态、判定记录与返工任务 R1。

环境变量：
  DISPATCH_API_KEY / DISPATCH_BASE_URL / DISPATCH_MODEL
  DISPATCH_DAILY_BUDGET_CNY   每日预算（元），默认 2
  DISPATCH_COST_LOG           cost_log.jsonl 路径
  DISPATCH_LOG                运行日志路径
  DISPATCH_VERDICT_DIR        判定明细目录
  DISPATCH_PRICE_IN / _OUT    每百万 token 人民币单价，默认 2 / 8
  QUEUE_INBOX / QUEUE_OUTBOX / QUEUE_LOCK  透传给 queue.py（测试沙箱用）
"""
import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import error, request

DISPATCH_DIR = Path(__file__).resolve().parent
QUEUE_PY = Path(r"D:\索引\data\queue.py")
CLOUD_JSON = Path(r"D:\tools\scheduler_data\cloud.json")

TZ_CN = timezone(timedelta(hours=8))
RED_FLAGS = ("无法验证", "跳过", "未执行", "待补", "未跑", "无法确认")
MAX_RESULT_CHARS = 12000


class CloudError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class BudgetExhausted(Exception):
    pass


def _utf8_stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass


def _load_queue_module():
    """复用 queue.py 的 inbox 解析 / 原子写 / 写锁，避免两套格式实现漂移。"""
    spec = importlib.util.spec_from_file_location("task_queue", str(QUEUE_PY))
    if spec is None or spec.loader is None:
        raise SystemExit("无法加载队列模块：%s" % QUEUE_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


Q = _load_queue_module()


# ---------------------------------------------------------------- 基础
def now_utc():
    return datetime.now(timezone.utc)


def rfc3339(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def today_cn():
    return datetime.now(TZ_CN).strftime("%Y-%m-%d")


def log_path():
    return Path(os.environ.get("DISPATCH_LOG", str(DISPATCH_DIR / "dispatch.log")))


def cost_log_path():
    return Path(os.environ.get("DISPATCH_COST_LOG", str(DISPATCH_DIR / "cost_log.jsonl")))


def verdict_dir():
    return Path(os.environ.get("DISPATCH_VERDICT_DIR", str(DISPATCH_DIR / "verdicts")))


def _log(msg, level="INFO"):
    line = "[%s] %s %s" % (datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S"), level, msg)
    try:
        print(line)
    except UnicodeEncodeError:
        print(line.encode("utf-8", "replace").decode("utf-8", "replace"))
    try:
        p = log_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_config():
    cloud = {}
    try:
        cloud = json.loads(CLOUD_JSON.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return {
        "base": (os.environ.get("DISPATCH_BASE_URL") or cloud.get("base") or
                 "https://api.deepseek.com/v1").rstrip("/"),
        "key": os.environ.get("DISPATCH_API_KEY") or cloud.get("key") or "",
        "model": os.environ.get("DISPATCH_MODEL") or cloud.get("model") or "deepseek-chat",
        "budget": float(os.environ.get("DISPATCH_DAILY_BUDGET_CNY", "2")),
        "price_in": float(os.environ.get("DISPATCH_PRICE_IN", "2")),
        "price_out": float(os.environ.get("DISPATCH_PRICE_OUT", "8")),
        "max_retries": int(os.environ.get("DISPATCH_MAX_RETRIES", "2")),
    }


def _read_jsonl(path):
    rows = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows


def spent_today(path=None):
    path = path or cost_log_path()
    day = today_cn()
    return sum(float(r.get("cost_cny") or 0) for r in _read_jsonl(path)
               if r.get("day") == day)


def record_cost(entry):
    p = cost_log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    entry.setdefault("ts", rfc3339(now_utc()))
    entry.setdefault("day", today_cn())
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- 队列读取
def queue_list(stream):
    cmd = [sys.executable, str(QUEUE_PY), "list"]
    if stream:
        cmd += ["--stream", stream]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          env=os.environ.copy())
    if proc.returncode != 0:
        raise SystemExit("queue.py list 失败（%d）：%s" % (proc.returncode, proc.stderr.strip()))
    try:
        return json.loads(proc.stdout or "[]")
    except ValueError as exc:
        raise SystemExit("queue.py list 输出不是合法 JSON：%s" % exc)


def queue_done(eid, result_path):
    cmd = [sys.executable, str(QUEUE_PY), "done", eid, "--file", str(result_path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          env=os.environ.copy())
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def parse_inbox():
    return Q._parse_inbox(Q._read_inbox_or_die())


def find_entry(entries, eid):
    for e in entries:
        if e["id"] == eid:
            return e
    return None


def read_result(eid):
    p = Q.OUTBOX / (eid + ".md")
    if not p.exists():
        return None, p
    try:
        return p.read_text(encoding="utf-8"), p
    except OSError:
        return None, p


# ---------------------------------------------------------------- 验收点切分
def split_checkpoints(verify):
    text = (verify or "").strip()
    if not text:
        return []
    parts = re.split(r"(?:^|\n)\s*(?:\d+\s*[.、)）]|[-*])\s*|；|;|\n", text)
    out = []
    for p in parts:
        p = p.strip().strip("。.").strip()
        if p:
            out.append(p)
    return out


def _norm(s):
    s = re.sub(r"[\s\u3000]+", "", s or "")
    return s.strip("“”\"'`。；;,.，：:")


# ---------------------------------------------------------------- 验收段解析
# 证据只能来自报告声明的验收段：优先 verify_result，其次 open 里的“验收”小节。
# changed / diff / 代码块不属于验收段，任何来自这些位置的引用都判无效。
CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"
CIRCLED_MAP = {ch: i + 1 for i, ch in enumerate(CIRCLED)}
TOP_FIELD_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):\s*(.*)$")
CN_HEADING_RE = re.compile(r"^\s*[一二三四五六七八九十百]+、")
FENCE_RE = re.compile(r"^\s*```")
CIRCLED_ITEM_RE = re.compile(r"^\s*([%s])\s*" % CIRCLED)
NUM_ITEM_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?(\d{1,2})\s*(?:[.．](?!\d)|[、)）])\s*(?:\*\*)?\s*")
PAREN_ITEM_RE = re.compile(r"^\s*(?:[-*]\s*)?[（(]\s*(\d{1,2})\s*[)）]\s*")
# 复选框条目（- [x] / - [ ]）：没有编号，按出现顺序从 1 起编
CHECK_ITEM_RE = re.compile(r"^\s*[-*]\s*\[[ xX]\]\s*")
# markdown 标题里的中文序号（## 五、验收对照），去掉 # 前缀后再按中文序号识别
MD_CN_HEADING_RE = re.compile(r"^\s*#+\s*[一二三四五六七八九十百]+、")
PATH_RE = re.compile(r"[A-Za-z]:\\[^\s，。；：、（）()\[\]\"'*?]+")
REL_ART_RE = re.compile(
    r"(?:^|(?<=[\s/]))([\w\u4e00-\u9fff][\w\u4e00-\u9fff.\-]*\.(?:png|jpe?g|ply|md))\b")
QUOTED_RE = re.compile(r"[“\"「]([^”\"」]{4,})[”\"」]")
ART_EXTS = (".png", ".jpg", ".jpeg", ".ply", ".md")
NUMERIC_WORD_RE = re.compile(r"(?:exit|hits|elapsed_ms|\d+\s*px|%|ms\b)")


def _label(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return str(n)
    return CIRCLED[n - 1] if 1 <= n <= len(CIRCLED) else "%d" % n


def _fence_flags(lines):
    """逐行标记是否处于 ``` 代码块内（含围栏本身）。"""
    flags = []
    inside = False
    for raw in lines:
        if FENCE_RE.match(raw):
            flags.append(True)
            inside = not inside
            continue
        flags.append(inside)
    return flags


def parse_sections(lines):
    """按列首 field: 切段，返回 {field: {head, body:[行下标], inline}}。"""
    sections = {}
    cur = None
    in_fence = False
    for i, raw in enumerate(lines):
        if FENCE_RE.match(raw):
            in_fence = not in_fence
            if cur is not None:
                sections[cur]["body"].append(i)
            continue
        m = None if in_fence else TOP_FIELD_RE.match(raw)
        if m:
            cur = m.group(1)
            sections.setdefault(cur, {"head": i, "body": [], "inline": m.group(2)})
            continue
        if cur is not None:
            sections[cur]["body"].append(i)
    return sections


def acceptance_zone(lines):
    """返回 (段落名, 行下标列表)。找不到验收段返回 (None, [])。"""
    sections = parse_sections(lines)
    vr = sections.get("verify_result")
    if vr and vr["body"]:
        return "verify_result", list(vr["body"])
    op = sections.get("open")
    if not op:
        return None, []
    body = op["body"]
    start = None
    for k, li in enumerate(body):
        t = lines[li].strip()
        if "验收" in t and (CN_HEADING_RE.match(lines[li]) or t.startswith("验收")
                            or MD_CN_HEADING_RE.match(lines[li])):
            start = k
            break
    if start is None:
        return None, []
    zone = []
    for li in body[start + 1:]:
        if CN_HEADING_RE.match(lines[li]) or MD_CN_HEADING_RE.match(lines[li]):
            break
        zone.append(li)
    return "open/" + lines[body[start]].strip().lstrip("#").strip(), zone


def _item_marker(raw):
    m = CIRCLED_ITEM_RE.match(raw)
    if m:
        return CIRCLED_MAP[m.group(1)], raw[m.end():]
    m = NUM_ITEM_RE.match(raw)
    if m:
        return int(m.group(1)), raw[m.end():]
    m = PAREN_ITEM_RE.match(raw)
    if m:
        return int(m.group(1)), raw[m.end():]
    return None, None


def parse_items(lines, zone):
    """把验收段切成条目，保留每条在原文件中的 1-based 行范围。"""
    items = []
    cur = None
    for li in zone:
        raw = lines[li]
        ordinal, rest = _item_marker(raw)
        if ordinal is None and CHECK_ITEM_RE.match(raw):
            # 复选框无编号：接上一条序号 +1（首条为 1）
            ordinal = (items[-1]["ordinal"] + 1) if items else 1
            rest = raw[CHECK_ITEM_RE.match(raw).end():]
        if ordinal is not None:
            cur = {"ordinal": ordinal, "start": li, "end": li, "lines": [li],
                   "start_body": rest, "body_lines": {li: rest},
                   "text": rest.strip()}
            items.append(cur)
        elif cur is not None:
            cur["end"] = li
            cur["lines"].append(li)
            cur["body_lines"][li] = raw
            cur["text"] += "\n" + raw.strip()
    for it in items:
        it["point"] = it["text"].strip().replace("\n", " ")[:60]
    return items


def _ordinal_issue(items):
    """条目序号是否缺号或重复。"""
    present = {}
    for it in items:
        present[it["ordinal"]] = present.get(it["ordinal"], 0) + 1
    n = max(present) if present else 0
    for i in range(1, n + 1):
        if i not in present:
            return True
    return any(v > 1 for v in present.values())


def _concrete_score(s):
    """具体证据打分：数值 / 路径 / 命令输出 / 引用文案。纯 PASS 之类记 0。"""
    s = (s or "").strip()
    if not s:
        return 0
    if _norm(s).upper() in ("PASS", "通过", "已完成", "DONE", "OK"):
        return 0
    score = 0
    if re.search(r"\d", s):
        score += 2
    if PATH_RE.search(s) or REL_ART_RE.search(s):
        score += 3
    if NUMERIC_WORD_RE.search(s):
        score += 2
    if QUOTED_RE.search(s):
        score += 2
    return score


def _resolve_rel_artifact(token, abs_paths):
    # 1) 由同段绝对路径的文件名前缀推导：
    #    pc10_view_front.png + "_side45.png" -> pc10_view_side45.png
    if token.startswith("_"):
        for p in abs_paths:
            cand = p.parent / (p.stem.rsplit("_", 1)[0] + token)
            try:
                if cand.exists():
                    return cand
            except OSError:
                pass
    # 2) 同目录精确文件名
    for p in abs_paths:
        cand = p.parent / token
        try:
            if cand.exists():
                return cand
        except OSError:
            pass
    # 3) 最后才用通配兜底
    dirs = []
    for p in abs_paths:
        if p.parent not in dirs:
            dirs.append(p.parent)
    for d in dirs:
        try:
            for c in sorted(d.glob("*" + token)):
                if c.exists():
                    return c
        except OSError:
            pass
    return None


def collect_artifacts(text, strict_rel=True):
    """抽取验收条目引用的产物文件（png/jpg/ply/md），检查存在、大小与 mtime。

    strict_rel=False 时只强校验绝对路径；无法解析的裸文件名视为“报告名/提及”，
    不作为产物缺失处理（人话验收用，避免把 T-PC-01/…/10.md 误判成产物）。
    """
    found = {}
    abs_paths = []
    for m in PATH_RE.finditer(text):
        raw = m.group(0).rstrip("\\/.")
        if Path(raw).suffix.lower() in ART_EXTS:
            found.setdefault(raw, Path(raw))
            abs_paths.append(Path(raw))
    for m in REL_ART_RE.finditer(text):
        token = m.group(1)
        resolved = _resolve_rel_artifact(token, abs_paths)
        if resolved is None and not strict_rel:
            continue
        found.setdefault(str(resolved) if resolved else token, resolved)
    out = []
    for key, p in found.items():
        if p is None:
            out.append({"path": key, "exists": False, "size": None, "mtime": None})
            continue
        try:
            st = p.stat()
            out.append({"path": str(p), "exists": True, "size": st.st_size,
                        "mtime": datetime.fromtimestamp(st.st_mtime, TZ_CN).isoformat(timespec="seconds")})
        except OSError:
            out.append({"path": str(p), "exists": False, "size": None, "mtime": None})
    return out


def _status_red(text, word):
    """未完成字样只在“状态位”生效：条目开头或“结论/结果/状态：”之后。"""
    head = (text or "").strip()
    if re.match(r"^(?:[-*]\s*)?(?:结论|结果|状态|验收)?\s*[:：]?\s*"
                + re.escape(word), head):
        return True
    return bool(re.search(r"(?:结论|结果|状态)\s*[:：]\s*" + re.escape(word), head))


# ================================================================ T-20261207-37 真验证判定
# 三态：passed / failed / unverifiable。数字只作比对对象，不作证据。
# 条目的宣称必须落到四类可取证的实体上：index.db 记录、磁盘行/大小/数量、8766 回答、命令退出码。
CODE_DIR = Path(r"D:\索引\app")
INDEX_DB = Path(r"D:\索引\index.db")
ASK_URL = "http://127.0.0.1:8766/ask"
TIMING_TOL_ABS = 0.3
TIMING_TOL_REL = 0.30
_DB_CACHE = {}


def _db_files():
    """index.db 的 {相对名: (status, chunk_count, path)}，按文件名小写索引。"""
    if _DB_CACHE:
        return _DB_CACHE
    try:
        import sqlite3
        con = sqlite3.connect("file:%s?mode=ro" % INDEX_DB.as_posix(), uri=True)
        for path, status, cc in con.execute(
                "select path, status, chunk_count from files"):
            _DB_CACHE[Path(path).name.lower()] = (status, int(cc or 0), path)
        con.close()
    except Exception as exc:                 # 库不可读不该判 pass，交给调用方标 unverifiable
        _DB_CACHE["__error__"] = (str(exc), 0, "")
    return _DB_CACHE


def _code_path(name):
    p = CODE_DIR / name
    return p if p.exists() else None


def _read_lines(p):
    try:
        return p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


def _claims(text):
    """从条目正文抽可取证的宣称：[(kind, payload...)]。抽不到就返回空表。"""
    out = []
    # 1) 显式文件名 + N chunk：“a.py 有 999 chunk”
    for m in re.finditer(r"([A-Za-z0-9_\-]+\.py)[^\n。；]{0,16}?(\d+)\s*chunk", text):
        out.append(("db", m.group(1), int(m.group(2))))
    # 2) “ok / 80 / 19 / 53 / 21” 四连（文件名由 ask/embed/tools/mcp_server 顺序推出）
    names = re.findall(r"ask|embed|tools|mcp_server", text)
    if len(names) >= 4:
        m = re.search(r"ok\s*/\s*(\d+)\s*/\s*(\d+)\s*/\s*(\d+)\s*/\s*(\d+)", text)
        if m:
            for nm, val in zip(names[:4], m.groups()):
                out.append(("db", nm + ".py", int(val)))
    # 3) 行号：第 N 行（文件名取该行号之前最近出现的 .py 名）
    for m in re.finditer(r"第\s*(\d+)\s*行", text):
        ln = int(m.group(1))
        head = text[:m.start()]
        fms = list(re.finditer(r"([A-Za-z0-9_\-]+\.py)", head))
        name = fms[-1].group(1) if fms else ""
        snip = ""
        tail = text[m.end():m.end() + 120]
        qm = re.search(r"[`“\"「]([^`”\"」]{4,})[`”\"」]", tail)
        if qm:
            snip = qm.group(1)
        out.append(("line", name, ln, snip))
    # 4) 文件总数量：app 下的总量宣称可直接数；扫描基线（8660）不可复现
    for m in re.finditer(r"(?:app\s*下|共|总共|一共)[^0-9]{0,6}(\d+)\s*个\s*\.py", text):
        out.append(("count", int(m.group(1)), True))
    for m in re.finditer(r"扫描[^0-9]{0,6}(\d+)\s*个文件", text):
        out.append(("count", int(m.group(1)), False))
    # 5) 耗时 + 引号问句
    if re.search(r"8766|/ask", text):
        for m in re.finditer(r"(\d+\.\d+)\s*(?:s|秒)", text):
            qm = re.search(r"[`“\"「]([^`”\"」]{6,})[`”\"」]", text)
            if qm:
                out.append(("timing", qm.group(1), float(m.group(1))))
                break
    # 6) 可执行命令行（含反引号里的单行命令）
    for raw in text.splitlines():
        for s in [raw.strip().lstrip("-*• ")] + re.findall(r"`([^`]+)`", raw):
            s = s.strip()
            if not re.match(r"(python|py|pwsh|powershell)[\s]", s, re.I):
                continue
            if "D:\\" not in s:
                continue
            if re.search(r"(rm |del |format |shutdown|restart)", s, re.I):
                continue
            out.append(("cmd", s))
    return out


def _verify_claim(c):
    """返回 (ok, measured, note)。ok=False 宣称与事实不符；None 表示这类宣称判不了。"""
    kind = c[0]
    if kind == "db":
        name, want = c[1].lower(), c[2]
        db = _db_files()
        if "__error__" in db:
            return None, "index.db 读不到：%s" % db["__error__"][0], "库不可读"
        rec = db.get(name)
        if not rec:
            if not _code_path(c[1]):
                return False, "库内无此文件，磁盘也没有：%s" % c[1], "文件不存在"
            return None, "库内无记录（磁盘有 %s）" % c[1], "未入库"
        status, cc, _path = rec
        if cc != want:
            return False, "%s 实际 %s/%d chunk" % (c[1], status, cc), "chunk 数不符"
        return True, "%s 实际 %s/%d chunk" % (c[1], status, cc), "一致"
    if kind == "line":
        name, ln, snip = c[1], c[2], c[3]
        if not name:
            return None, "条目没写文件名", "缺文件名"
        p = _code_path(name)
        if not p:
            return False, "磁盘上没有 %s" % name, "文件不存在"
        lines = _read_lines(p)
        if lines is None:
            return None, "%s 读不到" % name, "读取失败"
        if ln < 1 or ln > len(lines):
            return False, "%s 只有 %d 行，宣称第 %d 行" % (name, len(lines), ln), "行号越界"
        actual = lines[ln - 1]
        if snip and _norm(snip)[:30] not in _norm(actual):
            return False, "第 %d 行实际：%s" % (ln, actual.strip()[:80]), "行内容不符"
        return True, "%s 第 %d 行：%s" % (name, ln, actual.strip()[:60]), "行存在"
    if kind == "count":
        want = c[1]
        strict = c[2] if len(c) > 2 else True
        if not strict:
            return None, "宣称 %d，历史扫描基线无法复现（当前实际 15 个）" % want, "基线不可复现"
        got = len([p for p in CODE_DIR.glob("*.py") if p.is_file()])
        if got != want:
            return False, "实际 %d 个 .py" % got, "数量不符"
        return True, "实际 %d 个 .py" % got, "一致"
    if kind == "timing":
        q, want = c[1], c[2]
        t0 = time.time()
        try:
            body = json.dumps({"question": q, "mode": "text", "session_id": ""}).encode("utf-8")
            req = request.Request(ASK_URL, data=body,
                                  headers={"Content-Type": "application/json; charset=utf-8"})
            with request.urlopen(req, timeout=300) as resp:
                json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            return None, "8766 请求失败：%s" % exc, "服务不可用"
        got = time.time() - t0
        tol = max(TIMING_TOL_ABS, TIMING_TOL_REL * want)
        if abs(got - want) > tol:
            return False, "实测 %.3fs，宣称 %.3fs，容差 %.2fs" % (got, want, tol), "耗时超容差"
        return True, "实测 %.3fs（宣称 %.3fs，容差 %.2fs）" % (got, want, tol), "在容差内"
    if kind == "cmd":
        try:
            r = subprocess.run(c[1], shell=True, cwd=str(CODE_DIR.parent),
                               capture_output=True, timeout=180)
        except Exception as exc:
            return None, "命令未跑成：%s" % exc, "执行异常"
        if r.returncode != 0:
            out = (r.stdout + r.stderr).decode("utf-8", "replace").strip()[:160]
            return False, "exit %d：%s" % (r.returncode, out), "命令非零退出"
        return True, "exit 0", "命令成功"
    return None, "未知宣称类型", "不支持"


_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6,
              "七": 7, "八": 8, "九": 9, "十": 10}


def _cn_num(s):
    if not s:
        return 0
    if s == "十":
        return 10
    if s.startswith("十"):
        return 10 + _CN_DIGITS.get(s[1:2], 0)
    if "十" in s:
        a, b = s.split("十", 1)
        return _CN_DIGITS.get(a, 0) * 10 + (_CN_DIGITS.get(b, 0) if b else 0)
    return _CN_DIGITS.get(s, 0)


def _section_by_ordinal(lines, ordinal):
    """取报告里第 N 个中文序号章节（## 二、xxx）的正文，供“见第二节”式引用落地。"""
    if ordinal <= 0:
        return ""
    heads = []
    for i, ln in enumerate(lines):
        m = re.match(r"^\s*#+\s*([一二三四五六七八九十]+)、", ln)
        if m:
            heads.append((_cn_num(m.group(1)), i))
    for k, (num, idx) in enumerate(heads):
        if num != ordinal:
            continue
        end = heads[k + 1][1] if k + 1 < len(heads) else len(lines)
        return "\n".join(lines[idx:end])
    return ""


def verify_item(item, zone_name, lines=None):
    """按条目里的宣称逐条真验证，给出 passed / failed / unverifiable。"""
    text = item["text"]
    row = {"index": item["ordinal"], "label": "第%s条" % _label(item["ordinal"]),
           "point": item["point"], "section": zone_name, "status": "unverifiable",
           "passed": False, "evidence": "", "evidence_line": None,
           "artifacts": [], "claims": [], "reason": ""}
    cl = _claims(text)
    row["claims"] = [c[0] for c in cl]
    if not cl:
        row["reason"] = "条目里没有可取证的事实（命令/行号/库记录/数量/接口耗时），不下判定"
        return row
    results = []
    for c in cl:
        ok, measured, note = _verify_claim(c)
        results.append((c[0], ok, measured, note))
    bad = [r for r in results if r[1] is False]
    unknown = [r for r in results if r[1] is None]
    if bad:
        row["status"] = "failed"
        row["reason"] = "%s：%s" % (bad[0][3], bad[0][2])
        row["evidence"] = bad[0][2]
    elif unknown:
        row["status"] = "unverifiable"
        row["reason"] = "%s：%s" % (unknown[0][3], unknown[0][2])
        row["evidence"] = unknown[0][2]
    else:
        row["status"] = "passed"
        row["passed"] = True
        row["reason"] = "；".join(r[2] for r in results)[:180]
        row["evidence"] = row["reason"]
    row["evidence_line"] = item["lines"][0] + 1 if item.get("lines") else None
    return row


def analyze_item(item, lines, fence, zone_name, status_only_red=False, strict_rel_artifacts=True):
    """单条独立判定：证据必须落在该条目自己的行范围内，且为具体事实。"""
    best_score, best_line, best_text = 0, None, ""
    for li in item["lines"]:
        if fence[li]:
            continue
        raw = item["body_lines"].get(li, lines[li])
        if re.match(r"^\s*[+-]\s+", raw):
            continue  # diff 风格 +/- 行不作为证据
        score = _concrete_score(raw)
        if score > best_score:
            best_score, best_line, best_text = score, li, raw.strip()
    row = {"index": item["ordinal"], "label": "第%s条" % _label(item["ordinal"]),
           "point": item["point"], "section": zone_name,
           "evidence": best_text,
           "evidence_line": (best_line + 1) if best_line is not None else None,
           "artifacts": [], "passed": False, "reason": ""}
    if best_line is None:
        row["reason"] = "条目正文没有具体数值/路径/命令输出/引用文案，不能作为验收证据"
        return row
    red = ([w for w in RED_FLAGS if _status_red(item["text"], w)]
           if status_only_red else [w for w in RED_FLAGS if w in item["text"]])
    if red:
        row["reason"] = "条目含未完成字样：%s" % "、".join(red)
        return row
    artifacts = collect_artifacts(item["text"], strict_rel=strict_rel_artifacts)
    row["artifacts"] = artifacts
    bad = [a for a in artifacts if not a["exists"] or not a["size"]]
    if bad:
        row["reason"] = "引用产物不存在或为空：%s" % "、".join(a["path"] for a in bad)
        return row
    row["passed"] = True
    row["reason"] = "命中具体证据，行号与段落可追溯"
    return row


# ---------------------------------------------------------------- 云端判定
def _post_json(url, key, payload, timeout=60):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = request.Request(url, data=body, headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + key,
    })
    with request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def call_cloud(cfg, system, user, max_retries):
    """返回 (data, elapsed_ms)。失败抛 CloudError(错误码字符串)。"""
    url = cfg["base"] + "/chat/completions"
    payload = {
        "model": cfg["model"],
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    last = "unknown"
    started = time.time()
    for attempt in range(max_retries + 1):
        try:
            data = _post_json(url, cfg["key"], payload)
            return data, int((time.time() - started) * 1000)
        except error.HTTPError as exc:
            code = exc.code
            snippet = ""
            try:
                snippet = exc.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            last = "HTTP %s%s" % (code, (" " + snippet) if snippet else "")
            # 鉴权 / 余额：重试无意义，立即降级
            if code in (401, 403, 402, 4028):
                raise CloudError(str(code), last)
            if attempt < max_retries:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise CloudError(str(code), last)
        except Exception as exc:  # 网络 / 超时 / JSON
            last = "%s: %s" % (type(exc).__name__, str(exc)[:160])
            if attempt < max_retries:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise CloudError("network", last)
    raise CloudError("unknown", last)


SYSTEM_PROMPT = """你是任务验收员，只依据「任务书验收点」和「报告验收段」判断。
给你的信息：
A. 任务书验收点（逐条）。
B. 报告验收段解析出的条目（带序号、行号范围、原文）。changed / diff / 代码块不属于验收段，不能当证据。
规则：
1. 对每个验收点，判断报告验收条目里是否给出了具体事实（数值、路径、命令输出、文件存在、引用文案）足以支撑它。
2. covered_by 必须填写真正支撑该验收点的报告条目序号；找不到就 passed=false。
3. 只出现 PASS/通过/已完成 等字样不算证据；占位（待补充/略/同上）不算证据。
4. 不评价代码质量，不要求额外功能，只核对验收点是否被具体事实支撑。
只输出 JSON：
{"checkpoints":[{"index":1,"passed":true,"covered_by":[1,2],"reason":"中文理由"}],
 "verdict":"pass|fail",
 "summary":"一句中文摘要，说清通过或卡在哪条"}
verdict=pass 仅当所有验收点都有具体事实支撑。"""


def build_user_prompt(task, checkpoints, result_text, items, zone_name):
    head = [
        "任务ID：%s" % task["id"],
        "stream：%s" % task["fields"].get("stream", ""),
        "scope：%s" % task["fields"].get("scope", ""),
        "",
        "任务书验收点（逐条核对）：",
    ]
    for i, cp in enumerate(checkpoints, 1):
        head.append("%d. %s" % (i, cp))
    head.append("")
    head.append("报告验收段：%s" % (zone_name or "未找到"))
    if items:
        for it in items:
            body = it["text"]
            if len(body) > 800:
                body = body[:800] + "…"
            head.append("第%d条（L%d-L%d）：%s"
                        % (it["ordinal"], it["start"] + 1, it["end"] + 1, body))
    else:
        head.append("（没有任何可解析的编号验收条目）")
    head.append("")
    head.append("报告原文（行号从 1 开始，超长已截断）：")
    if len(result_text) > MAX_RESULT_CHARS:
        result_text = result_text[:MAX_RESULT_CHARS] + "\n……（结果过长，已截断）"
    head.append(result_text)
    return "\n".join(head)


def _parse_model_json(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, flags=re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except ValueError:
                pass
    return None


def reconcile(checkpoints, items, item_rows, zone_name, model_obj, judge_checkpoints=True):
    """合并确定性条目判定与模型对验收点的覆盖判断；任一条 fail 则整份 fail。"""
    rows = list(item_rows)
    present = {}
    for it in items:
        present[it["ordinal"]] = present.get(it["ordinal"], 0) + 1
    n = max(present) if present else 0
    for i in range(1, n + 1):
        if i not in present:
            rows.append({"index": i, "label": "第%s条" % _label(i),
                         "point": "（缺失）报告验收第%s条" % _label(i),
                         "section": zone_name, "evidence": "", "evidence_line": None,
                         "artifacts": [], "passed": False,
                         "reason": "报告验收段缺少第%s条整条，该条无证据" % _label(i)})

    by_index = {}
    for it in (model_obj or {}).get("checkpoints") or []:
        try:
            idx = int(it.get("index"))
        except (TypeError, ValueError):
            continue
        by_index[idx] = it

    passed_ord = {r["index"] for r in item_rows if r["passed"]}
    cp_rows = []
    for i, cp in enumerate(checkpoints, 1):
        if not judge_checkpoints:
            break
        m = by_index.get(i) or {}
        try:
            covered = [int(x) for x in (m.get("covered_by") or [])]
        except (TypeError, ValueError):
            covered = []
        row = {"index": "cp%d" % i, "label": "验收点%d" % i, "point": cp,
               "section": zone_name, "evidence": "", "evidence_line": None,
               "covered_by": covered, "artifacts": [], "passed": False, "reason": ""}
        if not m.get("passed"):
            row["reason"] = "模型判定该验收点未被报告中的具体事实支撑"
        elif not covered:
            row["reason"] = "没有指出由哪条报告验收条目支撑"
        elif not any(c in passed_ord for c in covered):
            row["reason"] = "引用的报告验收条目均未通过：%s" % covered
        else:
            row["passed"] = True
            row["reason"] = ""
        cp_rows.append(row)

    missing = []
    for r in rows:
        if not r["passed"]:
            missing.append({"index": r["index"], "label": r.get("label"),
                            "point": r["point"], "reason": r["reason"]})
    for r in cp_rows:
        if not r["passed"]:
            missing.append({"index": r["index"], "label": r["label"],
                            "point": r["point"], "reason": r["reason"]})
    for ord_, cnt in present.items():
        if cnt > 1:
            missing.append({"index": ord_, "label": "第%s条" % _label(ord_),
                            "point": "报告验收条目",
                            "reason": "验收条目序号重复（%s 出现 %d 次）" % (_label(ord_), cnt)})
    if not items:
        missing.append({"index": 0, "label": "验收段", "point": "验收段",
                        "reason": "报告没有可解析的验收段或编号条目"
                                  "（verify_result 缺失/为空，且 open 中无验收小节）"})

    verdict = ("pass" if rows and item_rows and not missing
               and all(r["passed"] for r in rows) and all(r["passed"] for r in cp_rows)
               else "fail")
    summary = str((model_obj or {}).get("summary") or "").strip()
    if not summary:
        summary = ("全部验收条目均有可追溯的具体证据" if verdict == "pass"
                   else "未通过：%s" % "；".join(
                       "%s %s" % (m.get("label") or "第%s条" % m.get("index"), m.get("reason"))
                       for m in missing[:4]))
    return {"verdict": verdict, "summary": summary,
            "checkpoints": rows + cp_rows, "missing": missing,
            "acceptance_section": zone_name,
            "acceptance_item_count": len(items)}


def judge_task(task, checkpoints, result_text, cfg, budget_left):
    """返回 (judgement, meta)。云端不可用时抛 CloudError；预算不足抛 BudgetExhausted。"""
    lines = result_text.splitlines()
    fence = _fence_flags(lines)
    zone_name, zone = acceptance_zone(lines)
    items = parse_items(lines, zone) if zone else []
    item_rows = [analyze_item(it, lines, fence, zone_name or "（无验收段）")
                 for it in items]

    red = [w for w in RED_FLAGS if w in result_text]
    if red:
        # 规则判定，不花云端 token
        for row in item_rows:
            row["passed"] = False
            row["reason"] = "结果含未完成字样：%s" % "、".join(red)
        missing = [{"index": r["index"], "label": r.get("label"),
                    "point": r["point"],
                    "reason": "结果含未完成字样：%s" % "、".join(red)}
                   for r in item_rows]
        if not missing:
            missing = [{"index": 0, "label": "结果", "point": "整份报告",
                        "reason": "结果含未完成字样：%s" % "、".join(red)}]
        return ({"verdict": "fail",
                 "summary": "结果中出现 %s，按规则一律视为未通过" % "、".join(red),
                 "checkpoints": item_rows, "missing": missing,
                 "acceptance_section": zone_name,
                 "acceptance_item_count": len(items)},
                {"model": "rule(red-flag)", "elapsed_ms": 0, "prompt_tokens": 0,
                 "completion_tokens": 0, "cost_cny": 0.0})

    if spent_today() >= cfg["budget"]:
        raise BudgetExhausted()

    # 确定性失败先短路：验收段缺失、条目缺号/重复、任一条目无具体证据，都不调用云端。
    if (not items or _ordinal_issue(items)
            or any(not r["passed"] for r in item_rows)):
        judgement = reconcile(checkpoints, items, item_rows, zone_name, None,
                              judge_checkpoints=False)
        return (judgement,
                {"model": "rule(evidence)", "elapsed_ms": 0, "prompt_tokens": 0,
                 "completion_tokens": 0, "cost_cny": 0.0})

    user = build_user_prompt(task, checkpoints, result_text, items, zone_name)
    data, elapsed_ms = call_cloud(cfg, SYSTEM_PROMPT, user, cfg["max_retries"])
    usage = data.get("usage") or {}
    pt = int(usage.get("prompt_tokens") or 0)
    ct = int(usage.get("completion_tokens") or 0)
    cost = pt / 1e6 * cfg["price_in"] + ct / 1e6 * cfg["price_out"]
    if cost > budget_left:
        # 本次调用已经发生，如实记账；后续不再调用由预算检查负责
        pass
    text = ""
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        pass
    model_obj = _parse_model_json(text)
    if model_obj is None:
        judgement = {"verdict": "fail",
                     "summary": "云端返回无法解析为 JSON，按未通过处理",
                     "checkpoints": item_rows,
                     "missing": [{"index": 0, "label": "云端输出", "point": "验收判定",
                                  "reason": "返回非 JSON：%s" % text[:120]}],
                     "acceptance_section": zone_name,
                     "acceptance_item_count": len(items)}
    else:
        judgement = reconcile(checkpoints, items, item_rows, zone_name, model_obj)
    meta = {"model": cfg["model"], "elapsed_ms": elapsed_ms,
            "prompt_tokens": pt, "completion_tokens": ct, "cost_cny": round(cost, 6)}
    return judgement, meta


# ---------------------------------------------------------------- 规则路由
SENSITIVE_WORDS = ("改代码", "修改代码", "重构", "实现", "安全", "审计", "密钥", "凭证",
                   "删除", "迁移", "升级")
READONLY_WORDS = ("只读", "查询", "列出", "统计", "读取", "搜索", "找文件", "汇总")
STREAM_OWNER = {"scheduler": "local", "index": "local", "pointcloud": "local",
                "default": "local"}


def rule_route(task):
    """云端不可用/无需云端时的规则路由：返回 (owner, 依据)。"""
    fields = task["fields"]
    text = " ".join(str(fields.get(k, "")) for k in ("scope", "verify", "body"))
    for w in SENSITIVE_WORDS:
        if w in text:
            return "need-human", "含敏感动作关键词「%s」" % w
    for w in READONLY_WORDS:
        if w in text:
            return "local", "含只读关键词「%s」" % w
    stream = fields.get("stream") or "default"
    return STREAM_OWNER.get(stream, "need-human"), "按 stream=%s 默认" % stream


def _set_owner_line(entry, lines, owner):
    idx = entry["field_line_idx"].get("owner")
    if idx is not None:
        lines[idx] = "- owner: " + owner
    else:
        cidx = entry["field_line_idx"].get("created")
        insert_at = cidx + 1 if cidx is not None else entry["header_idx"] + 1
        lines.insert(insert_at, "- owner: " + owner)


def route_pending(eid):
    with Q._inbox_write_lock():
        entries, lines = Q._parse_inbox(Q._read_inbox_or_die())
        entry = find_entry(entries, eid)
        if entry is None:
            return None
        owner, why = rule_route(entry)
        if not entry["fields"].get("owner"):
            _set_owner_line(entry, lines, owner)
            Q._atomic_write(Q.INBOX, "\n".join(lines))
            _log("规则路由：%s -> owner=%s（%s）" % (eid, owner, why))
            return owner
        _log("规则路由：%s 已有 owner=%s，保持（建议 %s，%s）"
             % (eid, entry["fields"].get("owner"), owner, why))
        return entry["fields"].get("owner")


# ---------------------------------------------------------------- 打回 / 结案
def _rework_exists(entries, eid):
    pat = re.compile(r"^" + re.escape(eid) + r"-R\d+$")
    return [e["id"] for e in entries if pat.match(e["id"])]


def _next_rework_id(entries, eid):
    n = 1
    ids = {e["id"] for e in entries}
    while ("%s-R%d" % (eid, n)) in ids:
        n += 1
    return "%s-R%d" % (eid, n)


def _build_rework_block(eid, new_id, task, judgement, passed_points):
    fields = task["fields"]
    failed = judgement.get("missing") or []
    lines = [
        "## %s [pending]" % new_id,
        "- created: %s" % rfc3339(now_utc()),
        "- owner: ",
        "- stream: %s" % (fields.get("stream") or "default"),
        "- scope: %s" % (fields.get("scope") or ""),
        "- verify: %s" % "；".join(m["point"] for m in failed if m.get("point")),
        "- body:",
        "  返工任务（dispatch 自动生成，只补未通过部分）。",
        "  原任务：%s" % eid,
        "  未通过验收点及缺失证据：",
    ]
    for m in failed:
        label = m.get("label") or ("第%s条" % m.get("index"))
        lines.append("    - %s「%s」：%s" % (label, m.get("point", ""), m.get("reason", "")))
    if passed_points:
        lines.append("  已通过、不要重复的验收点：")
        for p in passed_points:
            lines.append("    - %s" % p)
    lines += [
        "  要求：补齐上述缺失证据后，把新结果写入 %s"
        % (Q.OUTBOX / (new_id + ".md")),
    ]
    return "\n".join(lines) + "\n"


def rework_and_close(eid, task, judgement):
    """追加返工任务，并把原任务置 failed（保留原结果文件，不覆盖证据）。"""
    with Q._inbox_write_lock():
        entries, lines = Q._parse_inbox(Q._read_inbox_or_die())
        entry = find_entry(entries, eid)
        if entry is None:
            raise SystemExit("打回失败：inbox 中找不到 %s" % eid)
        new_id = _next_rework_id(entries, eid)
        passed_points = [r["point"] for r in judgement.get("checkpoints", []) if r.get("passed")]
        block = _build_rework_block(eid, new_id, task, judgement, passed_points)
        Q._set_status(entry, lines, "failed")
        text = "\n".join(lines).rstrip("\n") + "\n\n" + block
        Q._atomic_write(Q.INBOX, text)
    _log("已打回：%s -> %s（未通过 %d 条）"
         % (eid, new_id, len(judgement.get("missing") or [])))
    return new_id


def write_verdict(eid, judgement, meta):
    d = verdict_dir()
    d.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": eid,
        "verdict": judgement.get("verdict"),
        "summary": judgement.get("summary"),
        "checkpoints": judgement.get("checkpoints"),
        "missing": judgement.get("missing"),
        "acceptance_section": judgement.get("acceptance_section"),
        "acceptance_item_count": judgement.get("acceptance_item_count"),
        "meta": meta,
        "at": rfc3339(now_utc()),
    }
    path = d / (eid + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return path


def _print_judgement(eid, judgement):
    print("")
    print("任务 %s 判定：%s" % (eid, "通过" if judgement["verdict"] == "pass" else "不通过"))
    print("摘要：%s" % judgement.get("summary", ""))
    for row in judgement.get("checkpoints", []):
        mark = "PASS" if row["passed"] else "FAIL"
        print("  [%s] %s %s" % (mark, row.get("label") or "第%s条" % row["index"],
                               row["point"]))
        if row.get("evidence_line"):
            print("         行号：L%d（%s）" % (row["evidence_line"],
                                               row.get("section") or ""))
        if row.get("evidence"):
            print("         证据：%s" % row["evidence"].replace("\n", " ")[:160])
        for a in row.get("artifacts") or []:
            print("         产物：%s exists=%s size=%s mtime=%s"
                  % (a.get("path"), a.get("exists"), a.get("size"), a.get("mtime")))
        if row.get("reason"):
            print("         原因：%s" % row["reason"])


# ---------------------------------------------------------------- 人话验收
def _zone_short(name):
    if not name:
        return "（无验收段）"
    return name.split("（")[0].split("(")[0].strip()


def _short_point(text, limit=22):
    t = re.sub(r"\s+", " ", (text or "").strip()).rstrip("：:。.")
    return t if len(t) <= limit else t[:limit - 1] + "…"


def evidence_judgement(result_text, result_path, legacy=False):
    """只看验收段与条目自身行范围，给出证据层面的判定（不调用云端、不写文件）。
    legacy=True 时退回旧逻辑（含数字/路径/引号即通过），只用于反例自测对照。"""
    lines = result_text.splitlines()
    fence = _fence_flags(lines)
    zone_name, zone = acceptance_zone(lines)
    items = parse_items(lines, zone) if zone else []
    if legacy:
        rows = [analyze_item(it, lines, fence, zone_name or "（无验收段）",
                             status_only_red=True, strict_rel_artifacts=False)
                for it in items]
        for r in rows:
            r["status"] = "passed" if r["passed"] else "failed"
    else:
        rows = [verify_item(it, zone_name or "（无验收段）", lines) for it in items]
    present = {}
    for it in items:
        present[it["ordinal"]] = present.get(it["ordinal"], 0) + 1
    expected = max(present) if present else 0
    missing = []
    if not items:
        missing.append({"index": 0, "label": "验收段", "point": "验收段",
                        "kind": "zone", "evidence_line": None,
                        "reason": "报告没有可解析的验收段或编号条目"})
    for i in range(1, expected + 1):
        if i not in present:
            pos = None
            for it in items:
                if it["ordinal"] > i:
                    pos = it["start"] + 1
                    break
            if pos is None and items:
                pos = items[-1]["end"] + 1
            missing.append({"index": i, "label": "第%s条" % _label(i),
                            "point": "验收条目", "kind": "missing",
                            "evidence_line": pos,
                            "reason": "缺第%s条（编号不连续）" % _label(i)})
    for ord_, cnt in present.items():
        if cnt > 1:
            missing.append({"index": ord_, "label": "第%s条" % _label(ord_),
                            "point": "验收条目", "kind": "duplicate",
                            "evidence_line": None,
                            "reason": "序号重复（%s 出现 %d 次）" % (_label(ord_), cnt)})
    for r in rows:
        if not r["passed"]:
            missing.append({"index": r["index"], "label": r["label"],
                            "point": r["point"],
                            "kind": "unverifiable" if r.get("status") == "unverifiable" else "invalid",
                            "evidence_line": r["evidence_line"],
                            "reason": r["reason"]})
    counts = {"passed": sum(1 for r in rows if r.get("status") == "passed"),
              "failed": sum(1 for r in rows if r.get("status") == "failed"),
              "unverifiable": sum(1 for r in rows if r.get("status") == "unverifiable")}
    if not items or missing and any(m.get("kind") in ("missing", "duplicate", "zone") for m in missing):
        verdict = "fail"
    elif counts["failed"]:
        verdict = "fail"
    elif counts["passed"] == len(items) and len(items) > 0:
        verdict = "pass"
    else:
        verdict = "unverifiable"
    return {"verdict": verdict, "checkpoints": rows, "missing": missing,
            "counts": counts,
            "acceptance_section": zone_name,
            "acceptance_item_count": len(items),
            "result_path": str(result_path),
            "summary": ("全部 %d 条验收条目均通过实机验证" % len(items)
                        if verdict == "pass"
                        else "passed %d / failed %d / unverifiable %d"
                             % (counts["passed"], counts["failed"], counts["unverifiable"]))}


def _check_headline(j):
    c = j.get("counts") or {}
    if j["verdict"] == "pass":
        return "通过 · %d/%d 条实机验证" % (len(j["checkpoints"]),
                                          j["acceptance_item_count"])
    if j["verdict"] == "unverifiable" and c:
        return ("未判 · passed %d / failed %d / unverifiable %d（共 %d 条，需人工看）"
                % (c.get("passed", 0), c.get("failed", 0),
                   c.get("unverifiable", 0), j["acceptance_item_count"]))
    if c:
        return ("不通过 · passed %d / failed %d / unverifiable %d（共 %d 条）"
                % (c.get("passed", 0), c.get("failed", 0),
                   c.get("unverifiable", 0), j["acceptance_item_count"]))
    for m in j["missing"]:
        if m.get("kind") == "missing":
            return "不通过 · 缺第%s条" % _label(m["index"])
    for m in j["missing"]:
        if m.get("kind") == "invalid":
            return "不通过 · 第%s条证据无效" % _label(m["index"])
    return "不通过 · 验收段缺失"


def _check_item_lines(j):
    rows = j["checkpoints"]
    sec = _zone_short(j.get("acceptance_section"))
    entries = []
    for r in rows:
        entries.append((r["index"], r))
    for m in j["missing"]:
        if m.get("kind") in ("missing", "duplicate"):
            entries.append((m["index"], m))
    entries.sort(key=lambda x: (x[0] or 0, 0 if isinstance(x[1], dict) else 1))
    out = []
    for idx, r in entries:
        label = _label(idx)
        if "passed" in r:
            ln = "L%s" % r["evidence_line"] if r.get("evidence_line") else "无行号"
            st = r.get("status") or ("passed" if r["passed"] else "failed")
            if st == "passed":
                out.append("%s %s → passed（%s，%s）"
                           % (label, _short_point(r["point"]), ln, sec))
            elif st == "unverifiable":
                out.append("%s %s → unverifiable（%s：%s）"
                           % (label, _short_point(r["point"]), ln,
                              str(r.get("reason") or "")[:40]))
            else:
                out.append("%s %s → failed（%s：%s）"
                           % (label, _short_point(r["point"]), ln,
                              str(r.get("reason") or "")[:40]))
        else:
            ln = "L%s 前" % r["evidence_line"] if r.get("evidence_line") else "位置未知"
            out.append("%s （缺条） → failed（%s，%s）" % (label, ln, sec))
    return out


def _apply_check(eid, judgement, result_path):
    """--apply 才写回：判定记录 + 队列状态 + 返工任务 R1。"""
    entries, _ = parse_inbox()
    entry = find_entry(entries, eid)
    if entry is None:
        raise SystemExit("写回失败：inbox 中找不到 %s" % eid)
    vp = write_verdict(eid, judgement, {"model": "rule(evidence)", "elapsed_ms": 0,
                                       "prompt_tokens": 0, "completion_tokens": 0,
                                       "cost_cny": 0.0})
    info = {"verdict": str(vp)}
    if judgement["verdict"] == "pass":
        if entry["status"] == "running":
            rc, out = queue_done(eid, result_path)
            info["queue"] = "done" if rc == 0 else "未写入（%s）" % out.strip()[:80]
        else:
            info["queue"] = "保持 %s" % entry["status"]
    elif judgement["verdict"] == "unverifiable":
        info["queue"] = "未改动（判不了，需人工看）"
    else:
        existing = _rework_exists(entries, eid)
        if existing:
            info["rework"] = existing[0]
        else:
            info["rework"] = rework_and_close(eid, entry, judgement)
        info["inbox"] = str(Q.INBOX)
        info["queue"] = "failed"
    return info


def _check_action(j, applied, info):
    if j["verdict"] == "pass":
        if not applied:
            return "可直接合并（本次未改动任何状态）"
        return "可直接合并；判定记录已写入 %s" % info["verdict"]
    if j["verdict"] == "unverifiable":
        return "判不了（无实机事实），不改队列；需要人看回答全文再定"
    if applied:
        return ("需返工，R1（返工单）已写到 %s；判定记录：%s"
                % (info.get("inbox", str(Q.INBOX)), info["verdict"]))
    return "需返工；加 --apply 才会生成 R1（返工单）并写判定记录"


def cmd_check(args):
    eid = args.id
    result_file = getattr(args, "file", None)
    if result_file:
        eid = eid or Path(result_file).stem
        result_path = Path(result_file)
        if not result_path.exists():
            raise SystemExit("找不到结果文件：%s" % result_path)
        result_text = result_path.read_text(encoding="utf-8")
    else:
        tasks = queue_list(None)
        if not any(t["id"] == eid for t in tasks):
            raise SystemExit("找不到任务：%s" % eid)
        result_text, result_path = read_result(eid)
        if result_text is None:
            raise SystemExit("找不到结果文件：%s" % result_path)
    judgement = evidence_judgement(result_text, result_path,
                                   legacy=bool(getattr(args, "legacy", False)))
    info = _apply_check(eid, judgement, result_path) if args.apply and not result_file else None

    head = _check_headline(judgement)
    if judgement["verdict"] != "pass":
        head += "（文件：%s）" % judgement["result_path"]
    item_lines = _check_item_lines(judgement)
    action = _check_action(judgement, bool(args.apply), info)
    if len(item_lines) > 9:
        item_lines = ["；".join(item_lines[i:i + 2]) for i in range(0, len(item_lines), 2)]
    if len(item_lines) + 2 <= 10:
        print(head)
        for line in item_lines:
            print(line)
        print("建议动作：" + action)
    else:
        print(head + "｜建议：" + action)
        for line in item_lines:
            print(line)
    if args.verbose:
        print(json.dumps({"id": eid, "judgement": judgement, "applied": bool(args.apply),
                          "info": info}, ensure_ascii=False, indent=2))
    return 0


def cmd_verify_new(args):
    tasks = queue_list(None)
    entries, _ = parse_inbox()
    rows = []
    for t in tasks:
        if t["status"] != "done":
            continue
        eid = t["id"]
        vp = verdict_dir() / (eid + ".json")
        if vp.exists():
            try:
                if json.loads(vp.read_text(encoding="utf-8")).get("verdict") == "pass":
                    continue
            except (OSError, ValueError):
                pass
        text, path = read_result(eid)
        if text is None:
            rows.append((eid, "不通过 · 缺结果文件", str(path), "否"))
            continue
        judgement = evidence_judgement(text, path)
        r1 = _rework_exists(entries, eid)
        r1_text = r1[0] if r1 else "否"
        if args.apply:
            info = _apply_check(eid, judgement, path)
            if info.get("rework"):
                r1_text = info["rework"]
        missing = judgement["missing"][0]["reason"] if judgement["missing"] else "-"
        rows.append((eid, _check_headline(judgement), missing, r1_text))

    print("任务ID | 结论 | 缺哪条 | 返工任务")
    for eid, head, missing, r1_text in rows:
        print("%s | %s | %s | %s" % (eid, head, missing, r1_text))
    print("共 %d 条%s。" % (len(rows), "，已按 --apply 写回" if args.apply
                           else "，默认只读，未改动任何状态"))
    return 0


# ---------------------------------------------------------------- 主流程
def cmd_run(args):
    cfg = load_config()
    _log("调度开始：stream=%s id=%s model=%s 预算=%.2f 元"
         % (args.stream or "(全部)", args.id or "(全部)", cfg["model"], cfg["budget"]))
    tasks = queue_list(args.stream)
    if args.id:
        tasks = [t for t in tasks if t["id"] == args.id]
    entries, _ = parse_inbox()

    exhausted = spent_today() >= cfg["budget"]
    if exhausted:
        _log("预算用尽，今日仅排活不验收（已用 %.4f / %.2f 元），待验收任务保留在队列，次日不自动补，需人确认"
             % (spent_today(), cfg["budget"]), "WARN")

    degraded_reason = None
    judged = routed = 0
    for t in tasks:
        eid = t["id"]
        entry = find_entry(entries, eid)
        if entry is None:
            continue
        if t["status"] == "pending":
            route_pending(eid)
            routed += 1
            continue
        if t["status"] != "running":
            continue

        result_text, result_path = read_result(eid)
        if result_text is None:
            _log("%s 仍在执行（无 outbox 结果），跳过" % eid)
            continue
        if _rework_exists(entries, eid):
            _log("%s 已打回（存在 %s），等待返工，跳过"
                 % (eid, ",".join(_rework_exists(entries, eid))))
            continue
        if exhausted:
            _log("%s 待验收，但预算用尽，保留不动" % eid, "WARN")
            continue
        if degraded_reason:
            route_pending(eid)
            _log("%s 云端不可用（%s），保留待验收，仅规则路由" % (eid, degraded_reason), "WARN")
            routed += 1
            continue

        checkpoints = split_checkpoints(entry["fields"].get("verify", ""))
        if not checkpoints:
            checkpoints = ["任务书未给出可拆分的验收点，按整体判定"]
        budget_left = max(0.0, cfg["budget"] - spent_today())
        try:
            judgement, meta = judge_task(entry, checkpoints, result_text, cfg, budget_left)
        except BudgetExhausted:
            exhausted = True
            _log("预算用尽，今日仅排活不验收（已用 %.4f / %.2f 元）"
                 % (spent_today(), cfg["budget"]), "WARN")
            continue
        except CloudError as exc:
            degraded_reason = exc.code
            _log("已降级为规则路由，原因：%s" % exc.code, "ERROR")
            record_cost({"id": eid, "model": cfg["model"], "prompt_tokens": 0,
                         "completion_tokens": 0, "cost_cny": 0.0, "elapsed_ms": 0,
                         "verdict": "degraded", "degraded": True,
                         "reason": str(exc)[:300], "summary": "云端不可用，规则路由"})
            route_pending(eid)
            routed += 1
            continue

        _print_judgement(eid, judgement)
        write_verdict(eid, judgement, meta)
        record_cost({"id": eid, "model": meta["model"],
                     "prompt_tokens": meta["prompt_tokens"],
                     "completion_tokens": meta["completion_tokens"],
                     "cost_cny": meta["cost_cny"], "elapsed_ms": meta["elapsed_ms"],
                     "verdict": judgement["verdict"], "degraded": False,
                     "summary": judgement.get("summary", "")})
        judged += 1

        if judgement["verdict"] == "pass":
            rc, out = queue_done(eid, result_path)
            if rc == 0:
                _log("验收通过并标记 done：%s｜%s" % (eid, judgement.get("summary", "")))
            else:
                _log("验收通过，但 queue.py done 失败（%d）：%s" % (rc, out.strip()), "ERROR")
        else:
            rework_and_close(eid, entry, judgement)

    _log("调度结束：判定 %d 条，规则路由 %d 条%s"
         % (judged, routed, ("，已降级：" + degraded_reason) if degraded_reason else ""))
    return 0


def cmd_cost(args):
    rows = _read_jsonl(cost_log_path())
    day = args.day or today_cn()
    rows = [r for r in rows if r.get("day") == day]
    total = sum(float(r.get("cost_cny") or 0) for r in rows)
    pt = sum(int(r.get("prompt_tokens") or 0) for r in rows)
    ct = sum(int(r.get("completion_tokens") or 0) for r in rows)
    print("日期 %s：%d 次判定，input %d / output %d tokens，合计 %.6f 元"
          % (day, len(rows), pt, ct, total))
    for r in rows:
        print("  %s %s verdict=%s cost=%.6f%s"
              % (r.get("ts", ""), r.get("id", ""), r.get("verdict", ""),
                 float(r.get("cost_cny") or 0),
                 "（降级）" if r.get("degraded") else ""))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(prog="dispatch", description="云端调度员：排活 + 验收")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="跑一轮：待验收→判定，pending→规则路由")
    p.add_argument("--stream", default=None)
    p.add_argument("--id", default=None)
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("cost", help="按日汇总 cost_log.jsonl")
    p.add_argument("--day", default=None)
    p.set_defaults(func=cmd_cost)
    p = sub.add_parser("check", help="人话验收：单个任务，默认只读")
    p.add_argument("id", nargs="?", default=None)
    p.add_argument("--file", default=None, help="直接对一个报告文件判定（反例自测用，不写队列）")
    p.add_argument("--legacy", action="store_true",
                   help="退回旧逻辑（含数字/路径/引号即通过），只用于对照")
    p.add_argument("--apply", action="store_true",
                   help="写回判定记录 / 队列状态 / 返工任务 R1（返工单）")
    p.add_argument("--verbose", action="store_true", help="附加打印结构化判定")
    p.set_defaults(func=cmd_check)
    p = sub.add_parser("verify-new", help="扫描 done 未验收任务并汇总，默认只读")
    p.add_argument("--apply", action="store_true",
                   help="写回判定记录 / 队列状态 / 返工任务 R1（返工单）")
    p.add_argument("--verbose", action="store_true")
    p.set_defaults(func=cmd_verify_new)
    return ap


def main(argv=None):
    _utf8_stdout()
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
