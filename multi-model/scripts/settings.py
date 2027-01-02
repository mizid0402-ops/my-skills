"""多模型共享配置读取（~/.config/multi-model/settings.json）。

不写死子代理上限和会议默认参数；缺文件或缺键使用内置默认值，JSON 损坏直接报错。
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import state_store

DEFAULTS: dict[str, Any] = {
    "schema_version": 1,
    "delegation": {
        "max_subagents": 5,
        "budget_scope": "task",
    },
    "conference": {
        "default_rounds": 3,
        "max_rounds": 5,
        "stop_on_consensus": True,
        "hands_on": True,
        "auto_apply_small": True,
        "small_change": {
            "max_files": 3,
            "max_lines": 80,
        },
        "copy_keep_days": 7,
        "auto_handoff": False,
    },
}


def settings_file() -> Path:
    return state_store.config_dir() / "settings.json"


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], val)
        else:
            out[key] = val
    return out


def load_settings() -> dict[str, Any]:
    path = settings_file()
    if not path.is_file():
        return deepcopy(DEFAULTS)
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as err:
        raise ValueError(f"配置文件损坏，请检查 {path}：{err}") from None
    if not isinstance(raw, dict):
        raise ValueError(f"配置文件根对象必须是 JSON 对象：{path}")
    return _merge(DEFAULTS, raw)


def max_subagents() -> int:
    cfg = load_settings()
    val = cfg.get("delegation", {}).get("max_subagents", 5)
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        return 5
    return val


def budget_scope() -> str:
    cfg = load_settings()
    val = cfg.get("delegation", {}).get("budget_scope", "task")
    return val if val in ("task", "per_member") else "task"


def delegation_note() -> str:
    limit = max_subagents()
    if limit <= 0:
        return ""
    scope = "整场任务共享" if budget_scope() == "task" else "单次派发最多"
    return (
        f"子模型协作授权：你可以按需调用自己的子模型/子代理辅助查证、分析或完成子任务"
        f"（默认上限 {limit} 个，{scope}，可通过 ~/.config/multi-model/settings.json 调整）。"
        f"子代理必须遵守本次任务相同的读写范围与安全限制，最终结论由你核实汇总。"
    )
