"""自动生成项目进度快照 PROGRESS.md。

设计边界（TRAE + TapTap AI 评审结论）：
- 只写独立 PROGRESS.md，不改 README 的人工结论；
- 输入全部来自可复核来源：git / selftest_last_run.txt / baseline.py --json /
  metrics.jsonl / runner_last_run.log / watch.pid / watch.log / inbox；
- 不写机器名、用户名、绝对路径；不自动改 hosts / 代理；
- --check：只比较不落盘，变化退出 1，不变退出 0；
- --write：原子写 PROGRESS.md；
- --commit-push：只提交 PROGRESS.md（显式 pathspec + 提交后复核），带 [skip ci]；
  工作树有非 PROGRESS.md 改动时只更新本地报告并标记 STALE，不提交不推送；
  有非进度提交待推送时只生成不推送；push 失败保留本地提交并写 pending，下次重试。
"""
import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
PROGRESS = BASE / "PROGRESS.md"
STATE = BASE / ".git" / "progress_sync_state.json"
LOCK = BASE / ".git" / "progress_sync.lock"
LOG = BASE / "progress_sync.log"


def find_git():
    exe = shutil.which("git")
    if exe:
        return exe
    for p in (r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files\Git\bin\git.exe"):
        if os.path.exists(p):
            return p
    return "git"


GIT = find_git()


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg)
    try:
        print(line)
    except Exception:
        pass
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def run(cmd, timeout=60, cwd=None, env=None):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, cwd=cwd or str(BASE), env=env)
        return r.returncode, r.stdout or "", r.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", "timeout after %ss" % timeout
    except Exception as e:
        return 1, "", repr(e)


def git(args, timeout=60):
    return run([GIT, "-C", str(BASE)] + list(args), timeout=timeout)


def fmt_mtime(path):
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def pid_alive(pid):
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
            if h:
                ctypes.windll.kernel32.CloseHandle(h)
                return True
            return False
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def git_status_entries():
    rc, out, _ = git(["status", "--porcelain"])
    if rc != 0:
        return []
    return [ln for ln in out.splitlines() if ln.strip()]


def nonprogress_dirty(entries=None):
    entries = git_status_entries() if entries is None else entries
    res = []
    for ln in entries:
        path = ln[3:].strip() if len(ln) > 3 else ""
        if path == "PROGRESS.md":
            continue
        res.append(ln)
    return res


def selftest_facts():
    p = BASE / "selftest_last_run.txt"
    if not p.exists():
        return {"missing": "selftest_last_run.txt 不存在"}
    txt = p.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"汇总[：:]\s*(\d+)\s*条判据[，,]\s*(\d+)\s*PASS[，,]\s*(\d+)\s*FAIL", txt)
    if not m:
        return {"missing": "selftest_last_run.txt 未找到汇总行", "mtime": fmt_mtime(p)}
    total, passed, failed = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return {"total": total, "pass": passed, "fail": failed,
            "ok": failed == 0, "mtime": fmt_mtime(p)}


def baseline_facts():
    p = BASE / "baseline.py"
    if not p.exists():
        return {"missing": "baseline.py 不存在"}
    rc, out, err = run([sys.executable, "-X", "utf8", str(p), "--json"], timeout=60)
    if rc != 0:
        return {"missing": "baseline.py 执行失败/超时: %s" % (err.strip()[:160] or "rc=%s" % rc)}
    try:
        d = json.loads(out)
        ev = d.get("events", {})
        verdicts = ev.get("verdicts", {})
        return {
            "total": ev.get("total"),
            "success_rate_pct": ev.get("success_rate_pct"),
            "handled_success_rate_pct": ev.get("handled_success_rate_pct"),
            "false_green_rate_pct": ev.get("false_green_rate_pct"),
            "verdicts": verdicts,
        }
    except Exception as e:
        return {"missing": "baseline.py JSON 解析失败: %r" % e}


def recent_real_runs(limit=3):
    p = BASE / "metrics.jsonl"
    if not p.exists():
        return [], "metrics.jsonl 不存在"
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
    except Exception as e:
        return [], "metrics.jsonl 读取失败: %r" % e
    runs = []
    for ln in reversed(lines):
        try:
            d = json.loads(ln)
        except Exception:
            continue
        src = str(d.get("source") or "")
        task = str(d.get("task") or "")
        if src == "selftest" or task.startswith("selftest-"):
            continue
        runs.append(d)
        if len(runs) >= limit:
            break
    runs.reverse()
    return runs, ""


def runner_facts():
    p = BASE / "runner_last_run.log"
    if not p.exists():
        return {"missing": "runner_last_run.log 不存在"}
    txt = p.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"汇总[：:]\s*(\d+)\s*条判据[，,]\s*(\d+)\s*PASS[，,]\s*(\d+)\s*FAIL", txt)
    if not m:
        return {"missing": "runner_last_run.log 未找到汇总行", "mtime": fmt_mtime(p)}
    return {"total": int(m.group(1)), "pass": int(m.group(2)), "fail": int(m.group(3)),
            "mtime": fmt_mtime(p)}


def watch_facts():
    out = {}
    pidp = BASE / "watch.pid"
    watcher_pid = None
    try:
        watcher_pid = int(pidp.read_text(encoding="utf-8").strip().split()[0])
    except Exception:
        watcher_pid = None
    out["pid"] = watcher_pid
    out["alive"] = pid_alive(watcher_pid) if watcher_pid else False
    try:
        out["inbox"] = len(list((BASE / "inbox").glob("*.json")))
    except Exception:
        out["inbox"] = None
    out["last_event"] = None
    lp = BASE / "watch.log"
    if lp.exists():
        try:
            lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
            for ln in reversed(lines):
                m = re.match(r"^\d{2}:\d{2}:\d{2}\s+\[([^\]]+)\]\s+exit=(-?\d+)", ln)
                if m:
                    out["last_event"] = {"task": os.path.basename(m.group(1)),
                                         "exit": int(m.group(2))}
                    break
        except Exception:
            pass
    return out


def is_progress_subject(s):
    return str(s or "").startswith("chore(progress):")


def last_nonprogress_commit(rev=None):
    args = ["log", "-60", "--format=%H%x09%s"]
    if rev:
        args.append(rev)
    rc, out, _ = git(args)
    if rc == 0:
        for ln in out.splitlines():
            if "\t" in ln:
                h, s = ln.split("\t", 1)
                if not is_progress_subject(s):
                    return h, s
    return "", ""


def collect():
    facts = {}
    rc, head, _ = git(["rev-parse", "HEAD"])
    facts["raw_head"] = head.strip() if rc == 0 else ""
    code_head, code_subject = last_nonprogress_commit()
    if not code_head:
        code_head, code_subject = facts["raw_head"], ""
    facts["head"] = code_head
    facts["head_subject"] = code_subject
    rc, branch, _ = git(["rev-parse", "--abbrev-ref", "HEAD"])
    facts["branch"] = branch.strip() if rc == 0 else ""
    rc, origin, _ = git(["rev-parse", "--verify", "origin/main"])
    facts["origin"] = origin.strip() if rc == 0 else ""
    origin_code, _ = last_nonprogress_commit("origin/main") if facts["origin"] else ("", "")
    facts["origin_code"] = origin_code
    ahead = behind = None
    if code_head and origin_code:
        rc, cnt, _ = git(["rev-list", "--left-right", "--count",
                          "%s...%s" % (origin_code, code_head)])
        if rc == 0 and cnt.strip():
            parts = cnt.split()
            if len(parts) == 2:
                behind, ahead = int(parts[0]), int(parts[1])
    facts["ahead"] = ahead
    facts["behind"] = behind
    entries = git_status_entries()
    facts["dirty_all"] = entries
    facts["dirty_nonprogress"] = nonprogress_dirty(entries)
    rc, log_out, _ = git(["log", "-40", "--format=%h%x09%s"])
    facts["recent_commits"] = []
    if rc == 0:
        for ln in log_out.splitlines():
            if "\t" in ln:
                h, s = ln.split("\t", 1)
                if not is_progress_subject(s):
                    facts["recent_commits"].append((h, s))
            if len(facts["recent_commits"]) >= 5:
                break
    facts["outgoing"] = []
    facts["nonprogress_outgoing"] = []
    if facts["origin"]:
        rc, outg, _ = git(["log", "--format=%h%x09%s", "origin/main..HEAD"])
        if rc == 0:
            for ln in outg.splitlines():
                if "\t" in ln:
                    h, s = ln.split("\t", 1)
                    facts["outgoing"].append((h, s))
                    if not is_progress_subject(s):
                        facts["nonprogress_outgoing"].append((h, s))
    facts["selftest"] = selftest_facts()
    facts["baseline"] = baseline_facts()
    facts["runs"], facts["runs_err"] = recent_real_runs(3)
    facts["runner"] = runner_facts()
    facts["watch"] = watch_facts()
    return facts


def render(facts):
    lines = []
    lines.append("# 项目自动进度（机器生成）")
    lines.append("")
    lines.append("> 本文件由 `progress_sync.py` 自动生成，只陈述可复核的机器事实，不替代 `README.md` 的人工结论。")
    lines.append("> 请勿手工编辑；同一组输入连续生成字节一致；不包含机器名、用户名或绝对路径。")
    lines.append("> `chore(progress):` 自动进度提交不计入代码 HEAD、最近提交和领先/落后，避免自激循环。")
    lines.append("")
    lines.append("## 1. 代码状态")
    lines.append("")
    lines.append("- 分支：`%s`" % (facts.get("branch") or "（未知）"))
    head = facts.get("head") or ""
    lines.append("- 代码 HEAD（排除自动进度提交）：`%s` %s" % (
        head[:12] if head else "（未知）", facts.get("head_subject") or ""))
    origin_code = facts.get("origin_code") or ""
    lines.append("- origin/main 最新非进度提交：`%s`" % (
        origin_code[:12] if origin_code else "（未拉取/未知）"))
    ahead, behind = facts.get("ahead"), facts.get("behind")
    lines.append("- 代码提交领先/落后：ahead %s / behind %s" % (
        "?" if ahead is None else ahead, "?" if behind is None else behind))
    dirty = facts.get("dirty_nonprogress") or []
    lines.append("- 未提交改动（不含 PROGRESS.md）：%d 个" % len(dirty))
    for ln in dirty[:10]:
        lines.append("  - `%s`" % ln)
    if len(dirty) > 10:
        lines.append("  - … 其余 %d 个" % (len(dirty) - 10))
    nonprog = facts.get("nonprogress_outgoing") or []
    lines.append("- 待推送的非进度提交：%d 个" % len(nonprog))
    for h, s in nonprog[:5]:
        lines.append("  - `%s` %s" % (h, s))
    lines.append("")

    lines.append("## 2. 最近提交")
    lines.append("")
    for h, s in facts.get("recent_commits") or []:
        lines.append("- `%s` %s" % (h, s))
    if not facts.get("recent_commits"):
        lines.append("- （无数据）")
    lines.append("")

    lines.append("## 3. 自检（selftest_last_run.txt）")
    lines.append("")
    st = facts.get("selftest") or {}
    if st.get("missing"):
        lines.append("- 数据缺失：%s" % st["missing"])
    else:
        lines.append("- 汇总：%d 条判据，%d PASS，%d FAIL（exit 推断：%s）；文件时间：%s" % (
            st["total"], st["pass"], st["fail"], "0" if st["ok"] else "2",
            st.get("mtime", "")))
    lines.append("")

    lines.append("## 4. 基线（baseline.py --json，口径排除 selftest）")
    lines.append("")
    b = facts.get("baseline") or {}
    if b.get("missing"):
        lines.append("- 数据缺失：%s" % b["missing"])
    else:
        v = b.get("verdicts") or {}
        lines.append("- 样本 %s；成功率 %s%%；处理成功率 %s%%；假绿率 %s%%" % (
            b.get("total"), b.get("success_rate_pct"), b.get("handled_success_rate_pct"),
            b.get("false_green_rate_pct")))
        lines.append("- verdict 分布：" + "，".join(
            "%s=%s" % (k, v.get(k, 0)) for k in ("PASS", "FAIL", "REFUSED", "UNVERIFIABLE")))
    lines.append("")

    lines.append("## 5. 最近真实运行（metrics.jsonl，排除 selftest）")
    lines.append("")
    runs = facts.get("runs") or []
    if facts.get("runs_err"):
        lines.append("- 数据缺失：%s" % facts["runs_err"])
    elif not runs:
        lines.append("- 暂无真实运行记录")
    else:
        for r in runs:
            lines.append("- %s `%s` %s → %s%s (%sms)" % (
                r.get("ts", ""), r.get("task", ""), r.get("check", ""),
                r.get("verdict", ""),
                ("/" + str(r.get("failure_code"))) if r.get("failure_code") else "",
                r.get("duration_ms", "")))
    lines.append("")

    lines.append("## 6. Runner 汇总（runner_last_run.log）")
    lines.append("")
    rf = facts.get("runner") or {}
    if rf.get("missing"):
        lines.append("- 数据缺失：%s" % rf["missing"])
    else:
        lines.append("- 汇总：%d 条判据，%d PASS，%d FAIL；文件时间：%s" % (
            rf["total"], rf["pass"], rf["fail"], rf.get("mtime", "")))
    lines.append("")

    lines.append("## 7. Watcher 状态")
    lines.append("")
    w = facts.get("watch") or {}
    lines.append("- watch.pid=%s，alive=%s，inbox 待处理=%s 个" % (
        w.get("pid"), w.get("alive"), w.get("inbox")))
    ev = w.get("last_event")
    if ev:
        lines.append("- 最近事件：`%s` exit=%s" % (ev["task"], ev["exit"]))
    else:
        lines.append("- 最近事件：无可用记录")
    lines.append("")
    return "\n".join(lines) + "\n"


def read_current():
    try:
        return PROGRESS.read_text(encoding="utf-8")
    except Exception:
        return ""


def write_progress(text):
    tmp = PROGRESS.with_name(PROGRESS.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, PROGRESS)


def load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(d):
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        with open(STATE, "w", encoding="utf-8", newline="\n") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log("state save failed: %r" % (e,))


def acquire_lock():
    for _ in range(2):
        try:
            fd = os.open(str(LOCK), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.write(fd, ("%d %f" % (os.getpid(), time.time())).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                parts = LOCK.read_text(encoding="utf-8").strip().split()
                old_pid, old_ts = int(parts[0]), float(parts[1])
                if time.time() - old_ts > 600 and not pid_alive(old_pid):
                    LOCK.unlink()
                    continue
            except Exception:
                pass
            return False
        except Exception:
            return False
    return False


def release_lock():
    try:
        LOCK.unlink()
    except Exception:
        pass


def do_check():
    facts = collect()
    text = render(facts)
    changed = text != read_current()
    print("changed=%s bytes=%d" % (changed, len(text.encode("utf-8"))))
    return 1 if changed else 0


def do_write():
    facts = collect()
    text = render(facts)
    changed = text != read_current()
    if changed:
        write_progress(text)
    print("changed=%s bytes=%d" % (changed, len(text.encode("utf-8"))))
    return 0


def do_commit_push():
    if not acquire_lock():
        log("locked: another progress_sync is running (or lock not stale)")
        return 0
    try:
        facts = collect()
        text = render(facts)
        changed = text != read_current()
        if changed:
            write_progress(text)
        state = load_state()
        state["last_content_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        state["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")

        entries = git_status_entries()
        dirty = nonprogress_dirty(entries)
        if dirty:
            state["last_result"] = "STALE_DIRTY"
            save_state(state)
            log("STALE: working tree has %d non-progress change(s); wrote local PROGRESS.md only, skip commit/push" % len(dirty))
            return 0

        committed = False
        if changed:
            rc, out, err = git(["add", "--", "PROGRESS.md"])
            if rc != 0:
                log("git add failed: %s" % err.strip()[:300])
                return 1
            rc_diff, _, _ = git(["diff", "--cached", "--quiet", "--", "PROGRESS.md"])
            if rc_diff == 0:
                changed = False
                log("no change vs HEAD; nothing to commit")
            rc, out, err = git(["commit", "-m", "chore(progress): auto sync [skip ci]", "--", "PROGRESS.md"]) if changed else (0, "", "")
            if changed and rc != 0:
                log("git commit failed: %s" % (err.strip() or out.strip())[:300])
                state["last_result"] = "COMMIT_FAILED"
                save_state(state)
                return 1
            if changed:
                rc, names, _ = git(["show", "--pretty=format:", "--name-only", "HEAD"])
                touched = [x for x in names.splitlines() if x.strip()]
                if touched != ["PROGRESS.md"]:
                    log("REFUSE push: auto commit touched unexpected files: %r" % touched)
                    state["last_result"] = "BAD_COMMIT_FILES"
                    save_state(state)
                    return 1
                committed = True
                log("committed: chore(progress): auto sync [skip ci]")

        # 推送前复核：只允许推送纯进度提交
        rc, outg, _ = git(["log", "--format=%h%x09%s", "origin/main..HEAD"])
        nonprog = []
        if rc == 0:
            for ln in outg.splitlines():
                if "\t" in ln:
                    h, s = ln.split("\t", 1)
                    if not is_progress_subject(s):
                        nonprog.append((h, s))
        if nonprog:
            state["last_result"] = "STALE_NONPROGRESS_AHEAD"
            save_state(state)
            log("SKIP push: non-progress outgoing commits present: %s" %
                ", ".join("%s %s" % (h, s[:60]) for h, s in nonprog[:5]))
            return 0

        ahead = 0
        rc, cnt, _ = git(["rev-list", "--count", "origin/main..HEAD"])
        if rc == 0:
            try:
                ahead = int(cnt.strip())
            except Exception:
                ahead = 0
        need_push = bool(committed or state.get("push_pending") or ahead > 0)
        if not need_push:
            state["last_result"] = "NO_CHANGE"
            state["push_pending"] = False
            save_state(state)
            log("no change; nothing to commit or push")
            return 0

        pushed = False
        last_err = ""
        for attempt in range(2):
            rc, out, err = git(["push", "origin", "main"], timeout=60)
            if rc == 0:
                pushed = True
                break
            last_err = (err.strip() or out.strip())[:300]
            if attempt == 0:
                time.sleep(2)
        if pushed:
            state["push_pending"] = False
            state["last_result"] = "PUSHED"
            state["last_push"] = time.strftime("%Y-%m-%d %H:%M:%S")
            log("pushed origin/main")
        else:
            state["push_pending"] = True
            state["last_result"] = "PUSH_FAILED"
            state["last_push_error"] = last_err
            log("PUSH_FAILED (kept local commit, pending retry next run): %s" % last_err)
        save_state(state)
        return 0
    finally:
        release_lock()


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true", help="只生成并比较，变化退出 1")
    g.add_argument("--write", action="store_true", help="生成并原子写 PROGRESS.md")
    g.add_argument("--commit-push", action="store_true", help="写 + 仅提交 PROGRESS.md + 可选 push")
    args = ap.parse_args()
    if args.check:
        return do_check()
    if args.write:
        return do_write()
    return do_commit_push()


if __name__ == "__main__":
    sys.exit(main())