"""失败原因码表（唯一来源）。

规则：
- 调度器/执行器/校验层只允许产出本表里的码，不允许自由文本当码；
- layer 标明责任层：card=规划/任务卡，guard=权限护栏，execute=执行，verify=校验，env=环境；
- retryable 只表示“机器可以原样重试”，不代表应该无限重试；
- 后续自我提炼/重试策略以本表为准，新增码必须同时更新这里和文档。
"""

FAILURE_CODES = {
    # code: (layer, retryable, 说明)
    "OK": ("none", False, "通过，无失败"),
    "CARD_INVALID": ("card", False, "任务卡不符合 schema v1（JSON 损坏、缺字段、类型错、未知字段）"),
    "CHECK_UNKNOWN": ("card", False, "check 不在已支持列表，无法验收"),

    "POLICY_ERROR": ("guard", False, "policy.json 读取/解析失败，按 fail-closed 拒绝"),
    "PATH_DENIED": ("guard", False, "路径不在 allow_read / allow_write 白名单"),
    "DOMAIN_DENIED": ("guard", False, "URL 域名不在 allow_domains 白名单"),
    "ACTION_DENIED": ("guard", False, "动作不在 policy.allow_actions 白名单"),

    "TARGET_NOT_FOUND": ("verify", False, "目标文件/目录不存在，本地真值为空"),
    "MCP_TOOL_MISSING": ("env", False, "MCP 工具表缺少所需工具（shell / Screenshot）"),
    "MCP_TIMEOUT": ("execute", True, "MCP 调用超时"),
    "MCP_BAD_RESPONSE": ("execute", True, "MCP 回复无法解析或不是预期格式"),
    "BACKREAD_MISMATCH": ("verify", False, "MCP 读回与本地独立复算不一致"),
    "EXPECT_MISMATCH": ("verify", False, "实测结果不符合任务卡里的 expect/判据"),
    "VERIFY_FAIL": ("verify", False, "通用校验失败（网页 oracle 等）"),

    "WRITE_VERIFY_MISMATCH": ("verify", False, "写入后本地读回 SHA-256 或 MCP 写入回复不符"),
    "IMAGE_MISSING": ("execute", True, "Screenshot 返回内容里没有 image"),
    "IMAGE_DECODE_FAILED": ("execute", True, "Screenshot base64 解码失败"),
    "IMAGE_INVALID": ("verify", False, "PNG 结构/体积/签名/IHDR 不合法"),
    "IMAGE_SIZE_MISMATCH": ("verify", False, "PNG 尺寸与 MCP 自报或 WMI 当前分辨率不一致"),

    "AGENT_TIMEOUT": ("execute", True, "cdp_agent 子进程超时"),
    "AGENT_START_FAILED": ("env", True, "cdp_agent 子进程无法启动"),
    "AGENT_BAD_OUTPUT": ("execute", True, "cdp_agent stdout 无法解析为 JSON"),
    "AGENT_REFUSED": ("guard", False, "cdp_agent 因策略/域名/动作白名单拒绝"),
    "AGENT_UNVERIFIABLE": ("verify", True, "cdp_agent 返回 UNVERIFIABLE（页面未加载等）"),
    "REFUSAL_UNVERIFIED": ("verify", False, "自报 REFUSED 但缺少越界 blocked_url 或执行动作证据，不能采信"),

    "VERIFY_UNVERIFIABLE": ("verify", False, "校验层无法判定（证据缺失/无法复算）"),
    "TITLE_EXTRACT_INCOMPLETE": ("verify", True, "结果槽位足够但非空标题不足，属采集/判定证据不完整，不应当业务 FAIL"),
    "EXTRACTOR_NO_SLOTS": ("verify", True, "页面已加载但结果槽位为 0（选择器失效/验证码/改版），不是业务结果不足"),
    "UNEXPECTED_ERROR": ("env", True, "未捕获异常或进程级异常退出"),

    # 探针卡（本地模型选择能力实测）
    "SELECTOR_ABSTAINED": ("verify", False, "应选择的探针卡中模型返回 pick=0（漏选）"),
    "SELECTOR_PICKED_DISTRACTOR": ("verify", False, "模型选中了无关/错误候选（误选）"),
    "SELECTOR_BAD_OUTPUT": ("execute", True, "选择器模型返回无法解析或调用失败"),
    "MODEL_WRONG": ("verify", False, "环境充足但模型判断错误（误选/漏选，归因于模型）"),
    "MODEL_UNGROUNDED": ("verify", False, "模型选了候选但 evidence 不是该候选原文子串，被程序强制 pick=0"),
    "ENV_INSUFFICIENT": ("env", True, "环境未提供足够候选/页面结果不足，不能归因于模型判断错误"),
    "PROBE_EXEC_FAILED": ("execute", False, "探针候选命令执行失败"),
    "UIA_EDITOR_NOT_FOUND": ("env", False, "UIA 树中找不到记事本编辑区"),
    "UIA_ACTION_FAILED": ("execute", True, "UIA 动作调用失败"),
    "UIA_READBACK_MISMATCH": ("verify", False, "UIA 回读文本与输入不一致"),
}


def describe(code):
    """返回 {code, layer, retryable, desc}；None 视为 OK。"""
    key = "OK" if not code else str(code)
    if key not in FAILURE_CODES:
        return {"code": key, "layer": "env", "retryable": False,
                "desc": "未登记的原因码（请补进 failure_codes.py）"}
    layer, retryable, desc = FAILURE_CODES[key]
    return {"code": key, "layer": layer, "retryable": retryable, "desc": desc}


def is_known(code):
    return (not code) or str(code) in FAILURE_CODES