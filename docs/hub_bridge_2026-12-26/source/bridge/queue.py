#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""进程间任务队列：远程会话 → Trae 本地会话的任务交接。

Trae 本地会话 operable=false，外部无法直接写入，只能由人在窗口里发一句触发，
然后由本工具按固定文件协议领取 / 完成 / 失败 / 归档任务。仅使用标准库。

路径（固定，不可越界读写其它位置）：
    INBOX   = D:\\索引\\data\\inbox.md
    OUTBOX  = D:\\索引\\data\\outbox\\<id>.md
    ARCHIVE = D:\\索引\\data\\outbox\\archive\\<id>.md
    LOCK    = D:\\索引\\data\\.lock\\<id>

所有 inbox 修改均走「读全文 → 内存改 → 写临时文件 → os.replace 原子替换」，
禁止就地改写。领取互斥依赖 LOCK 文件的 O_CREAT|O_EXCL 原子创建。
"""
import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------- 路径常量
BASE = Path(r"D:\索引")
DATA = BASE / "data"
INBOX = DATA / "inbox.md"
OUTBOX = DATA / "outbox"
ARCHIVE_DIR = OUTBOX / "archive"
LOCK = DATA / ".lock"

# 测试沙箱可用环境变量覆盖（不影响默认行为）
INBOX = Path(os.environ.get("QUEUE_INBOX", str(INBOX)))
OUTBOX = Path(os.environ.get("QUEUE_OUTBOX", str(OUTBOX)))
ARCHIVE_DIR = OUTBOX / "archive"
LOCK = Path(os.environ.get("QUEUE_LOCK", str(LOCK)))

# ---------------------------------------------------------------- 时间戳账（T-33）
# 只许追加的 jsonl；测试可用 QUEUE_TSLOG 覆盖路径。
TSLOG = Path(os.environ.get("QUEUE_TSLOG", str(DATA / "timestamps.jsonl")))

# T-34：end 的前置闸与后置检测。
# 60 秒是「写盘延迟」容差，不是判断标准：文件系统 mtime 与日志时间本来就允许几秒差。
ORDER_TOL_SECONDS = 60
REQUIRE_ROOT = BASE
ORDER_NOTE = ("note: 抢跑不可修正。需在报告里写 understated_by_min=<n>，"
              "让人知道该数被低估多久。")

# ---------------------------------------------------------------- 状态与阈值
# T-27 口径定案：`logged` = 登记态（archive），不是任务态。
# 永不调度 / 不进 pass·fail 统计 / gc 不清。状态字面量只在本段出现一次，
# 其余代码一律按下面的集合/常量取，避免同一状态在多处写字面量再漂移。
S_PENDING = "pending"
S_RUNNING = "running"
S_DONE = "done"
S_FAILED = "failed"
S_LOGGED = "logged"

SCHEDULABLE = {S_PENDING}                 # 参与调度的状态
PASSFAIL = {S_DONE, S_FAILED}             # 参与通过率统计的状态
ARCHIVE = {S_LOGGED}                      # 登记态：不调度、不统计、gc 不清
TERMINAL = PASSFAIL | ARCHIVE
STATUSES = SCHEDULABLE | {S_RUNNING} | TERMINAL
RECLAIM_SECONDS = 30 * 60        # running 超过 30 分钟可被 --force 回收
GC_MIN_AGE_SECONDS = 10 * 60     # 距 finished_at 不足 10 分钟一律不归档（防手滑）

# ---------------------------------------------------------------- 字段约定
# T-29：inbox 条目的字段规范只有这一处真源。`add` 写什么、`parse` 认什么，都从
# INBOX_FIELDS 取；不许在别处再写字段名字面量（T-27 的 `add` 与 T-26 的白名单各自
# 演进，撞成「自己写的条目自己读不了、整本 exit 1」）。
INBOX_FIELDS = ("created", "owner", "stream", "scope", "verify", "body",
                "cards", "summary", "source", "file")
ADD_FIELDS = INBOX_FIELDS[6:8]                 # add 写出哪两个字段：见 INBOX_FIELDS
F_CARDS, F_SUMMARY = ADD_FIELDS                # 同一个源头取名，代码里用这两个名字
DEFAULT_STREAM = "default"
RESULT_KEYS = ("id", "status", "started_at", "finished_at", "owner",
               "changed", "diff", "verify", "open")
# done 校验的必填字段：changed/verify 硬性（边界3），其余为身份/时间/结论核心字段
REQUIRED_RESULT = {"id", "status", "started_at", "finished_at", "owner",
                   "changed", "verify", "open"}

ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")          # id 仅允许安全文件名字符，防路径穿越
HEADER_RE = re.compile(r"^##\s+(\S+)\s+\[([^\]]+)\]\s*$")
FIELD_RE = re.compile(r"^-\s*([A-Za-z_]+):\s?(.*)$")
RESULT_FIELD_RE = re.compile(r"^([A-Za-z_]+):\s?(.*)$")
PROMPT_RE = re.compile(r"^[\s]*[$#>][\s]*")        # 命令提示符 $ / > / #

# verify 内判定「可执行命令」的常见命令名；路径式或带可执行扩展名也视为命令
KNOWN_COMMANDS = frozenset({
    "python", "python3", "python2", "py", "pip", "pip3", "pytest",
    "git", "npm", "npx", "node", "yarn", "pnpm", "deno", "bun",
    "curl", "wget", "go", "cargo", "rustc", "java", "javac", "dotnet",
    "docker", "docker-compose", "make", "cmake", "ninja", "gcc", "clang", "g++",
    "bash", "sh", "zsh", "cmd", "powershell", "pwsh",
    "ls", "dir", "cat", "type", "grep", "find", "cd", "echo", "timeout",
    "ollama", "ffmpeg", "ffprobe", "sqlite3", "sqlite", "psql", "mysql",
    "redis-cli", "scp", "ssh", "tar", "unzip", "zip", "7z",
    "tasklist", "taskkill", "netstat", "ping", "ipconfig", "where",
    "ruff", "black", "mypy", "flake8", "eslint", "tsc", "vite", "webpack",
})


class QueueError(Exception):
    """带退出码的业务错误。"""

    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- 基础工具
def _ensure_utf8_stdout():
    """Windows 控制台默认 GBK，中文/特殊字符会让 print/JSON 抛错。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass


def _write_json(obj):
    _ensure_utf8_stdout()
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except UnicodeEncodeError:
        sys.stdout.buffer.write(
            (json.dumps(obj, ensure_ascii=True, indent=2) + "\n").encode("ascii"))
        sys.stdout.flush()


def _now_utc():
    return datetime.now(timezone.utc)


def _rfc3339(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_rfc3339(text):
    if not text:
        return None
    s = text.strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _atomic_write(path, text):
    """写临时文件后 os.replace 原子替换，避免多进程写坏目标文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- inbox 解析
def _read_inbox_bytes():
    """读 inbox 原始字节（add/set 用，保证一个字节都不被转义）。"""
    if not INBOX.exists():
        raise QueueError("inbox.md 不存在：%s（不自动重建）" % INBOX)
    try:
        return INBOX.read_bytes()
    except OSError as exc:
        raise QueueError("inbox.md 读取失败：%s" % exc)


def _read_inbox_or_die():
    """读 inbox.md；不存在则报错并绝不自动重建（边界4）。"""
    if not INBOX.exists():
        raise QueueError("inbox.md 不存在：%s（不自动重建）" % INBOX)
    try:
        # T-27：newline="" 关掉通用换行翻译，否则 CRLF 文件一读就被翻成 LF，
        # gc / set 再把 LF 写回去，行尾就永久丢了。
        with INBOX.open("r", encoding="utf-8", newline="") as f:
            return f.read()
    except OSError as exc:
        raise QueueError("inbox.md 读取失败：%s" % exc)


def _parse_inbox(text):
    """解析 inbox.md，返回 (entries, lines)。

    entries 每项含 id/status/fields/header_idx/end/field_line_idx。

    T-30 `body` 语义（唯一正确语义）：`body:` 的值取到「下一个 INBOX_FIELDS 字段行、
    下一个 `## ` 标题行、或文件末尾」三者先到者为止。`body` 放中间/末尾/最前面结果一致；
    body 里形如 `- zzz:` 的行，`zzz` 不在 INBOX_FIELDS 里就按续行处理，不报错。

    结构损坏（整本读不了，exit 1）：
      S-1 任何 `- <key>:` 字段行出现在第一个 `## ` 标题之前
      S-2 同一个 id 出现两次及以上
      S-3 `## ` 行存在但 HEADER_RE 匹配不上
    条目级问题（WARN + 跳过 + exit 0）：状态不在 STATUSES 里。
    """
    lines = text.split("\n")
    if not text.strip():
        raise QueueError("inbox.md 格式损坏：文件为空（第 0 条可解析条目）")
    entries = []
    seen = set()
    seen_header = False
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if stripped == "":
            i += 1
            continue
        # 顶层 h1 标题或注释（非 h2 条目）允许跳过
        if stripped.startswith("#") and not line.startswith("## "):
            i += 1
            continue
        if not line.startswith("## "):
            if not seen_header and FIELD_RE.match(line):
                raise QueueError(
                    "inbox.md 格式损坏：S-1 字段行出现在第一个 ## 标题之前 第 %d 行：%r"
                    % (i + 1, line))
            raise QueueError(
                "inbox.md 格式损坏：第 %d 行既不是条目标题也不是空行/注释：%r" % (i + 1, line))
        m = HEADER_RE.match(line)
        if not m:
            raise QueueError("inbox.md 格式损坏：S-3 标题无法解析 第 %d 行：%r" % (i + 1, line))
        seen_header = True
        eid = m.group(1)
        status = m.group(2).strip()
        header_idx = i
        if status not in STATUSES:
            # T-26 条目级容错：状态不认识 → WARN + 跳过该条 + 继续解析（exit 0）
            sys.stderr.write("WARN: 跳过条目 %s，原因：未知状态 %r\n" % (eid, status))
            j = header_idx + 1
            while j < n and not lines[j].startswith("## "):
                j += 1
            i = j
            continue
        if eid in seen:
            raise QueueError("inbox.md 格式损坏：S-2 重复 id %s" % eid)
        seen.add(eid)

        # 本条目的行区间 [i+1, j)
        j = i + 1
        while j < n and not lines[j].startswith("## "):
            j += 1

        fields = {}
        field_line_idx = {}
        body_buf = None          # None = 还没遇到 body:；list = 正在收 body
        for k in range(i + 1, j):
            lj = lines[k]
            fm = FIELD_RE.match(lj)
            key = fm.group(1) if fm else None
            if key == "body":
                field_line_idx["body"] = k
                body_buf = []
                if fm.group(2):
                    body_buf.append(fm.group(2))
                continue
            if key is not None and key in INBOX_FIELDS:
                if body_buf is not None:
                    fields["body"] = "\n".join(body_buf)
                    body_buf = None
                fields[key] = fm.group(2)
                field_line_idx[key] = k
                continue
            if body_buf is not None:
                body_buf.append(lj)      # 未知键/普通行都算 body 续行
                continue
            if lj.strip() == "":
                continue
            raise QueueError(
                "inbox.md 格式损坏：条目 %s 的字段区出现无法识别的行 第 %d 行：%r"
                % (eid, k + 1, lj))
        if body_buf is not None:
            fields["body"] = "\n".join(body_buf)

        entries.append({
            "id": eid,
            "status": status,
            "fields": fields,
            "header_idx": header_idx,
            "end": j,
            "field_line_idx": field_line_idx,
        })
        i = j
    return entries, lines


def _find(entries, eid):
    for e in entries:
        if e["id"] == eid:
            return e
    return None


def _write_inbox(lines):
    _atomic_write(INBOX, "\n".join(lines))


def _set_status(entry, lines, new_status):
    lines[entry["header_idx"]] = re.sub(
        r"\[[^\]]*\]", "[" + new_status + "]", lines[entry["header_idx"]], count=1)


def _set_owner(entry, lines, owner):
    idx = entry["field_line_idx"].get("owner")
    if idx is not None:
        lines[idx] = "- owner: " + owner
    else:
        # 原文件缺 owner 行时插入到 created 行之后（created 之后的行号不受影响）
        cidx = entry["field_line_idx"].get("created")
        insert_at = cidx + 1 if cidx is not None else entry["header_idx"] + 1
        lines.insert(insert_at, "- owner: " + owner)


# ---------------------------------------------------------------- 锁与结果文件
def _create_lock_exclusive(eid, owner, claimed_at):
    """O_CREAT|O_EXCL 原子建锁；已存在返回 False（视为已被领取）。"""
    LOCK.mkdir(parents=True, exist_ok=True)
    content = ("owner: %s\nclaimed_at: %s\n" % (owner, claimed_at)).encode("utf-8")
    try:
        fd = os.open(str(LOCK / eid), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    try:
        os.write(fd, content)
    finally:
        os.close(fd)
    return True


def _delete_lock(eid):
    try:
        (LOCK / eid).unlink()
    except OSError:
        pass


def _reclaim_lock(eid, owner, claimed_at):
    """--force 回收：删旧锁后 O_EXCL 重建；重建失败（并发被抢）返回 False。"""
    try:
        os.remove(LOCK / eid)
    except FileNotFoundError:
        pass
    return _create_lock_exclusive(eid, owner, claimed_at)


def _read_lock_info(eid):
    p = LOCK / eid
    if not p.exists():
        return None
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return None
    info = {}
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z_]+):\s?(.*)$", line)
        if m:
            info[m.group(1)] = m.group(2)
    return info


def _task_stream(fields):
    """任务的 stream 归属；缺失或空值视为 default。"""
    return (fields.get("stream") or "").strip() or DEFAULT_STREAM


def _resolve_owner(args):
    owner = (getattr(args, "owner", None) or os.environ.get("QUEUE_OWNER", "")).strip()
    if not owner:
        raise QueueError("缺少领取者标识：传 --owner 或设置 QUEUE_OWNER", 2)
    return owner


@contextlib.contextmanager
def _inbox_write_lock(timeout=15.0):
    """inbox 读-判断-写的全局互斥锁，避免两个进程并发 claim 互相覆盖。"""
    LOCK.mkdir(parents=True, exist_ok=True)
    lock_path = LOCK / ".inbox.lock"
    deadline = time.time() + timeout
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            break
        except FileExistsError:
            # 超过 60 秒的残留锁视为进程已崩溃，清理后重试
            try:
                if time.time() - lock_path.stat().st_mtime > 60:
                    lock_path.unlink()
                    continue
            except OSError:
                pass
            if time.time() > deadline:
                raise QueueError("等待队列写锁超时：%s" % lock_path, 2)
            time.sleep(0.02)
    try:
        os.write(fd, ("owner: %s\npid: %d\nacquired_at: %s\n"
                      % (os.environ.get("QUEUE_OWNER", ""), os.getpid(),
                         _rfc3339(_now_utc()))).encode("utf-8"))
        yield
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            lock_path.unlink()
        except OSError:
            pass


def _result_exists(eid):
    return (OUTBOX / (eid + ".md")).exists()


def _parse_result(path):
    """解析结果文件为字段字典；多行值（changed/diff/verify/open）按缩进续行聚合。"""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise QueueError("结果文件无法读取：%s" % exc, 3)
    fields = {}
    current = None
    for line in text.split("\n"):
        m = RESULT_FIELD_RE.match(line)
        if m and m.group(1) in RESULT_KEYS:
            current = m.group(1)
            fields[current] = m.group(2)
        elif current is not None:
            fields[current] = fields.get(current, "") + "\n" + line
        # 首个字段之前的行忽略
    return fields


def _looks_like_command(line):
    """单行是否像一条可执行命令（剥掉 $/>/# 提示符后首词为命令名/路径/可执行扩展名）。"""
    s = PROMPT_RE.sub("", line.strip(), count=1)
    if not s:
        return False
    token = s.split(None, 1)[0].strip('"\'')
    low = token.lower()
    if low in KNOWN_COMMANDS:
        return True
    if "/" in token or "\\" in token:
        return True
    if low.endswith((".exe", ".bat", ".cmd", ".ps1", ".sh", ".py", ".pl",
                     ".js", ".ts", ".rb", ".go", ".rs", ".jar")):
        return True
    return False


def _has_executable_command(verify_text):
    for line in verify_text.splitlines():
        if _looks_like_command(line):
            return True
    return False


def _validate_result(eid, fields):
    """done 校验：必填字段齐全、id 匹配、verify 含可执行命令，否则 exit 3。"""
    missing = [k for k in REQUIRED_RESULT if k not in fields]
    if missing:
        raise QueueError("结果文件缺必填字段：%s" % ", ".join(missing), 3)
    if fields.get("id", "").strip() != eid:
        raise QueueError("结果文件 id 与任务不匹配：%r != %r" % (fields.get("id"), eid), 3)
    if not _has_executable_command(fields.get("verify", "")):
        raise QueueError("结果文件 verify 字段未包含可执行命令（不接受纯文字说明）", 3)


def _result_finished_at(eid):
    """gc 年龄基准：优先结果文件 finished_at，缺失回退调用方处理 created。"""
    p = OUTBOX / (eid + ".md")
    if not p.exists():
        return None
    try:
        fields = _parse_result(p)
    except QueueError:
        return None
    return _parse_rfc3339(fields.get("finished_at", ""))


# ---------------------------------------------------------------- 命令实现
def _cmd_list(args):
    entries, _ = _parse_inbox(_read_inbox_or_die())
    want_stream = getattr(args, "stream", None)
    out = []
    for e in entries:
        stream = _task_stream(e["fields"])
        if want_stream and stream != want_stream:
            continue
        if args.status and e["status"] != args.status:
            continue
        out.append({
            "id": e["id"],
            "status": e["status"],
            "stream": stream,
            "owner": e["fields"].get("owner", ""),
            "created": e["fields"].get("created", ""),
        })
    _write_json(out)
    # T-27：按集合统计；logged 单列，且不计入 pass/fail
    counts = {s: 0 for s in STATUSES}
    for e in entries:
        counts[e["status"]] = counts.get(e["status"], 0) + 1
    sched = sum(counts[s] for s in SCHEDULABLE)
    pf = {s: counts[s] for s in PASSFAIL}
    arch = sum(counts[s] for s in ARCHIVE)
    sys.stderr.write(
        "summary: total=%d pending=%d running=%d done=%d failed=%d logged=%d"
        "（logged 已排除，不计入 pass/fail）\n"
        % (len(entries), sched, counts[S_RUNNING],
           pf[S_DONE], pf[S_FAILED], arch))
    return 0


def _cmd_claim(args):
    eid = args.id
    if not ID_RE.match(eid):
        raise QueueError("非法 id：%r" % eid)
    owner = _resolve_owner(args)
    force = args.force
    want_stream = getattr(args, "stream", None)

    with _inbox_write_lock():
        entries, lines = _parse_inbox(_read_inbox_or_die())
        entry = _find(entries, eid)
        if entry is None:
            raise QueueError("任务不存在：%s" % eid)
        stream = _task_stream(entry["fields"])
        if want_stream and stream != want_stream:
            raise QueueError("该任务属于 stream=%s，不能由 stream=%s 领取"
                             % (stream, want_stream), 2)
        now = _now_utc()
        rfc = _rfc3339(now)

        if not force:
            if entry["status"] not in SCHEDULABLE:
                info = _read_lock_info(eid) or {}
                raise QueueError(
                    "任务 %s 状态为 %s（owner=%s, claimed_at=%s），不可领取"
                    % (eid, entry["status"],
                       info.get("owner") or entry["fields"].get("owner", ""),
                       info.get("claimed_at", "")), 2)
            if not _create_lock_exclusive(eid, owner, rfc):
                info = _read_lock_info(eid) or {}
                raise QueueError("任务 %s 已被占用（owner=%s, claimed_at=%s）"
                                 % (eid, info.get("owner", ""),
                                    info.get("claimed_at", "")), 2)
            try:
                _set_status(entry, lines, S_RUNNING)
                _set_owner(entry, lines, owner)
                _write_inbox(lines)
            except BaseException:
                _delete_lock(eid)   # 回滚，避免留下「有锁但 inbox 未改」的中间态
                raise
            _write_json({"id": eid, "status": S_RUNNING, "stream": stream,
                         "owner": owner})
            return 0

        # ---- --force 回收：running 超 30 分钟且无结果文件才允许 ----
        if entry["status"] != S_RUNNING:
            raise QueueError("任务 %s 状态为 %s，无法强制回收" % (eid, entry["status"]), 2)
        lock_info = _read_lock_info(eid)
        if not lock_info:
            raise QueueError("任务 %s 无锁信息，无法判断是否超时" % eid, 2)
        claimed = _parse_rfc3339(lock_info.get("claimed_at", ""))
        if claimed is None:
            raise QueueError("任务 %s 锁信息缺少合法 claimed_at" % eid, 2)
        age = (now - claimed).total_seconds()
        if age < RECLAIM_SECONDS:
            raise QueueError("任务 %s 运行未满 30 分钟（%d 秒），不可回收" % (eid, int(age)), 2)
        if _result_exists(eid):
            raise QueueError("任务 %s 已有结果文件，不可回收" % eid, 2)

        old_owner = lock_info.get("owner", "")
        _ensure_utf8_stdout()
        sys.stderr.write("回收任务 %s：原 owner=%s，开始于 %s，已运行 %d 秒\n"
                         % (eid, old_owner, lock_info.get("claimed_at", ""), int(age)))
        # 在结果文件记录被抢占（旧 owner 的本次领取记为 failed）
        OUTBOX.mkdir(parents=True, exist_ok=True)
        _atomic_write(OUTBOX / (eid + ".md"),
                      "id: %s\n"
                      "status: failed\n"
                      "started_at: %s\n"
                      "finished_at: %s\n"
                      "owner: %s\n"
                      "changed: []\n"
                      "diff: none\n"
                      "verify: none\n"
                      "open: 被 %s 于 %s 抢占，原 owner %s 超过 30 分钟未产出结果\n"
                      % (eid, _rfc3339(claimed), rfc, old_owner, owner, rfc, old_owner))
        if not _reclaim_lock(eid, owner, rfc):
            raise QueueError("任务 %s 回收时被并发抢占" % eid, 2)
        _set_owner(entry, lines, owner)
        _write_inbox(lines)
        _write_json({"id": eid, "status": S_RUNNING, "stream": stream,
                     "owner": owner, "preempted_from": old_owner})
        return 0


def _cmd_done(args):
    with _inbox_write_lock():
        return _do_done(args)


def _do_done(args):
    eid, path = args.id, args.file
    if not ID_RE.match(eid):
        raise QueueError("非法 id：%r" % eid)
    entries, lines = _parse_inbox(_read_inbox_or_die())
    entry = _find(entries, eid)
    if entry is None:
        raise QueueError("任务不存在：%s" % eid)
    if entry["status"] != S_RUNNING:
        raise QueueError("任务 %s 状态为 %s，不能置 done" % (eid, entry["status"]))

    src = Path(path)
    if not src.exists():
        raise QueueError("结果文件不存在：%s" % src, 3)
    _validate_result(eid, _parse_result(src))

    # 保证规范结果文件 outbox/<id>.md 存在（边界5：结果文件保留）
    canonical = OUTBOX / (eid + ".md")
    if src.resolve() != canonical.resolve():
        OUTBOX.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, canonical)

    _set_status(entry, lines, S_DONE)
    _write_inbox(lines)
    _write_json({"id": eid, "status": S_DONE})
    return 0


def _cmd_fail(args):
    with _inbox_write_lock():
        return _do_fail(args)


def _do_fail(args):
    eid, reason = args.id, args.reason
    if not ID_RE.match(eid):
        raise QueueError("非法 id：%r" % eid)
    entries, lines = _parse_inbox(_read_inbox_or_die())
    entry = _find(entries, eid)
    if entry is None:
        raise QueueError("任务不存在：%s" % eid)
    if entry["status"] != S_RUNNING:
        raise QueueError("任务 %s 状态为 %s，不能置 failed" % (eid, entry["status"]))

    now = _now_utc()
    lock_info = _read_lock_info(eid) or {}
    started_at = lock_info.get("claimed_at") or entry["fields"].get("created", "") or _rfc3339(now)
    owner = lock_info.get("owner") or entry["fields"].get("owner", "")
    OUTBOX.mkdir(parents=True, exist_ok=True)
    _atomic_write(OUTBOX / (eid + ".md"),
                  "id: %s\n"
                  "status: failed\n"
                  "started_at: %s\n"
                  "finished_at: %s\n"
                  "owner: %s\n"
                  "changed: []\n"
                  "diff: none\n"
                  "verify: none\n"
                  "open: %s\n"
                  % (eid, started_at, _rfc3339(now), owner, reason))

    _set_status(entry, lines, S_FAILED)
    _write_inbox(lines)
    _write_json({"id": eid, "status": S_FAILED})
    return 0


def _cmd_gc(args):
    with _inbox_write_lock():
        return _do_gc(args)


def _do_gc(args):
    days, yes = args.older_than, args.yes
    if days < 0:
        raise QueueError("--older-than 必须 >= 0")
    entries, lines = _parse_inbox(_read_inbox_or_die())
    now = _now_utc()
    targets = []
    for e in entries:
        if e["status"] in ARCHIVE:
            continue   # T-27：登记态 gc 不清
        if e["status"] not in PASSFAIL:
            continue
        ts = _result_finished_at(e["id"])
        if ts is None:
            ts = _parse_rfc3339(e["fields"].get("created", ""))
        if ts is None:
            continue   # 无法判断时间，保留在 inbox
        age = (now - ts).total_seconds()
        if age < GC_MIN_AGE_SECONDS:
            continue   # 距终态不足 10 分钟，一律不归档
        if age >= days * 86400:
            targets.append(e)

    ids = [e["id"] for e in targets]
    _ensure_utf8_stdout()
    print("将移动 %d 条：%s" % (len(ids), ", ".join(ids) if ids else "(无)"))
    if not yes:
        print("（预览模式，未实际移动；加 --yes 确认）")
        return 0

    # 从后往前删除 inbox 条目块，避免索引偏移；条目写入 ARCHIVE_DIR/<id>.md
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    for e in sorted(targets, key=lambda x: x["header_idx"], reverse=True):
        block = "\n".join(lines[e["header_idx"]:e["end"]]).rstrip("\n") + "\n"
        _atomic_write(ARCHIVE_DIR / (e["id"] + ".md"), block)
        del lines[e["header_idx"]:e["end"]]
    _write_inbox(lines)
    return 0


# ---------------------------------------------------------------- 账本写入（T-27）
def _md5_bytes(data):
    return hashlib.md5(data).hexdigest()


def _inbox_eol(raw):
    """探明 inbox 的行尾：出现 CRLF 就是 CRLF，否则 LF。不猜。"""
    return "CRLF" if b"\r\n" in raw else "LF"


def _header_line_bytes(raw, idx):
    """取出第 idx 行（按 \\n 切，行尾 \\r 保留）的字节。"""
    return raw.split(b"\n")[idx]


def _others_md5(raw, idx):
    """除目标标题行外全部内容的 md5。"""
    parts = raw.split(b"\n")
    rest = b"\n".join(parts[:idx] + parts[idx + 1:])
    return _md5_bytes(rest)


def _cmd_add(args):
    eid, fpath, summary = args.id, args.file, args.summary
    if eid is None and fpath is None:
        raise QueueError("--id 与 --file 必须成对出现：两个都缺")
    if eid is None or fpath is None:
        raise QueueError("--id 与 --file 必须成对出现：缺 %s"
                         % ("--id" if eid is None else "--file"))
    if not ID_RE.match(eid):
        raise QueueError("非法 id：%r" % eid)
    raw = _read_inbox_bytes()
    text = raw.decode("utf-8")
    if re.search(r"^##\s+%s\s+\[" % re.escape(eid), text, re.M):
        raise QueueError("id 已存在，拒绝重复登记：%s" % eid)
    eol = _inbox_eol(raw)
    sep = "\r\n" if eol == "CRLF" else "\n"
    vals = {F_CARDS: fpath, F_SUMMARY: summary}
    block_lines = ["## %s [%s]" % (eid, S_PENDING)]
    for k in ADD_FIELDS:
        block_lines.append("- %s: %s" % (k, vals.get(k, "")))
    block_lines.append("")
    block = sep.join(block_lines)
    if not text.endswith("\n"):
        text += sep
    new_text = text + block
    prefix_md5 = _md5_bytes(raw)
    new_bytes = new_text.encode("utf-8")
    if _md5_bytes(new_bytes[:len(raw)]) != prefix_md5:
        raise QueueError("add 前缀 md5 不一致，已回滚（未写入）")
    _atomic_write(INBOX, new_text)
    _write_json({"added": eid, "eol": eol, "prefix_md5": prefix_md5})
    return 0


def _cmd_set(args):
    eid, status = args.id, args.status
    if not ID_RE.match(eid):
        raise QueueError("非法 id：%r" % eid)
    if status not in STATUSES:
        raise QueueError("非法状态：%r（合法：%s）"
                         % (status, ", ".join(sorted(STATUSES))))
    raw = _read_inbox_bytes()
    text = raw.decode("utf-8")
    entries, lines = _parse_inbox(text)
    entry = _find(entries, eid)
    if entry is None:
        raise QueueError("id 不存在，拒绝新建行：%s" % eid)
    cur = entry["status"]
    if (cur in ARCHIVE) != (status in ARCHIVE):
        raise QueueError("拒绝登记态与任务态互转：%s %s → %s"
                         % (eid, cur, status))
    if cur == status:
        _write_json({"id": eid, "status": status, "changed": 0})
        return 0
    idx = entry["header_idx"]
    before_others = _others_md5(raw, idx)
    eol = _inbox_eol(raw)
    head = lines[idx]
    cr = "\r" if head.endswith("\r") else ""
    body = head[:-1] if cr else head
    m = HEADER_RE.match(body)
    if not m:
        raise QueueError("标题无法解析：%r" % head)
    lines[idx] = "## %s [%s]%s" % (m.group(1), status, cr)
    new_text = "\n".join(lines)
    new_bytes = new_text.encode("utf-8")
    if _others_md5(new_bytes, idx) != before_others:
        raise QueueError("set 非目标行 md5 不一致，已回滚（未写入）")
    _atomic_write(INBOX, new_text)
    _write_json({"id": eid, "status": status, "changed": 1,
                 "eol": eol, "others_md5": before_others})
    return 0



# ---------------------------------------------------------------- 时间戳（T-33）
# 本段只做三件事：打点（append-only jsonl）、比对报告头、吐报告头。
# 时间一律取系统当前时刻，不接受外部传入；解析一律认完整时间串，
# 禁止用 (\S+) 这类截断式取值（那会把「2026-12-08 23:44」截成「2026-12-08」）。
_TS_FMTS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%m-%d %H:%M")
_DATE_ONLY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}|\d{2}-\d{2})$")


def parse_ts(text):
    """完整时间串 → 带时区的 datetime。只有日期的串一律报错。"""
    if text is None:
        raise QueueError("时间串为空")
    t = str(text).strip()
    if not t:
        raise QueueError("时间串为空")
    if _DATE_ONLY_RE.match(t):
        raise QueueError("只有日期、没有时刻，拒绝当午夜处理：%r" % text)
    try:
        d = datetime.fromisoformat(t)
    except ValueError:
        d = None
        for fmt in _TS_FMTS:
            try:
                d = datetime.strptime(t, fmt)
                break
            except ValueError:
                continue
        if d is None:
            raise QueueError("时间串无法解析：%r" % text)
        if fmt == "%m-%d %H:%M":
            d = d.replace(year=datetime.now().year)
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return d


def _tslog_lines():
    if not TSLOG.exists():
        return [], b""
    raw = TSLOG.read_bytes()
    out = []
    for line in raw.decode("utf-8").splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            raise QueueError("timestamps.jsonl 有坏行：%r" % line[:40])
    return out, raw


def _stamp_append(rec):
    """追加一行；追加前后前缀 md5 必须一致，否则 exit 3。"""
    _, raw = _tslog_lines()
    prefix_md5 = _md5_bytes(raw)
    line = json.dumps(rec, ensure_ascii=False, sort_keys=True)
    buf = raw
    if buf and not buf.endswith(b"\n"):
        buf += b"\n"   # 首次创建用 LF，既有行尾不改
    new = buf + line.encode("utf-8") + b"\n"
    if len(new) - len(line.encode("utf-8")) - 1 != len(buf):
        raise QueueError("时间戳追加长度异常，已放弃写入")
    TSLOG.parent.mkdir(parents=True, exist_ok=True)
    with open(TSLOG, "ab") as fh:      # 只追加，不整文件重写
        fh.write(b"\n" if (raw and not raw.endswith(b"\n")) else b"")
        fh.write(line.encode("utf-8") + b"\n")
    after = TSLOG.read_bytes()
    if not after.startswith(raw):
        raise QueueError("追加后前缀 md5 不一致：文件被别的进程改过", code=3)
    if _md5_bytes(after[:len(raw)]) != prefix_md5:
        raise QueueError("追加后前缀 md5 不一致：文件被别的进程改过", code=3)
    return prefix_md5



def _file_sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _require_check(spec):
    """--require 前置闸：存在、非空、在根之下；返回 path/bytes/sha256 对象列表。"""
    if not spec or not str(spec).strip():
        raise QueueError("stamp end 必须带 --require（逗号分隔的产物路径），不传拒打")
    bad = []
    items = []
    for raw in [x.strip() for x in str(spec).split(",") if x.strip()]:
        p = Path(raw)
        if not p.is_absolute():
            p = REQUIRE_ROOT / raw
        try:
            p.resolve().relative_to(REQUIRE_ROOT.resolve())
        except ValueError:
            bad.append("%s 越界：必须在 %s 之下" % (raw, REQUIRE_ROOT))
            continue
        if not p.exists():
            bad.append("%s 不存在" % raw)
            continue
        if p.stat().st_size <= 0:
            bad.append("%s 是 0 字节" % raw)
            continue
        items.append({"path": str(p.resolve().relative_to(REQUIRE_ROOT.resolve())),
                      "bytes": p.stat().st_size,
                      "sha256": _file_sha256(p)})
    if bad:
        raise QueueError("--require 校验不通过，拒打 end：\n  " + "\n  ".join(bad))
    return items



def _write_order_json(eid, exit_code, scope, checked, verdict, violations=None):
    """T-45：order-check 的判定落成独立文件，报告里只引用文件名（该文件不进 --require）。"""
    payload = {
        "id": eid,
        "exit": int(exit_code),
        "scope": scope,
        "checked": int(checked),
        "verdict": verdict,
        "violations": list(violations or []),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    OUTBOX.mkdir(parents=True, exist_ok=True)
    (OUTBOX / ("%s.order.json" % eid)).write_text(
        json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return payload


def _order_check(eid):
    """判据是内容哈希：改一字节即违例，mtime 只作信息；老行只能标 unknown。"""
    if not TSLOG.exists():
        raise QueueError("timestamps.jsonl 不存在，未测", code=2)
    recs, _ = _tslog_lines()
    ends = [r for r in recs if r.get("id") == eid and r.get("phase") == "end"]
    if not ends:
        raise QueueError("order-check：jsonl 里没有 %s 的 end 记录" % eid)
    rec = ends[-1]
    end_ts = rec.get("ts", "")
    end_dt = parse_ts(end_ts)
    req = rec.get("require") or []
    hashed = [x for x in req if isinstance(x, dict) and x.get("sha256")]
    if not hashed:
        scope = "fallback"
        print("order_scope: id=%s scope=fallback end=%s" % (eid, end_ts))
        files = sorted(OUTBOX.glob("%s*.md" % eid))
        card = DATA / "cards" / ("%s.md" % eid)
        if card.exists():
            files.append(card)
        for f in files:
            m = datetime.fromtimestamp(f.stat().st_mtime).astimezone()
            print("order_info: file=%s mtime=%s late_min=%.1f mtime_role=informational"
                  % (f, m.isoformat(timespec="seconds"),
                     (m - end_dt).total_seconds() / 60.0))
        print("verdict=unknown")
        print(ORDER_NOTE)
        _write_order_json(eid, 2, "fallback", 0, "unknown")
        return 2

    scope = "require"
    print("order_scope: id=%s scope=require end=%s" % (eid, end_ts))
    checked = 0
    bad = 0
    violations = []
    for item in hashed:
        f = REQUIRE_ROOT / item["path"]
        m = datetime.fromtimestamp(f.stat().st_mtime).astimezone() if f.exists() else None
        late = "NA" if m is None else "%.1f" % ((m - end_dt).total_seconds() / 60.0)
        print("order_info: file=%s mtime=%s late_min=%s mtime_role=informational"
              % (item["path"], "NA" if m is None else m.isoformat(timespec="seconds"), late))
        if not f.exists():
            print("content_missing: file=%s" % item["path"])
            violations.append({"path": item["path"], "kind": "content_missing"})
            bad += 1
            continue
        cur_sha = _file_sha256(f)
        cur_bytes = f.stat().st_size
        if cur_sha != item["sha256"] or cur_bytes != item["bytes"]:
            print("content_changed: file=%s sha_end=%s sha_now=%s bytes_end=%s bytes_now=%s"
                  % (item["path"], item["sha256"], cur_sha, item["bytes"], cur_bytes))
            violations.append({"path": item["path"], "kind": "content_changed"})
            bad += 1
            continue
        checked += 1
    if bad:
        print("verdict=content_violation")
        print(ORDER_NOTE)
        _write_order_json(eid, 1, scope, checked, "content_violation", violations)
        return 1
    print("order_ok: id=%s scope=%s checked=%d mtime_role=informational"
          % (eid, scope, checked))
    print(ORDER_NOTE)
    _write_order_json(eid, 0, scope, checked, "order_ok")
    return 0


def _cmd_fill(eid):
    """只生成 <id>.meta.json，内容全部取自 jsonl；不碰报告正文，不接受外部时间。"""
    if not TSLOG.exists():
        raise QueueError("timestamps.jsonl 不存在，未测", code=2)
    recs, _ = _tslog_lines()
    got = {}
    for r in recs:
        if r.get("id") == eid:
            got[r.get("phase")] = r.get("ts", "")
    if "begin" not in got or "end" not in got:
        raise QueueError("jsonl 缺 begin 或 end，拒填：%s" % eid)
    b = parse_ts(got["begin"])
    e = parse_ts(got["end"])
    meta = {"id": eid, "started_at": got["begin"], "finished_at": got["end"],
            "elapsed_min": round((e - b).total_seconds() / 60.0, 1),
            "source": "timestamps.jsonl",
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds")}
    out = OUTBOX / ("%s.meta.json" % eid)
    out.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8", newline="\n")
    _stamp_append({"id": eid, "phase": "fill", "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
                   "pid": os.getpid(), "host": os.environ.get("COMPUTERNAME", "")})
    print("filled: id=%s meta=%s started_at=%s finished_at=%s"
          % (eid, out, meta["started_at"], meta["finished_at"]))
    return 0


def _cmd_stamp(args):
    if args.ts is not None:
        raise QueueError("不接受 --ts：时间只能取系统当前时刻")
    eid = args.id
    if eid is None or not ID_RE.match(eid):
        raise QueueError("非法 id：%r" % eid)

    if args.emit_header:
        recs, _ = _tslog_lines()
        got = {r.get("phase"): r.get("ts", "") for r in recs if r.get("id") == eid}
        if "begin" not in got:
            raise QueueError("jsonl 里没有 %s 的 begin 记录" % eid)
        print("id: %s" % eid)
        print("status: 待填")
        print("started_at: %s" % got["begin"])
        print("finished_at: %s" % got.get("end", "待填"))
        print("owner: 待填")
        print("changed: 待填")
        print("open: 待填")
        return 0

    if args.check:
        if not args.report:
            raise QueueError("--check 需要 --report")
        rp = Path(args.report)
        if not rp.exists():
            raise QueueError("报告不存在：%s" % rp)
        recs, _ = _tslog_lines()
        got = {r.get("phase"): r.get("ts", "") for r in recs if r.get("id") == eid}
        if not got:
            print("missing：jsonl 里没有 %s" % eid)
            return 1
        head = {}
        for line in rp.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip() == "" and head:
                break
            m = RESULT_FIELD_RE.match(line)
            if m and m.group(1) in ("started_at", "finished_at"):
                head.setdefault(m.group(1), m.group(2))
        if not head.get("started_at") or not head.get("finished_at"):
            meta = OUTBOX / ("%s.meta.json" % eid)
            if not meta.exists():
                print("no_header：报告与 meta 都没有 started_at / finished_at")
                return 1
            mj = json.loads(meta.read_text(encoding="utf-8"))
            head["started_at"] = mj.get("started_at", "")
            head["finished_at"] = mj.get("finished_at", "")
            head["_src"] = "meta"
        bad = 0
        for k in ("started_at", "finished_at"):
            mine = got.get("begin" if k == "started_at" else "end", "")
            if head[k].strip() != mine:
                bad += 1
                try:
                    da = parse_ts(head[k])
                    db = parse_ts(mine)
                    diff = "%+.1f" % ((db - da).total_seconds() / 60.0)
                except QueueError:
                    diff = "NA"
                print("%s mismatch：报告=%s jsonl=%s 差值=%s 分钟"
                      % (k, head[k].strip(), mine, diff))
        if bad == 0:
            print("match：%s 的 started_at/finished_at 与 jsonl 逐字一致（源=%s）"
                  % (eid, head.get("_src", "report")))
            return 0
        return 1

    if args.fill_header:
        return _cmd_fill(eid)

    if args.phase == "order-check":
        return _order_check(eid)

    phase = args.phase
    if phase not in ("begin", "end"):
        raise QueueError("phase 只能是 begin 或 end：%r" % phase)
    recs, _ = _tslog_lines()
    if any(r.get("id") == eid and r.get("phase") == phase for r in recs):
        raise QueueError("同一 id 同一 phase 已存在，拒绝重复追加：%s %s" % (eid, phase))
    require_list = []
    if phase == "end":
        require_list = _require_check(getattr(args, "require", None))
        if not TSLOG.exists():
            raise QueueError("timestamps.jsonl 不存在，未测", code=2)
    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    if "+" not in ts and "Z" not in ts:
        raise QueueError("当前时间串没有时区偏移，拒绝写入：%r" % ts)
    rec = {"id": eid, "phase": phase, "ts": ts, "pid": os.getpid(),
           "host": os.environ.get("COMPUTERNAME", "")}
    if require_list:
        rec["require"] = require_list
    pre = _stamp_append(rec)
    _write_json({"id": eid, "phase": phase, "ts": ts,
                 "lines": len(_tslog_lines()[0]), "prefix_md5": pre})
    return 0


# ---------------------------------------------------------------- 入口
def build_parser():
    ap = argparse.ArgumentParser(prog="queue", description="进程间任务队列")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="列出任务")
    p.add_argument("--status", choices=sorted(STATUSES), default=None)
    p.add_argument("--stream", default=None, help="只列出该 stream 的任务")
    p.set_defaults(func=_cmd_list)

    p = sub.add_parser("claim", help="领取任务（pending→running）")
    p.add_argument("id")
    p.add_argument("--owner", default=None,
                   help="领取者标识（也可用环境变量 QUEUE_OWNER）")
    p.add_argument("--stream", default=None,
                   help="只领取该 stream 的任务，不一致则拒绝")
    p.add_argument("--force", action="store_true",
                   help="运行超 30 分钟且无结果文件时强制回收")
    p.set_defaults(func=_cmd_claim)

    p = sub.add_parser("done", help="完成任务（running→done）")
    p.add_argument("id")
    p.add_argument("--file", required=True, help="结果文件路径")
    p.set_defaults(func=_cmd_done)

    p = sub.add_parser("fail", help="标记失败（running→failed）")
    p.add_argument("id")
    p.add_argument("--reason", required=True, help="失败原因")
    p.set_defaults(func=_cmd_fail)

    p = sub.add_parser("add", help="登记新任务（原子追加，状态只能 pending）")
    p.add_argument("--id", default=None, help="任务 id（与 --file 成对）")
    p.add_argument("--file", default=None, help="卡片文件名（与 --id 成对）")
    p.add_argument("--summary", default="", help="一句话摘要")
    p.set_defaults(func=_cmd_add)

    p = sub.add_parser("set", help="改状态位（原子，只动目标行）")
    p.add_argument("id")
    p.add_argument("status")
    p.set_defaults(func=_cmd_set)

    p = sub.add_parser("gc", help="归档 done/failed 条目（不动登记态）")
    p.add_argument("--older-than", type=float, required=True,
                   help="终态距今超过多少天（天）")
    p.add_argument("--yes", action="store_true", help="确认后实际移动")
    p.set_defaults(func=_cmd_gc)
    p = sub.add_parser("stamp", help="打时间戳 / 比对报告头（T-33）")
    p.add_argument("--id", default=None, help="任务 id")
    p.add_argument("phase", nargs="?", default=None,
                   choices=["begin", "end", "order-check"])
    p.add_argument("--check", action="store_true", help="比对报告头与 jsonl")
    p.add_argument("--report", default=None, help="--check 时的报告路径")
    p.add_argument("--emit-header", action="store_true", dest="emit_header",
                   help="只打印报告头，不写文件")
    p.add_argument("--ts", default=None,
                   help="不接受外部时间，传了就报错退出")
    p.add_argument("--require", default=None,
                   help="end 的产物前置闸，逗号分隔，必须存在且非空")
    p.add_argument("--fill-header", nargs="?", const=True, default=None,
                   dest="fill_header",
                   help="生成 <id>.meta.json（end 之后可用，不接受外部时间）")
    p.set_defaults(func=_cmd_stamp)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except QueueError as exc:
        sys.stderr.write("错误：%s\n" % exc)
        return exc.code
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
