"""派活记录：每次派活一个文件夹 <配置目录>/runs/<run_id>/，供用户查看、停止和插话。

脚本写：
- run.json    状态，字段见 RunRecord；只由派活的进程写
- task.md     主控写的任务
- brief.md    实际发出的完整提示词，task.md 原样包含在内
- answer.md   完整回答
- turns.jsonl 答完之后的追加问答，每行 {id, time, role: user|model, text, seconds?, error?}
别的程序写：
- stop             空文件，要求停止；处理后由脚本删除
- inbox/<id>.json  用户留言 {id, time, text, context?}，先写 .tmp 再改名；context 是附带的背景，只发给模型，不算用户的话
留言的状态就是文件名，改名是原子的，所以不会既撤回又发出：
<id>.json 排队 → .sending.json → .sent.json 或 .failed.json（带 error）；发件方撤回改成 .cancelled.json。
记录写不进去时一律忽略，不影响派活。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

import state_store

VERSION = 1
WAIT_SECONDS = 300
RECENT_RUNS = 200


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def new_task_id() -> str:
    return f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


def valid_task_id(task_id: str) -> bool:
    """编号要当文件夹名用。"""
    return (bool(task_id) and not task_id.endswith((".", " ")) and not re.search(r'[\\/:*?"<>|\x00-\x1f]', task_id)
            and not re.match(r"(con|prn|aux|nul|com\d|lpt\d)(\.|$)", task_id, re.I))  # Windows 保留名


def runs_dir() -> Path:
    return state_store.config_dir() / "runs"


def _patiently(action: Callable[[], object]) -> None:
    """界面或杀毒软件正在读时，Windows 会暂时拒绝改名，稍等再试。"""
    for _ in range(20):
        try:
            action()
            return
        except PermissionError:
            time.sleep(0.05)
    action()


def _title(text: str) -> str:
    return next((line.strip("# \t") for line in text.splitlines() if line.strip("# \t")), "")[:60]


def process_alive(pid: object) -> bool:
    if os.name != "nt":
        return Path(f"/proc/{pid}").exists()
    found = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                           capture_output=True, stdin=subprocess.DEVNULL).stdout
    return f'"{pid}"'.encode() in found


def task_runs(task_id: str) -> list[RunRecord]:
    """同一任务最近的派活，旧的在前。"""
    try:
        folders = sorted(runs_dir().iterdir())[-RECENT_RUNS:]
    except OSError:
        return []
    runs = []
    for folder in folders:
        try:
            run = RunRecord.load(folder)
        except (OSError, ValueError):
            continue
        if run.data.get("task_id") == task_id:
            runs.append(run)
    return runs


def wait_for_replies(task_id: str) -> None:
    """等同一任务正在回答的留言答完。只在启动前等，同一批并行的派活不会互相等。"""
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline and any(run.replying() for run in task_runs(task_id)):
        time.sleep(1)


def collect_unread(task_id: str) -> list[dict[str, object]]:
    """取出主控还没读过的问答，每条只给一次。"""
    found: list[dict[str, object]] = []
    for run in task_runs(task_id):
        claimed = run.folder / f"read-{secrets.token_hex(4)}.jsonl"
        try:
            os.rename(run.folder / "unread.jsonl", claimed)
            found += [{"run_id": run.folder.name, **json.loads(line)}
                      for line in claimed.read_text(encoding="utf-8").splitlines()]
        except (OSError, ValueError):
            continue
    return found


class RunRecord:
    def __init__(self, **fields: object) -> None:
        self.folder: Path | None = None
        self.reply_error: str | None = None
        self.data: dict[str, object] = {
            "version": VERSION, "run_id": None, "task_id": None, "title": "", "scene": None,
            "provider": None, "model": None, "effort": None, "host": None, "reason": "",
            "project": None, "writable": False, "author": None, "round": None,
            "pid": os.getpid(), "started": now(), "ended": None, "status": "running",
            "error": None, "verdict": None, "usage": None, "changed": [], "report": None,
            "log": None, "session_id": None, "can_reply": False,
            "script": str(Path(__file__).resolve().with_name("dispatch.py")), "python": sys.executable, **fields,
        }

    @classmethod
    def load(cls, folder: Path) -> RunRecord:
        data = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("run.json 不是 JSON 对象")
        run = cls()
        run.folder, run.data = folder, data
        return run

    def _write(self, name: str, text: str) -> None:
        if self.folder is None:
            return
        try:
            state_store.write_atomic(self.folder / name, text)
        except Exception:
            pass

    def _append(self, name: str, entry: dict[str, object]) -> None:
        if self.folder is None:
            return
        try:
            with (self.folder / name).open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def start(self, brief: Path, prompt: str | None = None) -> None:
        """建文件夹，写任务和第一份 run.json。还没拼出提示词就被拒时不写 brief.md。"""
        try:
            task = brief.read_text(encoding="utf-8-sig") if brief.is_file() else ""
            self.data["title"] = self.data["title"] or _title(task)
            root = runs_dir()
            root.mkdir(parents=True, exist_ok=True)
            while True:
                run_id = f"{datetime.now():%Y%m%d-%H%M%S-%f}-{self.data['provider']}-{self.data['scene']}"
                try:
                    (root / run_id).mkdir()
                    break
                except FileExistsError:
                    time.sleep(0.001)
            self.folder, self.data["run_id"] = root / run_id, run_id
            (self.folder / "inbox").mkdir()
            self._write("task.md", task)
            if prompt is not None:
                self.set_prompt(prompt)
            self.update()
        except Exception:
            pass

    def set_prompt(self, prompt: str) -> None:
        self._write("brief.md", prompt)

    def answer(self, text: str) -> None:
        self._write("answer.md", text)

    def update(self, **fields: object) -> None:
        self.data.update(fields)
        # 运行中都能排队；Codex 的会话编号要到结束才读得到。
        self.data["can_reply"] = self.data["status"] == "running" or bool(self.data["session_id"])
        self._write("run.json", json.dumps(self.data, ensure_ascii=False, indent=2) + "\n")

    def finish(self, status: str, error: str | None = None) -> None:
        self.update(status=status, error=error, ended=now())

    def stop_requested(self) -> bool:
        try:
            return self.folder is not None and (self.folder / "stop").exists()
        except OSError:
            return False

    def clear_stop(self) -> None:
        if self.folder is not None:
            try:
                (self.folder / "stop").unlink(missing_ok=True)
            except OSError:
                pass

    # 插话 -----------------------------------------------------------------

    def lock(self):
        return state_store.file_lock(self.folder / ".reply.lock", wait=0)

    def replying(self) -> bool:
        if not any((self.folder / "inbox").glob("*.sending.json")):
            return False
        try:
            with self.lock():
                return False  # 没人在处理，是上次中断留下的
        except (state_store.StateError, OSError):
            return True

    def waiting(self) -> list[Path]:
        if self.folder is None:
            return []
        try:
            return [path for path in (self.folder / "inbox").glob("*.json")
                    if not path.stem.endswith((".sending", ".sent", ".failed", ".cancelled"))]
        except OSError:
            return []

    def take_message(self) -> dict[str, object] | None:
        """按时间取一条留言。调用方要拿着 lock()。"""
        queue = []
        for path in self.waiting():
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
                time_, text, context = str(raw["time"]), raw["text"], raw.get("context")
                extra = {k: raw[k] for k in ("from", "workspace", "writable") if k in raw and raw[k] is not None}
                if not isinstance(text, str) or not text.strip():
                    raise ValueError
            except FileNotFoundError:
                continue  # 刚被撤回
            except (OSError, ValueError, KeyError, TypeError):
                time_, text, context, extra = "", None, None, {}
            queue.append((time_, path.stem, text, context, extra, path))
        for time_, name, text, context, extra, path in sorted(queue, key=lambda item: item[:2]):
            try:
                _patiently(lambda: os.rename(path, path.with_name(f"{name}.sending.json")))
            except OSError:
                continue
            message = {"id": name, "time": time_ or now(), "text": text, **({"context": context} if context else {}), **extra}
            if text is None:
                self.close_message({**message, "text": ""}, error="留言格式不对")
                continue
            return message
        return None

    def close_message(self, message: dict[str, object], *, answer: str | None = None,
                      seconds: int | None = None, error: str | None = None) -> None:
        """记下回答或失败原因，再改文件名。"""
        sending = self.folder / "inbox" / f"{message['id']}.sending.json"
        entry = {"id": message["id"], "time": now(), "role": "model", "text": answer or ""}
        if seconds is not None:
            entry["seconds"] = seconds
        unread = {"question": message["text"], "answer": answer}
        if error is not None:
            entry["error"] = unread["error"] = error
            self._write(f"inbox/{sending.name}", json.dumps({**message, "error": error}, ensure_ascii=False) + "\n")
        self._append("turns.jsonl", entry)
        if message.get("from") != "office":
            self._append("unread.jsonl", unread)
        try:
            _patiently(lambda: os.replace(sending, sending.with_name(
                f"{message['id']}.{'sent' if error is None else 'failed'}.json")))
        except OSError:
            pass

    def add_question(self, message: dict[str, object]) -> None:
        entry: dict[str, object] = {"id": message["id"], "time": message["time"], "role": "user",
                                    "text": message["text"]}
        if message.get("from"):
            entry["from"] = message["from"]
        self._append("turns.jsonl", entry)

    def fail_interrupted(self) -> None:
        """处理者中途退出会留下 sending，不知道是否已送达，所以不重发。调用方要拿着 lock()。"""
        for path in (self.folder / "inbox").glob("*.sending.json"):
            try:
                message = json.loads(path.read_text(encoding="utf-8"))
                text, time_ = str(message["text"]), str(message["time"])
            except (OSError, ValueError, KeyError, TypeError):
                text, time_ = "", now()
            self.close_message({"id": path.name.removesuffix(".sending.json"), "time": time_, "text": text},
                               error="处理中断，请重新发送")

    def fail_waiting(self, error: str) -> None:
        """派活没有正常答完，排队的留言不再发出。"""
        if not self.waiting():
            return
        try:
            with self.lock():
                while message := self.take_message():
                    self.add_question(message)
                    self.close_message(message, error=error)
        except (state_store.StateError, OSError):
            pass
