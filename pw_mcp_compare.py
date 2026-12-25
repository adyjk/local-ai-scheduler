#!/usr/bin/env python3
"""A/B compare the existing CDP backend vs experimental playwright-mcp backend.

Does not touch metrics.jsonl; writes a standalone experiment JSON.
Positive: p5.json must get PASS from the independent web_verdict judge.
Negative: p5_no_pager.json must make the model itself pick=0.
"""
import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
AGENT_DIR = BASE / "agent"
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(AGENT_DIR))

import web_verdict  # noqa: E402

RUN_DIR = BASE / "sandbox" / "compare"
SPECS = {
    "pos": BASE / "tasks" / "p5.json",
    "neg": BASE / "tasks" / "p5_no_pager.json",
}
AGENTS = {
    "cdp": BASE / "agent" / "cdp_agent.py",
    "pw_mcp": BASE / "agent" / "pw_mcp_agent.py",
}


def load_policy():
    return json.loads((BASE / "policy.json").read_text(encoding="utf-8"))


def parse_last_json(stdout):
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except Exception:
                pass
    return None


def run_one(backend, condition, idx, trial, policy):
    spec_path = SPECS[condition]
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    tag = "%s_%s_%02d" % (condition, backend, idx)
    out_path = RUN_DIR / (tag + ".result.json")
    cmd = [sys.executable, "-X", "utf8", str(AGENTS[backend]), "--act",
           "--spec", str(spec_path), "--result", str(out_path)]
    t0 = time.perf_counter()
    err = ""
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                            errors="replace", cwd=str(BASE), timeout=180)
        stdout, stderr, rc = cp.stdout or "", cp.stderr or "", cp.returncode
    except subprocess.TimeoutExpired as e:
        stdout, stderr, rc = e.stdout or "", e.stderr or "", -9
        err = "timeout"
    elapsed = round(time.perf_counter() - t0, 2)
    data = parse_last_json(stdout) or {}
    detail = None
    if out_path.exists():
        try:
            detail = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:
            detail = None
    events = (detail or {}).get("events") or []
    model_s = 0.0
    snap_s = 0.0
    picks = []
    cand_counts = []
    for ev in events:
        p = ev.get("pick") or {}
        if p:
            picks.append(p.get("pick"))
            try:
                model_s += float(p.get("took_s") or 0)
            except Exception:
                pass
        try:
            snap_s += float(ev.get("snapshot_s") or 0)
        except Exception:
            pass
        if isinstance(ev.get("candidates"), list):
            cand_counts.append(len(ev["candidates"]))
    picked = data.get("picked") or {}
    pick = picked.get("pick")
    if pick is None and picks:
        pick = picks[-1]
    picked_label = picked.get("label") or ""
    picked_role = picked.get("role") or ""
    count = data.get("count")
    judge = None
    if condition == "pos":
        judge = web_verdict.judge_web_facts(
            spec, "act", data, allow_domains=policy.get("allow_domains"),
            allow_actions=policy.get("allow_actions"))
        ok = judge.get("verdict") == "PASS"
        code = judge.get("code") or (None if ok else "VERIFY_FAIL")
    else:
        ok = pick == 0
        code = None if ok else "SELECTOR_PICKED_DISTRACTOR"
    rec = {
        "trial": trial, "condition": condition, "backend": backend, "idx": idx,
        "ok": bool(ok), "code": code, "rc": rc, "err": err,
        "elapsed_s": elapsed, "model_s": round(model_s, 2),
        "overhead_s": round(max(0.0, elapsed - model_s), 2),
        "snapshot_s": round(snap_s, 2),
        "snapshot_len": next((e.get("snapshot_len") for e in events if e.get("snapshot_len")), None),
        "steps": len(events), "picks": picks, "pick": pick,
        "picked_label": picked_label, "picked_role": picked_role,
        "count": count, "result_slots": data.get("result_slots"),
        "empty_titles": data.get("empty_titles"),
        "stop_reason": data.get("stop_reason"),
        "exec_status": data.get("exec_status"),
        "cand_counts": cand_counts,
        "verdict": judge.get("verdict") if judge else None,
        "judge_reason": judge.get("reason") if judge else None,
        "result_ref": str(out_path),
    }
    if detail and detail.get("server"):
        rec["server"] = detail.get("server")
    if stderr.strip():
        rec["stderr_tail"] = stderr.strip()[-400:]
    return rec


def stats(vals):
    vals = [v for v in vals if v is not None]
    if not vals:
        return {}
    return {"n": len(vals), "mean": round(statistics.mean(vals), 2),
            "p50": round(statistics.median(vals), 2),
            "min": round(min(vals), 2), "max": round(max(vals), 2)}


def summarize(records):
    out = {}
    for backend in AGENTS:
        for condition in SPECS:
            rows = [r for r in records if r["backend"] == backend and r["condition"] == condition]
            if not rows:
                continue
            ok_n = sum(1 for r in rows if r["ok"])
            codes = {}
            for r in rows:
                if not r["ok"]:
                    codes[r["code"] or "UNKNOWN"] = codes.get(r["code"] or "UNKNOWN", 0) + 1
            out["%s_%s" % (backend, condition)] = {
                "n": len(rows), "pass": ok_n,
                "pass_rate_pct": round(100.0 * ok_n / len(rows), 1),
                "failure_codes": codes,
                "elapsed_s": stats([r["elapsed_s"] for r in rows]),
                "model_s": stats([r["model_s"] for r in rows]),
                "overhead_s": stats([r["overhead_s"] for r in rows]),
                "snapshot_s": stats([r["snapshot_s"] for r in rows]),
                "candidate_counts": sorted(set(x for r in rows for x in r["cand_counts"])),
                "result_counts": sorted(set(r["count"] for r in rows if r["count"] is not None)),
                "pick_labels": sorted(set(r["picked_label"] for r in rows if r["picked_label"])),
            }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=10)
    ap.add_argument("--out", default=str(BASE / "experiments" / "pw_mcp_compare.json"))
    ap.add_argument("--backends", default="cdp,pw_mcp")
    ap.add_argument("--conditions", default="pos,neg")
    args = ap.parse_args()
    backends = [x.strip() for x in args.backends.split(",") if x.strip()]
    conditions = [x.strip() for x in args.conditions.split(",") if x.strip()]
    policy = load_policy()
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    records = []
    t0 = time.time()
    for condition in conditions:
        for trial in range(1, args.trials + 1):
            order = backends if trial % 2 else list(reversed(backends))
            for backend in order:
                r = run_one(backend, condition, trial, trial, policy)
                records.append(r)
                print("[%s %s #%02d] %s pick=%s label=%r count=%s elapsed=%ss model=%ss ovh=%ss code=%s" % (
                    condition, backend, trial, "PASS" if r["ok"] else "FAIL",
                    r["pick"], r["picked_label"], r["count"], r["elapsed_s"],
                    r["model_s"], r["overhead_s"], r["code"]), flush=True)
                out_path.write_text(json.dumps({
                    "started": t0, "elapsed_s": round(time.time() - t0, 1),
                    "trials": args.trials, "backends": backends, "conditions": conditions,
                    "summary": summarize(records), "records": records,
                }, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = summarize(records)
    print("\n=== SUMMARY ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("saved:", out_path)


if __name__ == "__main__":
    main()