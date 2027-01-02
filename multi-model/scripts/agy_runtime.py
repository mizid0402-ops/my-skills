"""Antigravity CLI (agy.exe) 运行时适配器。

通过 --input-format stream-json --output-format stream-json --no-server 执行非交互与续聊，
突破 Windows 32KB 命令行长度限制，并保持基础型号与思考档位分离（防自审与会议选席一致）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import guard

EFFORT_SUFFIX_RE = re.compile(r"^(gemini-4-(?:neon|carbon|hydrogen)|gemini-helium)-(low|medium|high|xhigh)$", re.I)

MODEL_EFFORTS: dict[str, tuple[str, ...]] = {
    "gemini-4-neon": ("low", "medium", "high", "xhigh"),
    "gemini-4-carbon": ("low", "medium", "high"),
    "gemini-4-hydrogen": ("low", "medium", "high", "xhigh"),
    "gemini-helium": ("low", "medium", "high", "xhigh"),
}


def locate_agy(explicit: str | None = None) -> str | None:
    if explicit and Path(explicit).is_file():
        return str(Path(explicit))
    for name in ("agy.exe", "agy"):
        found = shutil.which(name)
        if found:
            return found
    candidates: list[Path] = []
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "agy" / "bin" / "agy.exe")
        candidates.append(Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")
    else:
        candidates.append(Path.home() / ".local" / "bin" / "agy")
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def is_agy_exe(exe: str) -> bool:
    return Path(exe).stem.lower() == "agy"


def split_model_effort(model: str, effort: str | None = None) -> tuple[str, str | None]:
    """将 gemini-4-neon-high 拆成 ('gemini-4-neon', 'high')，避免防自审和会议席位错配。"""
    m = EFFORT_SUFFIX_RE.match(model.strip())
    if m:
        base, embedded = m.group(1).lower(), m.group(2).lower()
        return base, (effort or embedded).lower()
    return model.strip(), effort.lower() if effort else None


def resolve_agy_model(base_model: str, effort: str | None = None) -> str:
    """把基础型号和思考档位拼回 agy.exe 接受的型号 ID，超限时自动回落到该型号最高档。"""
    base, eff = split_model_effort(base_model, effort)
    supported = MODEL_EFFORTS.get(base)
    if not supported:
        return base_model
    chosen = eff or "medium"
    if chosen not in supported:
        # e.g. xhigh/max on carbon -> high
        chosen = supported[-1] if chosen in ("xhigh", "max") else supported[0]
    return f"{base}-{chosen}"


def parse_stream_json(stdout: str) -> dict[str, Any]:
    """从 agy stream-json 输出中提取 init/result、conversation_id、正文与用量。"""
    conv_id: str | None = None
    init_model: str | None = None
    result_obj: dict[str, Any] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        ev = obj.get("event")
        if ev == "init":
            if obj.get("conversation_id"):
                conv_id = str(obj["conversation_id"])
            init_data = obj.get("init")
            if isinstance(init_data, dict) and init_data.get("model"):
                init_model = str(init_data["model"])
        elif ev == "result" and isinstance(obj.get("result"), dict):
            result_obj = obj["result"]
            if result_obj.get("conversation_id"):
                conv_id = str(result_obj["conversation_id"])
        elif "status" in obj and "response" in obj:
            result_obj = obj
            if obj.get("conversation_id"):
                conv_id = str(obj["conversation_id"])
    return {
        "conversation_id": conv_id,
        "init_model": init_model,
        "status": str(result_obj.get("status") or ""),
        "response": str(result_obj.get("response") or "").strip(),
        "error": str(result_obj.get("error") or ""),
        "usage": result_obj.get("usage") if isinstance(result_obj.get("usage"), dict) else {},
    }


def agy_command(exe: str, *, writable: bool, model: str, effort: str | None = None,
                session_id: str | None = None) -> list[str]:
    agy_model = resolve_agy_model(model, effort)
    cmd = [
        exe,
        "--model", agy_model,
        "--mode", "accept-edits" if writable else "plan",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--no-server",
    ]
    if session_id:
        cmd += ["--resume", session_id]
    return cmd


def run_agy_turn(
    exe: str,
    workdir: Path,
    prompt: str,
    *,
    model: str,
    effort: str | None,
    writable: bool,
    log: Path,
    timeout: int,
    session_id: str | None = None,
    run: Any = None,
) -> tuple[int, dict[str, Any], str]:
    cmd = agy_command(exe, writable=writable, model=model, effort=effort, session_id=session_id)
    payload = (json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n").encode("utf-8")
    with log.open("wb") as err_stream:
        proc = subprocess.Popen(
            cmd,
            cwd=workdir,
            env=guard.child_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=err_stream,
        )
        stdout_bytes = guard.communicate(proc, payload, timeout, run)
    stdout_text = stdout_bytes.decode("utf-8", errors="replace")
    with log.open("ab") as stream:
        stream.write(b"\n--- STDOUT ---\n")
        stream.write(stdout_bytes)
    parsed = parse_stream_json(stdout_text)
    if run is not None and parsed.get("conversation_id"):
        run.update(session_id=parsed["conversation_id"])
    return proc.returncode, parsed, stdout_text
