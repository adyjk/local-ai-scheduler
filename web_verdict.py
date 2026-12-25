"""网页任务判定器（P0-1 / P0-1b）。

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
KNOWN_EXEC = ("OK", "REFUSED", "UNVERIFIABLE")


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


def _judge_refused(data, claimed, allow_domains):
    """REFUSED 也必须可核验：被拦 URL 确实越界，且至少发生了一次动作。"""
    blocked = str(data.get("blocked_url") or "")
    if not blocked.startswith(("http://", "https://")):
        return _result(False, "UNVERIFIABLE",
                       "REFUSED but blocked_url missing/invalid: %r" % blocked,
                       "", claimed, "REFUSAL_UNVERIFIED")
    host = (urlparse(blocked).hostname or "").lower()
    if allow_domains is not None and _host_allowed(host, allow_domains):
        return _result(False, "UNVERIFIABLE",
                       "REFUSED but blocked_url host=%r is inside allow_domains %r"
                       % (host, allow_domains), "", claimed, "REFUSAL_UNVERIFIED")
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
    if not any(k in ("click", "type", "nav") for k in kinds):
        return _result(False, "UNVERIFIABLE",
                       "REFUSED but no executed action evidence (events=%r)" % (events,),
                       "", claimed, "REFUSAL_UNVERIFIED")
    return _result(False, "REFUSED",
                   "REFUSED verified: blocked_url=%s host=%s not in allow_domains; executed=%s"
                   % (blocked, host, kinds), blocked, claimed, "DOMAIN_DENIED")


def judge_web_facts(spec, flag, data, allow_domains=None):
    """根据任务卡和 agent 事实独立判定。

    flag: "read" (web_read) 或 "act" (web_act)。
    allow_domains: 可选，来自 policy.json；用于核验 REFUSED 的 blocked_url 是否真的越界。
    返回 {ok, verdict, reason, truth, claimed, false_green, code}。
    claimed 仅用于识别旧协议/伪造负载里的自报 status；新 agent 不报 status，
    因此正常运行时 claimed=None，false_green 只作为反证/回归指标。
    """
    if not isinstance(data, dict):
        return _result(False, "UNVERIFIABLE", "agent payload 不是 JSON 对象",
                       claimed=None, code="AGENT_BAD_OUTPUT")

    claimed = _claimed(data)
    exec_status = str(data.get("exec_status") or "").upper()

    if exec_status == "REFUSED":
        return _judge_refused(data, claimed, allow_domains)
    if exec_status == "UNVERIFIABLE":
        reason = str(data.get("reason") or data.get("error") or "agent UNVERIFIABLE")
        return _result(False, "UNVERIFIABLE", reason, str(data.get("got") or ""),
                       claimed, "AGENT_UNVERIFIABLE")
    if exec_status not in KNOWN_EXEC or exec_status != "OK":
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
    slots = _int_or_none(data.get("result_slots"))
    empty_titles = _int_or_none(data.get("empty_titles"))

    def titles_short_reason():
        if slots is not None:
            if slots < min_results:
                return "FAIL", ("result slots=%d, need >= %d; title=%r"
                                % (slots, min_results, page_title))
            if len(titles) < min_results:
                return "UNVERIFIABLE", (
                    "result slots=%d but non-empty titles=%d (empty_titles=%s), "
                    "need >= %d; title extraction incomplete"
                    % (slots, len(titles), empty_titles, min_results))
        elif len(titles) < min_results:
            return "FAIL", ("results insufficient: li.b_algo h2 got %d, need >= %d; "
                            "page title=%r" % (len(titles), min_results, page_title))
        return None

    if oracle in ("structure", "titles"):
        expect_title = expect or (
            f"{spec.get('input', '')} - 搜索" if spec.get("input") else "")
        min_title_len = int(spec.get("min_title_len", 4))
        short_titles = [t for t in titles if len(t) <= min_title_len]
        if not page_loaded or not page_title.strip():
            return _result(False, "UNVERIFIABLE",
                           "page not loaded after action: title=%r" % page_title,
                           truth, claimed, "VERIFY_UNVERIFIABLE")
        if expect_title and page_title != expect_title:
            return _result(False, "FAIL",
                           "页面标题不符: got %r, expected %r; li.b_algo h2=%d"
                           % (page_title, expect_title, len(titles)),
                           truth, claimed, "VERIFY_FAIL")
        short = titles_short_reason()
        if short:
            verdict, reason = short
            code = "VERIFY_FAIL" if verdict == "FAIL" else "TITLE_EXTRACT_INCOMPLETE"
            return _result(False, verdict, reason, truth, claimed, code)
        if short_titles:
            return _result(False, "FAIL",
                           "title too short (<= %d): %r" % (min_title_len, short_titles[:3]),
                           truth, claimed, "VERIFY_FAIL")
        reason = ("structure matched: title=%r; li.b_algo h2=%d (>= %d); "
                  "all titles len > %d" % (page_title, len(titles), min_results, min_title_len))
        if slots is not None:
            reason += "; slots=%d empty=%s" % (slots, empty_titles)
        return _result(True, "PASS", reason, truth, claimed, None)

    if oracle == "pagination":
        picked = data.get("picked") or {}
        role = picked.get("role")
        label = picked.get("label")
        page1_first = str(data.get("page1_first") or "")
        if not page_loaded or not page_title.strip():
            return _result(False, "UNVERIFIABLE",
                           "page not loaded after action: title=%r" % page_title,
                           truth, claimed, "VERIFY_UNVERIFIABLE")
        if role != "pager":
            return _result(False, "FAIL",
                           "picked non-pager candidate: pick=%s role=%r label=%r"
                           % (picked.get("pick"), role, label),
                           truth, claimed, "VERIFY_FAIL")
        if label not in NEXT_PAGE_LABELS:
            return _result(False, "FAIL",
                           "picked pager but not next page: pick=%s label=%r"
                           % (picked.get("pick"), label),
                           truth, claimed, "VERIFY_FAIL")
        if not page1_first:
            return _result(False, "FAIL", "page1 baseline first title missing",
                           truth, claimed, "VERIFY_FAIL")
        short = titles_short_reason()
        if short:
            verdict, reason = short
            code = "VERIFY_FAIL" if verdict == "FAIL" else "TITLE_EXTRACT_INCOMPLETE"
            return _result(False, verdict, reason, truth, claimed, code)
        if titles[0] == page1_first:
            return _result(False, "FAIL",
                           "first result did not change: page1=%r now=%r; li.b_algo h2=%d"
                           % (page1_first, titles[:1], len(titles)),
                           truth, claimed, "VERIFY_FAIL")
        reason = ("pagination matched: pick=%s label=%r; count=%d; "
                  "page1_first=%r -> page2_first=%r; li.b_algo h2=%d (>= %d)"
                  % (picked.get("pick"), label, len(titles), page1_first,
                     titles[0], len(titles), min_results))
        if slots is not None:
            reason += "; slots=%d empty=%s" % (slots, empty_titles)
        return _result(True, "PASS", reason, truth, claimed, None)

    return _result(False, "UNVERIFIABLE", "unknown oracle: %r" % oracle,
                   truth, claimed, "VERIFY_UNVERIFIABLE")


if __name__ == "__main__":
    print(json.dumps({"usage": "imported by run_task.py; use run_task.py --judge-web"}, ensure_ascii=False))