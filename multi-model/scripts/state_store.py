"""运行状态持久化（~/.config/multi-model/state.json）：失败冷却与审查 2 轮硬计数。

设计规则：
1. 失败冷却与审查轮次彻底分离：基础设施失败绝不消耗审查轮次；
2. 冷却按故障范围隔离：auth_error 冷却整个 provider，其他错误只冷却 (provider, model)。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Iterator

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

DEFAULT_COOLDOWN_SECONDS = 300


class StateError(Exception):
    """状态文件损坏或被冷却/轮次护栏拦截。"""


class TaskStopped(StateError):
    """任务已被用户停止，未经用户同意不再派发。"""


def config_dir() -> Path:
    return Path(os.environ.get("MULTI_MODEL_HOME", Path.home() / ".config" / "multi-model"))


def state_file() -> Path:
    return config_dir() / "state.json"


def lock_file() -> Path:
    return config_dir() / ".state.lock"


@contextlib.contextmanager
def state_lock() -> Iterator[None]:
    with file_lock(lock_file()):
        yield


@contextlib.contextmanager
def file_lock(path: Path, wait: float = 15.0) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if fcntl is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StateError("锁正被占用") from None
        elif msvcrt is not None:
            # 空文件也能锁第一个字节；先写一个字节反而会撞上别人刚拿到的锁。
            handle.seek(0)
            deadline = time.time() + wait
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.time() >= deadline:
                        raise StateError("等待状态文件锁超时") from None
                    time.sleep(0.05)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass


def cooldown_seconds() -> int:
    raw = os.environ.get("MULTI_MODEL_COOLDOWN")
    if raw is not None:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return DEFAULT_COOLDOWN_SECONDS


def load_state() -> dict[str, dict[str, object]]:
    path = state_file()
    if not path.exists():
        return {"failed": {}, "rounds": {}, "stopped": {}, "active": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise StateError(f"状态文件 {path} 损坏：{error}") from None
    if not isinstance(raw, dict):
        raise StateError(f"状态文件 {path} 必须是 JSON 对象")
    failed = raw.get("failed") if isinstance(raw.get("failed"), dict) else {}
    rounds = raw.get("rounds") if isinstance(raw.get("rounds"), dict) else {}
    stopped = raw.get("stopped") if isinstance(raw.get("stopped"), dict) else {}
    active = raw.get("active") if isinstance(raw.get("active"), dict) else {}
    return {"failed": dict(failed), "rounds": dict(rounds), "stopped": dict(stopped), "active": dict(active)}


def save_state(state: dict[str, dict[str, object]]) -> None:
    write_atomic(state_file(), json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def failure_key(provider: str, model: str, error_kind: str) -> str:
    if error_kind == "auth_error":
        return f"{provider}:__auth__"
    return f"{provider}:{model or 'default'}"


def check_switched_on(provider: str) -> None:
    """用户在办公室模型库关闭的公司不派活，--force 也不放行；没有这个文件就是全部开启。"""
    try:
        off = json.loads((config_dir() / "switches.json").read_text(encoding="utf-8"))["off"]
    except FileNotFoundError:
        return
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise StateError(f"读不了模型开关 switches.json：{error}") from None
    if provider in off:
        name = {"codex": "GPT", "claude": "Claude", "gemini": "Gemini"}[provider]
        raise StateError(f"{name} 已由用户在模型库关闭，不派活。请换其他公司的模型，或请用户开启。")


def check_cooldown(provider: str, model: str, *, force: bool = False) -> None:
    if force:
        return
    limit = cooldown_seconds()
    if limit <= 0:
        return
    state = load_state()
    now = time.time()
    for key in (f"{provider}:__auth__", f"{provider}:{model or 'default'}"):
        entry = state["failed"].get(key)
        if not isinstance(entry, dict):
            continue
        elapsed = now - float(entry.get("at", 0))
        if 0 <= elapsed < limit:
            remain = int(limit - elapsed)
            kind = entry.get("kind", "unknown")
            why = entry.get("why", "")
            raise StateError(
                f"{key} 在 {int(elapsed)} 秒前刚因 {kind} 失败（{why}），"
                f"冷却中（还剩 {remain} 秒）。建议切换其他模型或排查后加 --force 重试。"
            )


def record_failure(provider: str, model: str, error_kind: str, why: str) -> None:
    with state_lock():
        state = load_state()
        key = failure_key(provider, model, error_kind)
        state["failed"][key] = {"at": time.time(), "kind": error_kind, "why": why[:200]}
        save_state(state)


def clear_failure(provider: str, model: str) -> None:
    with state_lock():
        state = load_state()
        changed = False
        for key in (f"{provider}:__auth__", f"{provider}:{model or 'default'}"):
            if key in state["failed"]:
                del state["failed"][key]
                changed = True
        if changed:
            save_state(state)


def mark_stopped(task_id: str, workdir: Path) -> None:
    with state_lock():
        state = load_state()
        state["stopped"][task_id] = {"at": time.time(), "workdir": os.path.normcase(str(workdir))}
        save_state(state)


def check_stopped(task_id: str | None, workdir: Path, *, resume: bool = False) -> None:
    """停过的任务不再派发；没带编号时按项目目录认，避免漏带编号绕过停止。"""
    folder = os.path.normcase(str(workdir))
    def matching(state: dict[str, dict[str, object]]) -> list[str]:
        if task_id:
            return [task_id] if task_id in state["stopped"] else []
        return [key for key, entry in state["stopped"].items()
                if isinstance(entry, dict) and entry.get("workdir") == folder]
    found = matching(load_state())
    if not found:
        return
    if not resume:
        raise TaskStopped(
            f"任务 {'、'.join(found)} 已被用户停止。不要重派或改用子代理，先问用户；"
            "用户同意继续后加 --resume-stopped。")
    with state_lock():
        state = load_state()
        for key in matching(state):
            del state["stopped"][key]
        save_state(state)


def task_round_key(workdir: Path, role: str, base: str | None, task_id: str | None,
                   brief: Path | None = None, paths: list[str] | None = None) -> str:
    if task_id:
        return f"task:{task_id}:{role}"
    scope_parts = [os.path.normcase(str(workdir.resolve())), base or "none", role]
    if paths:
        scope_parts.append("paths:" + hashlib.sha1("\0".join(sorted(paths)).encode("utf-8")).hexdigest()[:12])
    elif brief is not None:
        scope_parts.append("brief:" + os.path.normcase(str(brief.resolve())))
    return "path:" + "|".join(scope_parts)


def check_round_limit(round_key: str, max_rounds: int, *, force: bool = False) -> int:
    """返回本次即将执行的轮次号（1-based）；超过 max_rounds 则拦截。"""
    if max_rounds <= 0:
        return 1
    state = load_state()
    prev = int(state["rounds"].get(round_key, 0))
    if prev >= max_rounds and not force:
        raise StateError(
            f"该任务审查已达上限（已完成 {prev}/{max_rounds} 轮有效审查），"
            "按规则停下交由用户裁决；确需继续请加 --force。"
        )
    return prev + 1


def round_limits(round_key: str, role: str, reviewer: str, max_rounds: int) -> list[tuple[str, int]]:
    """cross-check 按复核者各算，另设合计上限，换人不能无限续；其他场景同一任务共用上限，保住写审循环的 2 轮。"""
    if role != "cross-check":
        return [(round_key, max_rounds)]
    return [(f"{round_key}:{reviewer}", max_rounds), (round_key, 2 * max_rounds)]


def check_round_limits(limits: list[tuple[str, int]], *, force: bool = False) -> int:
    """逐项检查，返回第一项（这位复核者）的轮次号。"""
    return [check_round_limit(key, limit, force=force) for key, limit in limits][0]


def take_slot(limits: list[tuple[str, int]], seconds: int, *, force: bool = False) -> str | None:
    """审查期间先占住名额，同时派出的几次合起来也不超上限。进程被强行结束时，名额到期自动放开。"""
    limits = [] if force else [(key, limit) for key, limit in limits if limit > 0]
    if not limits:
        return None
    token = uuid.uuid4().hex
    with state_lock():
        state, now = load_state(), time.time()
        active = {key: {name: until for name, until in held.items() if until > now}
                  for key, held in state["active"].items() if isinstance(held, dict)}
        for key, limit in limits:
            held = active.setdefault(key, {})
            if int(state["rounds"].get(key, 0)) + len(held) >= limit:
                raise StateError(f"该任务还有 {len(held)} 次审查在进行，再派会超过 {limit} 轮上限，请等它们结束。")
            held[token] = now + seconds
        state["active"] = {key: held for key, held in active.items() if held}
        save_state(state)
    return token


def free_slot(token: str | None) -> None:
    if token is None:
        return
    with state_lock():
        state = load_state()
        active = {key: {name: until for name, until in held.items() if name != token}
                  for key, held in state["active"].items() if isinstance(held, dict)}
        state["active"] = {key: held for key, held in active.items() if held}
        save_state(state)


def record_review_round(limits: list[tuple[str, int]]) -> None:
    """仅在产出有效 PASS/FAIL 结论后累加，基础设施失败不调用本函数。"""
    with state_lock():
        state = load_state()
        for key, _ in limits:
            state["rounds"][key] = int(state["rounds"].get(key, 0)) + 1
        save_state(state)
