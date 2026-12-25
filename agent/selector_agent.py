"""Local selector model helper for probe cards.

The program enumerates candidates and numbers them; the local model only picks
one number (or 0 to abstain). It never writes commands, coordinates or verdicts.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request

OLLAMA = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
DEFAULT_MODEL = os.environ.get("PS_MODEL", "qwen2.5:14b-instruct")

SYSTEM_PROMPT = (
    "你是本地操作选择器。程序已经枚举好候选，你只从编号中选一个最合适的。"
    "如果候选里没有真正能推进目标的项，必须 pick=0，不能拿无关项凑数。"
    "只输出 JSON，格式：{\"pick\": 0, \"why\": \"简短理由\"}。不要输出额外文字。"
)

SYSTEM_PROMPT_EVIDENCE = (
    "你是本地操作选择器。程序已经枚举好候选，你只从编号中选一个最合适的。"
    "如果候选里没有真正能推进目标的项，必须 pick=0；近似但不等价也算不合适，不能拿无关项凑数。"
    "pick>0 时，evidence 必须是所选候选文本里逐字连续的一段原文（直接复制，不改写、不总结、不补字），"
    "空字符串或不匹配都会被程序判为未落地并强制 pick=0。"
    "只输出 JSON，格式：{\"pick\": 0, \"why\": \"简短理由\", \"evidence\": \"\"}。不要输出额外文字。"
)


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


def _http_json(url, timeout, payload):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    return json.loads(raw)


def ask_pick(task, candidates, model=None, num_predict=100, num_ctx=6144, timeout=75,
             require_evidence=False):
    """Ask the local model to choose one candidate number.

    candidates: list of dicts, each must expose a readable label via caller-built
    `display` string. With require_evidence=True, pick>0 must be accompanied by a
    verbatim substring evidence field; caller still validates it against the
    picked candidate text. Returns {pick, why, evidence, raw, took_s, model}.
    """
    model = model or DEFAULT_MODEL
    lines = []
    for i, c in enumerate(candidates, 1):
        lines.append("%d. %s" % (i, c.get("display") or c.get("label") or ""))
    cand_text = "\n".join(lines) if lines else "（空）"
    system = SYSTEM_PROMPT_EVIDENCE if require_evidence else SYSTEM_PROMPT
    ask = ("请选择下一步编号（没有合适就 pick=0）。" if not require_evidence else
           "请选择下一步编号（没有完全合适的就 pick=0）。pick>0 时给出所选候选原文里的连续 evidence；pick=0 时 evidence 留空。")
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": "任务：%s\n\n候选：\n%s\n\n%s" % (task, cand_text, ask)},
    ]
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "format": "json",
        "options": {"temperature": 0, "num_predict": num_predict, "num_ctx": num_ctx},
        "keep_alive": "10m",
    }
    last_err = None
    for attempt in range(2):
        t0 = time.time()
        try:
            resp = _http_json(f"{OLLAMA}/api/chat", timeout, payload)
            took = time.time() - t0
            content = (resp.get("message") or {}).get("content", "")
            parsed = extract_json(content)
            pick = parsed.get("pick")
            if not isinstance(pick, int) or isinstance(pick, bool) or pick < 0:
                raise ValueError("model pick is not a non-negative int: %r" % parsed)
            return {
                "pick": pick,
                "why": str(parsed.get("why", "")),
                "evidence": str(parsed.get("evidence", "") or ""),
                "raw": content,
                "took_s": round(took, 2),
                "model": model,
            }
        except Exception as e:
            last_err = e
            if attempt == 0:
                time.sleep(0.3)
    raise RuntimeError("selector model failed: %r" % (last_err,))