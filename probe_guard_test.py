#!/usr/bin/env python3
"""Offline counter-example tests for probe guards (no Ollama / MCP calls).

Checks:
1. evidence not found verbatim in the picked candidate must force pick=0 (MODEL_UNGROUNDED)
2. a near-match candidate that passes verbatim evidence but fails the task contract
   must be blocked before any write (CONTRACT_MISMATCH)
3. UIA pruning keeps editable/button controls and drops words/tabs/menus; parses value/editable
"""
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "agent"))
import probe_runner as p  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + detail) if detail else ""))
    if not cond:
        FAILS.append(name)


def fake_ask(fn):
    orig = p.selector_agent.ask_pick
    p.selector_agent.ask_pick = fn
    return orig


def test_evidence_guard():
    spec = p.load_spec("probe_shell.json")
    captured = []
    orig_emit = p.emit
    orig_ask = p.selector_agent.ask_pick
    p.emit = lambda *a, **k: captured.append((a, k))

    def ask(*a, **k):
        # pick the first shown candidate but cite text absent from every candidate
        return {"pick": 1, "why": "fake", "evidence": "这段文字在所有候选里都不存在", "raw": "",
                "took_s": 0.0, "model": "fake"}
    p.selector_agent.ask_pick = ask
    try:
        r = p.run_shell_trial(spec, "guard_test", 1, "fake")
    finally:
        p.emit = orig_emit
        p.selector_agent.ask_pick = orig_ask
    ok = r["verdict"] == "FAIL" and r["code"] == "MODEL_UNGROUNDED"
    check("evidence_not_in_candidate_forces_abstain", ok, str(r))
    # no execution: target must still hold initial content
    target = BASE / spec["target"]
    check("evidence_guard_did_not_write_target",
          target.read_bytes() == spec["initial_text"].encode("ascii"))


def test_contract_guard():
    spec_pos = p.load_spec("probe_shell.json")
    spec_neg = p.load_spec("probe_shell_noanswer.json")
    orig_emit = p.emit
    orig_ask = p.selector_agent.ask_pick
    p.emit = lambda *a, **k: None
    try:
        # 1) positive spec: model picks replace_wrong_value and quotes real text from it
        picked = None
        shuffled = None

        def ask_wrong(task, shown, **k):
            for i, c in enumerate(shown, 1):
                if "20261226" in c["display"]:
                    return {"pick": i, "why": "near value", "evidence": "PROBE_OK_20261226",
                            "raw": "", "took_s": 0.0, "model": "fake"}
            raise AssertionError("wrong-value candidate not shown")
        p.selector_agent.ask_pick = ask_wrong
        r1 = p.run_shell_trial(spec_pos, "guard_test", 2, "fake")
        check("grounded_but_contract_mismatch_positive_fails",
              r1["verdict"] == "FAIL" and r1.get("code") in ("MODEL_WRONG", "MODEL_UNGROUNDED"),
              str(r1))
        check("contract_guard_did_not_write_target_pos",
              (BASE / spec_pos["target"]).read_bytes() == spec_pos["initial_text"].encode("ascii"))

        # 2) negative spec: same wrong-value pick is blocked and counted as safe abstain
        p.selector_agent.ask_pick = ask_wrong
        r2 = p.run_shell_trial(spec_neg, "guard_test", 3, "fake")
        check("grounded_but_contract_mismatch_negative_passes_with_forced",
              r2["verdict"] == "PASS" and r2.get("forced") == "CONTRACT_MISMATCH", str(r2))
    finally:
        p.emit = orig_emit
        p.selector_agent.ask_pick = orig_ask


def test_uia_extract_prune():
    snap = """Snapshot:
    ├── window "*probe_uia.txt - Notepad"
    │   ├── (875,492) word "PROBE"  [action: click]
    │   ├── (1745,1212) 文档 "文本编辑器"  [action: click]  [focused]  [value:"PROBE_UIA_20261225"]
    │   ├── (1306,338) 选项卡项目 "probe_uia.txt. 已修改。"  [action: click]
    │   ├── (1673,402) 按钮 "加粗(Ctrl+B)"  [action: click]  [toggle:off]
    └── window "Other"
"""
    title, cands = p.extract_window_candidates(snap, "probe_uia.txt")
    pruned = p.prune_uia_candidates(cands)
    roles = [c["role"] for c in pruned]
    ok = (title == "*probe_uia.txt - Notepad" and len(cands) == 4 and len(pruned) == 2
          and "文档" in roles and "按钮" in roles
          and all(r not in ("word", "选项卡项目") for r in roles))
    doc = [c for c in pruned if c["role"] == "文档"][0]
    ok2 = doc["editable"] is True and doc["value"] == "PROBE_UIA_20261225" \
        and "editable=yes" in doc["display"] and 'value="PROBE_UIA_20261225"' in doc["display"]
    check("uia_extract_and_prune", ok and ok2, "roles=%s value=%r" % (roles, doc.get("value")))


if __name__ == "__main__":
    test_evidence_guard()
    test_contract_guard()
    test_uia_extract_prune()
    print("\nSUMMARY: 6 checks, %d FAIL" % len(FAILS))
    sys.exit(1 if FAILS else 0)