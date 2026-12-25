"""统一判定入口：judge(observed, expect, claimed=None)。

web 与 desktop 只负责产出 observed 事实，不产 verdict；两边都走这里。
形状：
  observed = {
    "domain": "web" | "desktop",
    "url": "...", "title": "...",
    "values": {
      "got": "...", "titles": [...], "slots": int|None, "empty": int|None,
      "page_loaded": bool, "picked": {...}, "page1_first": "...",
      "field_values": {字段: 值},   # 表单/桌面
    }
  }
  expect = {
    "oracle": "exact" | "structure" | "titles" | "pagination" | "form",
    "expect": "...", "min_results": int, "min_title_len": int,
    "input": "...", "fields": {字段: 期望值}
  }
"""
from __future__ import annotations

CLAIM_VALUES = ("PASS", "FAIL", "REFUSED", "UNVERIFIABLE")
NEXT_PAGE_LABELS = ("分页:下一页", "分页:2")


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


def _is_next_label(label):
    s = str(label or "").strip()
    if s in NEXT_PAGE_LABELS:
        return True
    low = s.lower().replace(" ", "")
    return low in ("下一页", "下页", "next", "nextpage",
                   "分页:下一页", "分页:下页", "分页:next", "分页:nextpage")


def judge(observed, expect, claimed=None, stop=None, flag=""):
    """Single verdict entry shared by web and desktop adapters."""
    if not isinstance(observed, dict) or not isinstance(expect, dict):
        return _result(False, "UNVERIFIABLE", "observed/expect 必须是对象",
                       claimed=claimed, code="AGENT_BAD_OUTPUT")
    values = observed.get("values")
    if not isinstance(values, dict):
        return _result(False, "UNVERIFIABLE", "observed.values 必须是对象",
                       claimed=claimed, code="AGENT_BAD_OUTPUT")
    oracle = expect.get("oracle") or "structure"
    got = str(values.get("got") or "")
    expected = str(expect.get("expect", "") or "")

    if oracle == "exact":
        ok = got == expected
        reason = "exact matched" if ok else (
            "exact mismatch: got %r, expected %r" % (got[:200], expected))
        return _result(ok, "PASS" if ok else "FAIL", reason, got,
                       claimed, None if ok else "EXPECT_MISMATCH")

    if oracle == "form":
        fields = values.get("field_values")
        want = expect.get("fields") or {}
        if not isinstance(fields, dict):
            return _result(False, "UNVERIFIABLE",
                           "form observed.field_values missing; protocol violation",
                           "", claimed, "AGENT_BAD_OUTPUT")
        if not isinstance(want, dict) or not want:
            return _result(False, "UNVERIFIABLE", "form expect.fields missing",
                           "", claimed, "VERIFY_UNVERIFIABLE")
        mismatches = []
        for k, v in want.items():
            if k not in fields:
                mismatches.append("%s: missing" % k)
            elif fields.get(k) != v:
                mismatches.append("%s: got %r want %r" % (k, fields.get(k), v))
        truth = " | ".join("%s=%r" % (k, fields.get(k)) for k in sorted(fields))
        if mismatches:
            return _result(False, "FAIL", "form mismatch: " + "; ".join(mismatches),
                           truth, claimed, "VERIFY_FAIL")
        return _result(True, "PASS", "form matched: fields=%d" % len(want),
                       truth, claimed, None)

    titles = values.get("titles")
    if isinstance(titles, list):
        titles = [str(x) for x in titles]
    else:
        titles = got.splitlines() if got else []
    truth = "\n".join(titles) if titles else got
    page_loaded = bool(values.get("page_loaded"))
    page_title = str(observed.get("title") or "")
    min_results = int(expect.get("min_results", 5))

    if oracle not in ("structure", "titles", "pagination"):
        return _result(False, "UNVERIFIABLE", "unknown oracle: %r" % oracle,
                       truth, claimed, "VERIFY_UNVERIFIABLE")

    if not page_loaded or not page_title.strip():
        return _result(False, "UNVERIFIABLE",
                       "page not loaded after action: title=%r" % page_title,
                       truth, claimed, "VERIFY_UNVERIFIABLE")

    slots = _int_or_none(values.get("slots"))
    empty = _int_or_none(values.get("empty"))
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
        expect_title = expected or (
            f"{expect.get('input', '')} - 搜索" if expect.get("input") else "")
        min_title_len = int(expect.get("min_title_len", 4))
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

    picked = values.get("picked") or {}
    role = picked.get("role")
    label = picked.get("label")
    page1_first = str(values.get("page1_first") or "")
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