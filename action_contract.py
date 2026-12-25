"""统一动作合同（web / desktop 共用，最小版）。

只定义动作名称与参数形状；执行适配器（cdp_agent / 桌面适配器）只能从这里
声明的动作里选，未注册动作在任务卡 precheck 阶段就被拒绝，不等到执行。
"""
from __future__ import annotations

ACTIONS = {
    "nav": {"required": ("url",), "optional": ()},
    "type": {"required": ("text",), "optional": ("sel", "ref", "submit")},
    "fill": {"required": ("value",), "optional": ("sel", "ref")},
    "select": {"required": ("value",), "optional": ("sel", "ref")},
    "check": {"required": (), "optional": ("sel", "ref", "value")},
    "submit": {"required": (), "optional": ("sel", "ref")},
    "click": {"required": (), "optional": ("sel", "ref")},
    "scroll": {"required": (), "optional": ("dy", "ref")},
    "read": {"required": (), "optional": ("sel", "ref")},
    "extract": {"required": (), "optional": ("sel", "ref")},
    "wait": {"required": (), "optional": ("ms",)},
}

ACTION_NAMES = tuple(ACTIONS)

DEFAULT_ACTION_SETS = {
    "web": ("nav", "type", "click", "read", "wait"),
    "desktop": ("click", "type", "fill", "extract", "read"),
}


class ActionContractError(ValueError):
    def __init__(self, msg, code="ACTION_DENIED"):
        self.code = code
        super().__init__(msg)


def validate_action(kind, params=None):
    """Raise ActionContractError if the action is unregistered or params malformed."""
    if not isinstance(kind, str) or kind not in ACTIONS:
        raise ActionContractError("action %r not registered in action_contract" % (kind,))
    spec = ACTIONS[kind]
    if params is None:
        return True
    if not isinstance(params, dict):
        raise ActionContractError("action %r params must be an object" % kind)
    allowed = set(spec["required"]) | set(spec["optional"])
    unknown = sorted(set(params) - allowed)
    if unknown:
        raise ActionContractError(
            "action %r has unknown params: %s" % (kind, ", ".join(unknown)))
    missing = [k for k in spec["required"] if k not in params]
    if missing:
        raise ActionContractError(
            "action %r missing required params: %s" % (kind, ", ".join(missing)))
    return True


def validate_action_set(action_set):
    """Return a list of validation errors; empty means valid."""
    if not isinstance(action_set, list):
        return ["action_set must be an array"]
    errors = []
    for kind in action_set:
        if not isinstance(kind, str) or kind not in ACTIONS:
            errors.append("action_set contains unregistered action: %r" % (kind,))
    return errors


def default_action_set(domain):
    return list(DEFAULT_ACTION_SETS.get(domain, ()))