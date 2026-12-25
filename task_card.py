"""任务卡合同（schema v1）——规划层唯一允许产出的数据形状。

设计原则：
1. 向后兼容：旧卡省略 check 时默认 line_count，省略 schema_version 时默认 1.0。
2. 只做结构与类型校验；未知 check 留给 run_task 记 CHECK_UNKNOWN（UNVERIFIABLE），
   不把“新检查类型”误判成坏卡。
3. 所有验收判据都来自卡内字段（expect/oracle/阈值），执行方不得自行解释或改写。
"""
import hashlib
import json

import action_contract

SCHEMA_VERSION = "1.0"
SUPPORTED_CHECKS = (
    "line_count", "char_count", "dir_count",
    "write_file", "screenshot",
    "web_read", "web_act",
)
WEB_CHECKS = ("web_read", "web_act")
ORACLES = ("exact", "titles", "structure", "pagination", "form")
DOMAINS = ("web", "desktop")

ALLOWED_FIELDS = {
    "schema_version", "id", "check", "file", "url", "expect", "content",
    "task", "goal", "input", "input_sel", "click_sel", "result_sel",
    "press_enter", "oracle", "out", "max_steps", "min_results",
    "min_title_len", "timeout_s", "drop_selectors", "drop_roles",
    "domain", "action_set",
}

# JSON Schema（供其他语言/其他模型做同样的校验；本模块的手写校验与它等价）
TASK_CARD_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "local-ai-scheduler/task-card-v1.json",
    "title": "调度器任务卡 v1",
    "type": "object",
    "additionalProperties": False,
    "required": ["id"],
    "properties": {
        "schema_version": {"type": "string", "const": SCHEMA_VERSION},
        "id": {"type": "string", "minLength": 1, "maxLength": 128},
        "check": {"type": "string", "minLength": 1,
                  "enum": list(SUPPORTED_CHECKS)},
        "file": {"type": "string", "minLength": 1},
        "url": {"type": "string", "minLength": 1},
        "expect": {"type": ["integer", "number", "string"]},
        "content": {"type": "string"},
        "task": {"type": "string"},
        "goal": {"type": "string"},
        "input": {"type": "string"},
        "input_sel": {"type": "string"},
        "click_sel": {"type": "string"},
        "result_sel": {"type": "string"},
        "press_enter": {"type": "boolean"},
        "oracle": {"type": "string", "enum": list(ORACLES)},
        "out": {"type": "string"},
        "max_steps": {"type": "integer", "minimum": 1},
        "min_results": {"type": "integer", "minimum": 0},
        "min_title_len": {"type": "integer", "minimum": 0},
        "timeout_s": {"type": "number", "exclusiveMinimum": 0},
        "drop_selectors": {"type": "array", "items": {"type": "string"}},
        "drop_roles": {"type": "array", "items": {"type": "string"}},
        "domain": {"type": "string", "enum": list(DOMAINS)},
        "action_set": {"type": "array", "items": {"type": "string",
                                                   "enum": list(action_contract.ACTION_NAMES)}},
    },
    "allOf": [
        {"anyOf": [{"required": ["file"]}, {"required": ["url"]}]},
        {
            "if": {"properties": {"check": {"enum": ["line_count", "char_count", "dir_count",
                                                       "write_file", "screenshot"]}},
                   "required": ["check"]},
            "then": {"required": ["file"]},
        },
        {
            "if": {"properties": {"check": {"const": "web_read"}}, "required": ["check"]},
            "then": {"anyOf": [{"required": ["url"]}, {"required": ["file"]}]},
        },
        {
            "if": {"properties": {"check": {"const": "web_act"}}, "required": ["check"]},
            "then": {"anyOf": [{"required": ["url"]}, {"required": ["file"]}]},
        },
    ],
}


class CardError(ValueError):
    """任务卡不符合 schema v1。errors 是逐条可读的原因。"""
    def __init__(self, errors, code="CARD_INVALID"):
        self.errors = list(errors)
        self.code = code
        super().__init__("；".join(self.errors))


def _nonempty_str(v):
    return isinstance(v, str) and bool(v.strip())


def validate_card(raw):
    """校验并返回规范化副本（补默认值）；失败抛 CardError。"""
    if not isinstance(raw, dict):
        raise CardError(["任务卡根必须是 JSON 对象"])
    errors = []

    unknown = sorted(set(raw) - ALLOWED_FIELDS)
    if unknown:
        errors.append("未知字段（可能是拼写错误）: %s" % ", ".join(unknown))

    ver = raw.get("schema_version", SCHEMA_VERSION)
    if ver != SCHEMA_VERSION:
        errors.append("不支持的 schema_version=%r（当前只支持 %s）" % (ver, SCHEMA_VERSION))

    tid = raw.get("id")
    if not _nonempty_str(tid):
        errors.append("id 必须是非空字符串")
    elif len(tid) > 128 or any(ord(c) < 32 for c in tid):
        errors.append("id 长度需 <=128 且不能含控制字符")

    check = raw.get("check", "line_count")
    if not _nonempty_str(check):
        errors.append("check 必须是非空字符串")
        check = "line_count"

    file_v = raw.get("file")
    url_v = raw.get("url")
    if file_v is not None and not _nonempty_str(file_v):
        errors.append("file 必须是非空字符串")
    if url_v is not None and not _nonempty_str(url_v):
        errors.append("url 必须是非空字符串")
    if not _nonempty_str(file_v) and not _nonempty_str(url_v):
        errors.append("必须提供 file 或 url 之一")
    if check not in WEB_CHECKS and not _nonempty_str(file_v):
        errors.append("check=%s 必须提供 file" % check)

    if "expect" in raw:
        exp = raw["expect"]
        if isinstance(exp, bool) or not isinstance(exp, (int, float, str)):
            errors.append("expect 只能是数字或字符串")

    if "content" in raw and not isinstance(raw["content"], str):
        errors.append("content 必须是字符串")

    for key in ("task", "goal", "input", "input_sel", "click_sel", "result_sel", "out"):
        if key in raw and not isinstance(raw[key], str):
            errors.append("%s 必须是字符串" % key)

    if "press_enter" in raw and not isinstance(raw["press_enter"], bool):
        errors.append("press_enter 必须是布尔值")

    if "oracle" in raw and raw["oracle"] not in ORACLES:
        errors.append("oracle 只能是 %s" % "/".join(ORACLES))

    inferred_domain = "web" if check in WEB_CHECKS else "desktop"
    if "domain" in raw:
        if raw["domain"] not in DOMAINS:
            errors.append("domain 只能是 %s" % "/".join(DOMAINS))
        elif raw["domain"] != inferred_domain:
            errors.append("domain=%s 与 check=%s 不匹配（应为 %s）"
                          % (raw["domain"], check, inferred_domain))
    if "action_set" in raw:
        errors.extend(action_contract.validate_action_set(raw["action_set"]))

    for key in ("max_steps",):
        if key in raw:
            v = raw[key]
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                errors.append("%s 必须是 >=1 的整数" % key)
    for key in ("min_results", "min_title_len"):
        if key in raw:
            v = raw[key]
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                errors.append("%s 必须是 >=0 的整数" % key)
    if "timeout_s" in raw:
        v = raw["timeout_s"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
            errors.append("timeout_s 必须是 >0 的数字")

    for key in ("drop_selectors", "drop_roles"):
        if key in raw:
            v = raw[key]
            if not isinstance(v, list) or any(not isinstance(x, str) for x in v):
                errors.append("%s 必须是字符串数组" % key)

    if errors:
        raise CardError(errors)

    card = dict(raw)
    card["schema_version"] = SCHEMA_VERSION
    card["check"] = check
    return card


def card_domain(card):
    """显式 domain 优先；否则按 check 推断（web_* -> web，其余 -> desktop）。"""
    if isinstance(card, dict) and card.get("domain") in DOMAINS:
        return card["domain"]
    check = (card or {}).get("check", "line_count") if isinstance(card, dict) else "line_count"
    return "web" if check in WEB_CHECKS else "desktop"


def card_action_set(card):
    """显式 action_set 优先；否则用该 domain 的最小默认动作集。"""
    raw = (card or {}).get("action_set") if isinstance(card, dict) else None
    if raw is not None:
        return list(raw)
    return action_contract.default_action_set(card_domain(card))


def card_sha256(card):
    """规范化 JSON 的 SHA-256，用于基线里定位“哪一版任务卡”。"""
    canon = json.dumps(card, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()