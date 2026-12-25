#!/usr/bin/env python3
"""Experimental web backend: Playwright MCP (stdio, pinned tools/playwright-mcp).

A/B candidate beside the existing agent/cdp_agent.py. It uses the same policy,
model prompt and action_contract, but candidate enumeration comes from the
playwright-mcp accessibility snapshot and actions go through browser_type /
browser_click / browser_evaluate MCP tools. Only pagination is implemented for
the first B-probe comparison.
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
AGENT_DIR = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import action_contract  # noqa: E402
import cdp_agent  # noqa: E402
from pw_mcp_client import StdioMCP  # noqa: E402

REQUIRED_TOOLS = ("browser_navigate", "browser_type", "browser_click",
                  "browser_evaluate", "browser_snapshot", "browser_wait_for")


class MCPRefused(cdp_agent.PolicyRefused):
    pass


def parse_eval_result(text, want_json=True):
    body = text
    if "### Result" in body:
        body = body.split("### Result", 1)[1]
    if "### Ran Playwright code" in body:
        body = body.split("### Ran Playwright code", 1)[0]
    body = body.strip()
    if not want_json:
        return body
    try:
        return json.loads(body)
    except Exception as e:
        raise ValueError("cannot parse browser_evaluate result: %r (%s)" % (body[:300], e))


def eval_json(session, js_func, timeout=30.0):
    _, text = session.call("browser_evaluate",
                           {"function": js_func, "format": "json"}, timeout=timeout)
    return parse_eval_result(text, want_json=True)


def read_facts(session, spec):
    inp_sel = spec.get("input_sel", "#sb_form_q")
    result_sel = spec.get("result_sel", "#b_results > li.b_algo h2")
    js = """() => {
        const q = document.querySelector(%s);
        const nodes = Array.from(document.querySelectorAll(%s));
        const raw = nodes.map(e => (e.innerText || '').trim());
        const titles = raw.filter(Boolean);
        return {
            title: document.title,
            url: location.href,
            hint: '',
            input_present: !!q,
            input_value: q ? q.value : null,
            out_text: null,
            result_titles: titles,
            result_slots: nodes.length,
            empty_titles: nodes.length - titles.length,
            results_count: titles.length
        };
    }""" % (json.dumps(inp_sel), json.dumps(result_sel))
    return eval_json(session, js)


def wait_for_results(session, spec):
    want = int(spec.get("min_results", 5))
    timeout_s = float(spec.get("timeout_s", 8))
    t0 = time.time()
    n = 0
    while time.time() - t0 < timeout_s:
        state = read_facts(session, spec)
        n = len(state.get("result_titles") or [])
        if n >= want:
            break
        time.sleep(0.3)
    return n, round(time.time() - t0, 2)


def wait_for_pagination_change(session, spec, first_before):
    want = int(spec.get("min_results", 5))
    timeout_s = float(spec.get("timeout_s", 8))
    t0 = time.time()
    titles = []
    first = ""
    changed = False
    while time.time() - t0 < timeout_s:
        state = read_facts(session, spec)
        titles = state.get("result_titles") or []
        first = titles[0] if titles else ""
        changed = bool(first and first_before and first != first_before)
        if changed and len(titles) >= want:
            break
        time.sleep(0.3)
    return {"changed": changed, "first": first, "count": len(titles),
            "waited_s": round(time.time() - t0, 2)}


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _link_text_children(lines, start_idx, parent_indent):
    """Collect visible text below a snapshot link node until indentation drops."""
    parts = []
    i = start_idx + 1
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        if _indent(line) <= parent_indent:
            break
        s = line.strip()
        m = re.match(r"-\s+(?:text|strong[^:]*|generic[^:]*):\s*(.*)$", s)
        if m:
            val = m.group(1).strip().strip('"')
            if val:
                parts.append(val)
        i += 1
    return "".join(parts).strip(), i


def parse_snapshot_candidates(snapshot_text, spec):
    """Turn the playwright-mcp accessibility snapshot into program-numbered candidates.

    Roles:
      pager  = links under navigation "...的更多搜索结果"
      result = level-2 heading -> link (Bing organic results)
      side   = links under heading "...的相关搜索"
    drop_roles removes real roles to create the negative probe.
    """
    lines = snapshot_text.splitlines()
    drop = set(str(x) for x in (spec.get("drop_roles") or []))
    buckets = {"pager": [], "result": [], "side": []}
    seen = set()

    # Pager: links nested inside the search-results pagination navigation.
    nav_idx = None
    nav_indent = 0
    for i, line in enumerate(lines):
        if "navigation" in line and "更多搜索结果" in line:
            nav_idx = i
            nav_indent = _indent(line)
            break
    if nav_idx is not None and "pager" not in drop:
        i = nav_idx + 1
        while i < len(lines):
            line = lines[i]
            if line.strip() and _indent(line) <= nav_indent:
                break
            m = re.search(r'-\s+link\s+"([^"]+)"\s+\[ref=([^\]]+)\]', line)
            if m:
                raw_label = m.group(1).strip()
                ref = m.group(2)
                mpage = re.match(r"第\s*(\d+)\s*页", raw_label)
                short = mpage.group(1) if mpage else raw_label
                label = "分页:" + short
                if ref not in seen and len(buckets["pager"]) < 4:
                    seen.add(ref)
                    buckets["pager"].append({"ref": ref, "label": label, "raw": raw_label})
            i += 1

    # Results: heading level 2 -> nested link -> visible text.
    if "result" not in drop:
        for i, line in enumerate(lines):
            if not re.search(r"-\s+heading\s+\[level=2\]", line):
                continue
            h_indent = _indent(line)
            j = i + 1
            ref = None
            label = ""
            while j < len(lines):
                cur = lines[j]
                if cur.strip() and _indent(cur) <= h_indent:
                    break
                m = re.search(r"-\s+link\s+\[ref=([^\]]+)\]", cur)
                if m and ref is None:
                    ref = m.group(1)
                    label, _ = _link_text_children(lines, j, _indent(cur))
                j += 1
            label = re.sub(r"\s+", " ", label).strip()
            if ref and label and ref not in seen and len(buckets["result"]) < 3:
                seen.add(ref)
                buckets["result"].append({"ref": ref, "label": "结果:" + label[:20],
                                          "raw": label})
            if len(buckets["result"]) >= 3:
                break

    # Sidebar: Bing related-search links are the /search?q=...FORM=QSRE links.
    if "side" not in drop:
        for i, line in enumerate(lines):
            if "FORM=QSRE" not in line:
                continue
            link_idx = None
            ref = None
            for k in range(i - 1, max(-1, i - 8), -1):
                m = re.search(r"-\s+link\s+\[ref=([^\]]+)\]", lines[k])
                if m:
                    link_idx = k
                    ref = m.group(1)
                    break
            if ref is None or ref in seen:
                continue
            txt, _ = _link_text_children(lines, link_idx, _indent(lines[link_idx]))
            txt = re.sub(r"\s+", " ", txt).strip()
            if txt and len(buckets["side"]) < 3:
                seen.add(ref)
                buckets["side"].append({"ref": ref, "label": "侧栏:" + txt[:20],
                                        "raw": txt})

    order_plan = ["result", "pager", "side", "result", "pager", "result", "pager", "side", "side"]
    idx = {"pager": 0, "result": 0, "side": 0}
    cands = []
    for role in order_plan:
        bucket = buckets[role]
        i = idx[role]
        if i >= len(bucket):
            continue
        it = bucket[i]
        idx[role] = i + 1
        cands.append({"kind": "click", "sel": it["ref"], "role": role,
                      "label": it["label"], "raw": it.get("raw", "")})
    return cands


def snapshot_candidates(session, spec):
    t0 = time.time()
    _, snap = session.call("browser_snapshot", {}, timeout=60)
    cands = parse_snapshot_candidates(snap, spec)
    return cands, round(time.time() - t0, 3), len(snap)


def check_live_url(session, policy, stage="post_action"):
    facts = eval_json(session, "() => ({url: location.href, title: document.title})")
    try:
        cdp_agent.check_url_allowed(facts.get("url") or "", policy, stage=stage)
    except cdp_agent.PolicyRefused as e:
        raise MCPRefused("REFUSED: live URL %s blocked (%s)" % (facts.get("url"), e),
                         stage=stage, blocked_url=facts.get("url"), code="DOMAIN_DENIED")
    return facts


def run_act(spec, tid, result_path, policy):
    if spec.get("oracle") != "pagination" or not spec.get("url"):
        raise RuntimeError("pw_mcp_agent experimental backend currently supports URL pagination cards only")
    session = StdioMCP()
    events = []
    shots = []
    exec_status, reason, got = "OK", "", None
    stop_reason = ""
    env_insufficient = None
    result_titles, result_slots, empty_titles = [], 0, 0
    picked_log = None
    page1_first = None
    page1_count = 0
    final_page_url = ""
    blocked_url = None
    refusal_stage = None
    refusal_code = None
    refused_action_kind = None

    def take_titles(st):
        nonlocal result_titles, result_slots, empty_titles
        result_titles = [str(x) for x in (st.get("result_titles") or [])]
        result_slots = int(st.get("result_slots", len(result_titles)) or 0)
        empty_titles = int(st.get("empty_titles", max(0, result_slots - len(result_titles))) or 0)

    def take_facts(st):
        take_titles(st)
        return "\n".join(result_titles)

    meta = {"page_loaded": False, "http_status": None, "title": "", "final_url": "",
            "error": None}
    final_title = ""
    max_steps = int(spec.get("max_steps", 3))
    expect = spec.get("expect", "")
    t0 = time.time()
    init = {}
    try:
        init = session.initialize()
        tool_names = set(session.list_tools())
        missing = [t for t in REQUIRED_TOOLS if t not in tool_names]
        if missing:
            raise RuntimeError("playwright-mcp missing tools: %s" % missing)
        session.call("browser_navigate", {"url": spec["url"]}, timeout=60)
        live = check_live_url(session, policy, stage="post_action")
        final_title = live.get("title", "")
        meta = {"page_loaded": bool(final_title.strip()), "http_status": None,
                "title": final_title, "final_url": live.get("url", ""), "error": None}
        if not meta["page_loaded"]:
            exec_status = "UNVERIFIABLE"
            reason = "page not loaded: empty title"
        if exec_status == "OK":
            for step in range(1, max_steps + 1):
                state = read_facts(session, spec)
                snap_secs = 0.0
                snap_len = 0
                inp_sel = spec.get("input_sel", "#sb_form_q")
                want = spec.get("input", "")
                if state.get("input_present") and state.get("input_value") != want:
                    cands = [{"kind": "type", "sel": inp_sel, "text": want, "submit": True,
                              "label": f"点击搜索框 {inp_sel} 填入 {want} 并回车", "role": "input"}]
                else:
                    cands, snap_secs, snap_len = snapshot_candidates(session, spec)
                env_insufficient = cdp_agent.env_guard_check(spec, state, cands, step)
                if env_insufficient:
                    exec_status = "UNVERIFIABLE"
                    stop_reason = "env_insufficient"
                    got = take_facts(state)
                    reason = ("environment insufficient before model call: "
                              + json.dumps(env_insufficient, ensure_ascii=False))
                    events.append({"step": step, "state": state, "candidates": cands,
                                   "pick": None, "env_guard": env_insufficient})
                    break
                model_t0 = time.time()
                pick_info = cdp_agent.ask_model(state, cands, spec)
                model_secs = round(time.time() - model_t0, 2)
                pick = pick_info["pick"]
                ev = {"step": step, "state": state, "candidates": cands,
                      "pick": pick_info, "snapshot_s": snap_secs,
                      "snapshot_len": snap_len, "model_s": model_secs}
                events.append(ev)
                if pick == 0:
                    stop_reason = "model_pick_zero"
                    picked_log = {"step": step, "pick": 0, "label": "(无可用候选)", "role": None}
                    got = take_facts(state)
                    reason = (f"model picked 0: {pick_info.get('why', '')}; "
                              f"page_loaded={meta.get('page_loaded')} "
                              f"title={state.get('title', '')!r} results={len(result_titles)}")
                    break
                if not (1 <= pick <= len(cands)):
                    stop_reason = "model_pick_bad"
                    got = take_facts(state)
                    reason = f"model picked out-of-range {pick} (candidates={len(cands)})"
                    break
                action = dict(cands[pick - 1])
                kind = action.get("kind")
                try:
                    action_contract.validate_action(kind)
                except action_contract.ActionContractError as e:
                    raise MCPRefused(str(e), stage="action_denied",
                                     action_kind=str(kind or ""), code="ACTION_DENIED")
                allowed = set(str(x) for x in policy.get("allow_actions", []))
                if kind not in allowed:
                    raise MCPRefused("action %r not in allow_actions" % kind,
                                     stage="action_denied", action_kind=kind,
                                     code="ACTION_DENIED")
                log_prefix = f"[act] step {step} pick={pick} backend=pw_mcp"
                print(log_prefix + f" -> {kind} {action.get('sel')}", file=sys.stderr, flush=True)
                if kind == "type":
                    session.call("browser_type", {"target": action["sel"],
                                                  "text": action.get("text", ""),
                                                  "submit": True}, timeout=60)
                    n, waited = wait_for_results(session, spec)
                    ev["executed"] = {"kind": "type", "sel": action["sel"],
                                      "text": action.get("text", ""), "submit": True,
                                      "results_after_submit": n, "results_wait_s": waited}
                elif kind == "click":
                    session.call("browser_click", {"target": action["sel"]}, timeout=60)
                    live = check_live_url(session, policy, stage="post_action")
                    ev["executed"] = {"kind": "click", "sel": action["sel"]}
                    ev["pagination_wait"] = wait_for_pagination_change(session, spec, page1_first)
                    state_after = read_facts(session, spec)
                    live = check_live_url(session, policy, stage="post_action")
                    change = ev["pagination_wait"]
                    picked_log = {"step": step, "pick": pick, "label": action.get("label"),
                                  "role": action.get("role"), "sel": action.get("sel")}
                    got = take_facts(state_after)
                    final_page_url = live.get("url", "")
                    final_title = state_after.get("title", final_title)
                    stop_reason = "pagination_clicked"
                    reason = (f"pagination candidate clicked: pick={pick} "
                              f"role={action.get('role')!r} label={action.get('label')!r}; "
                              f"count={len(result_titles)}; page1_first={page1_first!r}")
                    ev["pagination_facts"] = {
                        "page1_first": page1_first,
                        "page2_first": result_titles[0] if result_titles else "",
                        "titles": result_titles, "count": len(result_titles),
                        "result_slots": result_slots, "empty_titles": empty_titles,
                        "picked": picked_log,
                        "page_title": state_after.get("title", ""),
                    }
                    break
                else:
                    raise MCPRefused("unsupported action kind %r" % kind,
                                     stage="action_denied", action_kind=str(kind),
                                     code="ACTION_DENIED")
                state_after = read_facts(session, spec)
                ev["state_after"] = state_after
                final_title = state_after.get("title", final_title)
                got = take_facts(state_after)
                if kind == "type":
                    titles0 = result_titles
                    if page1_first is None and titles0:
                        page1_first = titles0[0]
                        page1_count = len(titles0)
                        ev["first_page"] = {"first": page1_first, "count": page1_count}
                else:
                    stop_reason = "unexpected_action"
                    reason = f"unexpected action kind {kind!r} for pagination"
                    break
            if exec_status == "OK" and not stop_reason:
                stop_reason = "max_steps"
                reason = f"max_steps {max_steps} reached"
                st_end = read_facts(session, spec)
                got = take_facts(st_end)
    except cdp_agent.PolicyRefused as e:
        exec_status = "REFUSED"
        reason = str(e)
        refusal_stage = e.stage
        refusal_code = e.code
        refused_action_kind = e.action_kind
        blocked_url = e.blocked_url
        events.append({"step": len(events) + 1, "refused": reason,
                       "refusal_stage": refusal_stage, "refusal_code": refusal_code,
                       "refused_action_kind": refused_action_kind,
                       "blocked_url": blocked_url})
    except Exception as e:
        exec_status = "UNVERIFIABLE"
        reason = "pw_mcp error: %r; stderr=%s" % (e, session.stderr_tail(6))
    finally:
        try:
            session.close()
        except Exception:
            pass

    res = {"task": tid, "backed": "pw_mcp", "mode": "web_act",
           "exec_status": exec_status, "stop_reason": stop_reason,
           "reason": reason, "expect": expect, "got": got,
           "steps": len(events), "events": events, "model": spec.get("model", cdp_agent.DEFAULT_MODEL),
           "ts": cdp_agent.now_iso(), "picked": picked_log}
    if env_insufficient:
        res["env_insufficient"] = env_insufficient
    res.update({
        "page_loaded": meta.get("page_loaded"), "page_title": final_title,
        "http_status": meta.get("http_status"),
        "final_url": meta.get("final_url"),
        "titles": result_titles, "count": len(result_titles),
        "result_slots": result_slots, "empty_titles": empty_titles,
        "final_page_url": final_page_url or meta.get("final_url"),
        "page1_first": page1_first, "page1_count": page1_count,
    })
    if exec_status == "REFUSED":
        res["blocked_url"] = blocked_url
        res["refusal_stage"] = refusal_stage
        res["refusal_code"] = refusal_code
        res["refused_action_kind"] = refused_action_kind
    if result_path:
        rp = Path(result_path)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        res["result"] = str(rp)

    out = {"task": tid, "backend": "pw_mcp", "mode": "web_act",
           "exec_status": exec_status, "stop_reason": stop_reason,
           "got": got, "expect": expect, "reason": reason,
           "steps": len(events), "picked": picked_log,
           "page_loaded": meta.get("page_loaded"), "page_title": final_title,
           "titles": result_titles, "count": len(result_titles),
           "result_slots": result_slots, "empty_titles": empty_titles,
           "page1_first": page1_first, "page1_count": page1_count,
           "final_url": meta.get("final_url"),
           "final_page_url": final_page_url or meta.get("final_url"),
           "server": (init.get("serverInfo") or {}).get("version"),
           "total_s": round(time.time() - t0, 2)}
    if env_insufficient:
        out["env_insufficient"] = env_insufficient
    if exec_status == "REFUSED":
        out.update({"error": reason, "blocked_url": blocked_url,
                    "refusal_stage": refusal_stage, "refusal_code": refusal_code,
                    "refused_action_kind": refused_action_kind})
    cdp_agent.emit(out)
    return 0 if exec_status == "OK" else 3


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--act", action="store_true")
    ap.add_argument("--spec", required=True)
    ap.add_argument("--result")
    args = ap.parse_args()
    tid = "web-task"
    try:
        spec_path = Path(args.spec).resolve()
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        tid = spec.get("id", "web-task")
        policy = cdp_agent.precheck_spec(spec)
        cdp_agent.ensure_edge()
        if args.act:
            return run_act(spec, tid, args.result, policy)
        raise RuntimeError("only --act is supported in the experimental backend")
    except cdp_agent.PolicyRefused as e:
        out = {"task": tid, "backend": "pw_mcp", "mode": "error",
               "exec_status": "REFUSED", "error": str(e), "reason": str(e),
               "refusal_stage": e.stage, "refusal_code": e.code,
               "blocked_url": e.blocked_url, "refused_action_kind": e.action_kind}
        cdp_agent.emit(out)
        return 3
    except Exception as e:
        cdp_agent.emit({"task": tid, "backend": "pw_mcp", "mode": "error",
                        "exec_status": "UNVERIFIABLE", "error": repr(e)})
        return 3


if __name__ == "__main__":
    sys.exit(main())