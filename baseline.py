"""基线统计：回答“加固前后到底有没有变好”。

数据源：
- metrics.jsonl：本次埋点后每次 run_task 一条结构化事件（有失败码、耗时、重试、假绿）；
- ledger.csv：历史台账（只有 verdict，没有失败码/耗时），用于看改造前大盘。

口径：
- 默认排除 source=selftest（自检调用不算真实任务）；--all 才包含；
- 成功率 = PASS / 全部任务；
- 处理成功率 = PASS / (PASS + FAIL)（不含 REFUSED/UNVERIFIABLE）；
- 假绿率 = claimed=PASS 但校验层非 PASS 的样本 / 有 claimed 的样本；
- 人工接管率 = manual_takeover=true / 全部任务；
- 只对“有数据的指标”报数，没有样本就写 n/a，不拿 0 冒充。
"""
import argparse
import csv
import json
import math
import os
from collections import Counter

BASE = os.path.dirname(os.path.abspath(__file__))
EVENTS = os.path.join(BASE, "metrics.jsonl")
LEDGER = os.path.join(BASE, "ledger.csv")
VERDICTS = ("PASS", "FAIL", "REFUSED", "UNVERIFIABLE")


def load_events(path=EVENTS):
    out = []
    if not os.path.isfile(path):
        return out
    with open(path, encoding="utf-8", errors="replace") as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                ev = json.loads(ln)
            except Exception:
                continue
            if isinstance(ev, dict):
                out.append(ev)
    return out


def load_legacy(path=LEDGER, include_selftest=False):
    out = []
    if not os.path.isfile(path):
        return out
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            tid = (r.get("task") or "").strip()
            if not include_selftest and tid.startswith("selftest"):
                continue
            v = (r.get("verdict") or "").strip().upper()
            if v not in VERDICTS:
                continue
            out.append({"ts": r.get("ts", ""), "task": tid, "file": r.get("file", ""),
                        "verdict": v})
    return out


def _pct(n, d):
    return round(100.0 * n / d, 2) if d else None


def _pctile(vals, p):
    if not vals:
        return None
    s = sorted(vals)
    idx = max(0, min(len(s) - 1, int(math.ceil(p * len(s))) - 1))
    return round(s[idx], 1)


def summarize_events(events, include_selftest=False):
    rows = []
    for ev in events:
        if not include_selftest:
            if ev.get("source") == "selftest" or str(ev.get("task", "")).startswith("selftest"):
                continue
        v = str(ev.get("verdict", "")).upper()
        if v not in VERDICTS:
            continue
        rows.append(ev)
    counts = Counter(str(ev.get("verdict", "")).upper() for ev in rows)
    total = len(rows)
    verdicts = {k: counts.get(k, 0) for k in VERDICTS}
    durations = [float(ev["duration_ms"]) for ev in rows if ev.get("duration_ms") is not None]
    retries = [int(ev.get("retry_count", 0) or 0) for ev in rows]
    claimed_rows = [ev for ev in rows if ev.get("claimed") is not None]
    fg = sum(1 for ev in claimed_rows if ev.get("false_green"))
    manual = sum(1 for ev in rows if ev.get("manual_takeover"))
    codes = Counter(ev.get("failure_code") for ev in rows
                    if str(ev.get("verdict", "")).upper() != "PASS" and ev.get("failure_code"))
    layers = Counter(ev.get("layer") for ev in rows
                     if str(ev.get("verdict", "")).upper() != "PASS" and ev.get("layer"))
    by_check = {}
    for ev in rows:
        ck = str(ev.get("check") or "unknown")
        d = by_check.setdefault(ck, {"total": 0, "PASS": 0, "FAIL": 0,
                                     "REFUSED": 0, "UNVERIFIABLE": 0, "_ms": []})
        d["total"] += 1
        d[str(ev.get("verdict", "")).upper()] += 1
        if ev.get("duration_ms") is not None:
            d["_ms"].append(float(ev["duration_ms"]))
    for ck, d in by_check.items():
        ms = d.pop("_ms")
        d["success_rate_pct"] = _pct(d["PASS"], d["total"])
        d["avg_ms"] = round(sum(ms) / len(ms), 1) if ms else None
    return {
        "total": total,
        "verdicts": verdicts,
        "success_rate_pct": _pct(verdicts["PASS"], total),
        "handled_success_rate_pct": _pct(verdicts["PASS"], verdicts["PASS"] + verdicts["FAIL"]),
        "false_green_samples": len(claimed_rows),
        "false_green_count": fg if claimed_rows else None,
        "false_green_rate_pct": _pct(fg, len(claimed_rows)) if claimed_rows else None,
        "manual_takeover_count": manual,
        "manual_takeover_rate_pct": _pct(manual, total) if total else None,
        "avg_duration_ms": round(sum(durations) / len(durations), 1) if durations else None,
        "p50_duration_ms": _pctile(durations, 0.50),
        "p95_duration_ms": _pctile(durations, 0.95),
        "avg_retry_count": round(sum(retries) / len(retries), 2) if retries else None,
        "failure_codes": dict(codes.most_common()),
        "layers": dict(layers.most_common()),
        "by_check": by_check,
    }


def summarize_legacy(rows):
    counts = Counter(r["verdict"] for r in rows)
    total = len(rows)
    verdicts = {k: counts.get(k, 0) for k in VERDICTS}
    return {
        "total": total,
        "verdicts": verdicts,
        "success_rate_pct": _pct(verdicts["PASS"], total),
        "handled_success_rate_pct": _pct(verdicts["PASS"], verdicts["PASS"] + verdicts["FAIL"]),
    }


def _fmt(v, suffix=""):
    return "n/a" if v is None else ("%s%s" % (v, suffix))


def print_events(s):
    print("=== 结构化事件 metrics.jsonl（基线口径） ===")
    if not s["total"]:
        print("样本数: 0（还没有埋点事件；跑过任务后再看）")
        return
    print("样本数: %d | PASS=%d FAIL=%d REFUSED=%d UNVERIFIABLE=%d" % (
        s["total"], s["verdicts"]["PASS"], s["verdicts"]["FAIL"],
        s["verdicts"]["REFUSED"], s["verdicts"]["UNVERIFIABLE"]))
    print("成功率(全量): %s | 处理成功率(PASS/(PASS+FAIL)): %s" % (
        _fmt(s["success_rate_pct"], "%"), _fmt(s["handled_success_rate_pct"], "%")))
    print("假绿: %s（样本 %d，检出 %s） | 人工接管: %s（%d 次）" % (
        _fmt(s["false_green_rate_pct"], "%"), s["false_green_samples"],
        _fmt(s["false_green_count"]), _fmt(s["manual_takeover_rate_pct"], "%"),
        s["manual_takeover_count"]))
    print("验收耗时: 平均 %s ms | P50 %s ms | P95 %s ms | 平均重试 %s 次" % (
        _fmt(s["avg_duration_ms"]), _fmt(s["p50_duration_ms"]),
        _fmt(s["p95_duration_ms"]), _fmt(s["avg_retry_count"])))
    if s["failure_codes"]:
        print("失败码分布: " + ", ".join("%s=%d" % kv for kv in s["failure_codes"].items()))
    if s["layers"]:
        print("失败责任层: " + ", ".join("%s=%d" % kv for kv in s["layers"].items()))
    print("按 check:")
    for ck in sorted(s["by_check"]):
        d = s["by_check"][ck]
        print("  %-14s n=%d 通过率=%s 平均耗时=%sms" % (
            ck, d["total"], _fmt(d["success_rate_pct"], "%"), _fmt(d["avg_ms"])))


def print_legacy(s, label="历史台账 ledger.csv（仅 verdict，无失败码/耗时）"):
    print("=== %s ===" % label)
    if not s["total"]:
        print("样本数: 0")
        return
    print("样本数: %d | PASS=%d FAIL=%d REFUSED=%d UNVERIFIABLE=%d" % (
        s["total"], s["verdicts"]["PASS"], s["verdicts"]["FAIL"],
        s["verdicts"]["REFUSED"], s["verdicts"]["UNVERIFIABLE"]))
    print("成功率(全量): %s | 处理成功率: %s" % (
        _fmt(s["success_rate_pct"], "%"), _fmt(s["handled_success_rate_pct"], "%")))


def main():
    ap = argparse.ArgumentParser(description="调度器基线统计")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--all", action="store_true", help="包含 selftest 调用样本")
    ap.add_argument("--legacy-only", action="store_true", help="只看 ledger.csv 历史基线")
    args = ap.parse_args()

    evs = load_events()
    legacy_rows = load_legacy(include_selftest=args.all)
    ev_sum = summarize_events(evs, include_selftest=args.all)
    legacy_sum = summarize_legacy(legacy_rows)
    if args.json:
        print(json.dumps({"events": ev_sum, "legacy": legacy_sum},
                         ensure_ascii=False, indent=2))
        return
    print("口径：%s；成功率=PASS/全部；处理成功率=PASS/(PASS+FAIL)；"
          "假绿=执行器自报 PASS 但校验层非 PASS" % (
              "包含 selftest" if args.all else "排除 selftest 调用"))
    if not args.legacy_only:
        print_events(ev_sum)
        print()
    print_legacy(legacy_sum)


if __name__ == "__main__":
    main()