"""结构化基线埋点：每次任务进程结束追加一行 metrics.jsonl。

ledger.csv 保持旧表头（台账证据）；metrics.jsonl 承担失败码/耗时/重试/假绿统计，
两者同一时刻写入，互不替代。
"""
import json
import os
import time
from datetime import datetime

from failure_codes import describe

BASE = os.path.dirname(os.path.abspath(__file__))
METRICS = os.path.join(BASE, "metrics.jsonl")
EVENT_SCHEMA = "baseline.event.v1"


def _env_int(name, default):
    try:
        v = int(os.environ.get(name, ""))
        return v if v >= 0 else default
    except Exception:
        return default


def current_source():
    return os.environ.get("SCHEDULER_SOURCE", "cli") or "cli"


def append_event(event):
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
    # 单次 O_APPEND 写入整行，避免 watch 与 selftest 并发时半行交错
    fd = os.open(METRICS, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def emit(*, task, file, check, verdict, code, duration_ms, truth="", detail="",
         executor="run_task", claimed=None, manual_takeover=None, card_sha=""):
    verdict = (verdict or "").upper()
    pass_ = verdict == "PASS"
    meta = describe("OK" if pass_ else code)
    false_green = None
    if claimed is not None:
        false_green = (str(claimed).upper() == "PASS" and not pass_)
    if manual_takeover is None:
        manual_takeover = os.environ.get("SCHEDULER_MANUAL_TAKEOVER", "") in ("1", "true", "True")
    event = {
        "schema": EVENT_SCHEMA,
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "task": str(task or ""),
        "file": str(file or ""),
        "check": str(check or ""),
        "verdict": verdict,
        "failure_code": None if pass_ else meta["code"],
        "layer": None if pass_ else meta["layer"],
        "retryable": False if pass_ else meta["retryable"],
        "duration_ms": round(float(duration_ms), 1),
        "attempt": _env_int("SCHEDULER_ATTEMPT", 1),
        "retry_count": _env_int("SCHEDULER_RETRY_COUNT", 0),
        "source": current_source(),
        "executor": executor,
        "claimed": None if claimed is None else str(claimed).upper(),
        "false_green": false_green,
        "manual_takeover": bool(manual_takeover),
        "card_sha256": card_sha,
        "truth": str(truth)[:120],
        "detail": str(detail or "").replace("\n", " ")[:240],
    }
    append_event(event)
    return event


def elapsed_ms(t0):
    return (time.perf_counter() - t0) * 1000.0