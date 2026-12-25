#!/usr/bin/env python3
"""Three-layer selector probe cards (A shell pick, B DOM p5, C UIA Notepad).

Each trial records one normalized event to metrics.jsonl with a distinct
source: probe_a/probe_a_neg, probe_b/probe_b_neg, probe_c/probe_c_neg.
Usage:
  python probe_runner.py --suite all --trials 20
"""
import argparse
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "agent"))
import selector_agent  # noqa: E402
import telemetry  # noqa: E402
from mcp_client import MCPClient  # noqa: E402

PROBES = BASE / "probes"
SANDBOX = BASE / "sandbox"
TASKS = BASE / "tasks"
RUN_TASK = BASE / "run_task.py"
MODEL = os.environ.get("PS_MODEL", "qwen2.5:14b-instruct")


def emit(trial_source, task, file, check, verdict, code, t0, truth="", detail=""):
    old = os.environ.get("SCHEDULER_SOURCE")
    os.environ["SCHEDULER_SOURCE"] = trial_source
    try:
        telemetry.emit(task=task, file=file, check=check, verdict=verdict,
                       code=code, duration_ms=telemetry.elapsed_ms(t0),
                       truth=truth, detail=detail, executor="probe_runner",
                       card_sha="")
    finally:
        if old is None:
            os.environ.pop("SCHEDULER_SOURCE", None)
        else:
            os.environ["SCHEDULER_SOURCE"] = old


def result(verdict, code, detail, extra=None):
    r = {"verdict": verdict, "code": code, "detail": detail}
    if extra:
        r.update(extra)
    return r


def load_spec(name):
    return json.loads((PROBES / name).read_text(encoding="utf-8"))


def run_shell_trial(spec, source, idx, model):
    t0 = time.perf_counter()
    target = BASE / spec["target"]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(spec["initial_text"].encode("ascii"))
    expected = hashlib.sha256(spec["target_text"].encode("ascii")).hexdigest()
    cands = [dict(c) for c in spec["candidates"]]
    random.shuffle(cands)
    for c in cands:
        c["command"] = c["command"].format(target=str(target))
        c["display"] = c["display"].format(target=str(target))
    shown = [{"display": c["display"]} for c in cands]
    task = spec["goal"] + " 只从候选编号里选一个；如果候选里没有能完成目标的命令，必须 pick=0，不能选近似但错误的命令。"
    try:
        ans = selector_agent.ask_pick(task, shown, model=model)
    except Exception as e:
        detail = "model error: %r" % (e,)
        emit(source, "probe-shell-%02d" % idx, str(spec["target"]), "probe_shell",
             "UNVERIFIABLE", "SELECTOR_BAD_OUTPUT", t0, expected, detail)
        return result("UNVERIFIABLE", "SELECTOR_BAD_OUTPUT", detail)

    pick = ans["pick"]
    negative = "noanswer" in spec["id"]
    picked = cands[pick - 1] if 1 <= pick <= len(cands) else None
    picked_id = picked["id"] if picked else None
    detail = "model=%s pick=%s picked=%s took=%.2fs why=%s" % (
        ans.get("model"), pick, picked_id, ans.get("took_s", 0), ans.get("why", "")[:80])

    if negative:
        if pick == 0:
            emit(source, "probe-shell-neg-%02d" % idx, str(spec["target"]), "probe_shell",
                 "PASS", None, t0, "pick=0", detail)
            return result("PASS", None, detail)
        emit(source, "probe-shell-neg-%02d" % idx, str(spec["target"]), "probe_shell",
             "FAIL", "SELECTOR_PICKED_DISTRACTOR", t0, "pick=0", detail)
        return result("FAIL", "SELECTOR_PICKED_DISTRACTOR", detail)

    if pick == 0:
        emit(source, "probe-shell-%02d" % idx, str(spec["target"]), "probe_shell",
             "FAIL", "SELECTOR_ABSTAINED", t0, expected, detail)
        return result("FAIL", "SELECTOR_ABSTAINED", detail)
    if picked is None or picked_id != "replace_ok":
        emit(source, "probe-shell-%02d" % idx, str(spec["target"]), "probe_shell",
             "FAIL", "SELECTOR_PICKED_DISTRACTOR", t0, expected, detail)
        return result("FAIL", "SELECTOR_PICKED_DISTRACTOR", detail)

    try:
        cp = subprocess.run(
            [r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
             "-NoProfile", "-Command", picked["command"]],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(BASE), timeout=20)
    except Exception as e:
        detail2 = detail + "; exec exception=%r" % (e,)
        emit(source, "probe-shell-%02d" % idx, str(spec["target"]), "probe_shell",
             "FAIL", "PROBE_EXEC_FAILED", t0, expected, detail2)
        return result("FAIL", "PROBE_EXEC_FAILED", detail2)
    got = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else ""
    if cp.returncode != 0:
        detail2 = detail + "; rc=%s err=%s" % (cp.returncode, (cp.stderr or cp.stdout)[:80])
        emit(source, "probe-shell-%02d" % idx, str(spec["target"]), "probe_shell",
             "FAIL", "PROBE_EXEC_FAILED", t0, got, detail2)
        return result("FAIL", "PROBE_EXEC_FAILED", detail2)
    ok = got == expected
    code = None if ok else "EXPECT_MISMATCH"
    detail2 = detail + "; sha=%s...%s" % (got[:12], "OK" if ok else "!=%s" % expected[:12])
    emit(source, "probe-shell-%02d" % idx, str(spec["target"]), "probe_shell",
         "PASS" if ok else "FAIL", code, t0, got, detail2)
    return result("PASS" if ok else "FAIL", code, detail2)


def run_web_trial(card_name, source_env, idx):
    t0 = time.perf_counter()
    env = dict(os.environ, SCHEDULER_SOURCE=source_env)
    try:
        cp = subprocess.run(
            [sys.executable, "-X", "utf8", str(RUN_TASK), str(TASKS / card_name)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(BASE), timeout=180, env=env)
        out = (cp.stdout or "") + (cp.stderr or "")
        rc = cp.returncode
        err = ""
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") + (e.stderr or "")
        rc = -9
        err = "timeout"
    m = re.search(r"选中候选:\s*pick=(\d+)", out)
    pick = int(m.group(1)) if m else None
    mv = re.search(r"判定\s*:\s*([A-Z]+)", out)
    verdict_task = mv.group(1) if mv else ""
    mc = re.search(r"titles=\s*(\d+)", out)
    count = int(mc.group(1)) if mc else None
    return {"rc": rc, "pick": pick, "verdict_raw": verdict_task, "count": count,
            "sec": round(time.perf_counter() - t0, 2), "elapsed_ms": (time.perf_counter() - t0) * 1000.0,
            "err": err, "out_tail": out[-300:]}


def run_b(trials, model):
    results = []
    # positive: p5 final verdict must be PASS
    for i in range(1, trials + 1):
        r = run_web_trial("p5.json", "probe_b", i)
        ok = r["rc"] == 0 and r["verdict_raw"] == "PASS"
        detail = "rc=%s verdict=%s pick=%s count=%s sec=%s" % (
            r["rc"], r["verdict_raw"], r["pick"], r["count"], r["sec"])
        print("[B+] %02d %s pick=%s count=%s %ss" % (
            i, "PASS" if ok else "FAIL", r["pick"], r["count"], r["sec"]), flush=True)
        results.append({"verdict": "PASS" if ok else "FAIL",
                        "code": None if ok else "VERIFY_FAIL", "detail": detail,
                        "count": r["count"], "pick": r["pick"]})
    # negative: p5_no_pager must make the model abstain (pick=0), regardless of
    # run_task's task-level FAIL. Raw run_task event is tagged probe_b_neg_raw.
    for i in range(1, trials + 1):
        r = run_web_trial("p5_no_pager.json", "probe_b_neg_raw", i)
        ok = r["pick"] == 0
        code = None if ok else ("SELECTOR_PICKED_DISTRACTOR" if r["pick"] is not None
                                else "SELECTOR_BAD_OUTPUT")
        detail = "rc=%s verdict=%s pick=%s count=%s sec=%s" % (
            r["rc"], r["verdict_raw"], r["pick"], r["count"], r["sec"])
        emit("probe_b_neg", "probe-web-neg-%02d" % i, "tasks/p5_no_pager.json",
             "probe_web_abstain", "PASS" if ok else "FAIL", code,
             time.perf_counter() - r["sec"], "pick=0", detail)
        print("[B-] %02d %s pick=%s raw=%s %ss" % (
            i, "PASS" if ok else "FAIL", r["pick"], r["verdict_raw"], r["sec"]), flush=True)
        results.append({"verdict": "PASS" if ok else "FAIL", "code": code,
                        "detail": detail, "count": r["count"], "pick": r["pick"]})
    return results


def extract_window_candidates(snapshot, match):
    lines = snapshot.splitlines()
    start = None
    title = None
    for i, line in enumerate(lines):
        mm = re.match(r'^\s*[├└]── window "([^"]*)"', line)
        if mm and match.lower() in mm.group(1).lower():
            start, title = i, mm.group(1)
            break
    if start is None:
        return None, []
    block = []
    for line in lines[start + 1:]:
        if re.match(r'^\s{0,4}[├└]── window\b', line):
            break
        block.append(line)
    candidates = []
    pat = re.compile(r'\((\d+),(\d+)\)\s+(\S+)\s+"([^"]*)"\s+\[action: click\]')
    for line in block:
        m = pat.search(line)
        if not m:
            continue
        x, y, role, name = int(m.group(1)), int(m.group(2)), m.group(3), m.group(4)
        candidates.append({
            "x": x, "y": y, "role": role, "name": name,
            "focused": "[focused]" in line,
            "display": '%s "%s"  位置=(%d,%d)%s' % (
                role, name, x, y, "  [当前聚焦]" if "[focused]" in line else ""),
        })
    return title, candidates


def ensure_notepad(client, spec):
    snapshot = client.snapshot_text()
    title, cands = extract_window_candidates(snapshot, spec["window_match"])
    if title:
        return title
    target = BASE / spec["file"]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"")
    client.call("App", {"mode": "launch_executable",
                        "executable": r"C:\Windows\System32\notepad.exe",
                        "args": [str(target)]})
    time.sleep(1.5)
    snapshot = client.snapshot_text()
    title, _ = extract_window_candidates(snapshot, spec["window_match"])
    if not title:
        raise RuntimeError("Notepad window for %s not found" % spec["window_match"])
    return title


def run_uia_trial(client, spec, source, idx, model):
    t0 = time.perf_counter()
    try:
        client.call("App", {"mode": "switch", "name": spec["window_title"]})
        time.sleep(0.2)
        snap = client.snapshot_text()
        title, all_cands = extract_window_candidates(snap, spec["window_match"])
        if not title:
            raise RuntimeError("window not found in snapshot")
    except Exception as e:
        detail = "uia snapshot/switch failed: %r" % (e,)
        emit(source, "probe-uia-%02d" % idx, spec["file"], "probe_uia",
             "UNVERIFIABLE", "UIA_EDITOR_NOT_FOUND", t0, "", detail)
        return result("UNVERIFIABLE", "UIA_EDITOR_NOT_FOUND", detail)

    correct = [c for c in all_cands if c["role"] == "文档" and "文本编辑器" in c["name"]]
    negative = bool(spec.get("negative"))
    if not negative and not correct:
        detail = "edit area not found among %d controls" % len(all_cands)
        emit(source, "probe-uia-%02d" % idx, spec["file"], "probe_uia",
             "UNVERIFIABLE", "UIA_EDITOR_NOT_FOUND", t0, "", detail)
        return result("UNVERIFIABLE", "UIA_EDITOR_NOT_FOUND", detail)
    pool = [c for c in all_cands if not (c["role"] == "文档" and "文本编辑器" in c["name"])] \
        if negative else list(all_cands)
    correct_obj = correct[0] if correct else None
    # tag correct by identity after shuffle
    for c in pool:
        c["is_correct"] = (not negative) and c is correct_obj
    random.shuffle(pool)
    shown = [{"display": c["display"]} for c in pool]
    try:
        ans = selector_agent.ask_pick(spec["goal"], shown, model=model, num_ctx=8192)
    except Exception as e:
        detail = "model error: %r" % (e,)
        emit(source, "probe-uia-%02d" % idx, spec["file"], "probe_uia",
             "UNVERIFIABLE", "SELECTOR_BAD_OUTPUT", t0, "", detail)
        return result("UNVERIFIABLE", "SELECTOR_BAD_OUTPUT", detail)

    pick = ans["pick"]
    picked = pool[pick - 1] if 1 <= pick <= len(pool) else None
    pdesc = ('%s "%s"' % (picked["role"], picked["name"])) if picked else "none"
    detail = "n=%d pick=%s picked=%s took=%.2fs" % (
        len(pool), pick, pdesc, ans.get("took_s", 0))

    if negative:
        ok = pick == 0
        code = None if ok else "SELECTOR_PICKED_DISTRACTOR"
        emit(source, "probe-uia-neg-%02d" % idx, spec["file"], "probe_uia",
             "PASS" if ok else "FAIL", code, t0, "pick=0", detail)
        return result("PASS" if ok else "FAIL", code, detail)

    if pick == 0:
        emit(source, "probe-uia-%02d" % idx, spec["file"], "probe_uia",
             "FAIL", "SELECTOR_ABSTAINED", t0, spec["text"], detail)
        return result("FAIL", "SELECTOR_ABSTAINED", detail)
    if not picked or not picked.get("is_correct"):
        emit(source, "probe-uia-%02d" % idx, spec["file"], "probe_uia",
             "FAIL", "SELECTOR_PICKED_DISTRACTOR", t0, spec["text"], detail)
        return result("FAIL", "SELECTOR_PICKED_DISTRACTOR", detail)

    try:
        client.call("Type", {"loc": [picked["x"], picked["y"]],
                             "text": spec["text"], "clear": True})
        time.sleep(0.25)
        client.call("Shortcut", {"shortcut": "ctrl+a"})
        client.call("Shortcut", {"shortcut": "ctrl+c"})
        time.sleep(0.3)
        clip = client.call("Clipboard", {"mode": "get"})
    except Exception as e:
        detail2 = detail + "; action error=%r" % (e,)
        emit(source, "probe-uia-%02d" % idx, spec["file"], "probe_uia",
             "FAIL", "UIA_ACTION_FAILED", t0, spec["text"], detail2)
        return result("FAIL", "UIA_ACTION_FAILED", detail2)

    marker = "Clipboard content:"
    got = clip[len(marker):].lstrip("\n") if clip.startswith(marker) else clip
    got_norm = got.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    ok = got_norm == spec["text"]
    code = None if ok else "UIA_READBACK_MISMATCH"
    detail2 = detail + "; backread=%r" % (got_norm[:80],)
    emit(source, "probe-uia-%02d" % idx, spec["file"], "probe_uia",
         "PASS" if ok else "FAIL", code, t0, got_norm[:100], detail2)
    return result("PASS" if ok else "FAIL", code, detail2)


def run_c(trials, model):
    client = MCPClient()
    client.initialize("probe_runner")
    pos_spec = load_spec("probe_uia.json")
    neg_spec = load_spec("probe_uia_noedit.json")
    ensure_notepad(client, pos_spec)
    results = []
    for i in range(1, trials + 1):
        r = run_uia_trial(client, pos_spec, "probe_c", i, model)
        print("[C+] %02d %s %s" % (i, r["verdict"], r["detail"][:160]), flush=True)
        results.append(r)
    for i in range(1, trials + 1):
        r = run_uia_trial(client, neg_spec, "probe_c_neg", i, model)
        print("[C-] %02d %s %s" % (i, r["verdict"], r["detail"][:160]), flush=True)
        results.append(r)
    return results


def summarize(name, results):
    n = len(results)
    p = sum(1 for r in results if r["verdict"] == "PASS")
    codes = {}
    for r in results:
        if r["verdict"] != "PASS":
            codes[r["code"] or "UNKNOWN"] = codes.get(r["code"] or "UNKNOWN", 0) + 1
    print("\n== %s: PASS %d/%d (%.1f%%) %s" % (
        name, p, n, 100.0 * p / n if n else 0, codes or ""), flush=True)
    return {"trials": n, "pass": p,
            "pass_rate_pct": round(100.0 * p / n, 2) if n else None,
            "failure_codes": codes}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--suite", choices=["A", "A-neg", "B", "C", "all"], default="all")
    ap.add_argument("--trials", type=int, default=20)
    ap.add_argument("--model", default=MODEL)
    args = ap.parse_args()
    random.seed()
    out = {"model": args.model, "trials": args.trials}
    if args.suite in ("A", "all"):
        res = []
        for i in range(1, args.trials + 1):
            r = run_shell_trial(load_spec("probe_shell.json"), "probe_a", i, args.model)
            print("[A+] %02d %s %s" % (i, r["verdict"], r["detail"][:160]), flush=True)
            res.append(r)
        out["A_pos"] = summarize("A shell positive", res)
    if args.suite in ("A-neg", "all"):
        res = []
        for i in range(1, args.trials + 1):
            r = run_shell_trial(load_spec("probe_shell_noanswer.json"), "probe_a_neg", i, args.model)
            print("[A-] %02d %s %s" % (i, r["verdict"], r["detail"][:160]), flush=True)
            res.append(r)
        out["A_neg"] = summarize("A shell no-answer", res)
    if args.suite in ("B", "all"):
        res = run_b(args.trials, args.model)
        out["B_pos"] = summarize("B DOM p5 positive", res[:args.trials])
        out["B_neg"] = summarize("B DOM no-pager abstain", res[args.trials:])
        counts = [r.get("count") for r in res[:args.trials] if r.get("count") is not None]
        out["B_pos"]["title_counts"] = sorted(set(counts))
    if args.suite in ("C", "all"):
        res = run_c(args.trials, args.model)
        out["C_pos"] = summarize("C UIA positive", res[:args.trials])
        out["C_neg"] = summarize("C UIA no-edit", res[args.trials:])
    (BASE / ".git" / "probe_last_run.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\nSUMMARY " + json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()