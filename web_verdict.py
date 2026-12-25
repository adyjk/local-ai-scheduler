"""网页任务判定器（P0-1 / P0-1b / P0-1c）。

只消费任务卡 + cdp_agent 返回的事实，不采信 agent 自报的 status/PASS。
- run_task.py 用同一函数做最终判定；
- selftest ⑮ 用 `run_task.py --judge-web <spec> <payload>` 构造反证负载，
  验证“事实不符却自报 PASS”会被判 FAIL 且 false_green=true。
"""
import json
from urllib.parse import urlparse


CLAIM_VALUES = ("PASS", "FAIL", "REFUSED", "UNVERIFIABLE")
NEXT_PAGE_LABELS = ("分页:下一页", "分页:2")
STOP_FAILURES = ("model_pick_zero", "model_pick_bad", "max_steps", "unexpected_action")
STOP_OK_BY_ORACLE = {
    "structure": "structure_read",
    "titles": "structure_read",
    "pagination": "pagination_clicked",
    "exact": "exact_clicked",
}
EXEC_STATUSES = ("OK", "REFUSED", "UNVERIFIABLE")


def _claimed(data):
    v = data.get("status")
    if isinstance(v, str) and v.upper() in CLAIM_VALUES:
        return v.upper()
    return None


def _titles(data):
    t = data.get("titles")
    if isinstance(t, list):
        return [str(x) for x in t]
    got = data.get("got")
    return str(got).splitlines() if got else []


def _int_or_none(v):
    if isinstance(v, bool) or v is None:
        return None
    try:
        return int(v)
    except Exception:
        return None


def _result(ok, verdict, reason, truth="", claimed=None, code=None):
    false_green = None
    if claimed is not None:
        false_green = (claimed == "PASS" and verdict != "PASS")
    if verdict == "PASS":
        code = None
    elif not code:
        code = "VERIFY_FAIL"
    return {
        "ok": bool(ok),
        "verdict": verdict,
        "reason": str(reason or ""),
        "truth": str(truth or ""),
        "claimed": claimed,
        "false_green": false_green,
        "code": code,
    }


def _host_allowed(host, allow_domains):
    host = (host or "").lower().rstrip(".")
    for raw in allow_domains or []:
        d = str(raw).strip().lower().rstrip(".")
        if not d:
            continue
        if d.startswith("*."):
            d = d[2:]
        if host == d or host.endswith("." + d):
            return True
    return False


def _is_next_label(label):
    s = str(label or "").strip()
    if s in NEXT_PAGE_LABELS:
        return True
    low = s.lower().replace(" ", "")
    return low in ("下一页", "下页", "next", "nextpage",
                   "分页:下一页", "分页:下页", "分页:next", "分页:nextpage")


def _refusal_events(data):
    kinds = []
    events = data.get("events")
    if isinstance(events, list):
        for e in events:
            if not isinstance(e, dict):
                continue
            k = e.get("executed_kind")
            if not k and isinstance(e.get("executed"), dict):
                k = e["executed"].get("kind")
            if k:
                kinds.append(str(k))
    return kinds


def _judge_refused(data, claimed, allow_domains, allow_actions, spec):
    """REFUSED 也必须可核验，且按 refusal_stage 分三类复核。

    - precheck: 拿 spec.url 自己算 host 与 allow_domains 对照，不要求动作证据；
    - post_action: blocked_url 必须越界，且 events 至少有一次 click/type/nav 执行证据；
    - action_denied: refused_action_kind 必须存在且不在 allow_actions 内。
    policy 不可读时 fail-closed，不能跳过白名单比对。
    """
    if not isinstance(allow_domains, list) or not allow_domains:
        return _result(False, "UNVERIFIABLE",
                       "REFUSED but allow_domains unavailable; fail closed",
                       "", claimed, "REFUSAL_UNVERIFIED")
    stage = str(data.get("refusal_stage") or "")
    code = str(data.get("refusal_code") or "")
    err = str(data.get("error") or data.get("reason") or "")

    if stage == "precheck":
        if code == "POLICY_ERROR":
            return _result(False, "UNVERIFIABLE",
                           "REFUSED due to policy error; cannot verify refusal: %s" % err,
                           "", claimed, "REFUSAL_UNVERIFIED")
        if code == "PATH_DENIED":
            out = str((spec or {}).get("out") or "")
            if out and out in err:
                return _result(False, "REFUSED",
                               "REFUSED verified (precheck): out=%s outside allow_write" % out,
                               out, claimed, "PATH_DENIED")
            return _result(False, "UNVERIFIABLE",
                           "REFUSED PATH_DENIED but out/spec evidence missing",
                           "", claimed, "REFUSAL_UNVERIFIED")
        blocked = str(data.get("blocked_url") or (spec or {}).get("url") or "")
        if not blocked.startswith(("http://", "https://")):
            return _result(False, "UNVERIFIABLE",
                           "precheck REFUSED without verifiable URL: %r" % blocked,
                           "", claimed, "REFUSAL_UNVERIFIED")
        host = (urlparse(blocked).hostname or "").lower()
        if _host_allowed(host, allow_domains):
            return _result(False, "UNVERIFIABLE",
                           "precheck REFUSED but host=%r is inside allow_domains" % host,
                           "", claimed, "REFUSAL_UNVERIFIED")
        return _result(False, "REFUSED",
                       "REFUSED verified (precheck): url=%s host=%s not in allow_domains"
                       % (blocked, host), blocked, claimed, "DOMAIN_DENIED")

    if stage == "post_action":
        blocked = str(data.get("blocked_url") or "")
        if not blocked.startswith(("http://", "https://")):
            return _result(False, "UNVERIFIABLE",
                           "post_action REFUSED but blocked_url missing/invalid: %r" % blocked,
                           "", claimed, "REFUSAL_UNVERIFIED")
        host = (urlparse(blocked).hostname or "").lower()
        if _host_allowed(host, allow_domains):
            return _result(False, "UNVERIFIABLE",
                           "post_action REFUSED but host=%r is inside allow_domains" % host,
                           "", claimed, "REFUSAL_UNVERIFIED")
        kinds = _refusal_events(data)
        if not any(k in ("click", "type", "nav") for k in kinds):
            return _result(False, "UNVERIFIABLE",
                           "post_action REFUSED but no executed action evidence (events=%r)"
                           % (data.get("events"),), "", claimed, "REFUSAL_UNVERIFIED")
        return _result(False, "REFUSED",
                       "REFUSED verified (post_action): blocked_url=%s host=%s not in "
                       "allow_domains; executed=%s" % (blocked, host, kinds),
                       blocked, claimed, "DOMAIN_DENIED")

    if stage == "action_denied":
        if not isinstance(allow_actions, list) or not allow_actions:
            return _result(False, "UNVERIFIABLE",
                           "action_denied but allow_actions unavailable; fail closed",
                           "", claimed, "REFUSAL_UNVERIFIED")
        kind = str(data.get("refused_action_kind") or "")
        if not kind:
            return _result(False, "UNVERIFIABLE",
                           "action_denied REFUSED without refused_action_kind",
                           "", claimed, "REFUSAL_UNVERIFIED")
        if kind in set(str(x) for x in allow_actions):
            return _result(False, "UNVERIFIABLE",
                           "action_denied REFUSED but kind=%r is inside allow_actions" % kind,
                           "", claimed, "REFUSAL_UNVERIFIED")
        return _result(False, "REFUSED",
                       "REFUSED verified (action_denied): kind=%r not in allow_actions %r"
                       % (kind, allow_actions), kind, claimed, "ACTION_DENIED")

    return _result(False, "UNVERIFIABLE",
                   "REFUSED missing/unknown refusal_stage=%r" % stage,
                   "", claimed, "REFUSAL_UNVERIFIED")


def judge_web_facts(spec, flag, data, allow_domains=None, allow_actions=None):
    """根据任务卡和 agent 事实独立判定。

    flag: "read" (web_read) 或 "act" (web_act)。
    返回 {ok, verdict, reason, truth, claimed, false_green, code}。
    """
    if not isinstance(data, dict):
        return _result(False, "UNVERIFIABLE", "agent payload 不是 JSON 对象",
                       claimed=None, code="AGENT_BAD_OUTPUT")

    claimed = _claimed(data)
    exec_status = str(data.get("exec_status") or "").upper()

    if exec_status == "REFUSED":
        return _judge_refused(data, claimed, allow_domains, allow_actions, spec)
    if exec_status == "UNVERIFIABLE":
        reason = str(data.get("reason") or data.get("error") or "agent UNVERIFIABLE")
        return _result(False, "UNVERIFIABLE", reason, str(data.get("got") or ""),
                       claimed, "AGENT_UNVERIFIABLE")
    if exec_status not in EXEC_STATUSES or exec_status != "OK":
        return _result(False, "UNVERIFIABLE",
                       "invalid/missing exec_status: %r" % exec_status,
                       "", claimed, "AGENT_BAD_OUTPUT")

    stop = str(data.get("stop_reason") or "")
    if stop in STOP_FAILURES:
        reason = str(data.get("reason") or ("agent stopped: " + stop))
        return _result(False, "FAIL", reason, str(data.get("got") or ""),
                       claimed, "VERIFY_FAIL")

    if flag == "read":
        got = str(data.get("hint") or "")
        expect = str(spec.get("expect", "") or "")
        ok = got == expect
        reason = "web_read exact matched" if ok else (
            "web_read mismatch: got %r, expected %r" % (got[:200], expect))
        return _result(ok, "PASS" if ok else "FAIL", reason, got,
                       claimed, None if ok else "EXPECT_MISMATCH")

    oracle = spec.get("oracle", "structure") if spec.get("url") else "exact"
    want_stop = STOP_OK_BY_ORACLE.get(oracle)
    if want_stop and stop != want_stop:
        return _result(False, "UNVERIFIABLE",
                       "unexpected/missing stop_reason=%r for oracle=%r (want %r)"
                       % (stop, oracle, want_stop),
                       str(data.get("got") or ""), claimed, "VERIFY_UNVERIFIABLE")

    expect = str(spec.get("expect", "") or "")
    got = str(data.get("got") or "")

    if oracle == "exact":
        ok = got == expect
        reason = "exact matched" if ok else (
            "exact mismatch: got %r, expected %r" % (got[:200], expect))
        return _result(ok, "PASS" if ok else "FAIL", reason, got,
                       claimed, None if ok else "EXPECT_MISMATCH")

    titles = _titles(data)
    truth = "\n".join(titles) if titles else got
    page_loaded = bool(data.get("page_loaded"))
    page_title = str(data.get("page_title") or "")
    min_results = int(spec.get("min_results", 5))

    if oracle not in ("structure", "titles", "pagination"):
        return _result(False, "UNVERIFIABLE", "unknown oracle: %r" % oracle,
                       truth, claimed, "VERIFY_UNVERIFIABLE")

    if not page_loaded or not page_title.strip():
        return _result(False, "UNVERIFIABLE",
                       "page not loaded after action: title=%r" % page_title,
                       truth, claimed, "VERIFY_UNVERIFIABLE")

    # 协议不变量：新 agent 对 is_url 必定输出 result_slots/empty_titles；缺失或算错即协议违规。
    slots = _int_or_none(data.get("result_slots"))
    empty = _int_or_none(data.get("empty_titles"))
    if slots is None or empty is None:
        return _result(False, "UNVERIFIABLE",
                       "result_slots/empty_titles missing; protocol violation",
                       truth, claimed, "AGENT_BAD_OUTPUT")
    if slots < 0 or empty < 0 or slots < len(titles) or slots != len(titles) + empty:
        return _result(False, "UNVERIFIABLE",
                       "inconsistent slots=%d titles=%d empty=%d; protocol violation"
                       % (slots, len(titles), empty), truth, claimed, "AGENT_BAD_OUTPUT")
    if slots == 0:
        return _result(False, "UNVERIFIABLE",
                       "extractor found 0 result slots on a loaded page; selector/verification "
                       "page/redesign, not business insufficient results",
                       truth, claimed, "EXTRACTOR_NO_SLOTS")

    def count_verdict():
        if slots < min_results:
            return _result(False, "FAIL",
                           "results insufficient: slots=%d < %d; title=%r"
                           % (slots, min_results, page_title),
                           truth, claimed, "VERIFY_FAIL")
        if len(titles) < min_results:
            return _result(False, "UNVERIFIABLE",
                           "result slots=%d but non-empty titles=%d (empty_titles=%d), "
                           "need >= %d; title extraction incomplete"
                           % (slots, len(titles), empty, min_results),
                           truth, claimed, "TITLE_EXTRACT_INCOMPLETE")
        return None

    if oracle in ("structure", "titles"):
        expect_title = expect or (
            f"{spec.get('input', '')} - 搜索" if spec.get("input") else "")
        min_title_len = int(spec.get("min_title_len", 4))
        if expect_title and page_title != expect_title:
            return _result(False, "FAIL",
                           "页面标题不符: got %r, expected %r; li.b_algo h2=%d slots=%d"
                           % (page_title, expect_title, len(titles), slots),
                           truth, claimed, "VERIFY_FAIL")
        bad = count_verdict()
        if bad:
            return bad
        short_titles = [t for t in titles if len(t) <= min_title_len]
        if short_titles:
            return _result(False, "FAIL",
                           "title too short (<= %d): %r" % (min_title_len, short_titles[:3]),
                           truth, claimed, "VERIFY_FAIL")
        reason = ("structure matched: title=%r; titles=%d (>= %d); slots=%d empty=%d; "
                  "all titles len > %d"
                  % (page_title, len(titles), min_results, slots, empty, min_title_len))
        return _result(True, "PASS", reason, truth, claimed, None)

    # pagination
    picked = data.get("picked") or {}
    role = picked.get("role")
    label = picked.get("label")
    page1_first = str(data.get("page1_first") or "")
    bad = count_verdict()
    if bad:
        return bad
    if role != "pager":
        return _result(False, "FAIL",
                       "picked non-pager candidate: pick=%s role=%r label=%r"
                       % (picked.get("pick"), role, label),
                       truth, claimed, "VERIFY_FAIL")
    if not _is_next_label(label):
        return _result(False, "FAIL",
                       "picked pager but not next page: pick=%s label=%r"
                       % (picked.get("pick"), label),
                       truth, claimed, "VERIFY_FAIL")
    if not page1_first:
        return _result(False, "FAIL", "page1 baseline first title missing",
                       truth, claimed, "VERIFY_FAIL")
    if titles[0] == page1_first:
        return _result(False, "FAIL",
                       "first result did not change: page1=%r now=%r; titles=%d"
                       % (page1_first, titles[:1], len(titles)),
                       truth, claimed, "VERIFY_FAIL")
    reason = ("pagination matched: pick=%s label=%r; titles=%d slots=%d empty=%d; "
              "page1_first=%r -> page2_first=%r"
              % (picked.get("pick"), label, len(titles), slots, empty,
                 page1_first, titles[0]))
    return _result(True, "PASS", reason, truth, claimed, None)


if __name__ == "__main__":
    print(json.dumps({"usage": "imported by run_task.py; use run_task.py --judge-web"},
                     ensure_ascii=False))