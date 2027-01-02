"""跨平台安全守卫：递归防嵌套、宿主识别、目录前后快照、允许路径检查与进程树终止。"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import subprocess
import threading
import time
from pathlib import Path

POLL_SECONDS = 0.5
HASH_LIMIT = 5 * 1024 * 1024
ACTIVE_MARK = "MULTI_MODEL_ACTIVE"
HOST_SESSION_VARS = (
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CODEX_THREAD_ID",
    "CODEX_CI",
    "CODEX_SANDBOX",
)


class StoppedByUser(Exception):
    """用户在派活记录里放了 stop 文件。"""


def detect_host_provider(explicit_me: str | None = None) -> str | None:
    if explicit_me:
        return None if explicit_me == "none" else explicit_me
    if os.environ.get("ANTIGRAVITY_AGENT") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "gemini"
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude"
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_CI") or os.environ.get("CODEX_SANDBOX"):
        return "codex"
    return None


def check_not_nested() -> None:
    if os.environ.get(ACTIVE_MARK):
        raise RuntimeError("当前处于被派发的子会话中，禁止再次向下派发")


def child_env() -> dict[str, str]:
    env = dict(os.environ)
    for var in HOST_SESSION_VARS:
        env.pop(var, None)
    env[ACTIVE_MARK] = "1"
    if os.name == "nt":
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def terminate_process_tree(proc: subprocess.Popen[bytes] | subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            capture_output=True, stdin=subprocess.DEVNULL,
        )
    else:
        proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def communicate(proc: subprocess.Popen[bytes], data: bytes, timeout: int, run=None) -> bytes | None:
    """等子进程结束，期间查停止请求；超时或停止时结束进程树。run 见 run_record.RunRecord。"""
    stdin, proc.stdin = proc.stdin, None

    def feed() -> None:
        try:
            with stdin:
                stdin.write(data)
        except OSError:
            pass  # 子进程没读完就退出，结果由输出判断

    # 子进程迟迟不读输入时，直接写会卡住，超时和停止都不起作用。
    threading.Thread(target=feed, daemon=True).start()
    deadline = time.monotonic() + timeout
    while True:
        try:
            return proc.communicate(timeout=max(0, min(POLL_SECONDS, deadline - time.monotonic())))[0]
        except subprocess.TimeoutExpired:
            if run is not None and run.stop_requested():
                terminate_process_tree(proc)
                raise StoppedByUser("用户已停止") from None
            if time.monotonic() >= deadline:
                terminate_process_tree(proc)
                raise


def snapshot(workdir: Path) -> tuple[str, dict[str, tuple[str, tuple[int, int] | str | None]]]:
    """记录目录当前 HEAD 与文件状态快照，用于只读场景事后防篡改校验。Git 项目里未提交的文件按内容比较。"""
    def stat_rel(rel: str) -> tuple[int, int] | None:
        try:
            st = (workdir / rel).stat()
            return st.st_size, st.st_mtime_ns
        except OSError:
            return None

    def content_rel(rel: str) -> tuple[int, int] | str | None:
        """大小和修改时间可以还原，内容不行；太大的文件仍按大小和时间。"""
        path = workdir / rel
        try:
            if path.is_file() and path.stat().st_size <= HASH_LIMIT:
                return hashlib.sha1(path.read_bytes()).hexdigest()
        except OSError:
            pass
        return stat_rel(rel)

    git = ["git", "--no-optional-locks", "-C", str(workdir), "-c", "core.quotePath=false"]
    listed = subprocess.run(
        git + ["status", "--porcelain", "-uall", "-z"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
    )
    if listed.returncode == 0:
        head_proc = subprocess.run(
            git + ["rev-parse", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
        )
        head = head_proc.stdout.strip() if head_proc.returncode == 0 else ""
        entries: dict[str, tuple[str, tuple[int, int] | None]] = {}
        tokens = listed.stdout.split("\0")
        idx = 0
        while idx < len(tokens):
            entry = tokens[idx]
            idx += 1
            if len(entry) <= 3:
                continue
            status, rel = entry[:2], entry[3:]
            entries[rel] = (status, content_rel(rel))
            if ("R" in status or "C" in status) and idx < len(tokens):
                old_rel = tokens[idx]
                idx += 1
                if old_rel:
                    entries[old_rel] = (status + "<-", content_rel(old_rel))
        return head, entries

    files: dict[str, tuple[str, tuple[int, int] | None]] = {}
    for root, dirs, names in os.walk(workdir):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "__pycache__", ".venv", "venv")]
        for name in names:
            rel = os.path.relpath(os.path.join(root, name), workdir)
            files[rel] = ("", stat_rel(rel))
    return "", files


def touched(
    before: dict[str, tuple[str, tuple[int, int] | None]],
    after: dict[str, tuple[str, tuple[int, int] | None]],
) -> list[str]:
    return sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))


def parse_porcelain_z_paths(raw_z: str) -> list[str]:
    """解析 `git status --porcelain -uall -z` 输出，提取所有改动路径（含重命名源和目标）。"""
    paths: list[str] = []
    tokens = raw_z.split("\0")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) <= 3:
            continue
        status, rel = entry[:2], entry[3:]
        paths.append(rel.replace("\\", "/"))
        if ("R" in status or "C" in status) and idx < len(tokens):
            old_rel = tokens[idx]
            idx += 1
            if old_rel:
                paths.append(old_rel.replace("\\", "/"))
    return paths


def check_allowed_paths(changed_paths: list[str], allow_patterns: list[str]) -> list[str]:
    """返回超出 allow_patterns 的改动路径列表；allow_patterns 为空时不做限制。"""
    if not allow_patterns:
        return []
    norms = [p.replace("\\", "/").strip().lower() for p in allow_patterns]
    out_of_scope: list[str] = []
    for raw in changed_paths:
        rel = raw.strip().strip('"').replace("\\", "/")
        low = rel.lower()
        ok = any(
            fnmatch.fnmatchcase(low, pat)
            or low == pat.rstrip("/")
            or low.startswith(pat.rstrip("/") + "/")
            for pat in norms
        )
        if not ok:
            out_of_scope.append(rel)
    return out_of_scope
