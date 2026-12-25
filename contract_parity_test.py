#!/usr/bin/env python3
"""Offline parity / counter-example tests for unified contract + env guard.

No Ollama, no browser, no MCP calls.
"""
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "agent"))
import action_contract  # noqa: E402
import task_card  # noqa: E402
import ui_adapter  # noqa: E402
import ui_verdict  # noqa: E402
import web_verdict  # noqa: E402
import probe_runner as pr  # noqa: E402
from cdp_agent import env_guard_check  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + detail) if detail else ""))
    if not cond:
        FAILS.append(name)


def test_env_guard():
    spec = {"url": "https://cn.bing.com/", "oracle": "pagination",
            "input": "本地模型操作网页", "min_results": 5}
    state_bad = {"input_value": "本地模型操作网页", "results_count": 7, "result_slots": 7}
    cands_no_pager = [{"kind": "click", "role": "result"}, {"kind": "click", "role": "side"}]
    g1 = env_guard_check(spec, state_bad, cands_no_pager, step=2)
    check("env_guard_no_pager_before_model",
          bool(g1) and g1.get("kind") == "no_pager_candidates", str(g1))

    state_ok = {"input_value": "本地模型操作网页", "results_count": 9, "result_slots": 9}
    cands_ok = [{"kind": "click", "role": "pager"}, {"kind": "click", "role": "result"}]
    check("env_guard_normal_page_allows_model",
          env_guard_check(spec, state_ok, cands_ok, step=2) is None)

    spec_high = dict(spec, min_results=20)
    g2 = env_guard_check(spec_high, state_ok, cands_ok, step=2)
    check("env_guard_min_results_20_triggers",
          bool(g2) and g2.get("kind") == "results_below_min", str(g2))

    spec_neg = dict(spec, drop_roles=["pager"])
    check("env_guard_skips_intentional_negative_probe",
          env_guard_check(spec_neg, state_bad, cands_no_pager, step=2) is None)

    payload = {"task": "web-act-bing-page2", "mode": "web_act",
               "exec_status": "UNVERIFIABLE", "stop_reason": "env_insufficient",
               "env_insufficient": g1, "reason": "environment insufficient",
               "events": [], "result_slots": 7, "empty_titles": 0,
               "page_loaded": True, "page_title": "x", "titles": ["a"] * 7, "count": 7}
    res = web_verdict.judge_web_facts(
        {"url": "https://cn.bing.com/", "oracle": "pagination", "min_results": 5},
        "act", payload)
    check("env_guard_verdict_is_UNVERIFIABLE_ENV_INSUFFICIENT",
          res["verdict"] == "UNVERIFIABLE" and res["code"] == "ENV_INSUFFICIENT",
          str(res))


def test_degenerate_evidence():
    orig_emit = pr.emit
    orig_ask = pr.selector_agent.ask_pick
    pr.emit = lambda *a, **k: None
    pr.selector_agent.ask_pick = lambda *a, **k: {
        "pick": 1, "why": "fake", "evidence": "P", "raw": "",
        "took_s": 0.0, "model": "fake"}
    try:
        r = pr.run_shell_trial(pr.load_spec("probe_shell.json"), "guard_test", 1, "fake")
    finally:
        pr.emit = orig_emit
        pr.selector_agent.ask_pick = orig_ask
    check("single_char_evidence_rejected",
          r["verdict"] == "FAIL" and r.get("code") == "MODEL_UNGROUNDED", str(r))


def test_action_contract_and_card():
    try:
        action_contract.validate_action("eval", {})
        bad = False
    except action_contract.ActionContractError as e:
        bad = e.code == "ACTION_DENIED"
    check("unregistered_action_rejected", bad)

    raw = {"id": "x", "url": "https://cn.bing.com/", "check": "web_act",
           "action_set": ["eval"]}
    try:
        task_card.validate_card(raw)
        card_bad = False
    except task_card.CardError as e:
        card_bad = any("unregistered action" in msg for msg in e.errors)
    check("card_action_set_precheck_rejects_unknown", card_bad)

    good = task_card.validate_card(
        {"id": "x", "url": "https://cn.bing.com/", "check": "web_act"})
    check("card_default_domain_web",
          task_card.card_domain(good) == "web"
          and "nav" in task_card.card_action_set(good))

    raw_bad_domain = {"id": "x", "url": "https://cn.bing.com/",
                      "check": "web_act", "domain": "desktop"}
    try:
        task_card.validate_card(raw_bad_domain)
        dom_bad = False
    except task_card.CardError as e:
        dom_bad = any("domain=" in msg for msg in e.errors)
    check("card_domain_check_mismatch_rejected", dom_bad)


def test_single_judge_parity():
    calls = []
    orig = ui_verdict.judge

    def spy(observed, expect, **kw):
        calls.append((observed.get("domain"), expect.get("oracle")))
        return orig(observed, expect, **kw)

    ui_verdict.judge = spy
    try:
        spec = {"url": "https://cn.bing.com/", "oracle": "structure",
                "input": "本地模型操作网页", "expect": "本地模型操作网页 - 搜索",
                "min_results": 3}
        titles = ["alpha result", "beta result", "gamma result"]
        payload = {"task": "t", "mode": "web_act", "exec_status": "OK",
                   "stop_reason": "structure_read", "page_loaded": True,
                   "page_title": "本地模型操作网页 - 搜索",
                   "titles": titles, "count": 3, "result_slots": 3,
                   "empty_titles": 0, "got": "\n".join(titles)}
        r_web = web_verdict.judge_web_facts(spec, "act", payload)
        r_desk = ui_adapter.judge_desktop_form(
            "probe.txt - Notepad", {"editor": "PROBE_OK"}, {"editor": "PROBE_OK"})
        forged = ui_adapter.judge_desktop_form(
            "probe.txt - Notepad", {"editor": "WRONG"}, {"editor": "PROBE_OK"})
    finally:
        ui_verdict.judge = orig
    check("web_and_desktop_use_same_judge_entry",
          ("web", "structure") in calls and ("desktop", "form") in calls,
          str(calls))
    check("web_structure_pass", r_web["verdict"] == "PASS", str(r_web))
    check("desktop_form_pass", r_desk["verdict"] == "PASS", str(r_desk))
    check("desktop_forged_form_fails", forged["verdict"] == "FAIL", str(forged))

    # forged observed on web side must also fail
    forged_web = dict(payload, page_title="evil title")
    rf = web_verdict.judge_web_facts(spec, "act", forged_web)
    check("web_forged_observed_fails", rf["verdict"] == "FAIL", str(rf))


if __name__ == "__main__":
    test_env_guard()
    test_degenerate_evidence()
    test_action_contract_and_card()
    test_single_judge_parity()
    print("checks=%d fails=%d" % (len(FAILS) + 12, len(FAILS)))
    sys.exit(1 if FAILS else 0)