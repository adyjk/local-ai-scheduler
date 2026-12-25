"""本地 AI 常驻调度器（最小闭环骨架）。

目标：一个「常驻 + 多任务 + 有记忆」的本地调度器，让本地模型能主动、并发地干活。

核心三要素：
1. 常驻运行 —— asyncio 事件循环，run_forever 不退出，靠 Ctrl+C / 信号优雅停机。
2. 多任务   —— asyncio.PriorityQueue（数字越小优先级越高）+ 信号量限流。
                 GPU 推理本质串行，多任务 = 并发排队 + 优先级抢占，不是真并行。
3. 记忆 —— 长期记忆复用 video-finder 的 mem0/qdrant（见 Memory 类），
           任务历史落本脚本同级 scheduler_data/ 的 tasks 表（情景记忆）。

用法：
    python ai_scheduler.py --test     跑最小闭环测试（队列 + 并发 + 记忆）
    python ai_scheduler.py            常驻运行，等待任务提交

依赖：requests + mem0（video-finder 的 venv 里已装）。任务历史落在本脚本同级
      scheduler_data/ 目录；长期记忆落在 video-finder 的 data/memory/。
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import html as _html
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import uuid
from collections import deque
from dataclasses import dataclass, field

import requests

# 复用 video-finder 的 mem0 记忆（与视频采集助手共享同一套记忆库，不割裂）
sys.path.insert(0, r"D:\video-finder")
from videofinder import memory as vf_memory  # noqa: E402

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "scheduler_data")
DB_PATH = os.path.join(DATA_DIR, "scheduler.db")
RUN_LOCK = os.path.join(DATA_DIR, "running.lock")   # 运行标记：正常退出才删；残留=上次异常中断（断电/强杀）

OLLAMA_BASE = os.environ.get("OLLAMA_BASE", "http://127.0.0.1:11434").rstrip("/")
MODEL = os.environ.get("AI_SCHEDULER_MODEL", "qwen3:8b")   # 默认/判断用模型
# 语义意图识别专用模型：只做"一句话分类 + 抽几个参数"，输出一个小 JSON。
# 单独成常量，不再跟 smart 角色绑定——换它不影响对话模型。
INTENT_MODEL = os.environ.get("AI_SCHEDULER_INTENT_MODEL", "qwen3:8b")
MAX_CONCURRENT = int(os.environ.get("AI_SCHEDULER_CONCURRENCY", "2"))  # 同时跑几个 GPU 任务

# 混合路由（可选）：配了云端就「简单走本地、复杂/实时走云端」，没配就全程本地（行为不变）。
# 三个环境变量：
#   AI_SCHEDULER_CLOUD_BASE   OpenAI 兼容地址，如 https://api.deepseek.com/v1
#   AI_SCHEDULER_CLOUD_KEY    云端 API Key
#   AI_SCHEDULER_CLOUD_MODEL  云端模型名，如 deepseek-chat
CLOUD_CONF_PATH = os.path.join(DATA_DIR, "cloud.json")


def _load_cloud_config() -> tuple[str, str, str]:
    """读 scheduler_data/cloud.json（本地填 Key 用，免设环境变量）。"""
    try:
        with open(CLOUD_CONF_PATH, "r", encoding="utf-8") as f:
            d = json.load(f) or {}
    except Exception:
        return "", "", "deepseek-chat"
    return (str(d.get("base") or "").strip().rstrip("/"),
            str(d.get("key") or "").strip(),
            str(d.get("model") or "deepseek-chat").strip())


_C_BASE, _C_KEY, _C_MODEL = _load_cloud_config()
CLOUD_BASE = (os.environ.get("AI_SCHEDULER_CLOUD_BASE") or _C_BASE).rstrip("/")
CLOUD_KEY = os.environ.get("AI_SCHEDULER_CLOUD_KEY") or _C_KEY
CLOUD_MODEL = os.environ.get("AI_SCHEDULER_CLOUD_MODEL") or _C_MODEL

# ---------------------------------------------------------------------------
# 模型操作模式：web 页「本地模型操作」按钮控制。
#   "cloud"（默认，不点亮）= 允许云端模型接管/参与；
#   "local"（点亮）= 纯本地，任何入口都不调用云端模型。
# 状态落盘 scheduler_data/model_mode.json，供网页、调度器、后续实体租约共用。
# ---------------------------------------------------------------------------
MODEL_MODE_PATH = os.path.join(DATA_DIR, "model_mode.json")


def _load_model_mode() -> str:
    env_m = (os.environ.get("AI_SCHEDULER_MODEL_MODE") or "").strip().lower()
    if env_m in ("local", "cloud"):
        return env_m
    try:
        with open(MODEL_MODE_PATH, "r", encoding="utf-8") as f:
            d = json.load(f) or {}
        m = str(d.get("mode") or "").strip().lower()
        if m in ("local", "cloud"):
            return m
    except Exception:
        pass
    return "cloud"


_MODEL_MODE = {"mode": _load_model_mode()}


def _model_mode() -> str:
    return _MODEL_MODE.get("mode", "cloud")


def _local_only() -> bool:
    return _model_mode() == "local"


def _set_model_mode(mode: str) -> str:
    m = (mode or "").strip().lower()
    if m not in ("local", "cloud"):
        raise ValueError("mode 只能是 local 或 cloud")
    _MODEL_MODE["mode"] = m
    try:
        tmp = MODEL_MODE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"mode": m, "updated": time.time()}, f, ensure_ascii=False)
        os.replace(tmp, MODEL_MODE_PATH)
    except Exception:
        pass
    return m


# 模型实体桥（PaperSpace 本机回环 8077）：8081 的开关同时决定第 2 实体 owner（本地青蓝/云端紫）
ENTITY_BRIDGE_URL = os.environ.get("PAPERSPACE_ENTITY_URL", "http://127.0.0.1:8077").rstrip("/")
_ENTITY_SIGNALS = ("实体", "第二实体", "模型实体", "小实体", "卡片", "指向", "瞄", "按住", "松开")


def _entity_request(path: str, payload: dict | None = None, timeout: float = 0.8):
    """访问 PaperSpace 实体桥；没开 PaperSpace 或超时返回 None。"""
    try:
        if payload is None:
            r = requests.get(ENTITY_BRIDGE_URL + path, timeout=timeout)
        else:
            r = requests.post(ENTITY_BRIDGE_URL + path, json=payload, timeout=timeout)
        if not r.ok:
            return None
        return r.json()
    except Exception:
        return None


def _entity_state() -> dict | None:
    st = _entity_request("/entity/state")
    return st if isinstance(st, dict) and st.get("ok") else None


def _entity_state_text() -> str:
    st = _entity_state()
    if not st:
        return "PaperSpace 实体桥没响应（127.0.0.1:8077）。先确认 PaperSpace.exe 已启动。"
    cards = st.get("cards") or []
    lines = [f"owner={st.get('owner')} phase={st.get('phase')} focused_card={st.get('focused_card')} "
             f"focused_title={st.get('focused_title') or '（无）'} pos={st.get('pos')}"]
    for c in cards[:20]:
        lines.append(f"  #{c.get('index')} {c.get('title')}")
    return "模型实体状态：\n" + "\n".join(lines)


def _entity_resolve_card(st: dict, card=None, title: str = ""):
    cards = st.get("cards") or []
    t = (title or "").strip().lower()
    if t:
        hits = [c for c in cards if t in str(c.get("title") or "").lower()]
        if hits:
            return int(hits[0].get("index")), None
        return None, f"没找到标题包含「{title}」的卡片。当前卡片：" + "；".join(
            f"#{c.get('index')} {c.get('title')}" for c in cards[:12])
    if card is None:
        return None, "没指定卡片（card 或 title 二选一）。"
    try:
        idx = int(card)
    except Exception:
        return None, "card 必须是整数（0-based 卡片序号）。"
    if not any(int(c.get("index", -1)) == idx for c in cards):
        return None, f"没有卡片 #{idx}（当前 {len(cards)} 张：0..{max(0, len(cards) - 1)}）。"
    return idx, None


def _entity_card_title(st: dict, idx: int) -> str:
    for c in st.get("cards") or []:
        if int(c.get("index", -1)) == idx:
            return str(c.get("title") or "")
    return ""


def _tool_entity_move(card=None, title: str = "", duration: float = 0.6) -> str:
    st = _entity_state()
    if not st:
        return "PaperSpace 实体桥没响应（127.0.0.1:8077），模型实体动不了；先打开 PaperSpace.exe。"
    idx, err = _entity_resolve_card(st, card, title)
    if err:
        return err
    try:
        dur = max(0.1, min(float(duration or 0.6), 10.0))
    except Exception:
        dur = 0.6
    r1 = _entity_request("/entity/move", {"card": idx, "duration": dur})
    r2 = _entity_request("/entity/aim", {"card": idx})
    if not r1 or not r1.get("ok") or not r2 or not r2.get("ok"):
        return f"模型实体移动指令没发出去（目标卡片 #{idx}）。"
    return f"模型实体已飞向卡片 #{idx}「{_entity_card_title(st, idx)}」，并指向它。"


def _tool_entity_aim(card=None, title: str = "") -> str:
    st = _entity_state()
    if not st:
        return "PaperSpace 实体桥没响应（127.0.0.1:8077），模型实体动不了；先打开 PaperSpace.exe。"
    if card is not None and str(card).strip() in ("-1", ""):
        r = _entity_request("/entity/aim", {"card": -1})
        return "已清除模型实体的指向。" if r and r.get("ok") else "清除指向失败（实体桥没响应）。"
    idx, err = _entity_resolve_card(st, card, title)
    if err:
        return err
    r = _entity_request("/entity/aim", {"card": idx})
    if not r or not r.get("ok"):
        return f"模型实体指向指令没发出去（目标卡片 #{idx}）。"
    return f"模型实体已指向卡片 #{idx}「{_entity_card_title(st, idx)}」。"


def _tool_entity_stop() -> str:
    r = _entity_request("/entity/stop")
    return "已让模型实体停下。" if r and r.get("ok") else "实体桥没响应（127.0.0.1:8077）。"


def _tool_entity_press(card=None, title: str = "", u: float = 0.0, v: float = 0.0) -> str:
    """模型实体按下（与用户同一条 Pick/Claim 逻辑）：按住后平移实体即拖动卡片。"""
    st = _entity_state()
    if not st:
        return "PaperSpace 实体桥没响应（127.0.0.1:8077），模型实体无法按下；先打开 PaperSpace.exe。"
    payload: dict = {}
    idx = None
    if card is not None or str(title or "").strip():
        idx, err = _entity_resolve_card(st, card, title)
        if err:
            return err
        payload = {"card": idx, "u": float(u or 0.0), "v": float(v or 0.0)}
    r = _entity_request("/entity/press", payload)
    if not r or not r.get("ok"):
        return "模型实体按下指令没发出去。"
    time.sleep(0.25)
    st2 = _entity_state() or {}
    phase = st2.get("phase")
    focus = st2.get("focused_card")
    if phase == "blocked":
        return (f"模型实体想按住卡片 #{focus}，但用户正拿着这张卡，已被拒绝（不抢用户的卡与鼠标）。"
                "等用户松手后再试。")
    return (f"模型实体已按住卡片 #{focus if focus is not None else idx}（phase={phase}）。"
            "接着用 entity_move 传 x/y/z 平移实体即可拖动卡片，拖完用 entity_release 松开。")


def _tool_entity_release() -> str:
    r = _entity_request("/entity/release")
    if not r or not r.get("ok"):
        return "实体桥没响应（127.0.0.1:8077）。"
    time.sleep(0.2)
    st = _entity_state() or {}
    return f"模型实体已松开（phase={st.get('phase')}，focused_card={st.get('focused_card')}）。"


_ENTITY_NOTIFY = {"mode": "", "t": 0.0}


def _notify_entity_owner(mode: str, force: bool = False) -> bool:
    """把 local/cloud 同步给 PaperSpace 的模型实体；没开 PaperSpace 就静默失败稍后重试。"""
    now = time.time()
    if not force and _ENTITY_NOTIFY["mode"] == mode and now - _ENTITY_NOTIFY["t"] < 5.0:
        return True
    _ENTITY_NOTIFY["t"] = now
    try:
        requests.post(ENTITY_BRIDGE_URL + "/entity/owner", json={"owner": mode}, timeout=0.4)
        _ENTITY_NOTIFY["mode"] = mode
        return True
    except Exception:
        return False

# ---------------------------------------------------------------------------
# 对外暴露本地模型（OpenAI 兼容接口）的鉴权 Key。
# 优先读环境变量 AI_SCHEDULER_API_KEY，其次读 scheduler_data/api_key.txt。
# 两者都没有时，/v1/* 接口一律 503（默认关闭，避免本地模型裸奔被白嫖显卡）。
# ---------------------------------------------------------------------------
API_KEY_PATH = os.path.join(DATA_DIR, "api_key.txt")


def _api_key() -> str:
    k = (os.environ.get("AI_SCHEDULER_API_KEY") or "").strip()
    if k:
        return k
    try:
        with open(API_KEY_PATH, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return ""


def _auth_ok(headers: dict) -> bool:
    key = _api_key()
    if not key:
        return False
    return (headers.get("authorization") or "").strip() == f"Bearer {key}"

# ---------------------------------------------------------------------------
# 模型分工表：不同「角色」派给不同本地模型，让调度器按任务类型自动选模型。
# 角色/模型/提示词都可在网页上增删改，持久化到 scheduler_data/roles.json，
# 全程不用碰代码。ROLE_MODELS 是运行时可变 dict（从 roles.json 加载）。
# ---------------------------------------------------------------------------
ROLE_DEFAULTS = {
    "fast":   {"model": "qwen2.5:3b",         "hint": "快速摘要/分类/短问答"},
    "smart":  {"model": "qwen3:8b",           "hint": "通用推理问答"},
    "pro":    {"model": "qwen3:14b-q4_K_M",   "hint": "复杂难题/长文本"},
    "code":   {"model": "qwen2.5-coder:14b",  "hint": "写代码/改代码/调试"},
    "vision": {"model": "qwen2.5vl:3b",       "hint": "看图/图片理解"},
}
ROLE_CONFIG_PATH = os.path.join(DATA_DIR, "roles.json")

ROLE_MODELS: dict[str, str] = {}   # role -> model，运行时可变
ROLE_HINTS: dict[str, str] = {}    # role -> hint，运行时可变


def _apply_roles(roles: dict) -> None:
    """把角色配置刷进全局 ROLE_MODELS / ROLE_HINTS（过滤掉非法项）。"""
    ROLE_MODELS.clear()
    ROLE_HINTS.clear()
    for role, conf in (roles or {}).items():
        if not isinstance(conf, dict):
            continue
        model = (conf.get("model") or "").strip()
        hint = (conf.get("hint") or "").strip()
        if role and model:
            ROLE_MODELS[role] = model
            ROLE_HINTS[role] = hint or role


def load_roles() -> dict:
    """从 roles.json 读角色配置；没有或损坏则用默认值。返回完整配置 dict。"""
    if os.path.exists(ROLE_CONFIG_PATH):
        try:
            with open(ROLE_CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data:
                _apply_roles(data)
                return data
        except Exception:
            pass
    _apply_roles(ROLE_DEFAULTS)
    return json.loads(json.dumps(ROLE_DEFAULTS))


def save_roles(roles: dict) -> None:
    """写回 roles.json 并立即生效（网页改完点保存即用）。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    clean = {}
    for role, conf in (roles or {}).items():
        if not isinstance(conf, dict):
            continue
        model = (conf.get("model") or "").strip()
        hint = (conf.get("hint") or "").strip()
        if role and model:
            clean[role] = {"model": model, "hint": hint}
    with open(ROLE_CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False, indent=2)
    _apply_roles(clean)


# 启动即加载一次（网页未改前，等价于原来的硬编码默认值）
load_roles()


def role_hint_text() -> str:
    """动态生成给调度员看的「角色=模型(含义)」清单。"""
    return "；".join(f"{r}={m}({ROLE_HINTS.get(r, '')})" for r, m in ROLE_MODELS.items())


def current_roles() -> dict:
    """返回当前生效的角色配置（role -> {model, hint}），供网页读取/回显。"""
    return {r: {"model": m, "hint": ROLE_HINTS.get(r, "")} for r, m in ROLE_MODELS.items()}


# kind -> 默认角色（任务没显式给 role 时按类型自动分流）
KIND_ROLE = {
    "generate": "smart",
    "chat":     "smart",
    "code":     "code",
    "vision":   "vision",
    "summary":  "fast",
    "classify": "fast",
}


def pick_model(payload: dict) -> str:
    """按 payload 选模型：显式 model > role 路由 > kind 默认角色 > 全局默认。"""
    if payload.get("model"):
        return payload["model"]
    role = payload.get("role") or KIND_ROLE.get(payload.get("kind", ""))
    if role and role in ROLE_MODELS:
        return ROLE_MODELS[role]
    return MODEL


# ---------------------------------------------------------------------------
# 存储层：SQLite 一张 tasks（情景记忆=任务历史）。长期记忆走 video-finder 的 mem0。
# ---------------------------------------------------------------------------

def _connect() -> sqlite3.Connection:
    """每次操作开独立连接，用完即关，避免跨线程共享连接的问题。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=20000")
    return conn


def init_db() -> None:
    conn = _connect()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            id         TEXT PRIMARY KEY,
            name       TEXT NOT NULL DEFAULT '',
            priority   INTEGER NOT NULL DEFAULT 0,
            payload    TEXT NOT NULL DEFAULT '{}',
            status     TEXT NOT NULL DEFAULT 'pending',
            result     TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL DEFAULT 0,
            started_at REAL NOT NULL DEFAULT 0,
            done_at    REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS sessions (
            sid        TEXT PRIMARY KEY,
            data       TEXT NOT NULL DEFAULT '{}',
            updated_at REAL NOT NULL DEFAULT 0
        );
        """
    )
    conn.commit()
    conn.close()


def _save_session(sid: str, sess: dict) -> None:
    """会话落库：原来只存在内存，一重启就没了、也翻不到；落库后重启仍在。"""
    try:
        payload = json.dumps(sess, ensure_ascii=False, default=str)
        conn = _connect()
        conn.execute(
            "INSERT INTO sessions(sid,data,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(sid) DO UPDATE SET data=?, updated_at=?",
            (sid, payload, time.time(), payload, time.time()),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def _load_sessions() -> None:
    """启动时把库里的会话读回内存，保证「翻对话」跨重启依然有效。"""
    try:
        conn = _connect()
        rows = conn.execute(
            "SELECT sid, data FROM sessions ORDER BY updated_at DESC LIMIT 50"
        ).fetchall()
        conn.close()
        for r in rows:
            try:
                data = json.loads(r["data"])
                if isinstance(data, dict) and isinstance(data.get("history"), list):
                    SESSIONS[r["sid"]] = data
            except Exception:
                pass
    except Exception:
        pass


def _check_last_shutdown() -> int:
    """启动自检：若上次的运行标记还在，说明上次是异常退出（断电/强杀）。
    把卡住的 running 任务标为 failed，并返回被打断的数量；随后写入本次运行标记。"""
    interrupted = 0
    if os.path.exists(RUN_LOCK):
        try:
            conn = _connect()
            cur = conn.execute(
                "UPDATE tasks SET status='failed', done_at=? WHERE status='running'",
                (time.time(),),
            )
            interrupted = cur.rowcount or 0
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[scheduler] 启动自检清理残留任务失败（忽略）：{e}")
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(RUN_LOCK, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "started": time.time()}, f, ensure_ascii=False)
    except Exception:
        pass
    return interrupted


def _clear_run_lock() -> None:
    """正常退出时删掉运行标记，下次启动才不会误判成异常断电。"""
    try:
        if os.path.exists(RUN_LOCK):
            os.remove(RUN_LOCK)
    except Exception:
        pass


def _save_task(task: "Task") -> None:
    conn = _connect()
    conn.execute(
        "INSERT INTO tasks(id,name,priority,payload,status,result,created_at,started_at,done_at) "
        "VALUES(?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET status=?, result=?, started_at=?, done_at=?",
        (
            task.id, task.name, task.priority, json.dumps(task.payload, ensure_ascii=False),
            task.status, task.result, task.created_at, task.started_at, task.done_at,
            task.status, task.result, task.started_at, task.done_at,
        ),
    )
    conn.commit()
    conn.close()


def _recent_tasks(limit: int = 20) -> list[dict]:
    conn = _connect()
    rows = conn.execute(
        "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 记忆层：短期（内存 dict）+ 长期（video-finder 的 mem0）+ 情景（tasks 表）
# ---------------------------------------------------------------------------

class Memory:
    """长期记忆复用 video-finder 的 mem0/qdrant，与视频采集助手共享同一套记忆库。

    - 短期记忆：self.short，进程内存里的工作上下文（重启即失）。
    - 长期记忆：vf_memory（mem0 + qdrant），与 video-finder 互通，重启仍在。
    - 情景记忆：tasks 表，记录「干过什么、结果如何」，即任务历史。
    """

    # 与 video-finder 用同一个 user_id，才能真正共享记忆；否则各自隔离
    USER_ID = "ai"

    def __init__(self) -> None:
        self.short: dict[str, str] = {}

    def remember(self, text: str) -> None:
        """记一笔长期记忆，委托给 video-finder 的 mem0（失败静默降级）。"""
        vf_memory.remember(text, user_id=self.USER_ID)

    def recall(self, query: str, top_k: int = 3) -> list[str]:
        """语义召回相关记忆，委托给 video-finder 的 mem0。"""
        return vf_memory.recall(query, user_id=self.USER_ID, top_k=top_k)


# ---------------------------------------------------------------------------
# Ollama 执行器：异步调用（think=False，qwen3 系列不吐内省噪声）
# ---------------------------------------------------------------------------

def _cloud_ready() -> bool:
    """云端模型是否配置可用：地址 + Key 都配了才算数。"""
    return bool(CLOUD_BASE and CLOUD_KEY)


def _cloud_allowed() -> bool:
    """当前模式是否允许调用云端：配好了云端，且网页开关没有点亮「纯本地」。"""
    return _cloud_ready() and not _local_only()


def _is_cloud_name(model: str) -> bool:
    """模型名本身是不是云端模型（约定以 cloud: 开头，或正好等于配置的云端模型名）。"""
    m = (model or "").strip()
    return _cloud_ready() and bool(m) and (m.startswith("cloud:") or m == CLOUD_MODEL)


def _is_cloud_model(model: str) -> bool:
    """判断模型名是不是云端模型；纯本地模式下强制返回 False。"""
    return _cloud_allowed() and _is_cloud_name(model)


def _local_model_name() -> str:
    """本地兜底模型名（默认模型若本身就是云端名，就退回 qwen3:8b）。"""
    return "qwen3:8b" if _is_cloud_name(MODEL) else MODEL


def _cloud_generate(prompt: str, model: str, as_json: bool = False) -> str:
    """调用云端大模型（OpenAI 兼容 /chat/completions）。

    只在配了 CLOUD_BASE + CLOUD_KEY 且未开纯本地时启用；出错自动回落本地。
    """
    if _local_only():
        return _local_generate(prompt, _local_model_name(), as_json=as_json)
    name = (model or "").strip()
    if name.startswith("cloud:"):
        name = name[len("cloud:"):].strip() or CLOUD_MODEL
    body = {
        "model": name or CLOUD_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "temperature": 0.6,
    }
    if as_json:
        body["response_format"] = {"type": "json_object"}
    t0 = time.time()
    try:
        r = requests.post(
            CLOUD_BASE + "/chat/completions",
            headers={"Authorization": "Bearer " + CLOUD_KEY, "Content-Type": "application/json"},
            json=body, timeout=180,
        )
        r.raise_for_status()
        d = r.json()
        txt = (((d.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        if not txt:
            raise RuntimeError("云端返回空内容")
        usage = d.get("usage") or {}
        _record_speed(model, {
            "eval_count": usage.get("completion_tokens", 0),
            "eval_duration": int((time.time() - t0) * 1e9),
            "total_duration": int((time.time() - t0) * 1e9),
        })
        return txt
    except Exception as e:
        code, short = _classify_ollama_error(e)
        _log_error(code, model, f"云端模型失败，回落本地（{short}：{e}）", "dispatcher", "cloud")
        return _local_generate(prompt, _local_model_name(), as_json=as_json)


# ---------------------------------------------------------------------------
# 云端「带工具」能力：让云端大脑能实地查本机（只读），而不是反问用户
# 工具只读、限路径、限大小，不执行任意命令。
# ---------------------------------------------------------------------------
_TOOLS_SPEC = [
    {"type": "function", "function": {
        "name": "sys_info",
        "description": "查本机硬件与运行状态：CPU/内存/显卡显存/温度、当前最占内存的进程。",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "list_dir",
        "description": "列出某个目录下的文件和子目录（只读）。用于找 Minecraft、mods 等目录。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "要列出的目录绝对路径"},
        }, "required": ["path"]},
    }},
    {"type": "function", "function": {
        "name": "read_text",
        "description": "读取一个文本文件内容（只读，最多 64KB）。用于看日志、配置、版本文件。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "文本文件绝对路径"},
        }, "required": ["path"]},
    }},
    {"type": "function", "function": {
        "name": "entity_state",
        "description": "查看 PaperSpace 3D 场景里模型实体（第二实体）的当前状态：owner、移动阶段、位置、指向的卡片，以及场景卡片列表（index 从 0 开始，含标题）。",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "entity_move",
        "description": "让模型实体移动到场景里的某张卡片前方并指向它（不碰用户视角/鼠标）；握住卡片（entity_press）后平移实体就会沿同一套拖动逻辑把卡片拖走。card 用 entity_state 返回的 0-based 卡片 index；或 title 用卡片标题关键词（如「夸克」「AI 调度」）。",
        "parameters": {"type": "object", "properties": {
            "card": {"type": "integer", "description": "0-based 卡片 index；用户说「第 N 张」时通常填 N-1（可先用 entity_state 核对）"},
            "title": {"type": "string", "description": "卡片标题关键词，与 card 二选一"},
            "duration": {"type": "number", "description": "飞过去的时长（秒），默认 0.6"},
        }},
    }},
    {"type": "function", "function": {
        "name": "entity_aim",
        "description": "让模型实体只改变指向（不动位置）；card=-1 清除指向。card 是 0-based index，或 title 标题关键词。",
        "parameters": {"type": "object", "properties": {
            "card": {"type": "integer", "description": "0-based 卡片 index；-1 表示清除指向"},
            "title": {"type": "string", "description": "卡片标题关键词，与 card 二选一"},
        }},
    }},
    {"type": "function", "function": {
        "name": "entity_press",
        "description": "模型实体在指向的卡片上按下左键（与用户同一条拾取/悬停/按住状态机）。按住后调用 entity_move（x/y/z 平移实体）即可拖动卡片；如果用户正拿着这张卡，会被拒绝并返回 blocked。不传 card/title 时按住当前指向的卡片。",
        "parameters": {"type": "object", "properties": {
            "card": {"type": "integer", "description": "0-based 卡片 index（可选，不传则按当前指向）"},
            "title": {"type": "string", "description": "卡片标题关键词，与 card 二选一"},
            "u": {"type": "number", "description": "卡片内命中点横向位置 -1..1，默认 0"},
            "v": {"type": "number", "description": "卡片内命中点纵向位置 -1..1，默认 0"},
        }},
    }},
    {"type": "function", "function": {
        "name": "entity_release",
        "description": "模型实体松开左键。拖动过就放下卡片（与用户松手同一套落位逻辑），没移动就视作一次单击。",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "entity_stop",
        "description": "停止模型实体当前的移动。",
        "parameters": {"type": "object", "properties": {}},
    }},
]

# 本地文件索引工具：默认只给本地链路；设 AI_SCHEDULER_INDEX_TOOLS=cloud 才下发给云端，
# 避免云端模型看到本机文件路径与正文。
_INDEX_TOOLS_SPEC = [
    {"type": "function", "function": {
        "name": "search_files",
        "description": "在本机文件索引里语义检索文件（按内容/文件名找「我记得有个但想不起名字」的文件）。只返回路径、行号、相关度，不含正文；需要正文再用 read_file。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "检索关键词或语义描述"},
            "topk": {"type": "integer", "description": "最多返回几条，默认 5"},
        }, "required": ["query"]},
    }},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "读取索引中某个文件命中位置附近的正文上下文（只读）。path 必须是 search_files 返回的绝对路径，line 为命中行号，span 为前后行数。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "文件绝对路径"},
            "line": {"type": "integer", "description": "命中行号，默认 1"},
            "span": {"type": "integer", "description": "前后行数，默认 10"},
        }, "required": ["path"]},
    }},
]


def _index_tools_mode() -> str:
    """索引工具下发模式：local（默认，仅本地链路）或 cloud（一并下发给云端）。"""
    mode = (os.environ.get("AI_SCHEDULER_INDEX_TOOLS") or "local").strip().lower()
    return "cloud" if mode == "cloud" else "local"


def _cloud_tools() -> list:
    """云端模型可用的工具清单；默认不含 search_files/read_file。"""
    tools = list(_TOOLS_SPEC)
    if _index_tools_mode() == "cloud":
        tools += _INDEX_TOOLS_SPEC
    return tools

_ALLOW_ROOTS = [os.path.expanduser("~"), "D:\\", "E:\\", "C:\\Users"]


def _path_allowed(p: str) -> bool:
    """只允许读用户目录 / D盘 / E盘，拒绝系统目录，降低误读风险。"""
    try:
        ap = os.path.abspath(str(p or ""))
    except Exception:
        return False
    low = ap.lower()
    if low.startswith(("c:\\windows", "c:\\program files")):
        return False
    return any(low.startswith(r.lower()) for r in _ALLOW_ROOTS)


def _tool_sys_info() -> str:
    parts = []
    try:
        parts.append(_hw_status_text())
    except Exception:
        pass
    try:
        import psutil
        vm = psutil.virtual_memory()
        parts.append(f"内存：总 {vm.total/1024**3:.1f}G，已用 {vm.percent:.0f}%")
        rows = []
        for p in psutil.process_iter(["name", "memory_info"]):
            mi = p.info.get("memory_info")
            if mi:
                rows.append((p.info.get("name") or "?", mi.rss))
        rows.sort(key=lambda x: x[1], reverse=True)
        top = "、".join(f"{n}({r/1024**3:.1f}G)" for n, r in rows[:8])
        if top:
            parts.append("最占内存进程：" + top)
    except Exception:
        pass
    return "\n".join(parts) or "（拿不到硬件信息）"


def _tool_list_dir(path: str) -> str:
    if not _path_allowed(path):
        return f"不允许访问该路径：{path}"
    try:
        items = []
        with os.scandir(path) as it:
            for e in it:
                items.append(e.name + ("/" if e.is_dir() else ""))
        items.sort()
        head = f"{path} 下共 {len(items)} 项"
        if len(items) > 200:
            head += "（只列前 200）"
        return head + "：\n" + "\n".join(items[:200])
    except Exception as e:
        return f"列目录失败：{e}"


def _tool_read_text(path: str) -> str:
    if not _path_allowed(path):
        return f"不允许访问该路径：{path}"
    try:
        if os.path.getsize(path) > 256 * 1024:
            return "文件太大（>256KB），不读。"
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(65536)
    except Exception as e:
        return f"读文件失败：{e}"


# 本地文件索引的只读 HTTP 服务地址（D:\\索引 的 serve-http，默认 127.0.0.1:8766）
_INDEX_HTTP = os.environ.get("AI_SCHEDULER_INDEX_HTTP", "http://127.0.0.1:8766").rstrip("/")


def _tool_search_files(query: str, topk: int = 5) -> str:
    q = (query or "").strip()
    if not q:
        return "（没给检索关键词）"
    try:
        topk = max(1, min(int(topk or 5), 50))
    except (TypeError, ValueError):
        topk = 5
    try:
        r = requests.post(_INDEX_HTTP + "/search",
                          json={"query": q, "topk": topk, "compact": True},
                          timeout=120)
        d = r.json()
    except Exception as e:
        return f"检索失败：{e}"
    if d.get("error"):
        return f"检索失败：{d.get('error')}"
    hits = (d.get("results") or [])[:topk]
    if not hits:
        return "没有找到匹配的文件（可换更具体的关键词/文件名）。"
    lines = [f"- {h.get('path')}  (line={h.get('line')}, score={h.get('score')})"
             for h in hits]
    return (f"共 {len(hits)} 条命中：\n" + "\n".join(lines))[:4000]


def _tool_read_file(path: str, line: int = 1, span: int = 10) -> str:
    p = (path or "").strip()
    if not p:
        return "（没给文件路径）"
    try:
        line = max(1, int(line or 1))
    except (TypeError, ValueError):
        line = 1
    try:
        span = max(0, min(int(span or 10), 40))
    except (TypeError, ValueError):
        span = 10
    try:
        r = requests.post(_INDEX_HTTP + "/read",
                          json={"path": p, "line": line, "span": span},
                          timeout=120)
        d = r.json()
    except Exception as e:
        return f"读取失败：{e}"
    if not d.get("ok"):
        return f"读取失败：{d.get('error') or '未在索引中登记或读取失败'}"
    return (d.get("text") or "")[:4000]


def _run_tool(name: str, args: dict) -> str:
    try:
        if name == "sys_info":
            return _tool_sys_info()
        if name == "list_dir":
            return _tool_list_dir(args.get("path", ""))
        if name == "read_text":
            return _tool_read_text(args.get("path", ""))
        if name == "search_files":
            return _tool_search_files(args.get("query", ""), args.get("topk", 5))
        if name == "read_file":
            return _tool_read_file(args.get("path", ""), args.get("line", 1), args.get("span", 10))
        if name == "entity_state":
            return _entity_state_text()
        if name == "entity_move":
            return _tool_entity_move(args.get("card"), args.get("title", ""), args.get("duration", 0.6))
        if name == "entity_aim":
            return _tool_entity_aim(args.get("card"), args.get("title", ""))
        if name == "entity_stop":
            return _tool_entity_stop()
        if name == "entity_press":
            return _tool_entity_press(args.get("card"), args.get("title", ""), args.get("u", 0.0), args.get("v", 0.0))
        if name == "entity_release":
            return _tool_entity_release()
    except Exception as e:
        return f"工具 {name} 出错：{e}"
    return f"未知工具：{name}"


def _cloud_chat_with_tools(messages: list, tools: list | None = None) -> dict:
    """带 tools 的云端调用（OpenAI 兼容 function calling）。"""
    body = {"model": CLOUD_MODEL, "messages": messages, "stream": False, "temperature": 0.4}
    if tools:
        body["tools"] = tools
    r = requests.post(
        CLOUD_BASE + "/chat/completions",
        headers={"Authorization": "Bearer " + CLOUD_KEY, "Content-Type": "application/json"},
        json=body, timeout=180,
    )
    r.raise_for_status()
    d = r.json()
    return ((d.get("choices") or [{}])[0].get("message") or {})


def _has_tool_markup(text: str) -> bool:
    """检测模型是否把工具调用写成了文本标记（DeepSeek 的 DSML 等），而不是标准 function calling。"""
    t = text or ""
    return ("DSML" in t) or ("｜" in t) or ("invoke name=" in t) or ("<|" in t)


def _cloud_agent(prompt: str, hist_text: str, mems: list[str] | None = None,
                 max_rounds: int = 6) -> str:
    """云端大脑带只读工具实地查本机：先查清楚，再给结论，不反问用户自己能查的事。"""
    if not _cloud_allowed():
        return ""
    sys = (
        "你是用户本机的 AI 助手，运行在 Windows 电脑上。你可以调用工具："
        "sys_info 查硬件、list_dir 列目录、read_text 读文本文件；"
        "entity_state/entity_move/entity_aim/entity_stop 驱动 PaperSpace 3D 场景里的模型实体（第二实体）。"
        "模型实体是独立于用户的第二实体，移动它不会动用户的鼠标或视角。"
        "凡是你能用工具查到/做到的（装了什么、目录里有什么、配置/日志写了什么、让实体飞到哪张卡片），"
        "都必须自己调用工具完成，绝对不要反问用户。先查清楚再基于真实结果下结论；查不到就直说，不要编。"
        "调用工具必须使用标准 function calling；严禁把工具调用写成文本（不要输出 DSML、invoke 等任何标记符号）。"
    )
    if hist_text:
        sys += "\n\n对话上下文：\n" + hist_text
    if mems:
        sys += "\n\n你记得的相关记忆：\n" + "\n".join(f"- {m}" for m in mems)
    messages = [{"role": "system", "content": sys},
                {"role": "user", "content": prompt}]
    for _ in range(max_rounds):
        msg = _cloud_chat_with_tools(messages, _cloud_tools())
        content = (msg.get("content") or "").strip()
        tcs = msg.get("tool_calls") or []
        if tcs:
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": tcs})
            for tc in tcs:
                fn = (tc.get("function") or {})
                name = fn.get("name") or ""
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                _log_event("tool", f"云端调用工具 {name} {json.dumps(args, ensure_ascii=False)[:80]}", "pro")
                res = _run_tool(name, args)
                messages.append({"role": "tool", "tool_call_id": tc.get("id") or "",
                                 "content": str(res)[:4000]})
            continue
        if _has_tool_markup(content):
            # 模型把工具调用写成了文本：纠正它，别把这段乱码当答案
            messages.append({"role": "assistant", "content": content})
            messages.append({"role": "user", "content":
                             "不要输出任何工具调用标记（DSML/invoke/<|｜>）。"
                             "需要查就用标准工具调用；已经查够就直接用自然语言把结论说清楚。"})
            continue
        return content
    try:
        msg = _cloud_chat_with_tools(
            messages + [{"role": "user", "content": "请基于已查到的真实信息，用自然语言直接给出结论，不要再调用工具，也不要输出任何标记。"}])
        txt = (msg.get("content") or "").strip()
        if _has_tool_markup(txt):
            return "（云端返回的是工具调用标记而不是结论，已忽略；建议换个问法重试一次）"
        return txt or "（查了几轮还没得出结论）"
    except Exception:
        return "（查了几轮还没得出结论，可能工具没拿到有用信息）"


# 「你自己去查」类：云端带工具实地查本机，而不是反问
_SELFCHECK_WORDS = ("自己查", "你自己查", "自己去查", "你去查", "你自己看", "自己看",
                    "查本机", "本机", "我的电脑", "看看我的电脑", "扫描本机", "自己找")


def _looks_like_selfcheck(prompt: str) -> bool:
    p = (prompt or "")
    return any(w in p for w in _SELFCHECK_WORDS)


# 「我记得有个……但不知道叫什么/在哪」→ 要去索引里把文件找出来。
# 强信号单独命中；其余必须同时含「回忆语气」+「文件类名词」，避免普通提问误入云端链路。
_FIND_FILE_STRONG = ("我记得有个", "忘了叫什么", "叫什么来着")
_FIND_FILE_MEMORY = ("记得有个", "忘了叫什么", "忘了名字", "忘了文件名",
                     "忘了在哪", "想不起来", "叫什么来着", "名字忘了")
_FIND_FILE_NOUNS = ("文件", "脚本", "文档", "代码", "目录", "图片", "表格")


def _looks_like_find_file(prompt: str) -> bool:
    """「想不起来文件名/位置」→ 需要去索引里找文件。"""
    p = (prompt or "")
    if any(w in p for w in _FIND_FILE_STRONG):
        return True
    return (any(w in p for w in _FIND_FILE_MEMORY)
            and any(w in p for w in _FIND_FILE_NOUNS))


def _ollama_generate(
    prompt: str,
    model: str = MODEL,
    images: list[str] | None = None,
    as_json: bool = False,
) -> str:
    """统一生成入口：云端模型走云端，其余走本地 Ollama。"""
    if _local_only() and _is_cloud_name(model):
        return _local_generate(prompt, _local_model_name(), images=images, as_json=as_json)
    if _is_cloud_model(model):
        return _cloud_generate(prompt, model, as_json=as_json)
    return _local_generate(prompt, model, images=images, as_json=as_json)


def _local_generate(
    prompt: str,
    model: str = MODEL,
    images: list[str] | None = None,
    as_json: bool = False,
) -> str:
    """同步调本地 Ollama，放在 asyncio.to_thread 里跑，避免阻塞事件循环。

    - model：指定用哪个本地模型（分工路由的结果）。
    - images：base64 图片数组，仅 vision 模型（qwen2.5vl）会用到。
    """
    body = {"model": model, "prompt": prompt, "stream": False, "think": False, "keep_alive": "24h"}
    if images:
        body["images"] = images
    if as_json:
        body["format"] = "json"
    r = requests.post(OLLAMA_BASE + "/api/generate", json=body, timeout=300)
    r.raise_for_status()
    d = r.json()
    _record_speed(model, d, kind="chat")   # 顺手记一笔生成速度（tokens/s）
    return (d.get("response") or "").strip()


def _auto_layout() -> dict:
    """让大模型给 8 个核心节点自动生成 3D 布局（坐标 + 连线），替代写死的正方体。"""
    nodes = [
        ("user", "我", "用户起点，交互入口"),
        ("dispatcher", "qwen3:8b", "调度员/总控，接收任务并分派给各模型"),
        ("memory", "bge-m3", "向量记忆库，各模型读写长期记忆"),
        ("fast", "qwen2.5:3b", "快速摘要/分类/短问答"),
        ("smart", "qwen3:8b", "通用推理问答"),
        ("pro", "qwen3:14b-q4_K_M", "复杂难题/长文本"),
        ("code", "qwen2.5-coder:14b", "写代码/改代码/调试"),
        ("vision", "qwen2.5vl:3b", "看图/图片理解"),
    ]
    valid = {k for k, _, _ in nodes}
    desc = "\n".join(f"- {k}：{label}（{hint}）" for k, label, hint in nodes)
    prompt = (
        "你是 3D 场景布局设计师。下面有 8 个核心节点（必须全部保留），"
        "你还可以额外增加一些子节点（最多 8 个），让整个结构更丰富、更贴近真实 AI 调度系统的样子。\n\n"
        f"核心节点：\n{desc}\n\n"
        "要求：\n"
        "1. 每个点给一个 [x,y,z] 坐标，范围在 -4 到 4 之间；\n"
        "2. 核心 8 个点必须全部出现在 points 里；\n"
        "3. 额外增加的子节点用简短英文 id（如 cache、queue、cloud、preprocess、log、gateway 等），并在 labels 里给一个简短中文说明；\n"
        "4. 每个点（核心+新增）都给一个 hex 颜色（形如 #3fd0ff），颜色要好看、相邻的点区分明显，放进 colors 里；\n"
        "5. 关系近、常交互的节点放得近（调度员居中、记忆库靠近各模型）；\n"
        "6. edges 列出所有连线，每条是两个节点 id；\n"
        "7. 结构要对称、有规律、好看，别挤成一团。\n\n"
        "只输出 JSON，格式严格如下，不要任何多余文字：\n"
        '{"points": {"user": [x,y,z], "dispatcher": [x,y,z], ..., "cache": [x,y,z]}, '
        '"colors": {"user": "#rrggbb", "cache": "#rrggbb", ...}, '
        '"labels": {"cache": "缓存"}, '
        '"edges": [["user","dispatcher"], ...]}'
    )
    raw = _ollama_generate(prompt, ROLE_MODELS.get("smart", MODEL), as_json=True)
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("模型返回的不是 JSON 对象")
    points = {}
    for k, v in (data.get("points") or {}).items():
        k = str(k).strip()
        if not k:
            continue
        if isinstance(v, (list, tuple)) and len(v) >= 3:
            try:
                points[k] = [round(float(v[0]), 3), round(float(v[1]), 3), round(float(v[2]), 3)]
            except (TypeError, ValueError):
                continue
    if not valid.issubset(set(points.keys())):
        raise ValueError("模型漏掉了核心节点")
    # 额外点数量上限：最多 8 个（超出丢弃，核心 8 个始终保留）
    extra = [k for k in points if k not in valid]
    for k in extra[8:]:
        points.pop(k, None)
    _hex = re.compile(r"#[0-9a-fA-F]{6}\Z")
    colors = {}
    for k, v in (data.get("colors") or {}).items():
        k = str(k).strip()
        if k in points and isinstance(v, str) and _hex.match(v.strip()):
            colors[k] = v.strip()
    labels = {str(k): str(v) for k, v in (data.get("labels") or {}).items() if str(k) in points}
    edges = []
    for e in (data.get("edges") or []):
        if isinstance(e, (list, tuple)) and len(e) == 2:
            a, b = str(e[0]).strip(), str(e[1]).strip()
            if a in points and b in points:
                edges.append([a, b])
    return {"points": points, "colors": colors, "labels": labels, "edges": edges}


def _load_image_base64(path: str) -> str:
    """把本地图片文件读成 base64，交给 vision 模型。"""
    import base64
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode("ascii")


def _summarize_memories(mems: list[str], model: str) -> str:
    """读侧整理：把召回的历史记忆交给模型压成 ≤80 字核心摘要。

    不再硬拼原始记忆，让模型自己摘关键事实，天然适配它自己的理解习惯。
    摘要这步失败就原样退回原始记忆，绝不因为这一步失败而丢掉记忆。
    """
    raw = "\n".join(f"- {m}" for m in mems)
    prompt = ("请把下面这些历史记忆整理成一段不超过80字的核心信息摘要，"
              "保留关键事实（人名、在做什么、明确偏好/指令），不要冗余内容：\n" + raw)
    try:
        return _ollama_generate(prompt, model).strip()
    except Exception:
        return raw


def _extract_fact(prompt: str, answer: str, model: str) -> str:
    """写侧提炼：从本轮对话提取值得长期记住的用户事实/偏好，替代问答流水账。

    只记「事实」（名字、在做的事、喜好、明确指令），不复述问答本身。
    提取失败或没东西可记时，退回记一句用户原话，保证至少不丢上下文。
    """
    p = ("从下面这轮对话里提取值得长期记住的「用户事实或偏好」（如名字、在做什么、"
         "喜好、明确指令）。只输出事实本身，不要复述问答；没有就输出「无」。\n"
         f"用户：{prompt[:200]}\n助手：{answer[:200]}")
    try:
        r = _ollama_generate(p, model).strip()
    except Exception:
        r = ""
    if not r or r == "无":
        r = f"用户说过：{prompt[:60]}"
    return r


# ---------------------------------------------------------------------------
# 模型调度员：让一个「主控模型」决定任务交给谁，配合关键词兜底
# ---------------------------------------------------------------------------

# 全局事件日志：供网页实时轮询，展示调度器每一步动作（像直播一样自刷新）
EVENT_LOG = deque(maxlen=200)
_EVENT_SEQ = [0]

# ---------------------------------------------------------------------------
# 单条请求链路（trace）：按「一次提问」分组，记录每一跳（意图/路由/执行/验证）的
# 事件、模型节点、相对耗时与失败点，供 /trace 页面用列表/时间轴展示真实调度。
# 数据复用 _log_event 事件流：靠 contextvar 把事件归到当前这一轮请求，
# 业务函数照旧只调 _log_event，不用每处传 trace id。
# 说明：纯内存态，只保留最近 40 轮，重启即清；不落库，避免拖慢对话。
# ---------------------------------------------------------------------------
TRACES: deque = deque(maxlen=40)
_TRACES_BY_ID: dict[str, dict] = {}
_CURRENT_ROUND: contextvars.ContextVar[str] = contextvars.ContextVar("current_round", default="")


def _trace_start(prompt: str, sid: str = "") -> dict:
    """一轮请求开始：建 trace 并把它设成当前上下文，之后 _log_event 自动归到它名下。"""
    rid = uuid.uuid4().hex[:8]
    tr = {"id": rid, "q": _state_clip(prompt, 200) or "（空消息）", "session": sid,
          "t0": time.time(), "t1": 0.0, "state": "running", "answer": "", "error": "",
          "events": []}
    TRACES.append(tr)
    _TRACES_BY_ID[rid] = tr
    while len(_TRACES_BY_ID) > TRACES.maxlen * 2:
        _TRACES_BY_ID.pop(next(iter(_TRACES_BY_ID)), None)
    _CURRENT_ROUND.set(rid)
    return tr


def _trace_finish(tr: dict, result: dict | None = None, error: str = "") -> None:
    """一轮请求结束：落状态/耗时/最终答复（或失败原因）。"""
    tr["t1"] = time.time()
    if error:
        tr["state"] = "error"
        tr["error"] = _state_clip(error, 200)
    elif result:
        tr["state"] = "clarify" if result.get("need_input") else (result.get("state") or "ok")
        tr["answer"] = _state_clip(result.get("answer") or result.get("question") or "", 200)
    else:
        tr["state"] = "ok"
    if _CURRENT_ROUND.get() == tr["id"]:
        _CURRENT_ROUND.set("")


def _trace_log(kind: str, text: str, node: str, to: str, dur: float,
               seq: int, t: float) -> None:
    """把一条事件挂到当前请求名下；没有当前请求（后台任务/健康检查）就丢弃。"""
    rid = _CURRENT_ROUND.get()
    tr = _TRACES_BY_ID.get(rid) if rid else None
    if tr is None or tr["state"] != "running":
        return
    tr["events"].append({"seq": seq, "dt": round(t - tr["t0"], 3), "kind": kind,
                         "text": text, "node": node, "to": to, "dur": dur})


def _traces_view(limit: int = 20) -> list[dict]:
    """给 /traces 的结构化视图：每跳补一个 gap（距上一跳的耗时），按 seq 排序。"""
    out = []
    for tr in list(TRACES)[-limit:][::-1]:
        prev, hops = 0.0, []
        for e in sorted(tr["events"], key=lambda x: x["seq"]):
            hop = dict(e)
            hop["gap"] = round(max(0.0, e["dt"] - prev), 3)
            prev = e["dt"]
            hops.append(hop)
        out.append({"id": tr["id"], "q": tr["q"], "session": tr["session"],
                    "state": tr["state"], "answer": tr["answer"], "error": tr["error"],
                    "started": tr["t0"],
                    "elapsed": round((tr["t1"] or time.time()) - tr["t0"], 2),
                    "running": tr["state"] == "running", "hops": hops})
    return out


# 对话会话：session_id -> {"history": [{"role","content"}], "dispatcher": str,
#                          "summary": str, "summary_until": int}
# 让「反问澄清」和「结论后追问」都能接着上次的话继续（网页不刷新也保留）。
SESSIONS: dict[str, dict] = {}

# ---------------------------------------------------------------------------
# 对话上下文三层压缩（避免越聊越长 → token 膨胀 → 超时）
#   第一层：构造历史视图时清洗每条内容（折叠空白 + 超长截断），砍掉无效冗余
#   第二层：历史条数超阈值时，用小模型把更早内容提炼成 ≤100 字「项目摘要」
#   第三层：只把最近 HIST_KEEP_ROUNDS 轮的完整原文喂给模型，更早的用摘要替代
# 设计：原始 history 一条不删（便于追溯/调试），只在「喂给模型的视图」上压缩；
#       摘要持久化回 sess，避免每轮重复生成；只有一个摘要前缀，不会出现双 system。
# ---------------------------------------------------------------------------
HIST_KEEP_ROUNDS = 6            # 保留最近几轮（一轮 = 用户问 + AI 答）
HIST_SUMMARY_TRIGGER = 14       # 历史条数超过此值才触发摘要（约 7 轮）
HIST_SUMMARY_MAX_CHARS = 120    # 摘要目标字数上限（约 100 字，留点余量）
HIST_MAX_CHARS = 8000           # hist_text 兜底字符上限，超了从远端丢原文
HIST_MSG_MAX_CHARS = 900        # 单条内容超长截断（砍冗余，保结构）

# ---------------------------------------------------------------------------
# 状态台账（跨会话）：记「改了什么 / 为什么改 / 还没做什么 / 踩过哪些坑」。
# 存在对话历史之外的文件里（scheduler_data/state.md），每轮有实质改动追加一行；
# 每轮对话开始读最近若干条注入上下文，让模型不靠翻聊天记录也记得自己干过什么。
# 设计：纯文件追加，不调模型、不阻塞；台账只当「上下文前缀」，原文仍存 sessions 表。
# ---------------------------------------------------------------------------
STATE_PATH = os.path.join(DATA_DIR, "state.md")
STATE_HEAD = "# 工作台账（自动追加｜每行一轮实质改动）\n\n> 格式：改动 ｜ 原因 ｜ 未完成 ｜ 坑\n\n"
STATE_MAX_ENTRIES = 300      # 台账最多保留多少条，超了从头裁掉，防止无限膨胀
STATE_INJECT_LINES = 12      # 注入上下文时带最近几条
STATE_INJECT_CHARS = 1200    # 注入字符上限（从尾部截）


def _state_path() -> str:
    """确保台账文件存在（首次用到时创建，带表头）。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(STATE_PATH):
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            f.write(STATE_HEAD)
    return STATE_PATH


def _state_clip(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[:n].rstrip() + "…"


def _state_trim() -> None:
    """条目超上限时只保留表头 + 最近 STATE_MAX_ENTRIES 条，防止台账越写越大拖慢注入。"""
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
        idx = next((i for i, ln in enumerate(lines) if ln.startswith("- ")), len(lines))
        entries = lines[idx:]
        if len(entries) <= STATE_MAX_ENTRIES:
            return
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            f.writelines(lines[:idx] + entries[-STATE_MAX_ENTRIES:])
    except Exception:
        pass


def _state_add(what: str = "", why: str = "", todo: str = "", pit: str = "") -> None:
    """追加一行台账。只在有实质改动时调用；写失败不影响对话。"""
    try:
        parts = [f"[{time.strftime('%Y-%m-%d %H:%M')}]"]
        if what:
            parts.append(f"改动：{_state_clip(what, 100)}")
        if why:
            parts.append(f"原因：{_state_clip(why, 60)}")
        if todo:
            parts.append(f"未完成：{_state_clip(todo, 80)}")
        if pit:
            parts.append(f"坑：{_state_clip(pit, 80)}")
        with open(_state_path(), "a", encoding="utf-8") as f:
            f.write("- " + parts[0] + " " + " ｜ ".join(parts[1:]) + "\n")
        _state_trim()
    except Exception as e:
        print(f"[state] 写台账失败（忽略）：{e}")


def _state_context() -> str:
    """读台账最近几条，拼成可注入对话的上下文；没有记录返回空串。"""
    try:
        with open(_state_path(), "r", encoding="utf-8") as f:
            lines = [ln.rstrip() for ln in f]
    except Exception:
        return ""
    entries = [ln for ln in lines if ln.startswith("- ")]
    if not entries:
        return ""
    text = "\n".join(entries[-STATE_INJECT_LINES:])
    if len(text) > STATE_INJECT_CHARS:
        text = text[-STATE_INJECT_CHARS:]
        text = text.split("\n", 1)[-1] if "\n" in text else text
    return "【工作台账·跨会话（改了什么/为什么/未完成/踩过的坑）】\n" + text


# plan_reason 命中这些词，说明这轮真的动了本机/外部（工具、搜索、拉取、看屏幕），才记台账；
# 普通问答/闲聊/纯生成不记，避免台账退化成流水账。
_STATE_ACTION_MARKERS = ("工具调度", "云端带工具", "看屏幕", "多平台搜索",
                         "关注推荐", "拉取视频", "拉取链接", "结束视频筛选器")


def _state_track(prompt: str, result: dict) -> None:
    """一轮对话结束后判断有没有实质改动，有就补一行台账。"""
    answer = (result.get("answer") or "").strip()
    if result.get("need_input"):
        _state_add("信息不足，先反问澄清", why=f"用户：{prompt}",
                   todo=result.get("question") or "")
        return
    reason = (result.get("plan_reason") or "").strip()
    if not any(m in reason for m in _STATE_ACTION_MARKERS):
        return
    pit = ""
    if any(k in answer for k in ("没成功", "失败", "没发出去", "未找到")):
        pit = answer
    _state_add(reason or "执行了本机动作", why=f"用户：{prompt}", pit=pit,
               todo=("本轮动作未成功，需重试或排查" if pit else ""))


def _clean_hist_content(content: str) -> str:
    """第一层：清洗单条历史内容——折叠多余空白、超长截断，砍掉无效冗余。"""
    s = re.sub(r"\s+", " ", content or "").strip()
    if len(s) > HIST_MSG_MAX_CHARS:
        s = s[:HIST_MSG_MAX_CHARS].rstrip() + "…"
    return s


def _gen_history_summary(old_text: str, prev_summary: str) -> str:
    """第二层：把更早的对话提炼成项目摘要（核心共识 + 待办目标），≤100 字。

    用小模型（fast 角色）跑，失败则沿用已有摘要，不让一次摘要失败打断对话。
    """
    model = ROLE_MODELS.get("fast", MODEL)
    prompt = (
        "把下面的早期对话提炼成不超过 100 字的摘要，只保留「核心共识、已决定要做的事、"
        "待办目标」，去掉思考过程、调试细节、重复客套话。直接输出摘要正文，不要加任何前缀。\n\n"
    )
    if prev_summary:
        prompt += f"已有摘要（需在此基础上合并更新）：{prev_summary}\n\n"
    prompt += f"早期对话：\n{old_text}\n"
    try:
        s = _ollama_generate(prompt, model).strip()
    except Exception:
        s = ""
    if not s:
        return prev_summary or ""
    s = re.sub(r"^(摘要|总结|项目摘要)[：:\s]*", "", s).strip().strip("\"'“”")
    if len(s) > HIST_SUMMARY_MAX_CHARS * 2:   # 模型啰嗦就粗截断
        s = s[:HIST_SUMMARY_MAX_CHARS].rstrip() + "…"
    return s


def _build_hist_view(history: list[dict], summary: str, summary_until: int) -> str:
    """构造喂给模型的历史视图：摘要前缀 + 最近若干轮原文（不修改原 history）。

    最后一条是当前用户消息，由调用方单独作为 prompt，不进历史。
    """
    lines: list[str] = []
    if summary:
        lines.append(f"【此前对话摘要】{summary}")
    start = max(0, min(summary_until, max(0, len(history) - 1)))
    for h in history[start:-1]:
        role = "用户" if h.get("role") == "user" else "AI"
        lines.append(f"{role}：{_clean_hist_content(h.get('content', ''))}")
    text = "\n".join(lines)
    # 第三层兜底：超字符上限时，从摘要之后的远端开始丢原文，保住最近细节
    if len(text) > HIST_MAX_CHARS:
        head = lines[0] if summary else ""
        body = lines[1:] if summary else list(lines)
        while body and len(head) + sum(len(x) for x in body) + len(body) > HIST_MAX_CHARS:
            body.pop(0)
        text = "\n".join(([head] if head else []) + body)
    return text


def _compress_and_view(history: list[dict], sess: dict | None) -> str:
    """chat() 的唯一入口：判断是否需要更新摘要，返回压缩后的 hist_text。

    sess 为 None（无会话）时不生成摘要，仅做第一层清洗 + 兜底。
    """
    summary = (sess or {}).get("summary", "")
    summary_until = int((sess or {}).get("summary_until", 0) or 0)
    if sess is not None and len(history) > HIST_SUMMARY_TRIGGER:
        cutoff = max(0, len(history) - HIST_KEEP_ROUNDS * 2)
        if cutoff > summary_until:
            old_lines = [
                f"{'用户' if h.get('role') == 'user' else 'AI'}：{h.get('content', '')}"
                for h in history[summary_until:cutoff]
            ]
            old_text = "\n".join(old_lines)
            if old_text:
                new_sum = _gen_history_summary(old_text, summary)
                sess["summary"] = new_sum
                sess["summary_until"] = cutoff
                summary, summary_until = new_sum, cutoff
    return _build_hist_view(history, summary, summary_until)


# 各平台采集失败信息：platform -> 错误原因。搜索/关注推荐后更新，供 3D 右上角红字提示。
PLATFORM_ERRORS: dict[str, str] = {}


def _update_platform_errors(res: dict) -> None:
    """根据一次多平台搜索结果，刷新全局失败提示：成功的平台清掉，失败的记上。"""
    ok_plats = set((res.get("by_platform") or {}).keys())
    for p in ok_plats:
        PLATFORM_ERRORS.pop(p, None)
    for p, err in (res.get("errors") or {}).items():
        PLATFORM_ERRORS[p] = str(err)


def _log_event(kind: str, text: str, node: str = "", to: str = "", dur: float = 0.0) -> None:
    """往全局事件日志追加一条（带自增序号 + 时间戳）。

    node 用于前端把事件定位到 3D 场景里的某个节点（dispatcher / 角色名 / memory）。
    to   表示这是一条从 node 发往 to 的真实消息（前端数据流据此点亮连线；缺省空=非消息事件）。
    dur  真实消息耗时（秒），前端用真实耗时驱动数据流动画；0 表示瞬时/未知。
    """
    _EVENT_SEQ[0] += 1
    now = time.time()
    ev = {"seq": _EVENT_SEQ[0], "t": now, "kind": kind, "text": text,
          "node": node, "to": to, "dur": dur}
    EVENT_LOG.append(ev)
    _trace_log(kind, text, node, to, dur, ev["seq"], now)


_BG_TASKS: set = set()


def _spawn_bg(coro) -> None:
    """把不必等的活儿（记忆提炼）丢到后台，不拖慢回复。"""
    try:
        t = asyncio.create_task(coro)
    except RuntimeError:
        return
    _BG_TASKS.add(t)
    t.add_done_callback(_BG_TASKS.discard)


def _classify_ollama_error(e: Exception) -> tuple[str, str]:
    """把 Ollama 调用抛出的异常归类成 (错误码, 一句话原因)。"""
    if isinstance(e, requests.exceptions.Timeout):
        return "OLLAMA_TIMEOUT", "Ollama 响应超时（可能正在冷启动加载模型）"
    if isinstance(e, requests.exceptions.ConnectionError):
        return "OLLAMA_CONN", "Ollama 服务连不上（未启动或端口不对）"
    if isinstance(e, requests.exceptions.HTTPError):
        sc = getattr(getattr(e, "response", None), "status_code", 0) or 0
        if sc == 404:
            return "MODEL_NOT_FOUND", "模型不存在或未安装"
        return f"OLLAMA_HTTP_{sc}", f"Ollama 返回 HTTP {sc}"
    return "OLLAMA_ERROR", "Ollama 调用异常"


def _log_error(code: str, source: str, reason: str, node: str = "", layer: str = "ollama") -> None:
    """往事件日志追加一条结构化错误，前端据此在对应 3D 节点上弹红色错误气泡 + 自愈按钮。"""
    _EVENT_SEQ[0] += 1
    now = time.time()
    text = f"[{code}] {source}：{reason}"
    EVENT_LOG.append({
        "seq": _EVENT_SEQ[0], "t": now, "kind": "error", "text": text,
        "node": node, "code": code, "source": source, "reason": reason, "layer": layer,
    })
    _trace_log("error", text, node, "", 0.0, _EVENT_SEQ[0], now)


def _ollama_models() -> list[str]:
    """返回 Ollama 已装模型名列表（供网页下拉框选调度员）。失败返回空。"""
    models: list[str] = []
    try:
        r = requests.get(OLLAMA_BASE + "/api/tags", timeout=5)
        r.raise_for_status()
        models = [m.get("name", "") for m in r.json().get("models", [])]
    except Exception:
        models = []
    # 配了云端，就把云端模型也列进下拉框，网页上可直接把它派给某个角色
    if _cloud_allowed() and ("cloud:" + CLOUD_MODEL) not in models:
        models.append("cloud:" + CLOUD_MODEL)
    return models


def _restart_model(model: str) -> dict:
    """软重启指定 Ollama 模型：先卸载（keep_alive=0）再重新加载并保活 24h。

    相当于「把模型从显存里踢出去再拉回来」，用于模型卡死/输出异常时的一键自愈。
    """
    model = (model or "").strip()
    if not model:
        return {"ok": False, "error": "模型名不能为空"}
    t0 = time.time()
    try:
        # 1) 卸载：keep_alive=0 表示本次请求结束后立即释放，不等默认 5 分钟
        try:
            requests.post(OLLAMA_BASE + "/api/generate",
                          json={"model": model, "prompt": "OK", "stream": False, "keep_alive": 0},
                          timeout=30)
        except Exception:
            pass  # 卸载失败不致命（可能本来就没加载）
        # 2) 重新加载并保活 24h（顺带探针验证模型能正常出字）
        r = requests.post(OLLAMA_BASE + "/api/generate",
                          json={"model": model, "prompt": "OK", "stream": False,
                                "think": False, "keep_alive": "24h"},
                          timeout=600)
        r.raise_for_status()
        probe = (r.json().get("response") or "").strip()
        return {"ok": True, "model": model, "elapsed": round(time.time() - t0, 1), "probe": probe[:60]}
    except Exception as e:
        code, short = _classify_ollama_error(e)
        return {"ok": False, "model": model, "code": code, "error": f"{short}：{e}"}


# ---------------------------------------------------------------------------
# 硬件监控 + 模型测速：全部走已有硬件/现成接口，不需要任何外接传感器。
#   - GPU：nvidia-smi 直接读温度/利用率/显存/功耗（零安装）
#   - CPU：ACPI 热区读温度（零安装；Intel 平台可能只是环境/主板温度）
#   - 测速：Ollama /api/generate 返回自带 eval_count/eval_duration，直接算 tokens/s
# ---------------------------------------------------------------------------
SPEED_LOG = deque(maxlen=400)   # 每条：{t, model, tps, first_ms, total_ms, kind}
_HW_CACHE = {"t": 0.0, "gpu": None, "cpu": None}


def _record_speed(model: str, d: dict, kind: str = "chat") -> None:
    """从 Ollama /api/generate 的返回 json 里算 tokens/s、首字延迟，记一笔。"""
    try:
        ec = int(d.get("eval_count") or 0)
        ed = int(d.get("eval_duration") or 0)        # 纳秒
        tps = (ec / (ed / 1e9)) if (ec and ed) else 0.0
        SPEED_LOG.append({
            "t": time.time(),
            "model": model,
            "tps": round(tps, 1),
            "first_ms": round(int(d.get("prompt_eval_duration") or 0) / 1e6, 0),
            "total_ms": round(int(d.get("total_duration") or 0) / 1e6, 0),
            "kind": kind,
        })
    except Exception:
        pass


def _speed_summary() -> list[dict]:
    """按模型汇总最近测速：最近一次 tps / 平均 tps / 采样次数，最近用过的排前面。"""
    agg: dict = {}
    for r in SPEED_LOG:
        a = agg.setdefault(r["model"], {"model": r["model"], "last_tps": 0.0,
                                        "last_t": 0.0, "_sum": 0.0, "_n": 0})
        a["last_tps"] = r["tps"]
        a["last_t"] = r["t"]
        a["_sum"] += r["tps"]
        a["_n"] += 1
    out = [{"model": a["model"], "last_tps": a["last_tps"],
            "avg_tps": round(a["_sum"] / a["_n"], 1) if a["_n"] else 0.0,
            "n": a["_n"], "last_t": a["last_t"]} for a in agg.values()]
    out.sort(key=lambda x: x["last_t"], reverse=True)
    return out


def _read_gpu() -> dict:
    """读 NVIDIA GPU 温度/利用率/显存/功耗（nvidia-smi，零安装）。"""
    import subprocess
    smi = r"C:\Windows\System32\nvidia-smi.exe"
    if not os.path.exists(smi):
        smi = "nvidia-smi"
    try:
        out = subprocess.run(
            [smi, "--query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total,power.draw",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=6,
        )
        line = (out.stdout or "").strip().splitlines()[0]
        p = [x.strip() for x in line.split(",")]

        def _f(s):
            try:
                return float(s)
            except Exception:
                return None
        return {"ok": True, "name": p[0], "temp": _f(p[1]), "util": _f(p[2]),
                "mem_used": _f(p[3]), "mem_total": _f(p[4]),
                "power": _f(p[5]) if len(p) > 5 else None}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _read_cpu_temp() -> dict:
    """读 CPU/主板温度（ACPI 热区，零安装；Intel 平台可能只是环境温度）。"""
    import subprocess
    ps = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    if not os.path.exists(ps):
        ps = "powershell"
    try:
        out = subprocess.run(
            [ps, "-NoProfile", "-Command",
             "Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature "
             "| Select-Object -ExpandProperty CurrentTemperature"],
            capture_output=True, text=True, timeout=8,
        )
        vals = []
        for ln in (out.stdout or "").splitlines():
            ln = ln.strip()
            if ln.isdigit():
                c = int(ln) / 10.0 - 273.15
                if 0 < c < 150:
                    vals.append(round(c, 1))
        if not vals:
            return {"ok": False, "error": "ACPI 无可用温度"}
        return {"ok": True, "temp": max(vals), "raw": vals}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------------------
# 感知层：让本地模型「有眼睛、有身体」，推理才有依据，而不是对着空气瞎猜。
#   - 看屏幕：截取当前整块屏幕 → 交给 vision(qwen2.5vl:3b) 看图描述（全程本地，不外发）
#   - 身体感知：GPU/CPU 温度、显存、利用率 → 喂进调度员上下文，让它知道卡不卡、热不热
# ---------------------------------------------------------------------------
SCREENSHOT_PATH = os.path.join(DATA_DIR, "last_screen.png")

# 触发「要看屏幕」的关键词：命中就直接截图给 vision，不被意图器误判成普通问答/搜索
_SCREEN_SIGNALS = ("看屏幕", "截图", "屏幕上有", "屏幕里", "屏幕内容", "看看屏幕",
                   "看下屏幕", "识别屏幕", "现在屏幕", "屏幕显示", "看屏")


def _grab_screen() -> str | None:
    """截取当前整块屏幕，存成 PNG 临时文件，返回路径；失败返回 None。"""
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab()
        os.makedirs(DATA_DIR, exist_ok=True)
        img.save(SCREENSHOT_PATH, "PNG")
        return SCREENSHOT_PATH
    except Exception as e:
        print(f"[sense] 截图失败：{e}")
        return None


def _hw_status_text() -> str:
    """把当前 GPU/CPU 实时状态拼成一句话，当模型的「身体感知」喂给它。"""
    gpu = _read_gpu()
    cpu = _read_cpu_temp()
    parts = []
    if gpu.get("ok"):
        g = []
        if gpu.get("temp") is not None:
            g.append(f"{gpu['temp']}°C")
        if gpu.get("util") is not None:
            g.append(f"利用率 {gpu['util']}%")
        if gpu.get("mem_used") is not None and gpu.get("mem_total"):
            # nvidia-smi 返回的是 MiB，除以 1024 转成 GB 给人看
            g.append(f"显存 {gpu['mem_used']/1024:.1f}/{gpu['mem_total']/1024:.0f}G")
        if g:
            parts.append("GPU " + " ".join(g))
    if cpu.get("ok") and cpu.get("temp") is not None:
        parts.append(f"CPU {cpu['temp']}°C")
    return "；".join(parts) if parts else "（读不到硬件状态）"


def _ollama_alive(timeout: float = 3.0) -> bool:
    """快速探测 Ollama 是否可达（/api/tags 返回 200 即视为在线）。"""
    try:
        return requests.get(OLLAMA_BASE + "/api/tags", timeout=timeout).status_code == 200
    except Exception:
        return False


def _start_ollama() -> bool:
    """后台拉起 ollama serve（Windows）。找不到可执行文件返回 False。"""
    import shutil
    exe = shutil.which("ollama")
    if not exe:
        for p in (
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Ollama", "ollama.exe"),
            r"C:\Program Files\Ollama\ollama.exe",
        ):
            if os.path.exists(p):
                exe = p
                break
    if not exe:
        return False
    try:
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW，避免弹黑窗
        subprocess.Popen([exe, "serve"], creationflags=flags)
        return True
    except Exception as e:
        print(f"[ollama] 自动拉起失败：{e}")
        return False


# ---------------------------------------------------------------------------
# 视频筛选器桥接：把 video-finder（8765 端口）拉到的视频 + AI 总结，接进本 3D 场景。
# ---------------------------------------------------------------------------
VIDEO_FINDER_BASE = os.environ.get("VIDEO_FINDER_BASE", "http://127.0.0.1:8765").rstrip("/")
VIDEO_DB_PATH = r"D:\video-finder\data\videos.db"


def _recent_videos(limit: int = 24) -> list[dict]:
    """读视频筛选器的 videos.db，返回最近一批视频（标题/作者/来源/一行摘要/封面/链接）。

    摘要列 summary 是 JSON 字符串，解出 one_line 字段当「一行总结」用。
    数据库没建好/没数据时返回空列表，不报错。
    """
    if not os.path.exists(VIDEO_DB_PATH):
        return []
    try:
        conn = sqlite3.connect(VIDEO_DB_PATH, timeout=5)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT rowid, title, author, source, url, cover_url, summary, play "
            "FROM videos ORDER BY rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
        conn.close()
    except Exception:
        return []
    out = []
    for r in rows:
        one_line = ""
        try:
            s = json.loads(r["summary"] or "")
            if isinstance(s, dict):
                one_line = (s.get("one_line") or s.get("摘要") or s.get("summary") or "").strip()
            elif isinstance(s, str):
                one_line = s.strip()
        except Exception:
            one_line = ""
        out.append({
            "id": r["rowid"],
            "title": (r["title"] or "").strip(),
            "author": (r["author"] or "").strip(),
            "source": (r["source"] or "").strip(),
            "url": (r["url"] or "").strip(),
            "cover": (r["cover_url"] or "").strip(),
            "one_line": one_line,
            "play": int(r["play"] or 0),
        })
    return out


def _video_finder_status() -> dict:
    """查视频筛选器当前是否在跑任务（running/phase/log）。连不上就返回空状态。"""
    try:
        r = requests.get(VIDEO_FINDER_BASE + "/api/job", timeout=4)
        r.raise_for_status()
        return r.json()
    except Exception:
        return {"running": "", "phase": "", "log": []}


def _video_finder_cancel() -> dict:
    """结束视频筛选器当前任务（POST /api/cancel 置停止开关）。"""
    try:
        r = requests.post(VIDEO_FINDER_BASE + "/api/cancel", timeout=6)
        return {"ok": r.status_code == 200, "status": r.status_code}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _video_finder_fetch() -> dict:
    """让视频筛选器开始拉取视频（POST /api/fetch）。它后台跑，立即返回 started/busy。"""
    try:
        r = requests.post(VIDEO_FINDER_BASE + "/api/fetch", timeout=8)
        data = {}
        try:
            data = r.json()
        except Exception:
            pass
        return {"ok": r.status_code == 200, "started": bool(data.get("started")),
                "busy": data.get("busy", "") or "", "status": r.status_code}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _wants_stop(prompt: str) -> bool:
    """判断用户是不是在喊「结束任务/停下」。单字「停」要带任务语境才认，避免误伤。"""
    p = (prompt or "").strip()
    if any(k in p for k in ("结束任务", "停止任务", "终止任务", "停下", "停一下", "别跑了", "别再拉", "别拉了")):
        return True
    if "停" in p and any(k in p for k in ("任务", "视频", "采集", "拉取", "筛选", "干活", "工作", "转写", "总结")):
        return True
    return False


def _wants_fetch(prompt: str) -> bool:
    """判断用户是不是让去拉取视频（触发视频筛选器 /api/fetch）。要求「拉/抓/采集」+ 视频语境，避免误触发。"""
    p = (prompt or "").strip()
    if any(k in p for k in ("拉取视频", "拉视频", "拉一批", "拉点视频", "去拉", "抓视频",
                            "抓一批", "采集视频", "采集一批", "更新视频", "刷新视频",
                            "找点视频", "找几个视频")):
        return True
    if any(k in p for k in ("拉", "抓", "采集")) and any(k in p for k in ("视频", "一批", "内容", "素材")):
        return True
    return False


# ---------------------------------------------------------------------------
# 指定链接：一条网址 → 下载 → 转写 → 翻译 → 总结
#   下载/转写/摘要由 video-finder 的 /api/link 完成（同步接口，1~5 分钟）；
#   调度器负责：从对话里抽出链接、调接口、把转写原文翻成目标语言、存档、把结果回到场景。
# ---------------------------------------------------------------------------
_URL_RE = re.compile(r"https?://[A-Za-z0-9_\-./?%&=#:+~]+", re.I)
_LANG_NAMES = {"zh": "简体中文", "en": "English", "ja": "日语", "ko": "韩语",
               "fr": "法语", "de": "德语", "es": "西班牙语", "ru": "俄语"}


def _extract_url(prompt: str) -> str:
    """从一句话里抠出第一条 http(s) 链接（只认 ASCII，避免把后面的中文一起吞进去）。"""
    m = _URL_RE.search(prompt or "")
    return m.group(0).rstrip(".,;:!?)]}") if m else ""


def _wants_link(prompt: str) -> bool:
    """话里带网址，且（整句只有网址）或（带拉取/翻译/总结等动作词）→ 走单链接流程。"""
    p = (prompt or "").strip()
    if not _extract_url(p):
        return False
    rest = re.sub(r"[\s，。！？,.!?：:]", "", _URL_RE.sub("", p))
    if not rest:
        return True
    return any(k in p for k in ("链接", "这个视频", "这条视频", "拉取", "拉一下", "下载", "转写",
                                "翻译", "总结", "识别", "字幕", "看一下", "看看", "处理"))


def _link_target(prompt: str) -> str:
    """「翻译成英文/日文…」→ 目标语言代码；没说就默认中文。"""
    m = re.search(r"翻译(?:成|为|到)(英文|英语|日文|日语|韩文|韩语|法文|法语|德文|德语|西班牙语?|俄语?)", prompt or "")
    if not m:
        return "zh"
    w = m.group(1)
    return next((code for code, names in (("en", ("英",)), ("ja", ("日",)), ("ko", ("韩",)), ("fr", ("法",)),
                                          ("de", ("德",)), ("es", ("西班牙",)), ("ru", ("俄",))) if w.startswith(names[0])), "zh")


def _cjk_ratio(text: str) -> float:
    letters = [c for c in (text or "") if c.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for c in letters if "\u4e00" <= c <= "\u9fff") / len(letters)


def _translate_text(text: str, target: str, model: str) -> str:
    """分块翻译：按句末标点切成 ≤1200 字的块逐块送模型；某块失败就保留该块原文。"""
    text = (text or "").strip()
    if not text:
        return ""
    lang = _LANG_NAMES.get(target, target)
    chunks, cur = [], ""
    for seg in re.split(r"(?<=[。！？.!?\n])", text):
        if cur and len(cur) + len(seg) > 1200:
            chunks.append(cur)
            cur = ""
        cur += seg
    if cur:
        chunks.append(cur)
    out = []
    for i, ch in enumerate(chunks):
        prompt = (f"把下面的内容翻译成{lang}。只输出译文，不要解释、不要注释、不要保留原文；"
                  f"专有名词、人名、数字保持原样。\n\n{ch}")
        try:
            out.append(_ollama_generate(prompt, model).strip() or ch)
        except Exception as e:
            out.append(ch)
            _log_event("think", f"翻译第 {i + 1}/{len(chunks)} 块失败，保留原文：{str(e)[:60]}", "translator")
    return "\n".join(out)


def _seg_is_foreign(seg: dict) -> bool:
    """这一段字幕对应的是不是外语人声。转写时已按段标了 lang 的以它为准，没标才按文字猜。"""
    lang = seg.get("lang")
    if lang:
        return lang != "zh"
    return _is_foreign(str(seg.get("text") or ""))


def _translate_link_result(data: dict, target: str) -> dict:
    """只翻译「外语人声」对应的字幕段，中文段原样保留，时间轴不动。

    哪些段是外语由转写环节逐段判定（segments[].lang）；整条视频按中文比例一刀切会把
    夹在中文里的外语段一起跳过。"""
    src = data.get("transcript") or ""
    segs = data.get("segments") or []
    if target == "zh":
        idx = [i for i, s in enumerate(segs) if _seg_is_foreign(s)]
        if not idx:
            data["translated"] = False
            data["translate_note"] = "音频里没有外语人声，无需翻译"
            return data
        model = (ROLE_MODELS.get("translate") or ROLE_MODELS.get("smart") or MODEL)
        t0 = time.time()
        _log_event("task", f"音频里有 {len(idx)} 段外语，只翻译这些段（模型 {model}）", "translator")
        done = _translate_segments([segs[i] for i in idx], target, model)
        for i, s in zip(idx, done):
            s["dub"] = True            # 标记：这一段是外语人声，译文要配 AI 语音
            segs[i] = s
        data["segments"] = segs
        data["transcript_original"] = src
        data["transcript"] = "".join(str(s.get("text") or "") for s in segs)
        data["foreign_segments"] = len(idx)
        data["translated"] = True
        data["translate_note"] = f"音频里有 {len(idx)} 段外语，已单独翻译并配音，其余中文段未改动"
        data["translate_model"] = model
        data["translate_target"] = target
        data["translate_elapsed_s"] = round(time.time() - t0, 1)
        return data
    model = (ROLE_MODELS.get("translate") or ROLE_MODELS.get("smart") or MODEL)
    t0 = time.time()
    _log_event("task", f"开始翻译成{_LANG_NAMES.get(target, target)}：转写 {len(src)} 字，模型 {model}", "translator")
    if src:
        data["transcript_original"] = src
        data["transcript"] = _translate_text(src, target, model)
    if data.get("segments"):
        # 字幕片段逐条翻译，时间轴保持不变，画面里才能对得上
        data["segments"] = _translate_segments(data["segments"], target, model)
    if target != "zh":
        if data.get("summary"):
            data["summary_original"] = data["summary"]
            data["summary"] = _translate_text(data["summary"], target, model)
        for key in ("points", "steps"):
            if data.get(key):
                data[key + "_original"] = list(data[key])
                data[key] = [_translate_text(x, target, model) for x in data[key]]
    data["translated"] = True
    data["translate_model"] = model
    data["translate_target"] = target
    data["translate_elapsed_s"] = round(time.time() - t0, 1)
    return data


def _save_link_result(res: dict, url: str) -> str:
    """把标题/总结/要点/转写原文/译文完整存成一份 md，对话气泡里放不下全文时到这里看。"""
    d = os.path.join(DATA_DIR, "links")
    os.makedirs(d, exist_ok=True)
    name = re.sub(r'[\\/:*?"<>|\s]+', "_", (res.get("title") or "link")).strip("_")[:60] or "link"
    path = os.path.join(d, f"{time.strftime('%Y%m%d_%H%M%S')}_{name}.md")
    dur = int(res.get("duration_s") or 0)
    L = [f"# {res.get('title') or url}", "",
         f"- 链接：{res.get('url') or url}",
         f"- 作者：{res.get('author') or '-'}",
         f"- 时长：{dur // 60} 分 {dur % 60:02d} 秒" + ("（超过 30 分钟，只处理了前 30 分钟）" if res.get("truncated") else ""),
         f"- 转写设备：{res.get('transcribe_device') or '-'}",
         f"- 摘要模型：{res.get('model') or '-'}",
         f"- 翻译：{'已翻译成' + _LANG_NAMES.get(res.get('translate_target'), res.get('translate_target') or '') + '（' + str(res.get('translate_model') or '') + '）' if res.get('translated') else (res.get('translate_note') or '未翻译')}", ""]
    if res.get("note"):
        L += [f"> 注意：{res['note']}", ""]
    if res.get("summary"):
        L += ["## 总结", res["summary"], ""]
    for key, title in (("points", "要点"), ("steps", "步骤")):
        if res.get(key):
            L += [f"## {title}"] + [f"{i}. {x}" for i, x in enumerate(res[key], 1)] + [""]
    if res.get("translated") and res.get("transcript"):
        L += ["## 译文", res["transcript"], ""]
    if res.get("transcript_original"):
        L += ["## 转写原文", res["transcript_original"], ""]
    elif res.get("transcript"):
        L += ["## 转写原文", res["transcript"], ""]
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(L))
        return path
    except OSError:
        return ""


def _is_foreign(text: str) -> bool:
    """这一段是不是外语：有字母、且中文字符占比很低（纯中文里的 "42岁" 这类不算）。"""
    t = (text or "").strip()
    letters = [c for c in t if c.isalpha()]
    return len(letters) >= 2 and _cjk_ratio(t) < 0.3


def _translate_segments(segs: list, target: str, model: str) -> list:
    """按时间轴片段翻译：每 20 条一批送模型，要求回一个等长的 JSON 数组（顺序一一对应）。
    某一批格式不对就整批保留原文，宁可字幕是原文也不让字幕和时间轴错位。"""
    lang = _LANG_NAMES.get(target, target)
    out = []
    for i in range(0, len(segs), 20):
        batch = segs[i:i + 20]
        lines = [str(s.get("text") or "") for s in batch]
        trs = lines
        if any(lines):
            prompt = (f"把下面 JSON 数组里的每一条文本翻译成{lang}。只输出一个 JSON 数组：长度必须是 {len(lines)}，"
                      f"顺序与输入一一对应，数组元素只能是字符串，不要解释、不要markdown代码块：\n"
                      + json.dumps(lines, ensure_ascii=False))
            try:
                arr = _parse_segment_translation(_ollama_generate(prompt, model, as_json=True), lines)
            except Exception as e:
                arr = None
                _log_event("think", f"字幕第 {i // 20 + 1} 批翻译失败，保留原文：{str(e)[:60]}", "translator")
            if arr is not None:
                trs = arr
                # 译文和原文一模一样（模型把感叹词、专名原样退回）的片段，单独再追一次
                for j, (ln, tr) in enumerate(zip(lines, trs)):
                    if str(tr).strip() and str(tr).strip() == str(ln).strip() and _is_foreign(ln):
                        try:
                            p2 = (f"把下面这句翻译成{lang}。即使是人名、品牌、口号、感叹词，也要给出对应的中文（音译或含义），"
                                  f"不能原样保留。只输出译文：\n{ln}")
                            r2 = (_ollama_generate(p2, model) or "").strip().splitlines()
                            if r2 and r2[0].strip() and r2[0].strip() != str(ln).strip():
                                trs[j] = r2[0].strip()
                        except Exception:
                            pass
            else:
                _log_event("think", f"字幕第 {i // 20 + 1} 批翻译格式不对（条数不符），保留原文", "translator")
        for s, t in zip(batch, trs):
            out.append({**s, "text_original": s.get("text") or "", "text": t})
    return out


def _parse_segment_translation(raw, lines: list):
    """把模型回的翻译解析成与 lines 等长的译文列表；对不上就返回 None。
    兼容三种回法：JSON 数组、{"原文":"译文"} 字典、[{"text":..}] / [{"translation":..}] 数组。"""
    raw = (raw or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = raw[raw.find("\n") + 1:] if "\n" in raw else raw
    try:
        obj = json.loads(raw)
    except Exception:
        try:
            obj = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
        except Exception:
            obj = json.loads(raw[raw.index("["): raw.rindex("]") + 1])
    if isinstance(obj, dict):
        vals = []
        for ln in lines:
            ln_s = str(ln).strip()
            hit = obj.get(ln) if ln in obj else obj.get(ln_s)
            if hit is None:
                hit = next((v for k, v in obj.items() if str(k).strip() == ln_s), None)
            vals.append(hit)
        if all(isinstance(v, str) and v.strip() for v in vals):
            return vals
        return None
    if isinstance(obj, list) and len(obj) == len(lines):
        vals = [(x.get("text") or x.get("translation")) if isinstance(x, dict) else x for x in obj]
        if all(isinstance(v, str) and v.strip() for v in vals):
            return vals
    return None


LINK_MEDIA_DIR = os.path.join(DATA_DIR, "links", "media")
LINK_VIDEO_MAX_SECONDS = 1200   # 超过 20 分钟的视频不下画面（文件太大），只给文字结果


def _download_link_video(url: str, name: str, use_cookies: bool) -> str:
    """把视频画面下到本地（不超过 1080p，合成 mp4），供对话面板里边播边显示字幕。
    已下过同名文件就直接复用。失败只影响画面，不影响文字结果；返回本地路径或空串。"""
    try:
        import yt_dlp
    except Exception as e:
        _log_event("think", f"没装 yt-dlp，跳过画面下载：{e}", "video-finder")
        return ""
    os.makedirs(LINK_MEDIA_DIR, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_\-]+", "_", name).strip("_")[:60] or "video"
    done = os.path.join(LINK_MEDIA_DIR, safe + ".mp4")
    if os.path.exists(done) and os.path.getsize(done) > 1024:
        return done
    tmpl = os.path.join(LINK_MEDIA_DIR, safe + ".%(ext)s")
    opts = {
        "format": "bv*[height<=1080]+ba/b[height<=1080]/b",
        "outtmpl": tmpl,
        "merge_output_format": "mp4",
        "quiet": True, "no_warnings": True, "noplaylist": True, "noprogress": True,
        "retries": 3, "fragment_retries": 3, "socket_timeout": 30,
        "http_headers": {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                         "Referer": "https://www.douyin.com/" if use_cookies else "https://www.bilibili.com/"},
    }
    if use_cookies:
        opts["cookiesfrombrowser"] = ("edge", None, None, None)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(url, download=True)
    except Exception as e:
        _log_event("think", f"视频画面下载失败（不影响文字结果）：{str(e)[:90]}", "video-finder")
        return ""
    for ext in ("mp4", "mkv", "webm"):
        p = os.path.join(LINK_MEDIA_DIR, f"{safe}.{ext}")
        if os.path.exists(p) and os.path.getsize(p) > 1024:
            return p
    return ""


def _video_finder_link(url: str, translate: bool = True, target: str = "zh") -> dict:
    """指定链接 → 下载 → 逐段识别语种转写 → 摘要 → 只翻译外语段并配中文语音 → 画面与上述并行 → 存档。"""
    try:
        r = requests.post(VIDEO_FINDER_BASE + "/api/link", json={"url": url}, timeout=1800)
        data = r.json()
    except Exception as e:
        return {"ok": False, "error": f"调用视频筛选器失败：{e}（它可能没开，端口 8765）"}
    if not isinstance(data, dict):
        return {"ok": False, "error": "视频筛选器返回了无法识别的内容"}
    if not data.get("ok"):
        return data
    # 画面下载和「翻译 + 配音」互不依赖，各开一个线程同时跑，省等待时间
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        dur = int(data.get("duration_s") or 0)
        if dur <= LINK_VIDEO_MAX_SECONDS:   # 时长未知(0)也试着下
            vf = ex.submit(_download_link_video, url, str(data.get("id") or ""), "douyin.com" in url)
        else:
            vf = None
            data["video_note"] = "视频超过 20 分钟，没有下载画面，只提供文字结果"

        def _translate_and_dub():
            out = _translate_link_result(data, target or "zh") if translate else data
            if out.get("translated"):
                _dub_link_segments(out, str(data.get("id") or ""))
            return out

        ft = ex.submit(_translate_and_dub)
        if vf is not None:
            try:
                path = vf.result()
            except Exception as e:
                path = ""
                _log_event("think", f"视频画面下载异常：{str(e)[:80]}", "video-finder")
            data["video_path"] = path
        try:
            data = ft.result()
        except Exception as e:
            data["translated"] = False
            data["translate_note"] = f"翻译失败：{e}"
    # 外语段翻成中文后，原文里的外语内容摘要模型没读懂，用翻译后的全文重做一次总结
    if data.get("foreign_segments") and data.get("transcript"):
        try:
            _resummarize_link(data)
        except Exception as e:
            _log_event("think", f"翻译后重做总结失败，保留原总结：{str(e)[:80]}", "translator")
    data["saved_path"] = _save_link_result(data, url)
    return data


TTS_VOICE = "zh-CN-XiaoxiaoNeural"      # 微软神经网络中文女声（edge-tts）；连不上时退回 Windows 自带语音
TTS_VOICES = {"zh": "zh-CN-XiaoxiaoNeural", "en": "en-US-AvaNeural", "ja": "ja-JP-NanamiNeural",
              "ko": "ko-KR-SunHiNeural", "yue": "zh-CN-XiaoxiaoNeural"}
LINK_TTS_MAX = 300                       # 一条视频最多配音这么多段


def _tts_one(text: str, out_path: str, voice: str) -> bool:
    """把一句话合成语音文件。先试 edge-tts，失败再用 Windows 自带语音。"""
    try:
        import asyncio
        import edge_tts

        async def _run():
            await edge_tts.Communicate(text, voice, rate="+0%").save(out_path)

        asyncio.run(_run())
        if os.path.isfile(out_path) and os.path.getsize(out_path) > 500:
            return True
    except Exception as e:
        _log_event("think", f"edge-tts 不可用，改用系统语音：{str(e)[:60]}", "tts")
    try:
        import subprocess

        wav = os.path.splitext(out_path)[0] + ".wav"
        safe = text.replace("'", "''")
        ps = ("Add-Type -AssemblyName System.Speech; $s=New-Object System.Speech.Synthesis.SpeechSynthesizer; "
              f"$s.SetOutputToWaveFile('{wav}'); $s.Speak('{safe}'); $s.Dispose()")
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=120)
        if os.path.isfile(wav) and os.path.getsize(wav) > 500:
            return True
    except Exception as e:
        _log_event("think", f"系统语音合成失败：{str(e)[:60]}", "tts")
    return False


def _dub_link_segments(data: dict, video_id: str) -> None:
    """给翻译过的外语段各合成一段中文语音，文件放 links/media，字幕段里记下文件名，播放器按时间点放。"""
    import concurrent.futures

    os.makedirs(LINK_MEDIA_DIR, exist_ok=True)
    voice = TTS_VOICES.get(str(data.get("translate_target") or "zh").lower(), TTS_VOICE)
    segs = [s for s in (data.get("segments") or []) if s.get("dub") and str(s.get("text") or "").strip()]
    segs = segs[:LINK_TTS_MAX]
    if not segs:
        return
    t0 = time.time()
    _log_event("task", f"给 {len(segs)} 段外语译文配中文语音（{voice}）", "tts")
    base = re.sub(r"[^0-9A-Za-z_-]+", "", video_id) or "link"
    files = [f"{base}_tts_{i}.mp3" for i in range(len(segs))]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        oks = list(ex.map(lambda a: _tts_one(str(a[0].get("text")), os.path.join(LINK_MEDIA_DIR, a[1]), voice),
                          zip(segs, files)))
    for s, f, ok in zip(segs, files, oks):
        if ok:
            s["tts"] = f if os.path.isfile(os.path.join(LINK_MEDIA_DIR, f)) else f[:-4] + ".wav"
    data["dub_count"] = sum(1 for x in oks if x)
    data["dub_voice"] = voice
    data["dub_elapsed_s"] = round(time.time() - t0, 1)
    _log_event("task", f"配音完成 {data['dub_count']}/{len(segs)} 段，用时 {data['dub_elapsed_s']} 秒", "tts")


def _resummarize_link(data: dict) -> None:
    """用翻译后的转写全文重做总结/要点（原来那次总结是在翻译之前做的，外语部分模型没读懂）。"""
    model = ROLE_MODELS.get("smart") or MODEL
    prompt = ("下面是一条视频的标题、简介和语音转写全文（外语部分已译成中文）。只依据材料输出 JSON，键名固定："
              '{"summary": "150~250字，讲清全片在说什么、发生了什么、结论是什么", '
              '"points": ["3~6条具体要点，保留人名、数值、时间"], "steps": ["按时间顺序列出事件经过；没有就留空数组"]}'
              "。不要编造，全部使用简体中文。\n"
              f"标题：{str(data.get('title') or '')[:200]}\n"
              f"简介：{str(data.get('desc') or '')[:600]}\n"
              f"转写全文：\n{str(data.get('transcript') or '')[:12000]}")
    raw = _ollama_generate(prompt, model, as_json=True)
    try:
        obj = json.loads(raw)
    except Exception:
        m = re.search(r"\{.*\}", raw or "", re.S)
        obj = json.loads(m.group(0)) if m else {}
    if isinstance(obj, dict) and obj.get("summary"):
        data["summary_before_translation"] = data.get("summary") or ""
        data["summary"] = str(obj["summary"])
        if isinstance(obj.get("points"), list) and obj["points"]:
            data["points"] = [str(x) for x in obj["points"]]
        if isinstance(obj.get("steps"), list) and obj["steps"]:
            data["steps"] = [str(x) for x in obj["steps"]]
        data["summary_model"] = model


def _format_link_answer(res: dict, url: str) -> str:
    """把单链接结果压成对话气泡里的文字：全文在 saved_path 那份 md 里。"""
    dur = int(res.get("duration_s") or 0)
    head = [f"《{res.get('title') or url}》"]
    if res.get("author"):
        head.append(f"作者 {res['author']}")
    head.append(f"时长 {dur // 60} 分 {dur % 60:02d} 秒")
    if res.get("transcribe_device"):
        head.append(f"转写设备 {res['transcribe_device']}")
    if res.get("truncated"):
        head.append("超过 30 分钟，只处理了前 30 分钟")
    lines = [" · ".join(head)]
    if res.get("note"):
        lines.append(f"注意：{res['note']}")
    if res.get("summary"):
        lines.append("\n【总结】" + res["summary"])
    for key, title in (("points", "要点"), ("steps", "步骤")):
        if res.get(key):
            lines.append(f"\n【{title}】")
            lines += [f"{i}. {x}" for i, x in enumerate(res[key], 1)]
    tr = res.get("transcript") or ""
    if res.get("video_path") and res.get("segments"):
        dubbed = [s for s in res["segments"] if s.get("tts")]
        if dubbed:
            lines.append(f"\n【外语段 · 已翻译并由 AI 配音】共 {len(dubbed)} 段，播放到对应时间点会自动读译文")
            lines += [f"{int(float(s.get('start') or 0)) // 60:02d}:{int(float(s.get('start') or 0)) % 60:02d} "
                      f"{s.get('text_original') or ''}\n    → {s.get('text') or ''}" for s in dubbed[:40]]
            if len(dubbed) > 40:
                lines.append(f"……另有 {len(dubbed) - 40} 段，见下方视频")
            lines.append("其余中文段字幕随下方视频同步显示。")
        else:
            lines.append("\n【字幕】全文随下方视频同步显示，这里不再重复")
    elif tr:
        lines.append(f"\n【{'译文' if res.get('translated') else '转写'}】（共 {len(tr)} 字，这里只放前 1200 字）")
        lines.append(tr[:1200] + ("\n……" if len(tr) > 1200 else ""))
    if res.get("translated"):
        lines.append(f"\n（已翻译成{_LANG_NAMES.get(res.get('translate_target'), '目标语言')}，"
                     f"模型 {res.get('translate_model')}，用时 {res.get('translate_elapsed_s')} 秒）")
    elif res.get("translate_note"):
        lines.append(f"\n（{res['translate_note']}）")
    if res.get("saved_path"):
        lines.append(f"\n完整结果已存：{res['saved_path']}")
    if res.get("video_path"):
        lines.append("视频画面在下方，点播放后字幕会跟着画面同步显示。"
                     + ("播放到外语段时会压低原声，自动读出中文译文。" if res.get("dub_count") else ""))
    elif res.get("video_note"):
        lines.append(f"\n（{res['video_note']}）")
    return "\n".join(lines)


def _video_finder_search(keyword: str, total: int = 5, platforms: list | None = None) -> dict:
    """让视频筛选器按关键词搜多平台内容（POST /api/search），返回统计。"""
    try:
        body = {"keyword": keyword, "total": total}
        if platforms:
            body["platforms"] = platforms
        r = requests.post(VIDEO_FINDER_BASE + "/api/search", json=body, timeout=180)
        data = r.json()
        return data if isinstance(data, dict) else {"ok": False, "error": "响应异常"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------------------
# 工具调度：让本地模型能「动手」操作本机程序（白名单 + 安全兜底）
#   第 1 档：打开/关闭程序、打开网址
#   第 2 档：按快捷键、输入文字（只在刚打开/指定的程序窗口里输入）
# 所有能让模型调用的程序都必须在 apps.json 白名单里，避免它乱开乱关。
# ---------------------------------------------------------------------------
APPS_CONFIG_PATH = os.path.join(DATA_DIR, "apps.json")
APP_DEFAULTS = {
    "记事本": "notepad.exe",
    "计算器": "calc.exe",
    "画图": "mspaint.exe",
    "资源管理器": "explorer.exe",
    "任务管理器": "taskmgr.exe",
    "命令提示符": "cmd.exe",
    "浏览器": "msedge.exe",
    "设置": "ms-settings:",
    "截图工具": "ms-screenclip:",
    "微信": "WeChat.exe",
    "QQ": "QQ.exe",
}

# 触发「这可能是操作电脑」的关键词：命中才去问模型，避免每句话都多调一次
_TOOL_SIGNALS = ("打开", "启动", "运行", "关闭", "退出", "输入", "打上", "键入",
                 "快捷键", "按一下", "按下", "网址", "网页", "浏览器", "记事本",
                 "计算器", "资源管理器", "任务管理器", "微信", "qq",
                 "实体", "第二实体", "模型实体", "小实体", "指向", "瞄准")


def _load_apps() -> dict:
    """读取程序白名单：内置常用程序 + apps.json 里用户自己加的（后者优先）。"""
    apps = dict(APP_DEFAULTS)
    if os.path.exists(APPS_CONFIG_PATH):
        try:
            with open(APPS_CONFIG_PATH, "r", encoding="utf-8") as f:
                extra = json.load(f)
            if isinstance(extra, dict):
                for k, v in extra.items():
                    if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                        apps[k.strip()] = v.strip()
        except Exception:
            pass
    return apps


def _norm_app(name: str) -> str:
    """把「记事本窗口」「运行框」这类说法还原成程序名（去掉窗口/程序/应用/框后缀）。"""
    n = (name or "").strip()
    for suf in ("窗口", "程序", "应用", "框"):
        if n.endswith(suf) and len(n) > len(suf):
            n = n[: -len(suf)]
    return n.strip()


def _match_app(name: str) -> tuple[str, str] | None:
    """把用户/模型说的程序名匹配到白名单条目，返回 (中文名, 启动目标)。"""
    apps = _load_apps()
    n = _norm_app(name)
    if not n:
        return None
    if n in apps:
        return n, apps[n]
    low = n.lower()
    for k, v in apps.items():
        if k.lower() == low:
            return k, v
    for k, v in apps.items():
        if (low and (low in k.lower() or k.lower() in low)) or low == os.path.splitext(os.path.basename(v))[0].lower():
            return k, v
    return None


def _launch_app(name: str) -> tuple[bool, str]:
    """按白名单启动程序（exe 或 ms-settings: 这类协议都能开）。"""
    hit = _match_app(name)
    if not hit:
        return False, f"「{name}」不在允许名单里。可用：" + "、".join(_load_apps().keys())
    label, target = hit
    try:
        os.startfile(target)  # noqa: SIM115  (Windows 专用，能开 exe 也能开协议)
        return True, f"已打开「{label}」"
    except Exception as e:
        return False, f"打开「{label}」失败：{e}"


def _close_app(name: str) -> tuple[bool, str]:
    """关闭白名单里的程序（按进程名 kill，未保存的内容会丢，所以只认白名单）。"""
    hit = _match_app(name)
    if not hit:
        return False, f"「{name}」不在允许名单里，不能关。"
    label, target = hit
    exe = os.path.basename(target)
    if not exe.lower().endswith(".exe"):
        return False, f"「{label}」不是普通程序，没法直接关。"
    try:
        r = subprocess.run(["taskkill", "/IM", exe, "/F"], capture_output=True,
                           text=True, timeout=15)
        if r.returncode == 0:
            return True, f"已关闭「{label}」"
        return False, f"关闭「{label}」失败（可能本来就没开）：" + (r.stderr.strip() or r.stdout.strip())
    except Exception as e:
        return False, f"关闭「{label}」失败：{e}"


def _open_url(url: str) -> tuple[bool, str]:
    """用默认浏览器打开网址（只允许 http/https）。"""
    u = (url or "").strip()
    if not u:
        return False, "没给网址。"
    if not u.lower().startswith(("http://", "https://")):
        u = "https://" + u
    try:
        os.startfile(u)
        return True, f"已用默认浏览器打开 {u}"
    except Exception as e:
        return False, f"打开网址失败：{e}"


# 快捷键名 -> Windows 虚拟键码
_VK = {
    "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B,
    "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B, "tab": 0x09,
    "space": 0x20, "backspace": 0x08, "delete": 0x2E, "insert": 0x2D,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
}


def _vk_of(key: str) -> int | None:
    """把单个按键名转成虚拟键码（支持字母、数字、F1~F12、常用功能键）。"""
    k = key.strip().lower()
    if not k:
        return None
    if k in _VK:
        return _VK[k]
    if len(k) == 1 and k.isalnum():
        return ord(k.upper())
    if k.startswith("f") and k[1:].isdigit() and 1 <= int(k[1:]) <= 12:
        return 0x6F + int(k[1:])
    return None


def _press_hotkey(keys: str) -> tuple[bool, str]:
    """按一个组合键，例如 ctrl+s、win+d、alt+tab（用 keybd_event 发系统级按键）。"""
    import ctypes
    parts = [p for p in re.split(r"[+\-\s]+", (keys or "").strip()) if p]
    codes = []
    for p in parts:
        vk = _vk_of(p)
        if vk is None:
            return False, f"不认识的按键：{p}"
        codes.append(vk)
    if not codes:
        return False, "没给按键。"
    user32 = ctypes.windll.user32
    try:
        for vk in codes:
            user32.keybd_event(vk, 0, 0, 0)
        for vk in reversed(codes):
            user32.keybd_event(vk, 0, 2, 0)
    except Exception as e:
        return False, f"按键失败：{e}"
    return True, f"已按下 {keys}"


def _type_text(text: str) -> tuple[bool, str]:
    """往当前焦点窗口输入文字（用 Unicode 注入，中文也能打，不占用剪贴板）。"""
    import ctypes
    from ctypes import wintypes

    if not text:
        return False, "没有要输入的内容。"

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                    ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]

    KEYEVENTF_UNICODE = 0x0004
    KEYEVENTF_KEYUP = 0x0002
    user32 = ctypes.windll.user32
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT

    def _send(ch: str) -> bool:
        if ch == "\n":
            vk = 0x0D
            user32.keybd_event(vk, 0, 0, 0)
            user32.keybd_event(vk, 0, 2, 0)
            return True
        code = ord(ch)
        sent = 0
        for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
            inp = INPUT(type=1)
            inp.u.ki = KEYBDINPUT(wVk=0, wScan=code, dwFlags=flags, time=0, dwExtraInfo=None)
            sent = user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        return sent == 1

    try:
        ok_count = 0
        for ch in text:
            if _send(ch):
                ok_count += 1
            time.sleep(0.01)
        if ok_count == 0:
            return False, "系统拒绝了键盘注入（SendInput 未生效）"
    except Exception as e:
        return False, f"输入失败：{e}"
    return True, f"已输入 {len(text)} 个字"


def _window_identity_text(hwnd) -> str:
    """窗口身份串（小写）：标题 + 窗口类名 + 进程 exe 名，用空格拼接。

    只匹配标题不够：Edge 的标题是网页标题，不含“浏览器/msedge”，
    但它的进程名是 msedge.exe、窗口类是 Chrome_WidgetWin_1，可以稳定认出。
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    parts: list[str] = []
    try:
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        n = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
        if n > 0:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetWindowTextW(wintypes.HWND(hwnd), buf, n + 1)
            if buf.value:
                parts.append(buf.value)
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        if user32.GetClassNameW(wintypes.HWND(hwnd), cls, 256) and cls.value:
            parts.append(cls.value)
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        if pid.value:
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            hproc = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
            if hproc:
                try:
                    path_buf = ctypes.create_unicode_buffer(1024)
                    size = wintypes.DWORD(1024)
                    kernel32.QueryFullProcessImageNameW.argtypes = [
                        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
                    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
                    if kernel32.QueryFullProcessImageNameW(hproc, 0, path_buf, ctypes.byref(size)) and path_buf.value:
                        parts.append(os.path.basename(path_buf.value))
                finally:
                    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                    kernel32.CloseHandle(hproc)
    except Exception:
        pass
    return " ".join(p for p in parts if p).lower()


def _activate_window(keywords: str | list[str]) -> bool:
    """按窗口标题 / 窗口类 / 进程名把目标窗口切到前台，并确认它真的到了前台。"""
    import ctypes
    from ctypes import wintypes

    if isinstance(keywords, str):
        kws = [keywords]
    else:
        kws = [k for k in keywords if k]
    kws = [k.strip().lower() for k in kws if k and k.strip()]
    if not kws:
        return False
    user32 = ctypes.windll.user32
    found: list[int] = []

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        ident = _window_identity_text(hwnd)
        if ident and any(k in ident for k in kws):
            found.append(hwnd)
            return False          # 找到第一个就停
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        if not found:
            return False
        hwnd = found[0]
        user32.ShowWindow(hwnd, 9)          # SW_RESTORE
        try:
            user32.SwitchToThisWindow(hwnd, True)
        except Exception:
            pass
        # 先轻按一下 Alt，绕过 Windows 的前台窗口抢占限制
        try:
            user32.keybd_event(0x12, 0, 0, 0)
            user32.SetForegroundWindow(hwnd)
            user32.keybd_event(0x12, 0, 2, 0)
        except Exception:
            pass
        user32.GetForegroundWindow.restype = wintypes.HWND
        for _ in range(4):
            time.sleep(0.15)
            if int(user32.GetForegroundWindow() or 0) == int(hwnd):
                return True
        return False
    except Exception:
        return False


def _foreground_title() -> str:
    """取当前前台窗口标题（小写）。拿不到就返回空串。"""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    try:
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        n = user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW(wintypes.HWND(hwnd), buf, n + 1)
        return (buf.value or "").lower()
    except Exception:
        return ""


def _foreground_matches(keywords: str | list[str]) -> bool:
    """当前前台窗口的身份（标题/窗口类/进程名）是否命中任一关键词（输入前安全确认）。"""
    import ctypes
    from ctypes import wintypes

    if isinstance(keywords, str):
        kws = [keywords]
    else:
        kws = [k for k in keywords if k]
    kws = [k.strip().lower() for k in kws if k and k.strip()]
    if not kws:
        return False
    try:
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        ident = _window_identity_text(hwnd)
        return bool(ident) and any(k in ident for k in kws)
    except Exception:
        return False


# 已保存文档的扩展名：往这类窗口里输入会改到用户文件，必须拦住
_DOC_EXT = re.compile(r"\.(txt|md|docx?|xlsx?|pptx?|json|py|js|html?|css|csv|log|ini|bat|ps1|zip|pdf)\b", re.I)


def _typing_target_ok(keywords: str | list[str]) -> tuple[bool, str]:
    """确认前台是目标程序、且不是已保存的文档。返回 (能否输入, 原因)。"""
    if not _foreground_matches(keywords):
        return False, "前台不是要操作的程序"
    title = _foreground_title()
    if _DOC_EXT.search(title):
        return False, f"当前是已保存的文档（{title}），为免改坏你的文件，先不输入"
    return True, ""


def _window_keywords(app: str) -> list[str]:
    """给某个程序生成「可能的窗口标题」候选：中文名 + exe 名（如 记事本/notepad）。"""
    hit = _match_app(app)
    if not hit:
        return [_norm_app(app)]
    label, target = hit
    base = os.path.splitext(os.path.basename(target))[0]
    cands = [label, base]
    if base.lower() == "notepad":
        cands.append("记事本")
    return [c for c in cands if c]


def _understand_tool(prompt: str, hist_text: str, model: str) -> dict | None:
    """判断这句话是不是要「操作本机程序」，并抽出参数。不是则返回 None。"""
    sys_prompt = (
        "你是电脑操作意图识别器。判断用户是否在要求操作本机程序或 3D 场景里的模型实体，并抽参数。\n"
        "action 只可能是：launch（打开/启动程序）、close（关闭程序）、open_url（打开网址）、"
        "hotkey（按快捷键）、type（向指定程序输入文字）、"
        "entity_move（让模型实体飞到某张卡片前方并指向它）、entity_aim（只改变模型实体指向）、"
        "entity_stop（让模型实体停下）、entity_state（查看模型实体和卡片列表）、none（不是操作电脑）。\n"
        "- launch：app 填程序名（如\"记事本\"）；如果还要输入内容，text 填要输入的文字。\n"
        "- 如果一句话里既让「打开程序」又让「写/输入内容」，用 launch，并把内容放进 text。\n"
        "- close：app 填要关的程序名。\n"
        "- open_url：url 填网址。\n"
        "- hotkey：keys 填组合键，如 ctrl+s、win+d。\n"
        "- type：只用于程序本来就已经开着、要往里输入的情况；app 填目标程序名，text 填内容。\n"
        "- entity_move / entity_aim：card 填 0-based 卡片序号（用户说\"第 N 张\"时填 N-1）；"
        "如果说的是标题（如\"夸克\"\"AI 调度\"），title 填标题关键词，card 留 -1；card 和 title 都没有就留空。\n"
        "- entity_stop：不需要参数。\n"
        "- 只是在聊天、问问题、或让另一套系统干活时，一律 none。\n"
        "只输出一个 JSON：{\"action\":\"launch|close|open_url|hotkey|type|entity_move|entity_aim|entity_stop|entity_state|none\","
        "\"app\":\"\",\"text\":\"\",\"keys\":\"\",\"url\":\"\",\"card\":-1,\"title\":\"\"}"
    )
    if hist_text:
        sys_prompt += f"\n\n对话历史：\n{hist_text}"
    sys_prompt += f"\n\n用户最新一句话：{prompt}"
    try:
        body = {"model": model, "prompt": sys_prompt, "stream": False,
                "format": "json", "keep_alive": "24h"}
        if "qwen3" in (model or ""):
            body["think"] = False
        r = requests.post(OLLAMA_BASE + "/api/generate", json=body, timeout=300)  # 意图识别可能撞上模型冷启动（首次加载进显存），给足 5 分钟，避免 ReadTimeout
        r.raise_for_status()
        data = _extract_json((r.json().get("response") or "").strip()) or {}
        action = (data.get("action") or "none").strip().lower()
        if action not in ("launch", "close", "open_url", "hotkey", "type",
                          "entity_move", "entity_aim", "entity_stop", "entity_state"):
            return None
        card = data.get("card")
        try:
            card = int(card) if card is not None and str(card).strip() != "" else None
        except Exception:
            card = None
        return {"action": action, "app": (data.get("app") or "").strip(),
                "text": data.get("text") or "", "keys": (data.get("keys") or "").strip(),
                "url": (data.get("url") or "").strip(),
                "card": card, "title": (data.get("title") or "").strip()}
    except Exception as e:
        code, short = _classify_ollama_error(e)
        _log_error(code, model, f"工具意图识别失败（{short}）：{e}", "dispatcher", "ollama")
        return None


def _execute_tool(tc: dict) -> tuple[bool, str]:
    """执行一个工具调用，返回 (是否成功, 给用户看的结果文字)。"""
    action = (tc.get("action") or "").strip().lower()
    app = (tc.get("app") or "").strip()
    text = tc.get("text") or ""
    if action == "launch":
        if not app:
            return False, "没说要打开哪个程序。"
        ok, msg = _launch_app(app)
        if ok and text:
            time.sleep(1.8)          # 等窗口起来（UWP 应用启动更慢）
            kws = _window_keywords(app)
            # 只有确认前台确实是这个程序才输入，避免文字跑到别的窗口里
            if not _foreground_matches(kws) and not _activate_window(kws):
                return ok, msg + "；但没能切换到它的窗口，怕输错地方，文字先没输入。"
            time.sleep(0.3)
            safe, why = _typing_target_ok(kws)
            if not safe:
                return ok, msg + "；" + why + "。"
            tok, tmsg = _type_text(text)
            msg += "，" + tmsg if tok else "，但输入失败：" + tmsg
        return ok, msg
    if action == "close":
        return _close_app(app)
    if action == "open_url":
        return _open_url(tc.get("url") or "")
    if action == "hotkey":
        return _press_hotkey(tc.get("keys") or "")
    if action == "type":
        if not text:
            return False, "没有要输入的内容。"
        if app:
            kws = _window_keywords(app)
            if not _activate_window(kws):
                # 程序没开就先帮它开起来，再往里输入（对应「打开X并写上…」这种说法）
                ok, msg = _launch_app(app)
                if not ok:
                    return False, f"没找到「{_norm_app(app)}」的窗口，先不输入了。"
                time.sleep(1.5)
                if not _activate_window(kws):
                    return False, msg + "；但没能切换到它的窗口，怕输错地方，文字先没输入。"
            if not _foreground_matches(kws):
                return False, "前台不是「" + app + "」，怕输错地方，文字先没输入。"
            safe, why = _typing_target_ok(kws)
            if not safe:
                return False, why + "。"
            time.sleep(0.2)
        return _type_text(text)
    if action == "entity_state":
        return True, _entity_state_text()
    if action == "entity_move":
        card = tc.get("card")
        if card is not None and card < 0:
            card = None
        res = _tool_entity_move(card, tc.get("title") or "")
        return (not res.startswith(("PaperSpace", "没找到", "没指定", "card ", "没有卡片", "模型实体移动指令"))), res
    if action == "entity_aim":
        card = tc.get("card")
        res = _tool_entity_aim(card, tc.get("title") or "")
        return (not res.startswith(("PaperSpace", "没找到", "没指定", "card ", "没有卡片", "模型实体指向指令"))), res
    if action == "entity_stop":
        res = _tool_entity_stop()
        return (not res.startswith("实体桥")), res
    return False, "没听懂要操作什么。"


INTENT_LOG_PATH = os.path.join(DATA_DIR, "intent.log")
INTENT_LOG_MAX_BYTES = 5 * 1024 * 1024   # 单文件上限 5MB，超了就滚成 .1（只留一份备份）


def _log_intent(tag: str, model: str, ms: float, raw: str, ok: bool) -> None:
    """每次意图请求落一行日志（会话 id、模型、耗时、模型原始输出）。

    之前这类问题因为没存原文，只能靠"同输入复现"反推；落盘后可直接对账。
    写日志失败一律吞掉，不能因为日志把对话打断。
    注意：raw 是模型输出，可能带用户原话（如 keyword 字段）；本文件只在本地，
    没有任何 HTTP 路由暴露它，隧道进来的请求更是全部 403。
    """
    try:
        try:
            if os.path.getsize(INTENT_LOG_PATH) > INTENT_LOG_MAX_BYTES:
                os.replace(INTENT_LOG_PATH, INTENT_LOG_PATH + ".1")
        except OSError:
            pass
        line = json.dumps({
            "t": time.strftime("%Y-%m-%d %H:%M:%S"),
            "session": tag or "",
            "model": model,
            "ms": round(ms, 1),
            "ok": ok,
            "raw": (raw or "")[:4000],
        }, ensure_ascii=False)
        with open(INTENT_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _clarify_ask(intent: dict) -> str:
    """信息不足时反问用户的问句，固定模板生成。

    intent["assume"] 是模型对自己的第三人称复述（例如"用户想看与…"），
    透给用户会像一句没头没尾的怪话，所以这里一个字都不用，只取 keyword 做锚点。
    """
    kw = (intent.get("keyword") or "").strip()
    if kw:
        return f"你是想让我处理「{kw}」相关的事吗？不是的话，告诉我具体目标。"
    return "我想确认一下：你具体想让我做什么？一句话说清目标就行。"


def _understand_intent(prompt: str, hist_text: str, mems: list[str], model: str,
                       tag: str = "") -> dict | None:
    """用本地模型理解语义意图 + 抽参数（search/fetch/stop/chat）。失败返回 None，调用方走关键词兜底。"""
    sys_prompt = (
        "你是意图识别器。根据对话历史和用户最新一句话，判断意图并抽取参数。\n"
        "意图只可能是：search（搜索某主题的视频/内容）、follow（看关注更新/关注推荐）、fetch（不指定主题、拉一批推荐）、stop（结束/停止任务）、chat（普通聊天问答）。\n"
        "- search：用户想找/搜某主题的视频/内容 → keyword 填主题词，count 填数量（没说则 5），platforms 从 [\"bilibili\",\"zhihu\"] 里选（没说则全选）。\n"
        "  注意：只有用户明确「想看/找某主题的内容或视频」时才是 search；翻译、解释、写作、写代码、常识问答一律是 chat。\n"
        "- follow：用户想看关注的 UP 主 / 关注吧 / 抖音关注与热榜的更新 → keyword 留空，platforms 从 [\"bilibili_follow\",\"tieba\",\"douyin_follow\",\"douyin_hot\"] 里选（没说则都选）。\n"
        "- 结合历史理解省略：上句搜了 X，本句说\"再来 5 个\"，keyword 仍是 X。\n"
        "- 猜与问的规则：能合理推断就先推断（把推断写进 assume），不要动不动反问；\n"
        "  只有缺了关键信息、猜错代价很大（比如要动文件/删东西）时，才把 need_clarify 设 true 并在 assume 里写要问的问题。\n"
        "- simple：如果这是普通简单聊天问答（不需要拆多步、不需要联网、不需要写代码/看图/搜索），就 true；否则 false。\n"
        "- web：这句话需要最新/实时资料（新闻、价格、天气、版本、人物近况、今天发生的事）就 true，否则 false；\n"
        "  web_query 填适合搜索引擎的短关键词。\n"
        "- confidence：你对意图判断的把握，0~1 的小数（拿不准就给低分）。\n"
        "只输出一个 JSON，不要解释：\n"
        '{"intent":"search|follow|fetch|stop|chat","keyword":"","count":5,"platforms":["bilibili_follow","tieba","douyin_follow","douyin_hot"],"simple":false,"web":false,"web_query":"","assume":"","need_clarify":false,"confidence":0.8}'
    )
    if hist_text:
        sys_prompt += f"\n\n对话历史：\n{hist_text}"
    if mems:
        sys_prompt += "\n\n相关记忆：\n" + "\n".join(f"- {m}" for m in mems)
    sys_prompt += f"\n\n用户最新一句话：{prompt}"
    try:
        # 意图识别是分类任务，不需要创造性：温度 0 → 贪心解码，同一输入稳定同一结果。
        # 采样参数必须放在 options 里，放顶层会被 Ollama 忽略。
        body = {"model": model, "prompt": sys_prompt, "stream": False, "format": "json",
                "keep_alive": "24h", "options": {"temperature": 0}}
        if "qwen3" in (model or ""):
            body["think"] = False
        _t0 = time.time()
        r = requests.post(OLLAMA_BASE + "/api/generate", json=body, timeout=300)  # 意图识别可能撞上模型冷启动（首次加载进显存），给足 5 分钟，避免 ReadTimeout
        r.raise_for_status()
        raw_text = (r.json().get("response") or "").strip()
        _log_intent(tag, model, (time.time() - _t0) * 1000, raw_text, True)
        data = _extract_json(raw_text) or {}
        it = (data.get("intent") or "").strip().lower()
        if it not in ("search", "follow", "fetch", "stop", "chat"):
            return None
        try:
            cnt = int(data.get("count") or 5)
        except (TypeError, ValueError):
            cnt = 5
        plats = data.get("platforms")
        if not isinstance(plats, list):
            plats = None
        try:
            conf = float(data.get("confidence", 1.0))
        except (TypeError, ValueError):
            conf = 1.0
        return {"intent": it, "keyword": (data.get("keyword") or "").strip(),
                "count": max(1, min(cnt, 50)), "platforms": plats,
                "simple": bool(data.get("simple", False)),
                "web": bool(data.get("web", False)),
                "web_query": (data.get("web_query") or "").strip(),
                "assume": (data.get("assume") or "").strip(),
                "need_clarify": bool(data.get("need_clarify", False)),
                "confidence": max(0.0, min(conf, 1.0))}
    except Exception as e:
        code, short = _classify_ollama_error(e)
        _log_intent(tag, model, 0.0, f"{type(e).__name__}: {e}", False)
        _log_error(code, model, f"意图识别失败，走关键词兜底（{short}：{e}）", "dispatcher", "ollama")
        print(f"[intent] 语义理解失败，走关键词兜底：{e}")
        return None


def _extract_json(text: str) -> dict | None:
    """容错解析模型返回的 JSON（qwen 有时会包一层 markdown 代码块）。"""
    try:
        return json.loads(text)
    except Exception:
        pass
    s, e = text.find("{"), text.rfind("}")
    if s >= 0 and e > s:
        try:
            return json.loads(text[s:e + 1])
        except Exception:
            pass
    return None


# ---------------------------------------------------------------------------
# 3D 点阵正方体：规模解析（本地模型，温度0）+ 连通性判定（纯代码，不交给模型猜）
# ---------------------------------------------------------------------------
_GRID_MAX = 16   # 单方向最大点数；16³=4096 个点，前端点云渲染可流畅操作
_GRID_MAX_TOTAL = _GRID_MAX ** 3
_GRID_ANALYZE_MAX = 64   # 分析接口的索引上限：圆柱的径向分段/高度环数可比立方体大


# 几何类型表：新增几何体只往这里加一项，参数校验、下限/上限、前端 type 分发都跟着走。
_GEOMETRY_TYPES: dict[str, dict] = {
    "cube": {
        "label": "点阵正方体",
        "priority": 0,
        "keywords": ("正方体", "立方体", "立方", "方块", "点阵", "cube", "box"),
        "params": {
            "nx": {"kind": "int", "min": 1, "max": _GRID_MAX, "default": 4},
            "ny": {"kind": "int", "min": 1, "max": _GRID_MAX, "default": 4},
            "nz": {"kind": "int", "min": 1, "max": _GRID_MAX, "default": 4},
        },
    },
    "cylinder": {
        "label": "圆柱点云",
        "priority": 10,
        "keywords": ("圆柱", "柱体", "cylinder"),
        "params": {
            "radius":   {"kind": "float", "min": 0.5,  "max": 16.0, "default": 2.0,
                         "labels": ("半径", "radius", "r")},
            "height":   {"kind": "float", "min": 0.5,  "max": 32.0, "default": 5.0,
                         "labels": ("高度", "高", "height", "h")},
            "segments": {"kind": "int",   "min": 3,    "max": 64,   "default": 16,
                         "labels": ("径向分段", "分段", "segments", "segment", "seg")},
            "x": {"kind": "float", "min": -16.0, "max": 16.0, "default": 0.0},
            "y": {"kind": "float", "min": -16.0, "max": 16.0, "default": 0.0},
            "z": {"kind": "float", "min": -16.0, "max": 16.0, "default": 0.0},
        },
    },
}


def _detect_geom_type(text: str) -> str:
    """按关键词判断几何类型；具体类型优先（如「点阵圆柱」判圆柱），认不出当正方体。"""
    low = (text or "").lower()
    best, best_score = "cube", -1
    for name, spec in _GEOMETRY_TYPES.items():
        for kw in spec.get("keywords", ()):
            if str(kw).lower() in low:
                score = int(spec.get("priority", 0)) * 100 + len(str(kw))
                if score > best_score:
                    best, best_score = name, score
    return best


def _clamp_one(v, spec: dict) -> tuple:
    """按表里的 min/max 校验一个参数，返回 (值, 是否被上下限校正)。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        f = float(spec["default"])
    lo, hi = float(spec["min"]), float(spec["max"])
    capped = f < lo or f > hi
    f = min(hi, max(lo, f))
    if spec.get("kind") == "int":
        return int(round(f)), capped
    return round(f, 3), capped


def _resolve_cylinder(text: str) -> dict:
    """圆柱参数解析：半径/高度/径向分段/位置，全部按表校验下限与上限。"""
    spec = _GEOMETRY_TYPES["cylinder"]
    t = text or ""
    raw: dict[str, str] = {}

    # 带标签的参数，如「半径3 高6 径向分段24」
    for name, ps in spec["params"].items():
        labels = ps.get("labels") or ()
        if not labels:
            continue
        pat = r"(?:" + "|".join(re.escape(x) for x in labels) + r")\s*[=:：]?\s*(-?\d+(?:\.\d+)?)"
        m = re.search(pat, t, re.I)
        if m:
            raw[name] = m.group(1)

    # 位置：位置(1,2,3) / 中心 1,2,3
    m = re.search(
        r"(?:位置|中心|position|center)\s*[=:：]?\s*[\(（]?\s*"
        r"(-?\d+(?:\.\d+)?)\s*[,，\s]\s*(-?\d+(?:\.\d+)?)\s*[,，\s]\s*(-?\d+(?:\.\d+)?)",
        t, re.I)
    if m:
        raw["x"], raw["y"], raw["z"] = m.groups()

    # 简写：圆柱 3×6×24 / 圆柱 3 6 24（半径×高度×径向分段）
    body = re.sub(r"圆柱|柱体|cylinder", " ", t, flags=re.I).strip()
    m2 = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+)\s*", body)
    if not m2:
        m2 = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s+(\d+)\s*", body)
    if m2 and not raw:
        raw["radius"], raw["height"], raw["segments"] = m2.groups()

    given = bool(raw)
    params: dict = {}
    capped = False
    for name in ("radius", "height", "segments"):
        params[name], c = _clamp_one(raw.get(name, spec["params"][name]["default"]),
                                     spec["params"][name])
        capped = capped or c
    for name in ("x", "y", "z"):
        params[name], c = _clamp_one(raw.get(name, spec["params"][name]["default"]),
                                     spec["params"][name])
        capped = capped or c

    # 环数由高度决定（与前端保持同一公式），限定在分析接口上限内
    params["rings"] = max(2, min(_GRID_ANALYZE_MAX, int(round(params["height"])) + 1))
    requested = (f"圆柱 R{params['radius']} H{params['height']} "
                 f"分段{params['segments']} 位置({params['x']},{params['y']},{params['z']})")
    note = ""
    if capped:
        note = "圆柱参数超出范围，已按上下限校正：" + requested
    elif not given:
        note = "没识别到圆柱参数，已用默认值：" + requested
    return {
        "type": "cylinder",
        "label": spec["label"],
        "params": params,
        "nx": params["segments"], "ny": params["rings"], "nz": 1,
        "raw": "local",
        "capped": capped,
        "requested": requested,
        "note": note,
    }


def _resolve_geometry(text: str, force_type: str = "") -> dict:
    """几何入口：先定类型，再按类型解析参数（表驱动，前端按 type 分发渲染）。"""
    ft = (force_type or "").strip()
    gtype = ft if ft in _GEOMETRY_TYPES else _detect_geom_type(text)
    if gtype == "cylinder":
        return _resolve_cylinder(text)
    return _resolve_cube(text)


def _resolve_cube(text: str) -> dict:
    """旧的正方体尺寸解析，补上 type/params 供前端统一分发。"""
    out = _resolve_cube_raw(text)
    out["type"] = "cube"
    out["label"] = _GEOMETRY_TYPES["cube"]["label"]
    out["params"] = {"nx": out["nx"], "ny": out["ny"], "nz": out["nz"]}
    return out


def _resolve_cube_raw(text: str) -> dict:
    """把用户一句话解析成 {nx,ny,nz} 整数尺寸；解析失败/没听懂一律兜底 4×4×4。

    安全阀：三轴各限 16（总量 4096）。像「900×900×900」这种输入在这里就被截断，
    并回传 capped/requested/note，前端据此提示「已按上限生成」，
    绝不会按 7.29 亿点去建几何体。
    """
    t = (text or "").strip()
    out = {"nx": 4, "ny": 4, "nz": 4, "raw": "", "capped": False,
           "requested": "", "note": ""}
    if not t:
        return out

    def _cap_note(nums: list[int], capped: bool) -> str:
        if not capped:
            return ""
        total = nums[0] * nums[1] * nums[2]
        return (f"输入 {'×'.join(map(str, nums))} = {total:,} 个点，"
                f"超过上限 {_GRID_MAX}×{_GRID_MAX}×{_GRID_MAX}（{_GRID_MAX_TOTAL} 点），"
                f"已按上限生成。")

    # 纯数字格式（900x900x900 / 12×8×6 / 6）本地直接解析：快，且不会被模型误判
    m = re.fullmatch(r"\s*(\d+)\s*(?:[x×*]\s*(\d+)\s*(?:[x×*]\s*(\d+))?)?\s*", t)
    if m and (m.group(2) is None or m.group(3) is not None):
        nums = [int(g) for g in m.groups() if g is not None]
        if len(nums) == 1:
            nums = nums * 3
        out.update(nx=max(1, min(nums[0], _GRID_MAX)),
                   ny=max(1, min(nums[1], _GRID_MAX)),
                   nz=max(1, min(nums[2], _GRID_MAX)))
        out["requested"] = "×".join(map(str, nums))
        out["capped"] = any(n > _GRID_MAX for n in nums)
        out["raw"] = "local"
        out["note"] = _cap_note(nums, out["capped"])
        return out

    sys_prompt = (
        "你是 3D 点阵正方体的尺寸解析器。把用户对点阵规模的要求解析成三个正整数 nx、ny、nz"
        "（分别代表 X/Y/Z 三个方向的点数）。\n"
        "规则：\n"
        "- \"5×5×5\" 或 \"5x5x5\" → nx=5,ny=5,nz=5。\n"
        "- 只给总数的（如\"要80个点\"），就近分解成三个整数，尽量接近正方体。\n"
        "- 只给一个数的（如\"来 6\"），三个方向都取 6。\n"
        "- 没提规模、听不懂、或数字异常时，三个方向都取 4。\n"
        "只输出一个 JSON，不要解释：\n"
        '{"nx":4,"ny":4,"nz":4}'
    )
    sys_prompt += f"\n\n用户要求：{t}"
    try:
        body = {"model": INTENT_MODEL, "prompt": sys_prompt, "stream": False,
                "format": "json", "keep_alive": "24h", "options": {"temperature": 0}}
        if "qwen3" in (INTENT_MODEL or ""):
            body["think"] = False
        r = requests.post(OLLAMA_BASE + "/api/generate", json=body, timeout=120)
        r.raise_for_status()
        raw = (r.json().get("response") or "").strip()
        out["raw"] = raw
        data = _extract_json(raw) or {}

        def _dim(key: str) -> int:
            try:
                n = int(data.get(key))
            except (TypeError, ValueError):
                return 4
            return max(1, min(n, _GRID_MAX))

        out["nx"], out["ny"], out["nz"] = _dim("nx"), _dim("ny"), _dim("nz")
    except Exception as e:
        print(f"[grid] 规模解析失败，用默认 4×4×4：{e}")
    # 自然语言里出现超大数字（如「要 900 个点」）也算被截断，回传提示
    nums = [int(n) for n in re.findall(r"\d+", t)]
    if nums and max(nums) > _GRID_MAX:
        out["capped"] = True
        out["note"] = (f"输入里的 {max(nums)} 超过单轴上限 {_GRID_MAX}"
                       f"（最多 {_GRID_MAX_TOTAL} 点），已按 "
                       f"{out['nx']}×{out['ny']}×{out['nz']} 生成。")
    out["requested"] = "×".join(str(out[k]) for k in ("nx", "ny", "nz"))
    return out


def _analyze_grid(nx, ny, nz, selected, edges=None) -> dict:
    """判定连通性并算缺口。

    - 有 edges（前端「选点连线」的图）时：以连线为准做连通分量，
      并沿每条连线数出中间没被选中的格点（缺口）。
    - 没有 edges 时退回旧行为：选中点按六邻域（坐标差 1）判定。
    相邻/缺口都只认格点，纯代码算，不交给模型猜。
    """
    def _clamp(v):
        try:
            n = int(v)
        except (TypeError, ValueError):
            return 4
        return max(1, min(n, _GRID_ANALYZE_MAX))
    nx, ny, nz = _clamp(nx), _clamp(ny), _clamp(nz)

    def _parse(p):
        if isinstance(p, dict):
            xyz = p.get("x"), p.get("y"), p.get("z")
        elif isinstance(p, (list, tuple)) and len(p) >= 3:
            xyz = p[0], p[1], p[2]
        else:
            return None
        try:
            x, y, z = int(xyz[0]), int(xyz[1]), int(xyz[2])
        except (TypeError, ValueError):
            return None
        if 0 <= x < nx and 0 <= y < ny and 0 <= z < nz:
            return (x, y, z)
        return None

    sel: set[tuple[int, int, int]] = set()
    for p in (selected or []):
        q = _parse(p)
        if q is not None:
            sel.add(q)

    edge_list: list[tuple] = []
    for e in (edges or []):
        if not isinstance(e, (list, tuple)) or len(e) < 2:
            continue
        a, b = _parse(e[0]), _parse(e[1])
        if a in sel and b in sel and a != b:
            edge_list.append((a, b))

    parent = {p: p for p in sel}

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    if edge_list:
        # 以「选点连出来的图」为准：每条连线把两端并到一个分量
        for a, b in edge_list:
            union(a, b)
    else:
        # 旧行为：六邻域相邻才算连通
        for (x, y, z) in sel:
            for dx, dy, dz in ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)):
                nb = (x + dx, y + dy, z + dz)
                if nb in sel:
                    union((x, y, z), nb)

    comps: dict = {}
    for p in sel:
        comps.setdefault(find(p), []).append(p)
    components = sorted(comps.values(), key=len, reverse=True)

    # 连线缺口：沿连线逐格采样，中间没选中的格点
    gap_pts: set[tuple[int, int, int]] = set()
    gap_edges = 0
    for a, b in edge_list:
        dx, dy, dz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
        n = max(abs(dx), abs(dy), abs(dz))
        miss = set()
        for s in range(1, n):
            f = s / n
            p = (round(a[0] + dx * f), round(a[1] + dy * f), round(a[2] + dz * f))
            if p != a and p != b and p not in sel:
                miss.add(p)
        if miss:
            gap_edges += 1
            gap_pts |= miss

    total = nx * ny * nz
    missing: list[tuple] = []
    if total <= 200000:   # 大网格不枚举全部空洞，避免一次请求生成上百万个元组
        full = [(x, y, z) for x in range(nx) for y in range(ny) for z in range(nz)]
        missing = [p for p in full if p not in sel]

    return {
        "nx": nx, "ny": ny, "nz": nz,
        "total": total,
        "selected": len(sel),
        "edge_count": len(edge_list),
        "mode": "edges" if edge_list else "neighbors",
        "gap_edges": gap_edges,
        "gap_points": len(gap_pts),
        "component_count": len(components),
        "components": [
            {"id": i, "size": len(c),
             "points": [{"x": x, "y": y, "z": z} for x, y, z in c]}
            for i, c in enumerate(components)
        ],
        "missing_count": total - len(sel),
        "missing": [{"x": x, "y": y, "z": z} for x, y, z in missing],
    }


def web_search(query: str, max_results: int = 5) -> list[dict]:
    """用 Bing 联网搜索，返回 [{title, snippet, url}]。失败返回空列表。

    本地模型默认断网，这是它「睁眼看世界」的入口：搜到的资料会被拼进
    执行模型的 prompt，让模型基于实时网页内容回答，而不是只靠训练数据。
    """
    q = (query or "").strip()
    if not q:
        return []
    url = "https://www.bing.com/search?q=" + urllib.parse.quote(q) + "&setlang=zh-hans&count=20"
    try:
        r = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            timeout=15,
        )
        r.raise_for_status()
        text = r.text
    except Exception as e:
        print(f"[web] 搜索失败：{e}")
        return []

    results = []
    for block in re.findall(r'<li class="b_algo".*?</li>', text, re.S):
        title = ""
        m = re.search(r"<h2.*?</h2>", block, re.S)
        if m:
            title = _html.unescape(re.sub(r"<[^>]+>", "", m.group(0))).strip()
        link = ""
        m = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"', block, re.S)
        if m:
            link = m.group(1)
        snippet = ""
        m = re.search(r"<p[^>]*>.*?</p>", block, re.S)
        if m:
            snippet = _html.unescape(re.sub(r"<[^>]+>", "", m.group(0))).strip()
        if title:
            results.append({"title": title, "snippet": snippet, "url": link})
        if len(results) >= max_results:
            break
    return results


# 本地环境与现状：注入提示词，让模型知道本机有哪些模型、硬件、能力边界（用户要求"告诉它们"）
SELF_KNOWLEDGE = """【本地环境与现状】
你运行在用户个人电脑上：显卡 RTX 5070 Ti（16GB 显存）+ 64GB 内存。
可用模型（角色=模型）：
- smart/dispatcher = qwen3:8b：总控、判意图、日常问答（最稳最快，实测意图判断 8/8 准）
- pro = qwen3:14b-q4_K_M：深度思考、难题（更强但慢，按需用）
- code = qwen2.5-coder:14b：写代码、改脚本
- vision = qwen2.5vl:3b：看图、识别截图
- fast = qwen2.5:3b：只做打杂/短分类（判断力弱，别让它做关键判断）
- memory = bge-m3：记忆检索
你可以：聊天问答、按关键词搜视频、拉取视频、开关白名单程序、按快捷键、往程序输入文字、联网搜索、记住事实、看当前屏幕（用 vision 角色截屏识别画面）。
你的身体感知：每轮调度时会告诉你当前 GPU/CPU 温度、显存、利用率；GPU 过热（≥80°C）说明该慢点、别硬堆并发。
你可以向开发提需求：发现我（调度器）有 bug、流程不合理、或想加能力时，在回答末尾用「[需求] 问题：xxx；建议：xxx」的格式写，会被记录转给开发改进；你只提需求，不要自己改代码。
已知结论：8b/14b 判断稳；3b 会把普通问题误判成搜视频，所以关键判断只用 8b/14b；拿不准就反问，别瞎猜。"""


def _plan(dispatcher_model: str, prompt: str, mems: list[str]) -> tuple[list[dict], str, str, str]:
    """让主控模型把任务拆解成多步执行计划（多角色接力）。

    返回 (steps, summary_role, plan_reason, ask)：
    - steps：每步 {role, action, reason, web, query}，按依赖顺序执行。
    - summary_role：最后汇总所有步骤结果的角色名。
    - plan_reason：整体思路（一句话，给用户看）。
    - ask：任务信息不足时要反问用户的问题（不模糊则为空串）。
    - assume：信息不全但你选择先做时，用一句话写清你的理解（供回答前声明，允许用户纠正）。
    失败返回 ([], "", "", "", "")，由调用方走关键词兜底。
    """
    role_list = "；".join(f"{r}={m}" for r, m in ROLE_MODELS.items())
    mem_text = "\n".join(f"- {m}" for m in mems) if mems else "（暂无相关记忆）"
    sys_prompt = (
        f"你是本地 AI 调度员，负责把用户任务拆解成多步执行计划，并分派给合适的执行模型。\n"
        f"可选角色及其模型：{role_list}\n"
        f"角色含义：{role_hint_text()}\n\n"
        f"{SELF_KNOWLEDGE}\n"
        f"【你此刻的身体状态（实时硬件感知）】{_hw_status_text()}\n\n"
        f"你以前处理过的事（记忆）：\n{mem_text}\n\n"
        f"用户任务：{prompt}\n\n"
        f"把任务拆成 1~5 个步骤，按依赖顺序执行（上一步结果会自动喂给下一步）。\n"
        f"- 简单任务只需 1 步；复杂任务才拆多步（例如：先联网查资料 → 再写代码 → 最后汇总）。\n"
        f"- 需要实时资料时把 web 设 true 并给出精简 query 关键词；需要看图用 vision 角色。\n"
        f"- 最后指定一个 summary 角色来汇总所有步骤结果（一般用 smart 或 pro）。\n"
        f"- 猜与问的规则（很重要）：能合理假设就先假设、先干，把假设写进 assume（例如\"把「它」理解成上一条说的 X\"）；\n"
        f"  只有缺关键信息且一旦猜错代价很大（要删/要改、目标完全不明）时，才在 ask 里反问。不要动不动就反问。\n"
        f"- 只有用户目标真的完全看不懂、连大致方向都判断不了时，plan_reason 写\"没听懂\"且 steps 留空。\n\n"
        f"只输出一个 JSON，不要任何解释：{{\"plan_reason\":\"一句话整体思路\",\"summary\":\"汇总角色名\","
        f"\"ask\":\"信息不足时反问用户的问题(不需要则空串)\",\"assume\":\"你先按什么理解做的(没有则空串)\","
        f"\"steps\":[{{\"role\":\"角色名\",\"action\":\"这一步做什么(给用户看)\",\"reason\":\"为什么这样\","
        f"\"web\":false,\"query\":\"联网关键词(不需要联网填空串)\"}}]}}"
    )
    try:
        # 统一走 _ollama_generate：调度员是云端模型时自动走云端（json 模式），否则走本地
        raw = _ollama_generate(sys_prompt, dispatcher_model, as_json=True)
        data = _extract_json((raw or "").strip()) or {}
        steps = []
        for s in data.get("steps", []):
            if not isinstance(s, dict):
                continue
            role = (s.get("role") or "").strip()
            if role not in ROLE_MODELS:
                continue
            steps.append({
                "role": role,
                "action": (s.get("action") or "").strip(),
                "reason": (s.get("reason") or "").strip(),
                "web": bool(s.get("web", False)),
                "query": (s.get("query") or "").strip(),
            })
        summary = (data.get("summary") or "").strip()
        if summary not in ROLE_MODELS:
            summary = "smart"
        plan_reason = (data.get("plan_reason") or "").strip()
        ask = (data.get("ask") or "").strip()
        assume = (data.get("assume") or "").strip()
        if steps:
            return steps, summary, plan_reason, ask, assume
    except Exception as e:
        code, short = _classify_ollama_error(e)
        _log_error(code, dispatcher_model, f"拆解规划失败，走关键词兜底（{short}：{e}）", "dispatcher", "ollama")
        print(f"[dispatcher] 计划生成失败，走兜底：{e}")
    return [], "", "", "", ""


def _guess_role(prompt: str) -> str:
    """兜底：主控模型没给出合法角色时，用关键词粗分。"""
    p = (prompt or "").lower()
    if any(k in p for k in ("写", "代码", "函数", "编程", "debug", "脚本", "程序", "code", "bug")):
        return "code"
    if any(k in p for k in ("图片", "看图", "截图", "照片", "屏幕", "画面", "桌面", "image", "图")):
        return "vision"
    if any(k in p for k in ("摘要", "概括", "总结", "分类", "一句话", "关键词")):
        return "fast"
    return "smart"


def _looks_like_question(prompt: str) -> bool:
    """粗判是不是在问问题：决定「完全没解析出来」时要不要去联网兜底。"""
    p = (prompt or "").strip()
    if any(k in p for k in ("？", "?")):
        return True
    return any(k in p for k in ("什么", "怎么", "为什么", "如何", "哪", "吗", "是不是", "能不能", "多少", "谁", "几点"))


# 寒暄/纯应答：这种交给本地小脑快速回，没必要为一句「你好」去花云端钱
_TRIVIAL_CHAT = {
    "你好", "您好", "在吗", "在么", "在不在", "嗨", "hi", "hello", "早上好", "中午好",
    "下午好", "晚上好", "晚安", "谢谢", "多谢", "好的", "好", "嗯", "嗯嗯", "哦",
    "ok", "哈", "哈哈", "在", "收到", "明白了",
}


def _is_trivial_chat(prompt: str) -> bool:
    """是不是纯寒暄/极短废话（≤4 字或命中寒暄词）。"""
    p = (prompt or "").strip().strip("。！!？?~～，, ")
    return len(p) <= 4 or p.lower() in _TRIVIAL_CHAT


_HEAVY_Q_WORDS = ("深度", "详细", "原理", "架构", "设计", "论证", "论文", "方案", "对比", "区别",
                  "优缺点", "为什么", "如何实现", "分析一下", "解释一下", "算法", "重构")


def _cloud_brain_worthy(prompt: str) -> bool:
    """这轮该不该上「云端大脑」：默认本地，只有复杂/较长的正经问句才交给云端，避免什么都打云端。"""
    if not _cloud_ready():
        return False
    if _is_trivial_chat(prompt):
        return False
    if not _looks_like_question(prompt):
        return False
    p = (prompt or "").strip()
    return len(p) >= 80 or any(k in p for k in _HEAVY_Q_WORDS)


# 「这是一个任务」的信号词：命中就别当闲聊丢给小模型，要进调度分配
_TASK_WORDS = (
    "写", "代码", "函数", "脚本", "程序", "编程", "生成", "设计", "翻译", "解释",
    "总结", "概括", "分析", "方案", "计划", "实现", "帮我", "做个", "做一", "画个",
    "改一下", "优化", "重构", "调试", "部署",
)


def _looks_like_task(prompt: str) -> bool:
    """粗判是不是「要干活的任务」（写代码/写文章/翻译/总结等），而不是闲聊。"""
    p = (prompt or "").lower()
    return any(k in p for k in _TASK_WORDS)


# 「对比」意图词：用户想拿记忆里的历史/多套方案做比较，而不是只回当前这一句
_COMPARE_WORDS = (
    "对比", "比较", "相比", "区别", "差异", "不同", "变化", "之前", "上次",
    "以前", "原先", "原来", "哪个好", "优劣", "有什么改变", "改进了",
    "进步", "退步", "一样吗", "一致吗", "更好了吗", "vs", "VS",
)


def _looks_like_compare(prompt: str) -> bool:
    """粗判是不是「对比」类请求：要从记忆里拉出历史/多方案来比。"""
    p = (prompt or "").strip()
    if not p:
        return False
    return any(w in p for w in _COMPARE_WORDS)


# 「想找内容」的语境词：意图器把普通问答误判成搜索时，用这个把关
_SEARCH_WORDS = ("搜", "找", "看看有没有", "来点", "来个", "推荐", "视频", "内容",
                 "更新", "热门", "热搜", "帖子", "吧", "博主", "up主", "素材")

# 没有实际意义的「主题词」：命中这些说明用户没说清想搜什么
_GENERIC_KW = ("有用的", "好看的", "好玩的", "有趣的", "一些", "几个", "推荐",
               "视频", "内容", "东西", "相关", "热门", "好的")


def _clean_search_keyword(kw: str) -> str:
    """把「推荐一些有用的视频」这类空泛词剥掉，露出真正的主题；剥完为空就返回空串。"""
    k = (kw or "").strip()
    for w in _GENERIC_KW:
        k = k.replace(w, "")
    return k.strip(" 的，。,.、")


def _looks_like_search(prompt: str) -> bool:
    """这句话里有没有「想找/想看内容」的语境（防止把翻译、解释类任务误判成搜视频）。"""
    p = (prompt or "").lower()
    return any(k in p for k in _SEARCH_WORDS)


def _should_use_cloud(prompt: str, urgent: bool) -> bool:
    """混合路由：配了云端且开着自动时，复杂/实时问题交给云端，简单问题留本地。"""
    if not _cloud_allowed():
        return False
    if os.environ.get("AI_SCHEDULER_CLOUD_AUTO", "1").strip() != "1":
        return False
    return urgent or len(prompt or "") >= 160


def _assume_prefix(assume: str, state: str) -> str:
    """「主动假设 + 可纠正」：回答前先声明我怎么理解的，给用户一次纠正的机会。"""
    a = (assume or "").strip()
    if a and (len(a) > 40 or "\n" in a):
        return ""      # 模型把正段答案当成了"假设"，这种就别展示了
    if a:
        return f"（我理解成：{a}；如果不对，直接纠正我就行）\n\n"
    if state == "unparsed":
        return "（我没太听明白你的意思，先按最可能的方向试着处理；如果不对，直接纠正我就行）\n\n"
    return ""


async def _execute_step(step: dict, idx: int, total: int, prompt: str, hist_text: str,
                        context: str, urgent: bool, model_override: str | None = None) -> tuple[str, dict]:
    """执行计划中的一步：按角色选模型，可选联网，返回 (文本, 步骤结果)。"""
    role = step["role"]
    model = model_override or ROLE_MODELS.get(role, MODEL)
    action = (step.get("action") or "完成你的部分").strip()
    reason = (step.get("reason") or "").strip()
    need_web = bool(step.get("web", False))
    if not need_web and urgent:
        need_web = True
        reason = (reason + "（含时效词，强制联网）").strip()

    _log_event("route", f"步骤{idx + 1}/{total} → {role}：{action[:40]}", "dispatcher", role)
    if reason:
        _log_event("think", reason, role)

    search_ctx = ""
    if need_web:
        search_term = (step.get("query") or "").strip() or prompt
        _log_event("web", f"联网搜索：{search_term[:40]}", role)
        docs = await asyncio.to_thread(web_search, search_term, 5)
        if docs:
            search_ctx = "\n".join(f"[{j + 1}] {d['title']}\n{d['snippet']}" for j, d in enumerate(docs))
            _log_event("web", f"搜到 {len(docs)} 条资料", role)
        else:
            _log_event("web", "联网搜索无结果，改用模型自身知识", role)

    exec_prompt = ""
    if hist_text:
        exec_prompt += f"对话历史：\n{hist_text}\n\n"
    exec_prompt += f"用户当前要你做的事：{prompt}\n"
    if context:
        exec_prompt += f"\n之前步骤已完成的结果：\n{context}\n"
    exec_prompt += f"\n你这一步要做的事：{action}\n"
    if search_ctx:
        exec_prompt += (
            f"\n以下是刚刚联网实时搜到的资料（可能不准确，请甄别）：\n{search_ctx}\n"
            f"请优先基于上面的资料完成这一步，资料不足时用你自己的知识补充。"
        )

    # 感知层：vision 角色 = 看当前屏幕（截屏 → 把画面喂给它），让模型「有眼睛」
    images = None
    if role == "vision":
        shot = await asyncio.to_thread(_grab_screen)
        if shot:
            _log_event("sense", "截取当前屏幕，交给 vision 看图", role)
            b64 = await asyncio.to_thread(_load_image_base64, shot)
            images = [b64]
            exec_prompt += "\n（已附带当前屏幕的截图，请根据截图里的内容回答；看不到就明说看不到。）"
        else:
            _log_event("sense", "截屏失败，vision 退回纯文字回答", role)

    _log_event("exec", f"{model} 开始处理…", role, "dispatcher")
    _t0 = time.time()
    try:
        text = (await asyncio.to_thread(_ollama_generate, exec_prompt, model) or "").strip()
    except Exception as e:
        code, short = _classify_ollama_error(e)
        _log_error(code, model, f"执行失败（{short}：{e}）", role, "ollama")
        raise
    _log_event("say", text[:120], role, "dispatcher", round(time.time() - _t0, 2))
    return text, {"role": role, "action": action, "text": text}


# ---------------------------------------------------------------------------
# 「生成 → 批评 → 验证」三段流水线：替代原来的「多角色串行接力 + 反思」。
# 设计要点（用户明确要求，务必照做）：
#   1. 模型之间只传结构化中间物 JSON，不传自然语言聊天记录；字段固定为
#      {结论, 依据, 待验证项, 反对意见}，逼模型给证据而不是互相恭维。
#   2. 分工成三段而非平等圆桌：生成（多模型各自独立作答）→ 批评（读多份产物，
#      提炼统一结论 + 可执行验证项）→ 验证（真正执行：跑代码 / 对数据 / 联网查证）。
#   3. 轮数外部强制：生成一轮 + 批评/验证一轮，共两轮，终止条件写死在脚本里，不循环复读。
# ---------------------------------------------------------------------------

# 生成阶段参与的 5 个模型：彼此隔离、各自独立作答，互相看不到对方的答案。
# 顺序按「强推理在前、看图模型在后」排；qwen2.5vl:3b 强项是看图，纯文本也能答。
ENSEMBLE_MODELS = (
    "qwen3:14b-q4_K_M",
    "qwen3:8b",
    "qwen2.5-coder:14b",
    "qwen2.5-coder-tools:14b",
    "qwen2.5vl:3b",
)

# 生成阶段各模型映射到 3D 场景里的角色节点（事件日志用，方便前端对应节点发光）
_ENSEMBLE_ROLE = {
    "qwen3:14b-q4_K_M": "pro",
    "qwen3:8b": "smart",
    "qwen2.5-coder:14b": "code",
    "qwen2.5-coder-tools:14b": "code",
    "qwen2.5vl:3b": "vision",
}

_ENSEMBLE_JSON_SCHEMA = (
    '{"结论":"你的最终结论/答案，直接可对用户说",'
    '"依据":"支撑结论的事实、推理或引用资料（给证据，别只说感觉）",'
    '"待验证项":["你结论里拿不准、需要实测或联网核实的具体点，每个写成一个可执行动作，不要空泛"],'
    '"反对意见":"你自己能想到的最有力反驳或反例"}'
)


async def _ensemble_generate(prompt: str, hist_text: str, mems: list[str],
                             hw_text: str, search_ctx: str = "",
                             models: tuple[str, ...] = ENSEMBLE_MODELS) -> list[dict]:
    """生成阶段：N 个模型各自独立作答，输出结构化 JSON，彼此隔离。

    返回 [{"model", "ok", "data"}]，单个模型失败不影响其它（标 ok=False）。
    顺序执行而非并发：本地 GPU 推理内部串行排队，并发会超时雪崩（项目记忆教训）。
    """
    mem_text = "\n".join(f"- {m}" for m in mems) if mems else ""
    out: list[dict] = []
    for model in models:
        node = _ENSEMBLE_ROLE.get(model, "dispatcher")
        sys_prompt = (
            f"你是用户本机的一个本地 AI 助手（模型：{model}）。请独立、完整地回答用户任务，"
            f"不要揣测别的模型会怎么答，按你自己的判断给最靠谱的结论。\n\n"
            f"{SELF_KNOWLEDGE}\n"
            f"【你此刻的身体状态（实时硬件感知）】{hw_text}\n\n"
        )
        if mem_text:
            sys_prompt += f"你记得的相关记忆：\n{mem_text}\n\n"
        if hist_text:
            sys_prompt += f"对话历史：\n{hist_text}\n\n"
        if search_ctx:
            sys_prompt += f"以下是联网实时搜到的资料（可能不准确，请甄别）：\n{search_ctx}\n\n"
        sys_prompt += (
            f"用户当前要你做的事：{prompt}\n\n"
            f"不要输出闲聊或解释，只输出一个 JSON，字段严格如下：\n{_ENSEMBLE_JSON_SCHEMA}"
        )
        _log_event("exec", f"{model} 独立作答中…", node, "dispatcher")
        entry = {"model": model, "ok": False, "data": None}
        try:
            raw = (await asyncio.to_thread(_ollama_generate, sys_prompt, model, as_json=True) or "").strip()
            data = _extract_json(raw) or {}
            entry["data"] = data
            entry["ok"] = bool((data.get("结论") or "").strip())
            _log_event("say", (data.get("结论") or "")[:100], node, "dispatcher")
        except Exception as e:
            code, short = _classify_ollama_error(e)
            _log_error(code, model, f"生成阶段失败（{short}：{e}）", node, "ollama")
        out.append(entry)
    return out


async def _critic(prompt: str, artifacts: list[dict], critic_model: str) -> dict:
    """批评阶段：读多份结构化产物，输出统一结论 + 可执行验证项 + 分歧说明。

    返回 dict；失败返回 {}（调用方退化：直接用生成阶段的结论）。
    关键约束：批评只负责把「待验证项/反对意见」收敛成【可执行】验证动作，
    不输出「我觉得有问题」这种空话——验证不了的就写进分歧，不列进验证项。
    """
    parts = []
    for a in artifacts:
        if not a.get("ok") or not isinstance(a.get("data"), dict):
            continue
        d = a["data"]
        items = d.get("待验证项") or []
        if isinstance(items, str):
            items = [items]
        parts.append(
            f"—— 模型 {a['model']} ——\n"
            f"结论：{d.get('结论', '')}\n"
            f"依据：{d.get('依据', '')}\n"
            f"待验证项：{'；'.join(str(x) for x in items)}\n"
            f"反对意见：{d.get('反对意见', '')}"
        )
    if not parts:
        return {}
    body = "\n\n".join(parts)
    sys_prompt = (
        f"你是严格审查者。下面 {len(parts)} 个模型各自独立回答了同一个用户任务，彼此没看过对方的答案。"
        f"你的任务是：\n"
        f"1) 综合它们的结论与依据，给出一个更可靠的统一结论（去掉明显错误、保留有依据的共同点）；\n"
        f"2) 把它们各自的「待验证项」「反对意见」收敛成【可执行】的验证动作，必须能真的跑出来：\n"
        f"   - kind=fact：联网查证（给 query 关键词）；\n"
        f"   - kind=local：核对本机硬件/文件（target 填「硬件」或具体文件绝对路径）；\n"
        f"   - kind=code：给一段能直接 python 运行的代码来验证某个主张；\n"
        f"   不要输出「我觉得有问题」这种空话，凡验证不了的就别列进验证项，写进分歧里。\n"
        f"3) 指出模型之间的分歧点（它们结论不一致的地方）。\n\n"
        f"用户任务：{prompt}\n\n"
        f"各模型的结构化产物：\n{body}\n\n"
        f"只输出一个 JSON，字段严格如下：\n"
        f'{{"结论":"统一结论(草稿)","验证项":[{{"kind":"fact|local|code","query":"fact 时的联网关键词",'
        f'"target":"local 时的硬件或文件路径","code":"code 时的 python 代码","claim":"这个验证想核实什么"}}],'
        f'"分歧":["分歧点",...]}}'
    )
    try:
        raw = (await asyncio.to_thread(_ollama_generate, sys_prompt, critic_model, as_json=True) or "").strip()
        data = _extract_json(raw) or {}
        return data if isinstance(data, dict) else {}
    except Exception as e:
        code, short = _classify_ollama_error(e)
        _log_error(code, critic_model, f"批评阶段失败（{short}：{e}）", "pro", "ollama")
        return {}


def _run_verify_code(code: str, timeout: float = 20.0) -> tuple[str, str]:
    """运行一段模型给出的 Python 代码，抓 stdout/stderr 当证据（只用于核实主张）。

    注意：这会执行模型生成的 Python；仅在本机、带超时、只取输出，不做系统改动。
    """
    try:
        p = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
        out = (p.stdout or "").strip()
        err = (p.stderr or "").strip()
        if p.returncode != 0:
            return "failed", (f"运行失败(退出码 {p.returncode})：" + err[:300]) or f"运行失败(退出码 {p.returncode})"
        return "done", (out[:600] or "（运行成功，无输出）")
    except subprocess.TimeoutExpired:
        return "failed", f"运行超时（>{timeout}s），判定为不可验证"
    except Exception as e:
        return "failed", f"运行异常：{e}"


async def _verify(verify_items: list[dict]) -> list[dict]:
    """验证阶段：对批评者给出的可执行验证项逐个执行，产出真实证据。

    返回 [{"kind","claim","status","evidence"}]。
    status：done(执行完) / failed(执行失败) / unverifiable(无法执行)。
    """
    results = []
    for item in (verify_items or []):
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        claim = str(item.get("claim") or "").strip()
        rec = {"kind": kind, "claim": claim, "status": "unverifiable", "evidence": ""}
        if kind == "fact":
            q = str(item.get("query") or claim or "").strip()
            if not q:
                results.append(rec)
                continue
            _log_event("web", f"验证：联网查证「{q[:40]}」", "dispatcher")
            try:
                docs = await asyncio.to_thread(web_search, q, 5)
                if docs:
                    rec["status"] = "done"
                    rec["evidence"] = "\n".join(
                        f"[{i + 1}] {d['title']}：{d['snippet']}" for i, d in enumerate(docs)
                    )
                else:
                    rec["status"] = "done"
                    rec["evidence"] = "（没搜到可用资料，无法佐证或反驳）"
            except Exception as e:
                rec["status"] = "failed"
                rec["evidence"] = f"联网查证失败：{e}"
        elif kind == "local":
            target = str(item.get("target") or "").strip()
            if target == "硬件":
                rec["status"] = "done"
                rec["evidence"] = _hw_status_text()
            elif target:
                try:
                    if os.path.isdir(target):
                        rec["status"] = "done"
                        rec["evidence"] = f"目录存在：{target}"
                    elif os.path.isfile(target):
                        with open(target, "r", encoding="utf-8", errors="replace") as f:
                            rec["evidence"] = f"文件存在：{target}\n内容前 500 字：\n" + f.read(500)
                        rec["status"] = "done"
                    else:
                        rec["status"] = "done"
                        rec["evidence"] = f"本机不存在：{target}"
                except Exception as e:
                    rec["status"] = "failed"
                    rec["evidence"] = f"读本机失败：{e}"
            else:
                rec["evidence"] = "没给 target，无法执行"
        elif kind == "code":
            code = str(item.get("code") or "").strip()
            if not code:
                rec["evidence"] = "没给代码，无法执行"
                results.append(rec)
                continue
            _log_event("exec", "验证：运行代码片段核实主张", "dispatcher")
            rec["status"], rec["evidence"] = await asyncio.to_thread(_run_verify_code, code)
        else:
            rec["evidence"] = f"未知验证类型：{kind}"
        results.append(rec)
    return results


async def _synthesize(prompt: str, critic_data: dict, verify_results: list[dict],
                      artifacts: list[dict], synth_model: str) -> str:
    """合成阶段：拿批评者的统一结论 + 验证证据 + 分歧，融合成最终答案。"""
    draft = str((critic_data.get("结论") or "")).strip()
    disagreements = critic_data.get("分歧") or []
    if isinstance(disagreements, str):
        disagreements = [disagreements]

    verify_text = ""
    for r in verify_results:
        tag = {"done": "已执行", "failed": "执行失败", "unverifiable": "无法执行"}.get(r.get("status"), "?")
        verify_text += f"- [{tag}] 核实「{r.get('claim', '')}」：{r.get('evidence', '')}\n"

    # 批评者没产出统一结论时，退化成取生成阶段第一个可用的结论
    if not draft:
        for a in artifacts:
            if a.get("ok") and isinstance(a.get("data"), dict):
                draft = str(a["data"].get("结论") or "")
                if draft:
                    break

    sys_prompt = (
        f"用户任务：{prompt}\n\n"
        f"多个模型独立作答后，审查者给出的统一结论草稿：\n{draft or '（无）'}\n\n"
    )
    if verify_text:
        sys_prompt += f"可执行验证的真实证据：\n{verify_text}\n\n"
    if disagreements:
        sys_prompt += f"模型之间的分歧点：\n" + "\n".join(f"- {d}" for d in disagreements) + "\n\n"
    sys_prompt += (
        "请把以上信息融合成一份连贯、完整、直接回答用户的最终答案："
        "以统一结论为主，用验证证据修正或佐证；有分歧时如实说明不同观点，不要硬装成唯一答案。"
        "不要提内部步骤/模型名/验证过程，直接给结论。"
    )
    try:
        text = (await asyncio.to_thread(_ollama_generate, sys_prompt, synth_model) or "").strip()
        return text or draft
    except Exception as e:
        code, short = _classify_ollama_error(e)
        _log_error(code, synth_model, f"合成失败，退回草稿结论（{short}：{e}）", "pro", "ollama")
        return draft


# ---------------------------------------------------------------------------
# 任务与调度器
# ---------------------------------------------------------------------------

@dataclass
class Task:
    name: str
    payload: dict = field(default_factory=dict)
    priority: int = 0
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = "pending"   # pending / running / done / failed
    result: str = ""
    created_at: float = field(default_factory=time.time)
    started_at: float = 0.0
    done_at: float = 0.0


class Scheduler:
    """常驻调度器：优先级队列 + 信号量限流 + 执行器 + 记忆。"""

    def __init__(self, max_concurrent: int = MAX_CONCURRENT) -> None:
        self.queue: asyncio.PriorityQueue[tuple[int, int, Task]] = asyncio.PriorityQueue()
        self.sem = asyncio.Semaphore(max_concurrent)
        self.mem = Memory()
        self._seq = 0
        self._workers: list[asyncio.Task] = []
        self._running = False
        self._ollama_task: asyncio.Task | None = None

    # -- 提交任务 -----------------------------------------------------------
    async def submit(self, name: str, payload: dict | None = None, priority: int = 0) -> Task:
        task = Task(name=name, payload=payload or {}, priority=priority)
        _save_task(task)
        self._seq += 1
        # 元组按 (priority, seq) 比较；seq 保证同优先级先进先出，且绝不会比较到 Task
        await self.queue.put((task.priority, self._seq, task))
        return task

    # -- 启动 / 停机 ---------------------------------------------------------
    async def start(self) -> None:
        init_db()
        interrupted = _check_last_shutdown()
        if interrupted:
            _log_event("task", f"检测到上次异常中断（断电/强杀），已把 {interrupted} 个卡住的任务标记为失败", "dispatcher")
            print(f"[scheduler] 检测到上次异常中断，清理了 {interrupted} 个残留任务")
        self._running = True
        self._workers = [asyncio.create_task(self.main_scheduler_loop()) for _ in range(MAX_CONCURRENT)]
        self._ollama_task = asyncio.create_task(self._ollama_health_loop())

    async def stop(self) -> None:
        self._running = False
        if self._ollama_task:
            self._ollama_task.cancel()
        for w in self._workers:
            w.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)

    async def _ollama_health_loop(self) -> None:
        """后台健康检查：Ollama 掉线就自动拉起，别让整个系统瘫着。"""
        await asyncio.sleep(1)
        while self._running:
            try:
                if not await asyncio.to_thread(_ollama_alive):
                    _log_event("think", "检测到 Ollama 不在线，正在自动拉起…", "dispatcher")
                    started = await asyncio.to_thread(_start_ollama)
                    if started:
                        for _ in range(20):
                            await asyncio.sleep(1)
                            if await asyncio.to_thread(_ollama_alive):
                                _log_event("think", "Ollama 已自动拉起，服务恢复", "dispatcher")
                                break
                        else:
                            _log_event("error", "Ollama 自动拉起后仍不可达，请手动检查", "dispatcher")
                    else:
                        _log_event("error", "未找到 ollama.exe，无法自动拉起", "dispatcher")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[ollama] 健康检查异常：{e}")
            await asyncio.sleep(30)

    async def run_forever(self) -> None:
        """常驻入口：不退出，直到被取消。"""
        await self.start()
        try:
            while True:
                await asyncio.sleep(3600)
        finally:
            await self.stop()

    # -- 工作循环 -----------------------------------------------------------
    async def main_scheduler_loop(self) -> None:
        """队列工作循环：从优先级队列取任务，完成「接收 → 派单 → 执行 → 返回」。

        注意：本循环只服务「队列任务」（submit() 入队，如 --test 的闭环测试）。
        实时对话（POST /chat）走的是另一条主链路：
            _handle_http → _chat_once → Scheduler.chat / vision_chat
        由 HTTP 层直接调度，并不经过本队列。两条链路共用 Scheduler 内部子函数
        （_understand_intent / _direct_chat / _run_one 等）。
        若要把实时对话也并入本循环，属行为级重构（并发/超时/异步任务语义都会变），
        需单独评估与测试，不可仅靠改名完成。
        """
        while True:
            _, _, task = await self.queue.get()
            try:
                async with self.sem:
                    await self._run_one(task)
            except Exception as e:  # 单个任务失败绝不拖垮循环
                self._mark(task, "failed", str(e))
            finally:
                self.queue.task_done()

    async def _run_one(self, task: Task) -> None:
        self._mark(task, "running")
        task.started_at = time.time()
        _save_task(task)

        kind = task.payload.get("kind", "generate")
        model = pick_model(task.payload)   # 分工路由：决定这活儿交给哪个模型

        if kind == "echo":
            # 模拟工作负载，用来验证「并发 + 优先级」，不打 GPU
            delay = float(task.payload.get("delay", 0.2))
            await asyncio.sleep(delay)
            out = {"echo": task.payload.get("text", ""), "waited": delay, "model": model}
        elif kind == "vision":
            # 看图：支持本地文件路径(image_path)或已编码的 base64(images)
            prompt = task.payload.get("prompt", "描述这张图片")
            images = list(task.payload.get("images", []))
            path = task.payload.get("image_path", "")
            if path:
                images = [await asyncio.to_thread(_load_image_base64, path)]
            text = await asyncio.to_thread(
                _ollama_generate, prompt, model, images, task.payload.get("json", False)
            )
            out = {"response": text, "model": model}
        elif kind in ("generate", "chat", "code", "summary", "classify"):
            # 文本类任务：统一走生成，模型由 role/kind 路由决定
            prompt = task.payload.get("prompt", "")
            text = await asyncio.to_thread(
                _ollama_generate, prompt, model, None, task.payload.get("json", False)
            )
            out = {"response": text, "model": model}
        else:
            out = {"error": f"unknown kind: {kind}"}

        task.done_at = time.time()
        self._mark(task, "done", json.dumps(out, ensure_ascii=False))
        # 记一笔长期记忆（mem0 会调 LLM 抽取 + 向量化，放进线程避免阻塞事件循环）
        await asyncio.to_thread(
            self.mem.remember,
            f"任务[{task.name}] 完成：{json.dumps(out, ensure_ascii=False)[:200]}",
        )

    def _mark(self, task: Task, status: str, result: str = "") -> None:
        task.status = status
        if result:
            task.result = result
        if status == "done":
            task.done_at = time.time()
        _save_task(task)

    async def join(self) -> None:
        """等队列清空（含在途任务跑完）。"""
        await self.queue.join()

    async def _sense_screen(self, prompt: str, hist_text: str) -> str:
        """感知层：截取当前屏幕，交给 vision 模型看图并回答（全程本地，不发外网）。"""
        role = "vision"
        model = ROLE_MODELS.get("vision", MODEL)
        shot = await asyncio.to_thread(_grab_screen)
        if not shot:
            return "我想看屏幕，但截图失败了（可能没有屏幕访问权限）。"
        b64 = await asyncio.to_thread(_load_image_base64, shot)
        exec_prompt = f"【你是谁】你是用户本机的看图助手（模型：{model}）。\n"
        if hist_text:
            exec_prompt += f"对话历史：\n{hist_text}\n\n"
        exec_prompt += (
            f"用户当前要你做的事：{prompt}\n"
            f"下面附了当前屏幕的截图，请根据画面里的内容直接回答，看不到就说看不到，不要编造。"
        )
        _log_event("sense", "截取当前屏幕，交给 vision 看图", role)
        _log_event("exec", f"{model} 看图识别中…", role, "dispatcher")
        try:
            text = (await asyncio.to_thread(_ollama_generate, exec_prompt, model, images=[b64]) or "").strip()
        except Exception as e:
            code, short = _classify_ollama_error(e)
            _log_error(code, model, f"看图失败（{short}：{e}）", role, "ollama")
            raise
        _log_event("say", text[:120], role, "dispatcher")
        return text

    async def _direct_chat(self, prompt: str, hist_text: str, role: str, node: str, kind: str,
                           force_web: bool = False, web_query: str = "",
                           model_override: str | None = None,
                           mems: list[str] | None = None) -> str:
        """就地直答（就近对话 / 简单问答共用）：召回记忆 + 必要时联网 + 生成 + 记记忆，返回文本。"""
        model = model_override or ROLE_MODELS.get(role, MODEL)
        compare = _looks_like_compare(prompt)   # 对比意图：多召回历史，交给模型逐项比
        if mems is None or compare:
            mems = await asyncio.to_thread(self.mem.recall, prompt, 8 if compare else 3)
            _log_event("memory",
                       f"召回相关记忆 {len(mems)} 条" + ("（对比模式）" if compare else ""),
                       "memory")
        # 只有意图识别明确要联网(force_web)，或问的确实是实时外部信息才联网；
        # 去掉「现在/当前/时间/今天」等宽泛词——正常对话常带这些词，硬联网会打断交流。
        _REALTIME_KW = ("最新", "新闻", "天气", "实时", "行情", "股价", "几点了")
        urgent = force_web or any(k in prompt for k in _REALTIME_KW)
        search_ctx = ""
        if urgent:
            q = (web_query or prompt).strip()
            _log_event("web", f"联网搜索：{q[:40]}", node)
            docs = await asyncio.to_thread(web_search, q, 5)
            if docs:
                search_ctx = "\n".join(f"[{j + 1}] {d['title']}\n{d['snippet']}" for j, d in enumerate(docs))
                _log_event("web", f"搜到 {len(docs)} 条资料", node)
        mem_text = "\n".join(f"- {m}" for m in mems) if mems else ""
        exec_prompt = f"【你是谁】你是用户本机的本地 AI 助手之一（模型：{model}）。用户电脑：RTX 5070 Ti 16G 显存 + 64G 内存，本机还有 qwen3:8b(总控)、qwen3:14b(深度)、coder:14b(代码)、vl:3b(看图)、bge-m3(记忆)。你能聊天问答、搜视频、联网、记忆、操作白名单程序。回答简洁诚实，不确定就说不知道。发现系统有 bug 或想改进时，用「[需求] 问题：xxx；建议：xxx」提出，会被记录给开发改。\n\n【你此刻的身体状态（实时硬件感知）】{_hw_status_text()}\n用户问硬件/温度/显存/CPU/GPU/内存时，直接报这里的真实数字，不要说自己无法获取。\n\n"
        if hist_text:
            exec_prompt += f"对话历史：\n{hist_text}\n\n"
        exec_prompt += f"用户当前要你做的事：{prompt}\n"
        if mem_text:
            exec_prompt += f"\n你记得的相关记忆：\n{mem_text}\n"
        if compare:
            exec_prompt += ("\n【对比要求】用户想对比。请以「你记得的相关记忆」为参照，"
                            "把记忆中的历史情况与用户当前问题/新情况逐项对比：先列相同点，"
                            "再列不同点与变化（谁从什么变成了什么），必要时用分点或表格，"
                            "最后给一句结论。记忆不足以下结论时，直接说缺哪部分信息，不要编。\n")
        if search_ctx:
            exec_prompt += f"\n以下是联网实时搜到的资料（可能不准确，请甄别）：\n{search_ctx}\n请优先基于资料回答。"
        _log_event("exec", f"{model} 开始处理…", node, "dispatcher")
        try:
            text = (await asyncio.to_thread(_ollama_generate, exec_prompt, model) or "").strip()
        except Exception as e:
            code, short = _classify_ollama_error(e)
            _log_error(code, model, f"对话失败（{short}：{e}）", node, "ollama")
            raise
        _log_event("say", text[:120], node, "dispatcher")
        _spawn_bg(self._remember_bg(prompt, text, model))
        return text

    async def _remember_bg(self, prompt: str, answer: str, model: str) -> None:
        """后台提炼并写入长期记忆：不挡回复，用户不用等记忆写完。"""
        try:
            fact = await asyncio.to_thread(_extract_fact, prompt, answer, model)
            await asyncio.to_thread(self.mem.remember, fact)
            _log_event("memory", "已写入长期记忆（后台）", "memory")
        except Exception:
            pass

    async def vision_chat(self, history: list[dict], images: list[str],
                          sess: dict | None = None) -> dict:
        """看图对话：用户发来的图片（base64）直接交给 vision 模型，不去截屏。

        与 chat() 的区别：不猜意图、不调度工具，图就是这轮要处理的对象。
        """
        prompt = (history[-1]["content"] if history else "").strip()
        if not prompt or prompt == "（发来一张图片）":
            prompt = "看看这张图片，告诉我里面是什么。"
        model = ROLE_MODELS.get("vision") or "qwen2.5vl:3b"
        hist_text = _compress_and_view(history[:-1], sess) if len(history) > 1 else ""
        # 注入状态台账：让看图这轮也带着「最近干过什么/还欠什么」开场
        _ledger = _state_context()
        if _ledger:
            hist_text = (_ledger + "\n\n" + hist_text).strip()
        _log_event("sense", f"收到图片 {len(images)} 张，先交给本地小脑 {model} 看图提取", "vision")
        # 「提示词全去了」：不再给看图模型任何“客观提取/别编造/别下结论”的指令模板，
        # 只把对话背景 + 用户随图说的话原样喂给它，让它按自己最自然的方式看图回答。
        exec_prompt = ""
        if hist_text:
            exec_prompt += f"对话背景：\n{hist_text}\n\n"
        exec_prompt += f"用户随图说了一句：{prompt}"
        _log_event("exec", f"{model} 看图提取中…", "vision", "dispatcher")
        try:
            seen = (await asyncio.to_thread(_ollama_generate, exec_prompt, model, images) or "").strip()
        except Exception as e:
            code, short = _classify_ollama_error(e)
            _log_error(code, model, f"看图失败（{short}：{e}）", "vision", "ollama")
            raise
        if not seen:
            seen = "（本地看图模型没提取到内容）"
        _log_event("say", "画面提取：" + seen[:80], "vision", "dispatcher")

        # 大脑（云端大模型）负责「想」：拿提取到的画面 + 用户的问题，做真正的分析/回答/诊断
        text = seen
        role = "vision"
        # 看图分析交给本地 pro（14b）：拿 vision 提取的文字 + 用户问题，本地分析作答，不打云端
        _log_event("route", "看图 → 本地 pro（14b）分析作答", "dispatcher", "pro")
        # 对比意图：召回记忆里的历史画面，和当前这张图一起交给本地 pro 比
        compare = _looks_like_compare(prompt)
        mem_ctx = ""
        if compare:
            try:
                m = await asyncio.to_thread(self.mem.recall, prompt, 8)
                if m:
                    mem_ctx = "\n".join(f"- {x}" for x in m)
                    _log_event("memory", f"对比模式：召回历史记忆 {len(m)} 条", "memory")
            except Exception:
                pass
        brain_prompt = (
            f"用户发来图片，并说：{prompt}\n\n"
            f"本地看图模型从「当前这张图」提取到的画面内容：\n{seen}\n\n"
        )
        if mem_ctx:
            brain_prompt += f"记忆里保存的历史画面/情况（供对比）：\n{mem_ctx}\n\n"
        if compare:
            brain_prompt += (
                "【对比要求】把「当前这张图的画面」与「记忆里的历史画面/情况」逐项对比："
                "先列相同点，再列不同点与变化（哪里改了什么），必要时用分点或表格，最后给结论；"
                "记忆里没有可比内容时，直接说明缺什么，不要编。\n\n"
            )
        brain_prompt += (
            "请基于以上信息直接回答/分析用户的问题。"
            "如果是「诊断问题 / 为什么不好用 / 报错」这类，请指出问题所在并给出具体建议；"
            "不要重复罗列画面描述，直接给结论和办法。"
        )
        try:
            text = (await asyncio.to_thread(
                _ollama_generate, brain_prompt, ROLE_MODELS.get("pro", MODEL)) or "").strip() or seen
            role = "pro"
        except Exception:
            _log_event("think", "本地 pro 分析失败，退回看图描述", "vision")
            text = seen
        _log_event("say", text[:120], role, "dispatcher")
        # 识图结果入记忆：把「画面客观内容」也存下来（不只存问答结论），
        # 以后做图片/画面级对比时，记忆里才有可比对的画面描述。
        mem_note = f"图片画面：{seen[:400]}"
        if prompt:
            mem_note += f"；用户问：{prompt[:80]}"
        if role == "pro" and text and text != seen:
            mem_note += f"；结论：{text[:160]}"
        _spawn_bg(asyncio.to_thread(self.mem.remember, mem_note))
        return {"need_input": False, "answer": text, "steps": 1, "summary_role": role,
                "state": "ok",
                "plan_reason": ("看图提取 → 云端大脑分析" if role == "pro" else "看图（本地图片直读）"),
                "trace": []}

    async def chat(self, history: list[dict], dispatcher_model: str, near_role: str | None = None,
                   sess: dict | None = None, sess_id: str = "") -> dict:
        """对话式执行：给定完整对话历史，调度员拆步/反问/多角色接力/汇总。

        history: [{"role": "user"|"assistant", "content": "..."}]，最后一条是用户最新消息。
        返回 dict：需要反问时 {"need_input": True, "question": ...}；
        否则 {"need_input": False, "answer": ..., "state": ...}。
        state 是这轮对话落在哪个状态（每一步都有去处，不会没听懂就闷头硬答）：
          ok        —— 完全理解，正常执行
          assumed   —— 大致理解，先按最可能做，并在回答前声明「我理解成 X，不对请纠正」
          clarify   —— 信息不足，反问澄清
          unparsed  —— 完全没解析成功，先说明没听懂，再按最可能方向试一次（问句会自动联网）
        每个模型的「想法/表达」都会进事件日志（带 node 定位），前端 3D 场景里
        对应节点会发光 + 弹气泡，把内心活动实时演出来。
        """
        prompt = (history[-1]["content"] if history else "").strip()
        # 三层压缩后的对话上下文：摘要 + 最近若干轮原文（更早的不喂模型，避免 token 膨胀超时）
        hist_text = _compress_and_view(history, sess)
        # 注入状态台账：每轮开场都带「改了什么/为什么/还欠什么/踩过哪些坑」，不靠翻聊天记录
        _ledger = _state_context()
        if _ledger:
            hist_text = (_ledger + "\n\n" + hist_text).strip()

        # 所有消息（含短句）统一交给意图模型理解，不做任何硬编码快判。
        _intent_mems = await asyncio.to_thread(self.mem.recall, prompt, 3)
        _log_event("memory", f"召回相关记忆 {len(_intent_mems)} 条", "memory")
        intent = await asyncio.to_thread(
            _understand_intent, prompt, hist_text, _intent_mems, INTENT_MODEL, sess_id
        )
        if intent:
            _note = f"意图：{intent['intent']}"
            if intent["intent"] == "search":
                _note += f"（搜「{intent.get('keyword', '')}」{intent.get('count', '')}个）"
            _log_event("think", _note, "dispatcher")

        # 纠偏：意图器有时把「翻译/解释/写代码」也判成搜索。
        # 句中没有任何「找/看内容」语境时，纠正成普通问答，别去搜视频。
        if intent and intent["intent"] == "search" and not _looks_like_search(prompt):
            _log_event("think", "这不像在找内容，按普通问答处理", "dispatcher")
            intent["intent"] = "chat"

        # 工具调度：判断是不是在「操作本机程序」→ 走白名单工具真的执行
        # 放在停止/搜索/简单问答之前，这样「打开记事本」不会被误判成别的意图
        if any(k in prompt.lower() for k in _TOOL_SIGNALS):
            # 模型实体指令：云端模式下交给云端大脑（DeepSeek）选卡+调用实体工具；纯本地模式走本地意图器
            if _cloud_allowed() and any(k in prompt for k in _ENTITY_SIGNALS):
                _log_event("route", f"实体指令 → 云端大脑（{CLOUD_MODEL}）接管", "pro")
                try:
                    text = await asyncio.to_thread(_cloud_agent, prompt, hist_text, _intent_mems)
                except Exception as e:
                    text = ""
                    _log_event("error", f"云端实体指令失败，回落本地：{e}", "pro")
                if text:
                    _log_event("say", text[:120], "pro", "user")
                    await asyncio.to_thread(self.mem.remember, f"云端驱动模型实体：{prompt[:50]} → {text[:80]}")
                    _log_event("memory", "已写入长期记忆", "memory")
                    return {"need_input": False, "answer": text, "steps": 1, "state": "ok",
                            "summary_role": "pro", "plan_reason": "云端大脑驱动模型实体", "trace": []}
            tool_call = await asyncio.to_thread(
                _understand_tool, prompt, hist_text, ROLE_MODELS.get("smart", MODEL)
            )
            if tool_call:
                target = (tool_call.get("app") or tool_call.get("keys")
                          or tool_call.get("url") or tool_call.get("title") or "")
                if tool_call["action"].startswith("entity") and tool_call.get("card") is not None:
                    target = f"card={tool_call.get('card')} {target}".strip()
                _log_event("route", f"工具调度 → {tool_call['action']} {target}".strip(), "dispatcher")
                ok, msg = await asyncio.to_thread(_execute_tool, tool_call)
                _log_event("say", msg[:120], "dispatcher", "user")
                await asyncio.to_thread(self.mem.remember, f"工具调度：{prompt[:60]} → {msg[:80]}")
                _log_event("memory", "已写入长期记忆", "memory")
                return {"need_input": False, "answer": msg, "steps": 1, "state": "ok",
                        "summary_role": "dispatcher",
                        "plan_reason": f"工具调度：{tool_call['action']}", "trace": []}

        # 「你自己查」类：云端大脑带只读工具去本机实地查（列目录/读文件/查硬件），不反问用户。
        # 找文件默认不下发索引工具给云端；只有 AI_SCHEDULER_INDEX_TOOLS=cloud 才交给云端大脑。
        _find_file = _looks_like_find_file(prompt)
        _cloud_find = _find_file and _index_tools_mode() == "cloud" and _cloud_allowed()
        if _cloud_allowed() and (_looks_like_selfcheck(prompt) or _cloud_find):
            _log_event("route", f"云端大脑带工具实地查（{CLOUD_MODEL}）", "dispatcher", "pro")
            try:
                text = await asyncio.to_thread(_cloud_agent, prompt, hist_text, _intent_mems)
            except Exception as e:
                text = ""
                _log_event("error", f"云端工具查失败：{e}", "pro")
            if text:
                _log_event("say", text[:120], "pro", "dispatcher")
                _spawn_bg(asyncio.to_thread(self.mem.remember, f"云端查本机：{prompt[:50]} → {text[:80]}"))
                return {"need_input": False, "answer": text, "steps": 1, "state": "ok",
                        "summary_role": "pro", "plan_reason": "云端带工具实地查", "trace": []}

        # 找文件（默认 local）：本地检索 + 本地模型组织回答，文件路径/正文不外发云端。
        if _find_file and not _cloud_find:
            _log_event("route", "本地索引检索（云端不下发检索工具）", "dispatcher", "smart")
            hits = []
            try:
                _sr = await asyncio.to_thread(
                    lambda: requests.post(_INDEX_HTTP + "/search",
                                          json={"query": prompt, "topk": 5, "compact": True},
                                          timeout=120))
                _sd = _sr.json()
                hits = [h for h in (_sd.get("results") or []) if isinstance(h, dict)]
            except Exception:
                hits = []
            # 命中不足时用变体 query 补搜，最多 3 轮（原句 + 2 个变体），按 path+line 去重合并
            if len(hits) < 3 or not hits or float(hits[0].get("score") or 0) < 1.0:
                _clean = re.sub(
                    r"我记得有个|但忘了叫什么|忘了叫什么|忘了名字|忘了文件名|忘了在哪|"
                    r"叫什么来着|名字忘了|想不起来|记得有个|有个|我记得|忘了",
                    " ", prompt)
                _clean = re.sub(r"[，。！？,!.?、\s]+", " ", _clean).strip()
                _variants = []
                if _clean and _clean != prompt:
                    _variants.append(_clean)
                if ("点状图" in prompt or "点云" in prompt) and "标定" in prompt:
                    _variants.append("点云 标定 脚本")
                elif "脚本" in prompt:
                    _variants.append("脚本")
                _seen = {(h.get("path"), h.get("line")) for h in hits}
                for _q in _variants[:2]:
                    try:
                        _r2 = await asyncio.to_thread(
                            lambda q=_q: requests.post(
                                _INDEX_HTTP + "/search",
                                json={"query": q, "topk": 5, "compact": True},
                                timeout=120))
                        _d2 = _r2.json()
                        for _h in (_d2.get("results") or []):
                            if not isinstance(_h, dict):
                                continue
                            _k = (_h.get("path"), _h.get("line"))
                            if _k in _seen:
                                continue
                            _seen.add(_k)
                            hits.append(_h)
                    except Exception:
                        continue
                hits.sort(key=lambda h: float(h.get("score") or 0), reverse=True)
                _log_event("tool", f"本地检索补搜 {min(len(_variants), 2)} 轮，合并 {len(hits)} 条", "smart")
            if not hits:
                answer = "没有在本地索引里找到匹配的文件（可换更具体的名字/关键词）。"
                _log_event("say", answer[:120], "dispatcher", "user")
                return {"need_input": False, "answer": answer, "steps": 1, "state": "ok",
                        "summary_role": "dispatcher", "plan_reason": "本地索引检索（无命中）",
                        "trace": []}
            listing = "\n".join(
                f"- {h.get('path')}  (line={h.get('line')}, score={h.get('score')})"
                for h in hits)
            top = hits[0]
            ctx = await asyncio.to_thread(
                _tool_read_file, top.get("path", ""), top.get("line") or 1, 8)
            local_model = ROLE_MODELS.get("smart", MODEL)
            ask_prompt = (
                f"用户想找本机的一个文件：{prompt}\n\n"
                f"本地索引检索到这些候选（按相关度排序）：\n{listing}\n\n"
                f"最相关文件的上下文：\n{ctx[:3000]}\n\n"
                "请直接告诉用户最可能是哪个文件，列出最相关的 2-3 个候选路径并简要说明；"
                "只使用上面列出的路径，不要编造。")
            try:
                answer = await asyncio.to_thread(_ollama_generate, ask_prompt, local_model)
            except Exception as e:
                answer = ""
                _log_event("error", f"本地整理回答失败：{e}", "smart")
            if not answer:
                answer = "在本地索引里找到这些候选：\n" + listing
            _log_event("say", answer[:120], "smart", "dispatcher")
            _spawn_bg(asyncio.to_thread(self.mem.remember, f"本地索引找文件：{prompt[:50]} → {answer[:80]}"))
            return {"need_input": False, "answer": answer, "steps": 1, "state": "ok",
                    "summary_role": "smart", "plan_reason": "本地索引检索", "trace": []}

        # 感知层：用户要「看屏幕/看画面」→ 截图交给 vision 模型看图（本地完成，不外发）
        if any(k in prompt for k in _SCREEN_SIGNALS):
            _log_event("sense", f"触发看屏幕：{prompt[:40]}", "vision")
            text = await self._sense_screen(prompt, hist_text)
            await asyncio.to_thread(self.mem.remember, f"看屏幕：{prompt[:60]} → {text[:80]}")
            _log_event("memory", "已写入长期记忆", "memory")
            return {"need_input": False, "answer": text, "steps": 1, "summary_role": "vision",
                    "state": "ok", "plan_reason": "看屏幕（本地截图识别）", "trace": []}

        # 指定链接：话里带网址 → 下载 → 转写 →（翻译）→ 总结，跑完把结果直接回给用户
        # 必须排在所有意图分支最前面：意图模型会把「拉取这个链接视频」判成 search/fetch，
        # 排在后面就会被搜索分支抢先返回，永远走不到这里。
        link_url = _extract_url(prompt)
        if link_url and _wants_link(prompt):
            no_tr = any(k in prompt for k in ("不翻译", "别翻译", "不用翻译", "不要翻译", "只总结"))
            target = _link_target(prompt)
            _log_event("task", f"拉取链接：{link_url[:60]}（下载 → 转写 → {'翻译 → ' if not no_tr else ''}总结，约 1~5 分钟，请稍等）",
                       "dispatcher", "video-finder")
            res = await asyncio.to_thread(_video_finder_link, link_url, not no_tr, target)
            answer = (_format_link_answer(res, link_url) if res.get("ok")
                      else "这条链接没处理成功：" + (res.get("error") or "未知错误") + "。目前只支持抖音和 B 站链接。")
            _log_event("say", answer[:140], "dispatcher", "user")
            await asyncio.to_thread(
                self.mem.remember,
                f"处理链接 {link_url[:80]}：{(res.get('title') or res.get('error') or '')[:60]}；{(res.get('summary') or '')[:120]}")
            _log_event("memory", "已写入长期记忆", "memory")
            return {"need_input": False, "answer": answer, "steps": 2, "summary_role": "dispatcher",
                    "plan_reason": f"拉取链接并{'翻译' if not no_tr else ''}总结：{link_url[:50]}",
                    "state": "ok" if res.get("ok") else "error", "trace": [], "link": res}

        # 结束任务：用户喊「结束/停止」→ 直接去结束视频筛选器当前任务，把结果演到 3D 场景
        # 只认「带停止语境」的话，避免意图器把普通句子误判成 stop
        if _wants_stop(prompt) or (
            intent and intent["intent"] == "stop"
            and any(k in prompt for k in ("停", "结束", "终止", "别跑", "别拉", "别采"))
        ):
            _log_event("task", "收到停止指令，去结束视频筛选器任务", "dispatcher")
            cancel = await asyncio.to_thread(_video_finder_cancel)
            status = await asyncio.to_thread(_video_finder_status)
            if cancel.get("ok"):
                if status.get("running"):
                    answer = f"已向视频筛选器发出结束指令。它刚才在跑「{status['running']}」，正在收尾，稍等它停下。"
                else:
                    answer = "视频筛选器当前没有在跑的任务，无需结束。"
            else:
                answer = "结束指令没发出去：" + (cancel.get("error") or "未知错误") + "。视频筛选器可能没开（端口 8765）。"
            _log_event("say", answer[:120], "dispatcher", "user")
            await asyncio.to_thread(self.mem.remember, f"用户让结束任务：{prompt[:60]}；结果：{answer[:80]}")
            _log_event("memory", "已写入长期记忆", "memory")
            return {"need_input": False, "answer": answer, "steps": 1, "summary_role": "dispatcher",
                    "plan_reason": "结束视频筛选器任务", "trace": []}

        # 搜索：模型判定要搜某主题 → 调视频筛选器多平台搜索，结果变金色球进场景
        # 状态机：keyword 缺失时不放弃，而是「主动假设」用原话去搜，并声明假设可纠正
        if intent and intent["intent"] == "search":
            kw = _clean_search_keyword(intent["keyword"] or (intent.get("assume") or "") or prompt)
            if not kw:
                # 没说出具体想搜什么 → 先问清楚，别拿「有用的」这种空词乱搜
                q = "你想找哪方面的视频？给我一个主题词（比如「机械键盘」「AI 教程」），我马上去搜。"
                _log_event("ask", q, "dispatcher")
                return {"need_input": True, "question": q, "state": "clarify",
                        "plan_reason": "搜索缺主题词，先问清楚"}
            assumed = not intent["keyword"]
            cnt = int(intent.get("count") or 5)
            _log_event("task", f"多平台搜索：{kw}（{cnt}个）", "dispatcher")
            res = await asyncio.to_thread(_video_finder_search, kw, cnt, intent.get("platforms"))
            if res.get("ok"):
                _update_platform_errors(res)
                by = res.get("by_platform") or {}
                by_s = "、".join(f"{k} {v}条" for k, v in by.items()) or "无"
                answer = (f"已搜「{kw}」，各平台：{by_s}；去重后 {res.get('found', 0)} 条，新增 {res.get('new', 0)} 条。"
                          "新视频会变成金色球出现在场景里，走过去看标题+摘要。")
                if res.get("errors"):
                    answer += "（失败：" + "、".join(res["errors"].keys()) + "）"
            else:
                answer = "搜索没成功：" + (res.get("error") or "视频筛选器可能没开（端口 8765）")
            if assumed:
                answer = f"（我理解成：你想搜「{kw}」，如果不对，直接告诉我关键词）\n\n" + answer
            _log_event("say", answer[:140], "dispatcher", "user")
            await asyncio.to_thread(self.mem.remember, f"搜索 {kw}：{answer[:80]}")
            _log_event("memory", "已写入长期记忆", "memory")
            return {"need_input": False, "answer": answer, "steps": 1, "summary_role": "dispatcher",
                    "plan_reason": f"多平台搜索：{kw}（{cnt}个）",
                    "state": "assumed" if assumed else "ok", "trace": []}

        # 关注推荐：用户想看关注的 UP 主 / 关注吧的更新 → 走关注类平台（B站关注 + 贴吧关注吧）
        if intent and intent["intent"] == "follow":
            cnt = int(intent.get("count") or 5)
            plats = intent.get("platforms") or ["bilibili_follow", "tieba", "douyin_follow", "douyin_hot"]
            _log_event("task", f"关注推荐：{plats}（{cnt}个）", "dispatcher")
            res = await asyncio.to_thread(_video_finder_search, "关注推荐", cnt, plats)
            if res.get("ok"):
                _update_platform_errors(res)
                by = res.get("by_platform") or {}
                by_s = "、".join(f"{k} {v}条" for k, v in by.items()) or "无"
                answer = (f"已拉关注更新，各平台：{by_s}；去重后 {res.get('found', 0)} 条，新增 {res.get('new', 0)} 条。"
                          "新内容会变成金色球出现在场景里，走过去看标题+摘要。")
                if res.get("errors"):
                    answer += "（失败：" + "、".join(res["errors"].keys()) + "）"
            else:
                answer = "关注推荐没成功：" + (res.get("error") or "视频筛选器可能没开（端口 8765）")
            _log_event("say", answer[:140], "dispatcher", "user")
            await asyncio.to_thread(self.mem.remember, f"关注推荐：{answer[:80]}")
            _log_event("memory", "已写入长期记忆", "memory")
            return {"need_input": False, "answer": answer, "steps": 1, "summary_role": "dispatcher",
                    "plan_reason": "关注推荐", "trace": []}

        # 拉取视频：用户说「拉取视频/去拉一批」→ 让视频筛选器开始拉，进度在右上角显示，拉完新视频自动变金色球
        if _wants_fetch(prompt) or (intent and intent["intent"] == "fetch"):
            _log_event("task", "收到拉取指令，让视频筛选器开始拉取", "dispatcher")
            res = await asyncio.to_thread(_video_finder_fetch)
            if res.get("started"):
                answer = "已开始拉取视频，进度显示在右上角「视频筛选器」。拉完新的视频会变成金色球出现在场景里，走过去就能看标题+摘要。"
            elif res.get("busy"):
                answer = f"视频筛选器正在跑「{res['busy']}」，等它忙完再拉。"
            else:
                answer = "拉取指令没发出去：" + (res.get("error") or "未知错误") + "。视频筛选器可能没开（端口 8765）。"
            _log_event("say", answer[:120], "dispatcher", "user")
            await asyncio.to_thread(self.mem.remember, f"用户让拉取视频：{prompt[:60]}；结果：{answer[:80]}")
            _log_event("memory", "已写入长期记忆", "memory")
            return {"need_input": False, "answer": answer, "steps": 1, "summary_role": "dispatcher",
                    "plan_reason": "拉取视频（视频筛选器）", "trace": []}

        # 就近直聊：用户在 3D 场景里走到某个模型旁边，直接跟它说话，跳过调度员统筹
        if near_role and near_role in ROLE_MODELS:
            _log_event("task", f"就近对话[{near_role}]：{prompt[:50]}", "dispatcher", near_role)
            text = await self._direct_chat(prompt, hist_text, near_role, near_role, "就近对话", mems=_intent_mems)
            return {"need_input": False, "answer": text, "steps": 1, "summary_role": near_role, "near": near_role, "trace": []}

        # 简单聊天问答：只有寒暄/闲聊才交给本地小脑（fast 3b）直接回，快且不花钱。
        # 正经问句 → 云端大脑直答；写代码/写文章这类任务 → 进调度分配，不当闲聊处理。
        if (intent and intent["intent"] == "chat" and intent.get("simple")
                and not _cloud_brain_worthy(prompt) and not _looks_like_task(prompt)):
            role = "fast"
            need_web = bool(intent.get("web"))
            if need_web:
                _log_event("think", "这问题可能要实时资料，先联网查一下再答", "dispatcher")
            _log_event("route", f"简单问答 → {role}（小模型直答，跳过拆解）", "dispatcher", role)
            text = await self._direct_chat(prompt, hist_text, role, role, "简单问答",
                                           force_web=need_web, web_query=intent.get("web_query", ""),
                                           mems=_intent_mems)
            assume = intent.get("assume") or ""
            try:
                conf = float(intent.get("confidence", 1.0))
            except (TypeError, ValueError):
                conf = 1.0
            # 只有「真拿不准 + 假设很短」才声明，避免把整段答案当成"我理解成…"
            use_assume = bool(assume) and conf < 0.7 and len(assume) <= 30
            state = "assumed" if use_assume else "ok"
            if use_assume:
                text = _assume_prefix(assume, state) + text
            return {"need_input": False, "answer": text, "steps": 1, "state": state, "summary_role": role,
                    "plan_reason": "简单问答，直接交给 fast 小模型", "trace": []}

        # ===== 正经问句 → 本地 pro（14b 强推理）直答，不打云端（省钱）=====
        # 分工：本地小脑只做理解/接待/简单短答/工具手脚；正经问答交给本地 pro 一次答完。
        # 实时/联网的词仍走本地联网搜索兜底，但「生成回答」仍用本地 pro，不再打云端。
        if _cloud_brain_worthy(prompt):
            _urgent = any(k in prompt for k in (
                "最新", "今天", "现在", "新闻", "天气", "实时", "当前", "行情", "股价", "几点了"))
            _log_event("route", "问句 → 本地 pro（14b）直接作答", "dispatcher", "pro")
            text = await self._direct_chat(
                prompt, hist_text, "pro", "pro", "本地强推理直答",
                force_web=_urgent, mems=_intent_mems,
            )
            return {"need_input": False, "answer": text, "steps": 1, "state": "ok",
                    "summary_role": "pro", "plan_reason": "本地 pro（14b）直答", "trace": []}

        _log_event("task", f"收到消息：{prompt[:60]}", "dispatcher")
        mems = _intent_mems   # 复用上面那次召回，不再重复向量化

        plan_input = prompt
        if hist_text:
            plan_input = f"对话历史：\n{hist_text}\n\n用户最新消息：{prompt}"

        # 总调度：本地 dispatcher 拆步（不打云端，省钱）
        plan_model = dispatcher_model
        steps, summary_role, plan_reason, ask, plan_assume = await asyncio.to_thread(
            _plan, plan_model, plan_input, mems
        )

        # 状态①：信息不足 → 反问澄清（用户回答会带着历史继续，不会断）
        # 绝不把 intent["assume"] 原样当问句发出去：那是模型对自己的第三人称复述
        # （"用户想看与…"），本就不该给用户看。澄清只用固定模板 + 关键词。
        if not ask and intent and intent.get("need_clarify") and intent.get("assume"):
            ask = _clarify_ask(intent)
        if ask:
            _log_event("ask", ask, "dispatcher")
            return {"need_input": True, "question": ask, "state": "clarify",
                    "plan_reason": plan_reason or "（信息不足，先问清楚）"}

        # 状态②：完全没解析出计划 → 不闷头乱答，先声明「没太听懂」，再按最可能的方向试一次
        unparsed = not steps
        assume_note = plan_assume
        if unparsed:
            role = _guess_role(prompt)
            looks_q = _looks_like_question(prompt)
            steps = [{"role": role,
                      "action": "先按最可能的意思试着回答/处理",
                      "reason": f"没解析出明确计划，按关键词粗判为 {role}",
                      "web": looks_q,
                      "query": prompt if looks_q else ""}]
            summary_role = summary_role or role
            plan_reason = plan_reason or "（没解析出明确计划，先按最可能的方向试一次）"
            _log_event("think", "没完全听懂，先按最可能的方向试一次（不对可以纠正）", "dispatcher")
        elif assume_note:
            _log_event("think", f"先这么理解：{assume_note}", "dispatcher")

        _log_event("think", plan_reason or f"已拆解为 {len(steps)} 步", "dispatcher")

        # 时效词：涉及实时信息，先联网查一次资料，喂给生成阶段的每个模型兜底
        urgent = bool(intent and intent.get("web")) or any(
            k in prompt for k in ("最新", "今天", "现在", "新闻", "天气", "实时", "当前", "行情", "股价", "几点了", "时间"))
        search_ctx = ""
        if urgent:
            q = ((intent.get("web_query") or "") if intent else "").strip() or prompt
            _log_event("web", f"联网搜索：{q[:40]}", "dispatcher")
            try:
                docs = await asyncio.to_thread(web_search, q, 5)
            except Exception:
                docs = []
            if docs:
                search_ctx = "\n".join(f"[{j + 1}] {d['title']}\n{d['snippet']}" for j, d in enumerate(docs))
                _log_event("web", f"搜到 {len(docs)} 条资料", "dispatcher")

        # ===== 生成 → 批评 → 验证 三段流水线（替代原「多角色串行接力 + 反思」）=====
        # 两轮外部强制：第 1 轮多模型各自独立生成；第 2 轮批评 + 可执行验证 + 合成。不循环复读。
        _log_event("route", f"多模型独立作答（{len(ENSEMBLE_MODELS)} 个模型隔离）→ 批评 → 验证", "dispatcher", "pro")
        artifacts = await _ensemble_generate(prompt, hist_text, mems, _hw_status_text(), search_ctx)
        ok_artifacts = [a for a in artifacts if a.get("ok")]

        critic_model = ROLE_MODELS.get("pro", MODEL)
        _log_event("route", f"批评 → {critic_model}（收敛结论 + 出可执行验证项）", "dispatcher", "pro")
        critic_data = await _critic(prompt, artifacts, critic_model)

        verify_results = await _verify(critic_data.get("验证项") or [])

        synth_model = ROLE_MODELS.get("pro", MODEL)
        _log_event("route", f"合成 → {synth_model}（融合验证证据出最终答案）", "dispatcher", "pro")
        final = await _synthesize(prompt, critic_data, verify_results, artifacts, synth_model)

        # trace：把各模型的独立结论记进结果，供前端 3D 场景 / 调试查看
        results = [
            {"role": _ENSEMBLE_ROLE.get(a["model"], "dispatcher"), "model": a["model"],
             "action": "独立作答", "text": (a.get("data") or {}).get("结论", "")}
            for a in artifacts if a.get("ok")
        ]

        state = "unparsed" if unparsed else ("assumed" if assume_note else "ok")
        prefix = _assume_prefix(assume_note, state)
        if prefix:
            final = prefix + final

        await asyncio.to_thread(
            self.mem.remember,
            f"多模型聚合[{dispatcher_model}]：{len(ok_artifacts)}/{len(ENSEMBLE_MODELS)} 个模型独立作答 → 批评 → 验证；{prompt[:80]}；最终结果：{final[:80]}",
        )
        _log_event("memory", "已写入长期记忆", "memory")
        plan_reason = plan_reason or f"多模型独立作答（{len(ok_artifacts)} 个）→ 批评 → 验证"
        return {"need_input": False, "answer": final, "steps": len(ok_artifacts), "state": state,
                "summary_role": "pro", "plan_reason": plan_reason, "assume": assume_note,
                "trace": results}


# ---------------------------------------------------------------------------
# 测试：提交任务验证 队列 + 并发 + 记忆 闭环
# ---------------------------------------------------------------------------

async def _run_test(sched: Scheduler) -> None:
    print(f"[test] 模型={MODEL}  并发={MAX_CONCURRENT}  base={OLLAMA_BASE}\n")

    await sched.start()
    t0 = time.time()

    # 1) 并发测试：5 个 echo 任务，每个 sleep 0.3s，优先级打乱
    #    并发=2 时总耗时约 ceil(5/2)*0.3 ≈ 0.9s，而非串行的 1.5s
    for i in range(5):
        pri = [2, 0, 1, 0, 2][i]
        await sched.submit(
            f"echo-{i}",
            {"kind": "echo", "text": f"任务{i}", "delay": 0.3},
            priority=pri,
        )

    # 2) 分工路由自检：打印角色表 + 验证 pick_model 正确分流（不真调 GPU）
    print("[test] 模型分工表：")
    for role, m in ROLE_MODELS.items():
        print(f"  {role:<7} -> {m}")
    assert pick_model({"kind": "code"}) == ROLE_MODELS["code"], "code 路由错"
    assert pick_model({"role": "fast"}) == ROLE_MODELS["fast"], "fast 路由错"
    assert pick_model({"role": "vision"}) == ROLE_MODELS["vision"], "vision 路由错"
    assert pick_model({"model": "自定义模型"}) == "自定义模型", "显式 model 未优先"
    assert pick_model({"kind": "generate"}) == ROLE_MODELS["smart"], "默认 smart 路由错"
    print("  pick_model 路由自检通过\n")

    # 3) 真实调用两个不同角色（fast 摘要 + smart 问答），验证分工真生效
    await sched.submit(
        "summary-fast",
        {"kind": "summary", "prompt": "用一句话概括：今天天气很好，适合出门散步。"},
        priority=0,
    )
    await sched.submit(
        "ask-smart",
        {"kind": "generate", "prompt": "用一句话（不超过10字）回答：1+1等于几？"},
        priority=0,
    )

    await sched.join()
    elapsed = time.time() - t0
    await sched.stop()

    print(f"[test] 全部任务完成，总耗时 {elapsed:.2f}s\n")
    for r in _recent_tasks(20):
        run = r["done_at"] - r["started_at"]
        try:
            res = json.loads(r["result"])
            model = res.get("model", "-")
            brief = res.get("response") or res.get("echo") or r["result"]
        except Exception:
            model, brief = "-", r["result"]
        print(f"  {r['name']:<12} pri={r['priority']}  状态={r['status']:<7} 模型={model:<18} 运行={run:.2f}s  {str(brief)[:48]}")

    # 3) 记忆闭环：召回刚写入的记忆
    hits = sched.mem.recall("任务")
    print(f"\n[test] 记忆召回 {len(hits)} 条：")
    for h in hits[:5]:
        print(f"  - {h}")


# ---------------------------------------------------------------------------
# 网页控制台（方式 B）：一个极简 HTTP 页面，选调度员 + 交任务
# ---------------------------------------------------------------------------

WEB_HTML_PATH = os.path.join(ROOT, "web_ui.html")
HTTP_PORT = 8081


def _lan_ip() -> str:
    """取本机局域网 IPv4；失败时回退主机名解析。只用于展示手机访问地址。"""
    s = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.1.1", 80))
        ip = s.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        try:
            if s:
                s.close()
        except OSError:
            pass
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "127.0.0.1"


def _mobile_url() -> str:
    return f"http://{_lan_ip()}:{HTTP_PORT}/m"


def _load_web_html() -> str:
    """读取网页前端（已从本文件拆到 web_ui.html，方便单独维护）。

    拆分后，改前端界面直接编辑 web_ui.html 即可，本文件不再内嵌那一大段 HTML。
    之前所有前端改动（组合键多键同按、转视角、缩放/翻转/移速持久化等）
    都完整保留在 web_ui.html 里，一行没丢。
    """
    try:
        with open(WEB_HTML_PATH, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        # 文件缺失时给个占位页，避免整个调度器崩掉（正常情况不会走到这里）
        return "<!DOCTYPE html><html><body><h1>网页文件缺失：web_ui.html</h1></body></html>"


WEB_HTML = _load_web_html()

# 事件驱动的 3D 实时视图：web3d.html + 本地 three.js（不走 CDN，断网也能开）
WEB3D_PATH = os.path.join(ROOT, "web3d.html")
THREE_JS_PATH = os.path.join(ROOT, "three.min.js")

# 单条请求链路视图（/trace）：纯列表/时间轴，不碰 3D
TRACE_PATH = os.path.join(ROOT, "trace.html")


def _load_trace_html() -> str:
    try:
        with open(TRACE_PATH, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return "<!DOCTYPE html><html><body><h1>网页文件缺失：trace.html</h1></body></html>"


def _load_3d_html() -> str:
    try:
        with open(WEB3D_PATH, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return "<!DOCTYPE html><html><body><h1>网页文件缺失：web3d.html</h1></body></html>"


def _load_three_js() -> str:
    try:
        with open(THREE_JS_PATH, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return "window.THREE=null;"


# 3D 点阵正方体：点选 + 纯代码连通性判定（规模交给本地模型解析一句话）
GRID_PATH = os.path.join(ROOT, "grid.html")
# 点阵拾取 / 选中连线 / 连通判定共享内核：grid.html 与 web_ui.html 共用一份
GRIDCORE_PATH = os.path.join(ROOT, "gridcore.js")


def _load_grid_html() -> str:
    try:
        with open(GRID_PATH, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return "<!DOCTYPE html><html><body><h1>网页文件缺失：grid.html</h1></body></html>"


def _load_gridcore_js() -> str:
    try:
        with open(GRIDCORE_PATH, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return "window.GridCore=null;"


def _http_response(body: str, ctype: str, status: int = 200) -> str:
    reason = {200: "OK", 400: "Bad Request", 404: "Not Found", 500: "Internal Server Error"}.get(status, "OK")
    return (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: {ctype}\r\n"
        f"Content-Length: {len(body.encode('utf-8'))}\r\n"
        "Access-Control-Allow-Origin: *\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n\r\n"
        f"{body}"
    )


def _parse_request(raw: str):
    head, _, body = raw.partition("\r\n\r\n")
    lines = head.split("\r\n")
    method, path, _ = (lines[0].split(" ", 2) + ["", ""])[:3]
    headers = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return method, path, headers, body


# ---------------------------------------------------------------------------
# 异步对话任务：POST /chat 加 async=true 立即返回任务号，前端轮询 GET /job?id=
# 手机的 POST 容易被 Wi-Fi 抖动/锁屏打断，模型又要跑几十秒；任务化后结果丢不了。
# ---------------------------------------------------------------------------
CHAT_JOBS: dict[str, dict] = {}


async def _chat_once(sched: "Scheduler", req: dict) -> dict:
    """执行一轮对话（同步/异步共用）。参数非法时抛 ValueError。"""
    dispatcher = (req.get("dispatcher") or MODEL).strip()
    if _local_only():
        # 纯本地模式：不管会话之前记了什么 dispatcher，一律回落本地模型
        dispatcher = _local_model_name()
    sid = (req.get("session") or "").strip()
    msg = (req.get("prompt") or req.get("reply") or "").strip()
    images = [s for s in (req.get("images") or []) if isinstance(s, str) and s][:4]
    # 文本文件：前端读成 [{name, content}] 发来，拼进消息当上下文，交给普通/多模型流水线
    files = []
    for f in (req.get("files") or []):
        if isinstance(f, dict):
            name = str(f.get("name") or "").strip() or "文件"
            content = str(f.get("content") or "").strip()
            if content:
                files.append((name, content[:8000]))   # 单个文件最多 8000 字，防撑爆上下文
    files = files[:5]
    if not msg and not images and not files:
        raise ValueError("消息内容不能为空")
    if files:
        file_text = "\n\n".join(f"【文件：{n}】\n{c}" for n, c in files)
        msg = (msg + "\n\n" + file_text) if msg else ("（发来文件）\n\n" + file_text)
    if not msg:
        msg = "（发来一张图片）"
    sess = SESSIONS.get(sid) if sid else None
    if not sess:
        # 客户端指定了会话名就沿用它（同一会话可跨页面/设备共享上下文），
        # 没指定才新生成一个随机 id。
        sid = sid or uuid.uuid4().hex
        sess = {"history": [], "dispatcher": dispatcher, "summary": "", "summary_until": 0}
        SESSIONS[sid] = sess
    else:
        if dispatcher and dispatcher != sess.get("dispatcher"):
            sess["dispatcher"] = dispatcher
    sess["history"].append({"role": "user", "content": msg})
    tr = _trace_start(msg, sid)   # 本轮链路：之后所有 _log_event 自动归到这次提问下
    try:
        if images:
            result = await sched.vision_chat(sess["history"], images, sess=sess)
        else:
            result = await sched.chat(sess["history"], sess["dispatcher"],
                                      near_role=(req.get("near") or "").strip() or None, sess=sess,
                                      sess_id=sid)
    except Exception as e:
        _trace_finish(tr, error=str(e))
        # 失败也是一条「坑」：记进台账，下一轮注入时模型能看见，不用用户重复描述
        _state_add("这轮执行失败", why=f"用户：{msg}", pit=str(e))
        raise
    _trace_finish(tr, result)
    _state_track(msg, result)
    if result.get("answer"):
        sess["history"].append({"role": "assistant", "content": result["answer"]})
        _maybe_capture_feedback(result.get("summary_role") or "dispatcher", result["answer"])
    elif result.get("need_input"):
        sess["history"].append({"role": "assistant", "content": result["question"]})
    result["session"] = sid
    result["model_mode"] = _model_mode()
    _save_session(sid, sess)
    return result


async def _run_chat_job(sched: "Scheduler", jid: str, req: dict) -> None:
    try:
        res = await _chat_once(sched, req)
        CHAT_JOBS[jid] = {"done": True, "result": res, "t": time.time()}
    except Exception as e:
        CHAT_JOBS[jid] = {"done": True, "error": str(e), "t": time.time()}
    now = time.time()
    for k, v in list(CHAT_JOBS.items()):
        if now - float(v.get("t") or now) > 600:
            CHAT_JOBS.pop(k, None)


async def _handle_http(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, sched: "Scheduler") -> None:
    try:
        # 先读完请求头，再按 Content-Length 读完整个请求体。
        # 不能只 read(65536) 一次：图片的 base64 有几百 KB，只读开头会把 JSON 截断。
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=60)
    except Exception:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return

    clen = 0
    for ln in head.decode("utf-8", "ignore").split("\r\n")[1:]:
        if ln.lower().startswith("content-length:"):
            try:
                clen = int(ln.split(":", 1)[1].strip())
            except Exception:
                clen = 0
    body = b""
    try:
        while len(body) < clen:
            chunk = await asyncio.wait_for(reader.read(clen - len(body)), timeout=60)
            if not chunk:
                break
            body += chunk
    except Exception:
        pass
    raw = (head + body).decode("utf-8", "ignore")

    status, ctype, resp_body = 200, "application/json; charset=utf-8", ""
    try:
        method, path, headers, body = _parse_request(raw)
        # 访问限制：请求经 Cloudflare 隧道而来（带 CF-Ray / CF-Connecting-IP）时，
        # 只放行 /v1 模型接口（仍需 Bearer Key），其余 UI/状态/配置/对话等路径一律 403，
        # 防止整个控制台被隧道暴露到公网。局域网/本机直连（无 CF 头）不受影响。
        via_tunnel = ("cf-ray" in headers) or ("cf-connecting-ip" in headers) or ("cf-visitor" in headers)
        if via_tunnel and not path.startswith("/v1/"):
            status, ctype, resp_body = 403, "application/json; charset=utf-8", json.dumps({"error": {"message": "该路径仅限局域网访问；隧道只对外开放 /v1 模型接口", "type": "forbidden"}}, ensure_ascii=False)
        elif method == "GET" and path in ("/", "/index.html", "/m"):
            # 每次请求都读最新 web_ui.html（前端热更新：改完刷新即生效，不用重启调度器）
            ctype, resp_body = "text/html; charset=utf-8", await asyncio.to_thread(_load_web_html)
        elif method == "GET" and path in ("/3d", "/3d.html"):
            # 事件驱动的 3D 实时视图（同样热更新）
            ctype, resp_body = "text/html; charset=utf-8", await asyncio.to_thread(_load_3d_html)
        elif method == "GET" and path in ("/trace", "/trace.html"):
            # 单条请求链路：按一次提问分组的时间轴（纯文字，不碰 3D）
            ctype, resp_body = "text/html; charset=utf-8", await asyncio.to_thread(_load_trace_html)
        elif method == "GET" and path.split("?")[0] == "/traces":
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            try:
                limit = max(1, min(40, int((qs.get("limit") or ["20"])[0])))
            except ValueError:
                limit = 20
            resp_body = json.dumps({"traces": _traces_view(limit), "now": time.time()}, ensure_ascii=False)
        elif method == "GET" and path == "/three.min.js":
            # 本地 three.js；走隧道时会被上面的 via_tunnel 规则挡掉，仅局域网可用
            ctype, resp_body = "application/javascript; charset=utf-8", await asyncio.to_thread(_load_three_js)
        elif method == "GET" and path == "/gridcore.js":
            # 点阵拾取 / 选中连线 / 连通判定共享内核（热更新，仅局域网）
            ctype, resp_body = "application/javascript; charset=utf-8", await asyncio.to_thread(_load_gridcore_js)
        elif method == "GET" and path in ("/grid", "/grid.html"):
            # 3D 点阵正方体（热更新，同样只限局域网）
            ctype, resp_body = "text/html; charset=utf-8", await asyncio.to_thread(_load_grid_html)
        elif method == "POST" and path == "/grid/resolve":
            req = json.loads(body or "{}")
            size = await asyncio.to_thread(
                _resolve_geometry, req.get("text") or "", req.get("type") or "")
            resp_body = json.dumps(size, ensure_ascii=False)
        elif method == "POST" and path == "/grid/analyze":
            req = json.loads(body or "{}")
            res = await asyncio.to_thread(
                _analyze_grid, req.get("nx"), req.get("ny"), req.get("nz"),
                req.get("selected"), req.get("edges"))
            resp_body = json.dumps(res, ensure_ascii=False)
        elif path.startswith("/v1/"):
            # OpenAI 兼容接口：让外部/云端客户端经公网隧道调用本地模型。
            # 必须带 Authorization: Bearer <key>；未配置 Key 时整段关闭（503）。
            if not _api_key():
                status = 503
                resp_body = json.dumps({"error": {"message": "服务端未配置 API Key（设 AI_SCHEDULER_API_KEY 或写 scheduler_data/api_key.txt）", "type": "config_error"}}, ensure_ascii=False)
            elif not _auth_ok(headers):
                status = 401
                resp_body = json.dumps({"error": {"message": "鉴权失败：请带 Authorization: Bearer <key>", "type": "auth_error"}}, ensure_ascii=False)
            elif method == "GET" and path == "/v1/models":
                data = [{"id": m, "object": "model", "owned_by": "local"} for m in _ollama_models()]
                resp_body = json.dumps({"object": "list", "data": data}, ensure_ascii=False)
            elif method == "POST" and path == "/v1/chat/completions":
                try:
                    payload = json.loads(body or "{}")
                except Exception:
                    payload = None
                if not isinstance(payload, dict):
                    status = 400
                    resp_body = json.dumps({"error": {"message": "请求体必须是 JSON 对象", "type": "invalid_request_error"}}, ensure_ascii=False)
                else:
                    payload["stream"] = False   # 本服务整包返回，暂不支持 SSE 流式

                    def _forward_openai():
                        r = requests.post(OLLAMA_BASE + "/v1/chat/completions", json=payload, timeout=600)
                        return r.status_code, r.text

                    st, txt = await asyncio.to_thread(_forward_openai)
                    status, resp_body = st, txt
            else:
                status = 404
                resp_body = json.dumps({"error": {"message": "未知的 /v1 路径", "type": "not_found"}}, ensure_ascii=False)
        elif method == "GET" and path == "/models":
            resp_body = json.dumps(_ollama_models(), ensure_ascii=False)
        elif method == "GET" and path == "/videos":
            resp_body = json.dumps({"videos": await asyncio.to_thread(_recent_videos)}, ensure_ascii=False)
        elif method == "POST" and path == "/video/link":
            # 指定链接 → 下载 → 转写 → 翻译 → 总结（同步，可能要几分钟）。body: {url, translate=true, target="zh"}
            try:
                req = json.loads(body or "{}")
            except Exception:
                req = {}
            url = _extract_url(str(req.get("url") or ""))
            if not url:
                status, resp_body = 400, json.dumps({"ok": False, "error": "缺少 url（需 http/https 链接）"}, ensure_ascii=False)
            else:
                res = await asyncio.to_thread(
                    _video_finder_link, url, bool(req.get("translate", True)), str(req.get("target") or "zh"))
                if not res.get("ok"):
                    status = 500
                resp_body = json.dumps(res, ensure_ascii=False)
        elif method == "GET" and path.split("?")[0] == "/video/file":
            # 链接结果的视频画面（只允许读 links/media 目录）。支持 Range：浏览器拖进度条靠它分段读取
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            name = os.path.basename(str((qs.get("name") or [""])[0]))
            fp = os.path.join(LINK_MEDIA_DIR, name) if name else ""
            if not name or not os.path.isfile(fp):
                status, resp_body = 404, json.dumps({"error": "视频文件不存在"}, ensure_ascii=False)
            else:
                total = os.path.getsize(fp)
                m = re.match(r"bytes=(\d*)-(\d*)$", (headers.get("range") or "").strip())
                start, end = 0, total - 1
                if m:
                    if m.group(1):
                        start = int(m.group(1))
                    elif m.group(2):                       # "bytes=-500" 取末尾 500 字节
                        start = max(0, total - int(m.group(2)))
                    if m.group(1) and m.group(2):
                        end = min(int(m.group(2)), total - 1)
                length = max(0, end - start + 1)

                def _read_slice(p=fp, s=start, n=length):
                    with open(p, "rb") as f:
                        f.seek(s)
                        return f.read(n)

                chunk = await asyncio.to_thread(_read_slice)
                partial = bool(m)
                ext = name.rsplit(".", 1)[-1].lower()
                ctype_v = {"webm": "video/webm", "mkv": "video/x-matroska", "mp3": "audio/mpeg",
                           "wav": "audio/wav"}.get(ext, "video/mp4")
                head_out = (f"HTTP/1.1 {206 if partial else 200} {'Partial Content' if partial else 'OK'}\r\n"
                            f"Content-Type: {ctype_v}\r\nContent-Length: {len(chunk)}\r\n"
                            f"Accept-Ranges: bytes\r\nAccess-Control-Allow-Origin: *\r\n"
                            f"Cache-Control: no-store\r\nConnection: close\r\n")
                if partial:
                    head_out += f"Content-Range: bytes {start}-{end}/{total}\r\n"
                writer.write(head_out.encode("ascii") + b"\r\n" + chunk)
                await writer.drain()
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
                return
        elif method == "POST" and path == "/cancel":
            cancel = await asyncio.to_thread(_video_finder_cancel)
            vf_status = await asyncio.to_thread(_video_finder_status)
            resp_body = json.dumps({"ok": cancel.get("ok"), "error": cancel.get("error", ""), "status": vf_status}, ensure_ascii=False)
        elif method == "GET" and path.split("?")[0] == "/mode":
            resp_body = json.dumps({
                "ok": True, "mode": _model_mode(), "local": _local_only(),
                "cloud_ready": _cloud_ready(), "cloud_model": CLOUD_MODEL if _cloud_ready() else "",
            }, ensure_ascii=False)
        elif method == "POST" and path.split("?")[0] == "/mode":
            req = json.loads(body or "{}")
            m = str(req.get("mode") or ("local" if req.get("local") else "")).strip().lower()
            if m not in ("local", "cloud"):
                status, resp_body = 400, json.dumps({"ok": False, "error": "mode 只能是 local 或 cloud"}, ensure_ascii=False)
            else:
                cur = _set_model_mode(m)
                _notify_entity_owner(cur, force=True)
                _log_event("route",
                           "模型操作模式 → 纯本地（禁用云端模型）" if cur == "local"
                           else f"模型操作模式 → 云端（允许 {CLOUD_MODEL if _cloud_ready() else '未配置'}）",
                           "dispatcher", "user")
                resp_body = json.dumps({
                    "ok": True, "mode": cur, "local": cur == "local",
                    "cloud_ready": _cloud_ready(), "cloud_model": CLOUD_MODEL if _cloud_ready() else "",
                }, ensure_ascii=False)
        elif method == "GET" and path == "/config":
            resp_body = json.dumps({"roles": current_roles(), "models": _ollama_models()}, ensure_ascii=False)
        elif method == "POST" and path == "/config":
            req = json.loads(body or "{}")
            roles = req.get("roles")
            if not isinstance(roles, dict):
                status, resp_body = 400, json.dumps({"error": "roles 必须是对象"}, ensure_ascii=False)
            else:
                save_roles(roles)
                resp_body = json.dumps({"ok": True, "roles": current_roles()}, ensure_ascii=False)
        elif method == "GET" and path == "/status":
            _notify_entity_owner(_model_mode())
            resp_body = json.dumps({
                "events": list(EVENT_LOG),
                "queue_size": sched.queue.qsize(),
                "since": _EVENT_SEQ[0],
                "vf": await asyncio.to_thread(_video_finder_status),
                "platform_errors": dict(PLATFORM_ERRORS),
                "model_mode": _model_mode(),
                "cloud_ready": _cloud_ready(),
                "cloud_model": CLOUD_MODEL if _cloud_ready() else "",
                "mobile_url": _mobile_url(),
            }, ensure_ascii=False)
        elif method == "GET" and path.split("?")[0] == "/layout":
            try:
                layout = await asyncio.to_thread(_auto_layout)
                resp_body = json.dumps({"ok": True, "layout": layout}, ensure_ascii=False)
            except Exception as e:
                status, resp_body = 500, json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False)
        elif method == "GET" and path.split("?")[0] == "/history":
            # 只读：翻看某个会话的对话历史（供排查/助手自查；图片只留了文字描述）
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            sid = (qs.get("session") or ["web-main"])[0]
            if (qs.get("all") or [""])[0] == "1":
                resp_body = json.dumps(
                    {k: v.get("history", []) for k, v in SESSIONS.items()}, ensure_ascii=False)
            else:
                sess = SESSIONS.get(sid)
                resp_body = json.dumps(
                    {"session": sid, "history": (sess or {}).get("history", [])}, ensure_ascii=False)
        elif method == "GET" and path == "/metrics":
            now = time.time()
            if now - _HW_CACHE["t"] >= 2.5 or _HW_CACHE["gpu"] is None:
                _HW_CACHE["gpu"] = await asyncio.to_thread(_read_gpu)
                _HW_CACHE["cpu"] = await asyncio.to_thread(_read_cpu_temp)
                _HW_CACHE["t"] = now
            resp_body = json.dumps({
                "gpu": _HW_CACHE["gpu"], "cpu": _HW_CACHE["cpu"],
                "speeds": _speed_summary(),
                "recent": list(SPEED_LOG)[-40:],
            }, ensure_ascii=False)
        elif method == "POST" and path == "/benchmark":
            req = json.loads(body or "{}")
            bmodel = (req.get("model") or "").strip()
            if not bmodel:
                status, resp_body = 400, json.dumps({"error": "model 不能为空"}, ensure_ascii=False)
            else:
                try:
                    t0 = time.time()
                    gb = await asyncio.to_thread(_read_gpu)
                    txt = await asyncio.to_thread(
                        _ollama_generate, "用一句话介绍一下你自己（这是测速，请简短回答）。", bmodel)
                    ga = await asyncio.to_thread(_read_gpu)
                    last = dict(SPEED_LOG[-1]) if SPEED_LOG else {}
                    resp_body = json.dumps({
                        "ok": True, "model": bmodel,
                        "elapsed": round(time.time() - t0, 1),
                        "output": txt[:80],
                        "tps": last.get("tps"), "first_ms": last.get("first_ms"),
                        "gpu_before": (gb or {}).get("temp"), "gpu_after": (ga or {}).get("temp"),
                    }, ensure_ascii=False)
                except Exception as e:
                    code, short = _classify_ollama_error(e)
                    resp_body = json.dumps({"ok": False, "model": bmodel, "code": code,
                                            "error": f"{short}：{e}"}, ensure_ascii=False)
        elif method == "POST" and path == "/chat":
            req = json.loads(body or "{}")
            if req.get("async"):
                jid = uuid.uuid4().hex
                CHAT_JOBS[jid] = {"done": False, "t": time.time()}
                asyncio.create_task(_run_chat_job(sched, jid, req))
                resp_body = json.dumps({"job": jid}, ensure_ascii=False)
            else:
                try:
                    result = await _chat_once(sched, req)
                except ValueError as e:
                    status, resp_body = 400, json.dumps({"error": str(e)}, ensure_ascii=False)
                else:
                    resp_body = json.dumps(result, ensure_ascii=False)
        elif method == "GET" and path.split("?")[0] == "/job":
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            jid = (qs.get("id") or [""])[0]
            j = CHAT_JOBS.get(jid)
            if not j:
                resp_body = json.dumps({"done": False, "missing": True}, ensure_ascii=False)
            else:
                resp_body = json.dumps({"done": bool(j.get("done")), "result": j.get("result"),
                                        "error": j.get("error")}, ensure_ascii=False)
        elif method == "POST" and path == "/retry":
            req = json.loads(body or "{}")
            sid = (req.get("session") or "").strip()
            sess = SESSIONS.get(sid) if sid else None
            # 重跑「最后一条用户消息」这一轮：先摘掉可能已挂上的 assistant 回复，保证 prompt 取到用户原话
            hist = list(sess["history"]) if (sess and sess.get("history")) else []
            if hist and hist[-1]["role"] == "assistant":
                hist = hist[:-1]
            if not hist or hist[-1]["role"] != "user":
                status, resp_body = 400, json.dumps({"error": "没有可重试的用户消息"}, ensure_ascii=False)
            else:
                result = await sched.chat(hist, sess.get("dispatcher", MODEL),
                                          near_role=(req.get("near") or "").strip() or None, sess=sess,
                                          sess_id=sid)
                content = result.get("answer") or result.get("question") or ""
                if result.get("answer"):
                    _maybe_capture_feedback(result.get("summary_role") or "dispatcher", result["answer"])
                sess["history"] = hist + ([{"role": "assistant", "content": content}] if content else [])
                result["session"] = sid
                resp_body = json.dumps(result, ensure_ascii=False)
        elif method == "POST" and path == "/restart_model":
            req = json.loads(body or "{}")
            resp_body = json.dumps(_restart_model(req.get("model") or ""), ensure_ascii=False)
        else:
            status, ctype, resp_body = 404, "text/plain; charset=utf-8", "Not Found"
    except Exception as e:
        status, ctype, resp_body = 500, "application/json; charset=utf-8", json.dumps({"error": str(e)}, ensure_ascii=False)

    try:
        writer.write(_http_response(resp_body, ctype, status).encode("utf-8"))
        await writer.drain()
    except Exception:
        pass
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 需求池：让本地模型能「主动提需求」——发现 bug / 想改进时，用 [需求] 格式说，
# 系统自动写进 feedback.jsonl，之后由开发者读取并改代码。模型只提、不改。
# ---------------------------------------------------------------------------
FEEDBACK_PATH = os.path.join(DATA_DIR, "feedback.jsonl")


def _save_feedback(source: str, problem: str, suggestion: str) -> bool:
    """把一条模型需求追加进需求池文件。"""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        entry = {"t": time.time(), "source": source, "problem": problem,
                 "suggestion": suggestion, "done": False}
        with open(FEEDBACK_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return True
    except Exception as e:
        print(f"[feedback] 写需求池失败：{e}")
        return False


def _extract_feedback(text: str) -> dict | None:
    """从回答里抠出 [需求] 结构化内容，返回 {problem, suggestion}；没有则 None。"""
    if "[需求]" not in (text or ""):
        return None
    seg = text.split("[需求]", 1)[1].strip()
    problem = suggestion = ""
    # 先按「建议」切开：前半是问题、后半是建议；再剥掉「问题：/建议：」前缀
    if "建议" in seg:
        head, _, tail = seg.partition("建议")
        problem = re.sub(r"^\s*问题\s*[:：]\s*", "", head).strip()
        suggestion = re.sub(r"^\s*[:：]\s*", "", tail).strip()
    else:
        problem = re.sub(r"^\s*问题\s*[:：]\s*", "", seg).strip()
    problem = problem.strip(" ；;")
    if not problem:
        problem = seg.strip(" ；;")
    return {"problem": problem, "suggestion": suggestion}


def _maybe_capture_feedback(source: str, text: str) -> bool:
    """检测回答里是否含 [需求]，有就写进需求池并记一条事件。"""
    fb = _extract_feedback(text)
    if not fb:
        return False
    if _save_feedback(source, fb["problem"], fb["suggestion"]):
        _log_event("feedback", f"{source} 提了需求：{fb['problem'][:40]}", "memory")
    return True


def _state_snapshot() -> str:
    """把当前本机模型分工/硬件拍成一条稳定事实，供写入长期记忆（内容固定，便于 mem0 覆盖旧的）。"""
    roles = "、".join(f"{r}={m}" for r, m in ROLE_MODELS.items())
    return (f"本机 AI 环境现状：硬件 RTX 5070 Ti 16G 显存 + 64G 内存；"
            f"模型分工：{roles}；"
            f"已知结论：qwen3:8b/14b 最适合作关键判断与问答，qwen2.5:3b 判断力弱、不要用来做关键判断。")


def _sync_state_to_memory(mem) -> None:
    """每次启动把最新状态写进长期记忆，避免记忆停留在旧配置（mem0 会自动更新同类记忆）。"""
    try:
        mem.remember(_state_snapshot())
        print("[scheduler] 已把当前模型配置/现状同步到长期记忆")
    except Exception as e:
        print(f"[scheduler] 状态同步记忆失败（忽略）：{e}")


async def run_web(sched: "Scheduler", host: str = "0.0.0.0", port: int = 8081) -> None:
    """常驻：起调度器 + 网页控制台。"""
    global HTTP_PORT
    HTTP_PORT = port
    await sched.start()
    await asyncio.to_thread(_load_sessions)   # 恢复历史会话：重启后仍能翻对话
    _state_path()                             # 确保状态台账文件存在（没有就建带表头的空台账）
    asyncio.create_task(asyncio.to_thread(_sync_state_to_memory, sched.mem))
    server = await asyncio.start_server(lambda r, w: _handle_http(r, w, sched), host, port)
    print(f"[scheduler] 网页控制台已启动：http://{host}:{port}  （手机用 http://192.168.1.10:{port}）")
    print(f"[scheduler] 并发={MAX_CONCURRENT}，默认模型={MODEL}。Ctrl+C 退出。")
    async with server:
        await server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(description="本地 AI 常驻调度器")
    parser.add_argument("--test", action="store_true", help="跑最小闭环测试后退出")
    parser.add_argument("--web", action="store_true", help="启动网页控制台（端口 8081）")
    parser.add_argument("--port", type=int, default=8081, help="网页控制台端口（默认 8081）")
    args = parser.parse_args()

    sched = Scheduler()
    if args.test:
        asyncio.run(_run_test(sched))
        return

    if args.web:
        try:
            asyncio.run(run_web(sched, port=args.port))
        except KeyboardInterrupt:
            _clear_run_lock()
            print("\n[scheduler] 已停止。")
        return

    print(f"[scheduler] 常驻运行中（模型={MODEL}，并发={MAX_CONCURRENT}）。Ctrl+C 退出。")
    try:
        asyncio.run(sched.run_forever())
    except KeyboardInterrupt:
        _clear_run_lock()
        print("\n[scheduler] 已停止。")


if __name__ == "__main__":
    main()
