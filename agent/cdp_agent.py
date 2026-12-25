#!/usr/bin/env python3
"""Local web agent for the scheduler: dedicated Edge (CDP 9223) + Ollama.

Subcommands:
  --doctor        ensure dedicated Edge is up, list targets, screenshot probe page
  --read          return the page's fixed hint text from DOM
  --pick          ask the local model which candidate action to take next (no execution)
  --act           execute model-picked whitelisted actions until #out matches expect

All logs go to stderr; the last stdout line is always one JSON object for run_task.py.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parent.parent
AGENT_DIR = Path(__file__).resolve().parent
SANDBOX_WEB = BASE / "sandbox" / "web"
DONE_DIR = BASE / "done"
PROFILE_DIR = BASE / "edge_profile"
POLICY_PATH = BASE / "policy.json"

PORT = int(os.environ.get("PS_EDGE_PORT", "9223"))
EDGE_EXE = os.environ.get(
    "PS_EDGE_EXE",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
)
OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
DEFAULT_MODEL = os.environ.get("PS_MODEL", "qwen2.5:14b-instruct")


class PolicyRefused(Exception):
    """Raised before any navigation/action when policy gate refuses the target."""


def load_web_policy():
    """Fail closed: both allow_domains and allow_actions must be present and non-empty."""
    if not POLICY_PATH.exists():
        raise PolicyRefused("REFUSED: policy.json missing, fail closed")
    try:
        data = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        raise PolicyRefused("REFUSED: policy.json unreadable: %r" % (e,))
    domains = data.get("allow_domains")
    actions = data.get("allow_actions")
    if not isinstance(domains, list) or not domains:
        raise PolicyRefused("REFUSED: policy allow_domains missing or empty, fail closed")
    if not isinstance(actions, list) or not actions:
        raise PolicyRefused("REFUSED: policy allow_actions missing or empty, fail closed")
    return data


def check_url_allowed(url, policy):
    """Domain gate: only http(s) on allow_domains (exact host or subdomain) is allowed."""
    if not isinstance(url, str) or not url.strip():
        raise PolicyRefused("REFUSED: empty URL, fail closed")
    u = urlparse(url.strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise PolicyRefused("REFUSED: unsupported URL scheme %r (only http/https)" % u.scheme)
    host = u.hostname.lower().rstrip(".")
    domains = [str(d).strip().lower().lstrip(".").rstrip(".") for d in policy.get("allow_domains", [])
               if str(d).strip()]
    if not domains:
        raise PolicyRefused("REFUSED: allow_domains empty, fail closed")
    if not any(host == d or host.endswith("." + d) for d in domains):
        raise PolicyRefused("REFUSED: domain %s not in allow_domains %s" % (host, domains))
    return host


def check_context_urls(context, policy, main_page=None):
    """Re-check every live page URL after an action; close/neutralize offending page and refuse."""
    for pg in list(context.pages):
        try:
            url = pg.url or ""
        except Exception:
            continue
        if not url.startswith(("http://", "https://")):
            continue
        try:
            check_url_allowed(url, policy)
        except PolicyRefused as e:
            try:
                same = main_page is not None and url == main_page.url
                if same:
                    pg.goto("about:blank", timeout=3000)
                else:
                    pg.close()
            except Exception:
                pass
            raise PolicyRefused("REFUSED: post-action URL %s blocked (%s)" % (url, e))


def precheck_spec(spec):
    """Run policy checks before ensure_edge()/Playwright so refused targets send zero requests."""
    policy = load_web_policy()
    if spec.get("url"):
        check_url_allowed(spec["url"], policy)
    if not spec.get("file") and not spec.get("url"):
        raise RuntimeError("spec missing file/url")
    return policy


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def now_iso():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def http_json(url, timeout=2.0, payload=None):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    return json.loads(raw) if raw.strip() else {}


def edge_version():
    try:
        return http_json(f"http://127.0.0.1:{PORT}/json/version", timeout=1.5)
    except Exception:
        return None


def ensure_edge():
    """Attach to an existing dedicated Edge on PORT, otherwise launch one."""
    ver = edge_version()
    if ver:
        log(f"[browser] attach existing Edge on {PORT}: {ver.get('Browser', '?')}")
        return False
    if not Path(EDGE_EXE).exists():
        raise RuntimeError(f"Edge executable not found: {EDGE_EXE}")
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    args = [
        EDGE_EXE,
        f"--remote-debugging-port={PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--remote-allow-origins=*",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=msEdgeFirstRunExperience,msEdgeSidebarV2",
        "--window-size=1280,900",
        "about:blank",
    ]
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    log(f"[browser] launching Edge on {PORT}, profile={PROFILE_DIR}")
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
    for _ in range(40):
        time.sleep(0.5)
        ver = edge_version()
        if ver:
            log(f"[browser] Edge ready: {ver.get('Browser', '?')}")
            return True
    raise RuntimeError(f"Edge did not open remote debugging port {PORT} within 20s")


def connect(p):
    """Return (browser, context, page) connected over CDP to the dedicated Edge."""
    browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
    context = browser.contexts[0] if browser.contexts else browser.new_context()
    page = context.pages[0] if context.pages else context.new_page()
    page.set_default_timeout(15000)
    return browser, context, page


def file_uri(path):
    return Path(path).resolve().as_uri()


def goto_page(page, spec, policy=None):
    if spec.get("url"):
        if policy is not None:
            check_url_allowed(spec["url"], policy)
        log(f"[nav] {spec['url']}")
        resp = page.goto(spec["url"], wait_until="domcontentloaded", timeout=30000)
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass
        page.wait_for_timeout(500)
        title = ""
        try:
            title = page.title()
        except Exception:
            pass
        if policy is not None:
            check_url_allowed(page.url, policy)
        loaded = bool(resp is not None and resp.ok and title.strip())
        meta = {
            "page_loaded": loaded,
            "http_status": resp.status if resp is not None else None,
            "title": title,
            "final_url": page.url,
            "error": None if loaded else "page not loaded (non-2xx or empty title)",
        }
        log(f"[nav] http={meta['http_status']} title={title!r} loaded={loaded}")
        return meta
    uri = file_uri(spec["file"])
    log(f"[nav] {uri}")
    page.goto(uri, wait_until="load", timeout=15000)
    try:
        page.wait_for_load_state("networkidle", timeout=3000)
    except Exception:
        pass
    page.wait_for_timeout(250)
    title = ""
    try:
        title = page.title()
    except Exception:
        pass
    return {"page_loaded": True, "http_status": None, "title": title,
            "final_url": page.url, "error": None}


def read_state(page, spec):
    inp_sel = spec.get("input_sel", "#q")
    btn_sel = spec.get("submit_sel", "#go")
    out_sel = spec.get("out_sel", "#out")
    hint_sel = spec.get("hint_sel", "#hint")
    result_sel = spec.get("result_sel", "")
    click_sel = spec.get("click_sel", "")
    return page.evaluate(
        """({inp_sel, btn_sel, out_sel, hint_sel, result_sel, click_sel}) => {
            const q = document.querySelector(inp_sel);
            const b = document.querySelector(btn_sel);
            const o = document.querySelector(out_sel);
            const h = document.querySelector(hint_sel);
            const c = click_sel ? document.querySelector(click_sel) : null;
            let titles = [];
            if (result_sel) {
                titles = Array.from(document.querySelectorAll(result_sel))
                    .map(e => (e.innerText || '').trim()).filter(Boolean);
            }
            return {
                title: document.title,
                url: location.href,
                hint: h ? h.innerText.trim() : "",
                input_present: !!q,
                input_value: q ? q.value : null,
                submit_present: !!b,
                submit_text: b ? b.innerText.trim() : "",
                out_present: !!o,
                out_text: o ? o.innerText : null,
                result_sel: result_sel || "",
                result_titles: titles,
                results_count: titles.length,
                click_sel: click_sel || "",
                click_present: !!c
            };
        }""",
        {"inp_sel": inp_sel, "btn_sel": btn_sel, "out_sel": out_sel,
         "hint_sel": hint_sel, "result_sel": result_sel, "click_sel": click_sel},
    )


def wait_for_results(page, spec):
    """Poll result headings until >= min_results or timeout_s (no fixed sleep-only wait)."""
    sel = spec.get("result_sel", "#b_results > li.b_algo h2")
    want = int(spec.get("min_results", 3))
    timeout_s = float(spec.get("timeout_s", 8))
    t0 = time.time()
    n = 0
    while time.time() - t0 < timeout_s:
        try:
            n = page.locator(sel).count()
            if n >= want:
                break
        except Exception:
            n = 0
        page.wait_for_timeout(250)
    waited = time.time() - t0
    log(f"[wait] results={n} need>={want} waited={waited:.2f}s")
    return n, waited


def build_candidates(state, spec, policy):
    """Program-built action whitelist filtered by policy allow_actions. Model only sees numbers."""
    allowed = set(str(x) for x in policy.get("allow_actions", []))
    cands = []
    if spec.get("url"):
        inp_sel = spec.get("input_sel", "#sb_form_q")
        result_sel = spec.get("result_sel", "#b_results > li.b_algo h2")
        click_sel = spec.get("click_sel", "")
        want = spec.get("input", "")
        titles = state.get("result_titles") or []
        if "type" in allowed and state.get("input_present") and state.get("input_value") != want:
            cands.append({"kind": "type", "sel": inp_sel, "text": want,
                          "submit": bool(spec.get("press_enter", True)),
                          "label": f"点击搜索框 {inp_sel} 填入 {want} 并回车"})
        elif titles and click_sel and "click" in allowed and state.get("click_present"):
            cands.append({"kind": "click", "sel": click_sel,
                          "label": f"点击第一条结果链接 {click_sel}"})
        elif "read" in allowed and titles:
            cands.append({"kind": "read", "sel": result_sel,
                          "label": f"读取搜索结果标题列表 h2（当前 {len(titles)} 条）"})
        return cands
    inp_sel = spec.get("input_sel", "#q")
    btn_sel = spec.get("submit_sel", "#go")
    want = spec.get("input", "hello-ui-1")
    drop = set(spec.get("drop_selectors", []))
    if "type" in allowed and inp_sel not in drop and state.get("input_present") and state.get("input_value") != want:
        cands.append({"kind": "type", "sel": inp_sel, "text": want,
                      "label": f"在输入框 {inp_sel} 填入 {want}"})
    if "click" in allowed and btn_sel not in drop and state.get("submit_present"):
        cands.append({"kind": "click", "sel": btn_sel,
                      "label": f"点击按钮 {btn_sel}（{state.get('submit_text', '')}）"})
    return cands


def extract_json(text):
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S | re.I).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    i, j = text.find("{"), text.rfind("}")
    if i >= 0 and j > i:
        return json.loads(text[i:j + 1])
    raise ValueError("not JSON: %r" % text[:200])


def ask_model(state, cands, spec):
    model = spec.get("model", DEFAULT_MODEL)
    task = spec.get("task") or (
        f"把输入框 {spec.get('input_sel', '#q')} 填入 {spec.get('input', 'hello-ui-1')}，"
        f"再点击提交按钮，让输出变成 {spec.get('expect', '')}。"
    )
    lines = [f"{i}. kind={c['kind']} sel={c['sel']} label={c['label']}"
             for i, c in enumerate(cands, 1)]
    cand_text = "\n".join(lines) if lines else "（空）"
    results_line = ""
    if spec.get("result_sel"):
        titles = state.get("result_titles") or []
        preview = " / ".join(t[:40] for t in titles[:3])
        results_line = f"页面结果标题数：{len(titles)}；前三条：{preview or '（无）'}\n"
    messages = [
        {"role": "system", "content": (
            "你是网页操作决策器。根据任务、页面状态和候选动作，只选一个最合适的下一步。"
            "只能从候选编号中选一个；如果候选为空或都不能推进任务，必须 pick=0。"
            "只输出 JSON，格式：{\"pick\": 0, \"why\": \"简短理由\"}。不要输出额外文字。"
        )},
        {"role": "user", "content": (
            f"任务：{task}\n"
            f"页面标题：{state.get('title', '')}\n"
            f"页面提示：{state.get('hint', '')}\n"
            f"输入框当前值：{state.get('input_value')!r}\n"
            f"输出当前值：{state.get('out_text')!r}\n"
            f"{results_line}"
            f"候选动作：\n{cand_text}\n"
            "请选择下一步。"
        )},
    ]
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "format": "json",
        "options": {"temperature": 0, "num_predict": 80, "num_ctx": 4096},
        "keep_alive": "10m",
    }
    t0 = time.time()
    resp = http_json(f"{OLLAMA}/api/chat", timeout=75, payload=payload)
    took = time.time() - t0
    content = (resp.get("message") or {}).get("content", "")
    parsed = extract_json(content)
    pick = parsed.get("pick")
    if not isinstance(pick, int) or isinstance(pick, bool):
        raise ValueError("model pick is not int: %r" % parsed)
    parsed["why"] = str(parsed.get("why", ""))
    parsed["raw"] = content
    parsed["took_s"] = round(took, 2)
    parsed["model"] = model
    log(f"[model] {model} pick={pick} why={parsed['why']!r} took={took:.2f}s")
    return parsed


def execute_action(page, action, spec, policy):
    kind, sel = action.get("kind"), action.get("sel")
    allowed = set(str(x) for x in policy.get("allow_actions", []))
    if kind not in allowed:
        raise PolicyRefused("REFUSED: action %r not in allow_actions %s" % (kind, sorted(allowed)))
    if kind == "type":
        loc = page.locator(sel)
        loc.click()
        loc.fill(action.get("text", ""))
        out = {"kind": "type", "sel": sel, "text": action.get("text", "")}
        if action.get("submit"):
            loc.press("Enter")
            out["submit"] = "Enter"
            if spec.get("url"):
                n, waited = wait_for_results(page, spec)
                out["results_after_submit"] = n
                out["results_wait_s"] = round(waited, 2)
        return out
    if kind == "click":
        context = page.context
        before_pages = list(context.pages)
        page.locator(sel).first.click()
        page.wait_for_timeout(500)
        new_pages = [pg for pg in list(context.pages) if pg not in before_pages]
        for np in new_pages:
            try:
                np.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:
                pass
        out = {"kind": "click", "sel": sel}
        if new_pages:
            out["new_pages"] = [np.url for np in new_pages]
        return out
    if kind == "wait":
        ms = int(action.get("ms", 300))
        page.wait_for_timeout(ms)
        return {"kind": "wait", "ms": ms}
    if kind == "read":
        if spec.get("url"):
            titles = page.evaluate(
                "(sel) => Array.from(document.querySelectorAll(sel))"
                ".map(e => (e.innerText || '').trim()).filter(Boolean)",
                sel,
            )
            return {"kind": "read", "sel": sel, "titles": titles,
                    "count": len(titles), "value": "\n".join(titles)}
        val = page.locator(sel).inner_text()
        return {"kind": "read", "sel": sel, "value": val}
    raise PolicyRefused("REFUSED: action outside whitelist: %r" % action)


def write_result(tid, result_path, obj):
    if result_path is None:
        result_path = DONE_DIR / f"{tid}.result.json"
    result_path = Path(result_path)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(result_path)


def run_doctor():
    ensure_edge()
    SANDBOX_WEB.mkdir(parents=True, exist_ok=True)
    probe = BASE / "fixtures" / "probe.html"
    shot = SANDBOX_WEB / "doctor.png"
    targets = []
    try:
        targets = http_json(f"http://127.0.0.1:{PORT}/json/list", timeout=3)
    except Exception as e:
        log(f"[doctor] /json/list failed: {e}")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser, context, page = connect(p)
        if probe.exists():
            goto_page(page, {"file": str(probe)})
            page.screenshot(path=str(shot))
            state = read_state(page, {})
        else:
            state = {"title": page.title(), "url": page.url, "hint": ""}
        info = {
            "ok": True,
            "mode": "doctor",
            "port": PORT,
            "version": edge_version() or {},
            "targets": [{"title": t.get("title"), "url": t.get("url"), "type": t.get("type")}
                        for t in (targets or []) if isinstance(t, dict)],
            "page": state,
            "screenshot": str(shot),
        }
        log(f"[doctor] targets={len(info['targets'])} screenshot={shot}")
        emit(info)
        try:
            browser.close()
        except Exception:
            pass
    return 0


def run_read(spec, tid, result_path, policy):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser, context, page = connect(p)
        goto_page(page, spec, policy)
        state = read_state(page, spec)
        hint = state.get("hint", "")
        res = {"task": tid, "mode": "web_read", "status": "PASS" if hint else "FAIL",
               "hint": hint, "page": state, "ts": now_iso()}
        rp = write_result(tid, result_path, res)
        emit({"task": tid, "mode": "web_read", "hint": hint, "ok": bool(hint), "result": rp})
        try:
            browser.close()
        except Exception:
            pass
    return 0 if hint else 2


def run_pick(spec, tid, policy):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser, context, page = connect(p)
        goto_page(page, spec, policy)
        state = read_state(page, spec)
        cands = build_candidates(state, spec, policy)
        pick = ask_model(state, cands, spec)
        emit({"task": tid, "mode": "pick", "pick": pick.get("pick"), "why": pick.get("why"),
              "candidates": cands, "state": state})
        try:
            browser.close()
        except Exception:
            pass
    return 0


def run_act(spec, tid, result_path, policy):
    from playwright.sync_api import sync_playwright
    SANDBOX_WEB.mkdir(parents=True, exist_ok=True)
    expect = spec.get("expect", "")
    max_steps = int(spec.get("max_steps", 6))
    is_url = bool(spec.get("url"))
    events = []
    shots = []
    status, reason, got = None, "", None
    blocked_url = None
    meta = {"page_loaded": False, "http_status": None, "title": "", "final_url": "", "error": None}
    final_title = ""
    with sync_playwright() as p:
        browser, context, page = connect(p)
        try:
            meta = goto_page(page, spec, policy)
        except PolicyRefused:
            raise
        except Exception as e:
            meta = {"page_loaded": False, "http_status": None, "title": "",
                    "final_url": spec.get("url", ""), "error": repr(e)}
        final_title = meta.get("title", "")
        before = SANDBOX_WEB / f"{tid}_before.png"
        try:
            page.screenshot(path=str(before))
            shots.append(str(before))
            log(f"[act] before screenshot: {before}")
        except Exception as e:
            log(f"[act] before screenshot failed: {e}")
        if is_url and not meta.get("page_loaded"):
            status = "UNVERIFIABLE"
            reason = (f"page not loaded: http={meta.get('http_status')} "
                      f"title={meta.get('title')!r} error={meta.get('error')!r}")
        if status is None:
            for step in range(1, max_steps + 1):
                state = read_state(page, spec)
                cands = build_candidates(state, spec, policy)
                pick_info = ask_model(state, cands, spec)
                pick = pick_info["pick"]
                ev = {"step": step, "state": state, "candidates": cands, "pick": pick_info}
                events.append(ev)
                if pick == 0:
                    status = "FAIL"
                    if is_url:
                        titles = state.get("result_titles") or []
                        got = "\n".join(titles)
                        reason = (f"model picked 0: {pick_info.get('why', '')}; "
                                  f"page_loaded={meta.get('page_loaded')} "
                                  f"title={state.get('title', '')!r} results={len(titles)}")
                    else:
                        reason = "model picked 0: " + pick_info.get("why", "")
                        got = state.get("out_text")
                    break
                if not (1 <= pick <= len(cands)):
                    status = "FAIL"
                    if is_url:
                        got = "\n".join(state.get("result_titles") or [])
                    else:
                        got = state.get("out_text")
                    reason = f"model picked out-of-range {pick} (candidates={len(cands)})"
                    break
                action = dict(cands[pick - 1])
                log(f"[act] step {step} pick={pick} -> {action['kind']} {action.get('sel')}")
                try:
                    done = execute_action(page, action, spec, policy)
                    ev["executed"] = done
                    if not is_url or action["kind"] != "type":
                        page.wait_for_timeout(300)
                    # 每个动作之后复查所有页面 URL（含 _blank 新开页）；越界当场关闭/拒绝
                    check_context_urls(context, policy, page)
                    state_after = read_state(page, spec)
                except PolicyRefused as e:
                    status = "REFUSED"
                    reason = str(e)
                    m = re.search(r"https?://\S+", reason)
                    blocked_url = m.group(0) if m else None
                    ev["refused"] = reason
                    if blocked_url:
                        ev["blocked_url"] = blocked_url
                    try:
                        state_after = read_state(page, spec)
                        if is_url:
                            got = "\n".join(state_after.get("result_titles") or [])
                        else:
                            got = state_after.get("out_text")
                    except Exception:
                        pass
                    break
                ev["state_after"] = state_after
                final_title = state_after.get("title", final_title)
                if is_url:
                    got = "\n".join(state_after.get("result_titles") or [])
                    if action["kind"] == "read":
                        titles = done.get("titles") or state_after.get("result_titles") or []
                        got = "\n".join(titles)
                        expect_title = expect or (f"{spec.get('input', '')} - 搜索" if spec.get("input") else "")
                        min_results = int(spec.get("min_results", 5))
                        min_title_len = int(spec.get("min_title_len", 4))
                        short_titles = [t for t in titles if len(t) <= min_title_len]
                        page_title = state_after.get("title", "")
                        if not meta.get("page_loaded") or not page_title.strip():
                            status = "UNVERIFIABLE"
                            reason = f"page not loaded after action: title={page_title!r}"
                        elif expect_title and page_title != expect_title:
                            status = "FAIL"
                            reason = (f"页面标题不符: got {page_title!r}, expected {expect_title!r}; "
                                      f"li.b_algo h2={len(titles)}")
                        elif len(titles) < min_results:
                            status = "FAIL"
                            reason = (f"results insufficient: li.b_algo h2 got {len(titles)}, "
                                      f"need >= {min_results}; page title={page_title!r}")
                        elif short_titles:
                            status = "FAIL"
                            reason = f"title too short (<= {min_title_len}): {short_titles[:3]!r}"
                        else:
                            status = "PASS"
                            reason = (f"structure matched: title={page_title!r}; "
                                      f"li.b_algo h2={len(titles)} (>= {min_results}); "
                                      f"all titles len > {min_title_len}")
                        ev["oracle"] = {"titles": titles, "expect_title": expect_title,
                                        "min_results": min_results, "min_title_len": min_title_len,
                                        "short_titles": short_titles, "page_title": page_title}
                        break
                else:
                    got = state_after.get("out_text")
                    if action["kind"] == "click":
                        if got == expect:
                            status, reason = "PASS", "oracle matched"
                        else:
                            status, reason = "FAIL", f"oracle mismatch: got {got!r}, expected {expect!r}"
                        break
            if status is None:
                status = "FAIL"
                reason = f"max_steps {max_steps} reached"
                st_end = read_state(page, spec)
                if is_url:
                    got = "\n".join(st_end.get("result_titles") or [])
                else:
                    got = st_end.get("out_text")
        after = SANDBOX_WEB / f"{tid}_after.png"
        try:
            page.screenshot(path=str(after))
            shots.append(str(after))
            log(f"[act] after screenshot: {after}")
        except Exception as e:
            log(f"[act] after screenshot failed: {e}")
        res = {"task": tid, "mode": "web_act", "status": status, "reason": reason,
               "expect": expect, "got": got, "steps": len(events), "events": events,
               "screenshots": shots, "model": spec.get("model", DEFAULT_MODEL), "ts": now_iso()}
        if is_url:
            res.update({
                "page_loaded": meta.get("page_loaded"),
                "page_title": final_title,
                "http_status": meta.get("http_status"),
                "final_url": meta.get("final_url"),
                "titles": (got or "").splitlines() if got else [],
            })
        if status == "REFUSED":
            res["blocked_url"] = blocked_url
        rp = write_result(tid, result_path, res)
        if status == "REFUSED":
            out = {"task": tid, "mode": "web_act", "status": "REFUSED", "error": reason,
                   "reason": reason, "blocked_url": blocked_url, "steps": len(events), "result": rp}
        else:
            out = {"task": tid, "mode": "web_act", "status": status, "got": got, "expect": expect,
                   "reason": reason, "steps": len(events), "result": rp}
            if is_url:
                out.update({"page_loaded": meta.get("page_loaded"), "page_title": final_title,
                            "titles": res["titles"]})
        emit(out)
        try:
            browser.close()
        except Exception:
            pass
    if status == "PASS":
        return 0
    return 3 if status in ("UNVERIFIABLE", "REFUSED") else 2


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--doctor", action="store_true")
    g.add_argument("--read", action="store_true")
    g.add_argument("--pick", action="store_true")
    g.add_argument("--act", action="store_true")
    ap.add_argument("--spec", help="task json path")
    ap.add_argument("--result", help="detail result json path (default done/<id>.result.json)")
    args = ap.parse_args()

    tid = "web-task"
    try:
        if args.doctor:
            tid = "doctor"
            return run_doctor()
        if not args.spec:
            raise RuntimeError("--spec is required for --read/--pick/--act")
        spec_path = Path(args.spec).resolve()
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        tid = spec.get("id", "web-task")
        policy = precheck_spec(spec)  # fail closed BEFORE ensure_edge/any page request
        ensure_edge()
        if args.read:
            return run_read(spec, tid, args.result, policy)
        if args.pick:
            return run_pick(spec, tid, policy)
        if args.act:
            return run_act(spec, tid, args.result, policy)
    except PolicyRefused as e:
        log("[refused] %s" % e)
        emit({"task": tid, "mode": "error", "status": "REFUSED", "error": str(e)})
        return 3
    except Exception as e:
        log("[fatal] %r" % (e,))
        emit({"task": tid, "mode": "error", "status": "UNVERIFIABLE",
              "error": repr(e)})
        return 3
    return 3


if __name__ == "__main__":
    sys.exit(main())