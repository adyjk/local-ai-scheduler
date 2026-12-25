"""把桌面侧事实包装成统一 observed 形状；判定只走 ui_verdict.judge。"""
from __future__ import annotations

import ui_verdict


def desktop_observed(window_title="", hwnd=None, focus_ref=None,
                     field_values=None, texts=None, got=None):
    return {
        "domain": "desktop",
        "url": "",
        "title": str(window_title or ""),
        "values": {
            "got": str(got if got is not None else ""),
            "titles": [str(x) for x in (texts or [])],
            "field_values": dict(field_values or {}),
            "focus_ref": focus_ref,
            "hwnd": hwnd,
        },
    }


def desktop_form_expect(fields):
    return {"oracle": "form", "fields": dict(fields or {})}


def judge_desktop_form(window_title, field_values, expected_fields, hwnd=None,
                       focus_ref=None, claimed=None):
    """Convenience wrapper proving desktop uses the exact same judge entry."""
    return ui_verdict.judge(
        desktop_observed(window_title=window_title, hwnd=hwnd, focus_ref=focus_ref,
                         field_values=field_values),
        desktop_form_expect(expected_fields),
        claimed=claimed,
    )