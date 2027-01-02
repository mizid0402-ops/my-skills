"""派活记录与停止：从命令行真实运行 dispatch.py，claude / codex 换成假程序，不调用模型。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import codex_role  # noqa: E402
import guard  # noqa: E402
import run_record  # noqa: E402
import state_store  # noqa: E402

FAKE = '''
import json, os, pathlib, sys, time
argv = sys.argv[1:]
codex = argv[0] == "codex"
here = pathlib.Path(os.environ["MM_FAKE_DIR"])
if codex and "list" in argv:
    print("[]"); sys.exit()
if codex and "prompt-input" in argv:
    print("x"); sys.exit()
text = sys.stdin.buffer.read().decode("utf-8")
resumed = "--resume" in argv or "resume" in argv
call = here / f"call-{time.time_ns()}-{os.getpid()}"  # 各写各的，同时追加一个文件会丢行
call.with_suffix(".tmp").write_text(json.dumps({"argv": argv, "text": text, "cwd": os.getcwd()}), encoding="utf-8")
call.with_suffix(".tmp").rename(call.with_suffix(".json"))
mode = os.environ.get("MM_FAKE_REPLY", "echo") if resumed else os.environ["MM_FAKE"]
if mode == "write":
    pathlib.Path("new.txt").write_text("x")
if mode in ("sleep", "wait"):
    if os.environ.get("MM_FAKE_WRITE"):
        pathlib.Path("half.txt").write_text("x")
    (here / "pid").write_text(str(os.getpid()))
    until = time.time() + 60
    while time.time() < until and not (mode == "wait" and (here / "go").exists()):
        time.sleep(0.05)
if mode == "fail":
    print(json.dumps({"is_error": True, "result": "rate_limit"})); sys.exit(1)
answer = "完整回答"
if mode == "echo":
    answer = "答：" + text.splitlines()[-1]
if mode == "review":
    answer = json.dumps({"verdict": "PASS", "report": "没有问题"})
usage = {"input_tokens": 3, "output_tokens": 5}
if codex:
    print(json.dumps({"type": "thread.started", "thread_id": "S1"}))
    print(json.dumps({"type": "turn.completed", "usage": usage}))
    pathlib.Path(argv[argv.index("-o") + 1]).write_text(answer, encoding="utf-8")
else:
    print(json.dumps({"result": answer, "session_id": "S1", "usage": usage}))
'''


def alive(pid: int) -> bool:
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True).stdout
    return str(pid).encode() in out


@unittest.skipUnless(os.name == "nt", "假程序用 .cmd 启动")
class RunRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="mm-run-", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home, self.work, fake = self.root / "home", self.root / "project", self.root / "bin"
        for folder in (self.home, self.work, fake):
            folder.mkdir()
        (fake / "fake.py").write_text(FAKE, encoding="utf-8")
        for name in ("claude", "codex"):
            (fake / f"{name}.cmd").write_text(f'@"{sys.executable}" "%~dp0fake.py" {name} %*\r\n', encoding="utf-8")
        (self.root / "config.toml").write_text("")
        self.brief = self.root / "brief.md"
        self.brief.write_text("# 检查导出功能\n\n正文", encoding="utf-8")
        self.pid_file = self.root / "pid"
        self.env = {k: v for k, v in os.environ.items()
                    if k not in (*guard.HOST_SESSION_VARS, guard.ACTIVE_MARK)}
        self.env.update(MULTI_MODEL_HOME=str(self.home), MM_FAKE_DIR=str(self.root), CODEX_HOME=str(self.root),
                       
                        PATH=f"{fake}{os.pathsep}{os.environ['PATH']}", PYTHONDONTWRITEBYTECODE="1")
        self.count = 0

    def popen(self, mode: str, *extra: str, scene: str = "plan", workdir: Path | None = None,
              provider: str = "claude", model: str = "opus", **env: str) -> subprocess.Popen[str]:
        self.count += 1
        return subprocess.Popen(
            [sys.executable, str(SCRIPT_DIR / "dispatch.py"), scene, "--provider", provider, "--me", "none",
             "--model", model, "--brief", str(self.brief), "--workdir", str(workdir or self.work),
             "--out", str(self.root / f"out-{self.count}.md"), *extra],
            env={**self.env, "MM_FAKE": mode, **env}, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")

    def run_cli(self, mode: str, *extra: str, **kw: object) -> tuple[int, str, str]:
        proc = self.popen(mode, *extra, **kw)
        out, err = proc.communicate(timeout=60)
        return proc.returncode, out, err

    def records(self) -> list[dict[str, object]]:
        return [json.loads(path.read_text(encoding="utf-8"))
                for path in sorted((self.home / "runs").glob("*/run.json"))]

    def calls(self) -> list[dict[str, object]]:
        return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(self.root.glob("call-*.json"))]

    def wait_running(self) -> Path:
        """等假程序真正跑起来，返回它的派活文件夹。"""
        deadline = time.time() + 30
        while not (self.pid_file.exists() and self.pid_file.read_text()):
            self.assertLess(time.time(), deadline, "假程序没有启动")
            time.sleep(0.05)
        running = [run for run in (self.home / "runs").iterdir()
                   if json.loads((run / "run.json").read_text(encoding="utf-8"))["status"] == "running"]
        self.assertEqual(len(running), 1)
        return running[0]

    def stop_running(self, proc: subprocess.Popen[str]) -> tuple[int, str]:
        (self.wait_running() / "stop").touch()
        _, err = proc.communicate(timeout=30)
        return proc.returncode, err

    def worktree(self) -> Path:
        tree = self.root / "tree"
        for args in (["init", "-b", "main"], ["commit", "--allow-empty", "-m", "init"],
                     ["worktree", "add", "-b", "task", str(tree)]):
            subprocess.run(["git", "-C", str(self.work), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                           check=True, capture_output=True)
        return tree

    def say(self, run: Path, name: str, text: str) -> None:
        inbox = run / "inbox"
        (inbox / f"{name}.tmp").write_text(json.dumps(
            {"id": name, "time": f"2027-01-01T10:00:{name[-2:]}", "text": text}), encoding="utf-8")
        (inbox / f"{name}.tmp").rename(inbox / f"{name}.json")

    def inbox(self, run: Path) -> list[str]:
        return sorted(path.name for path in (run / "inbox").iterdir())

    def turns(self, run: Path) -> list[tuple[str, str, str]]:
        lines = (run / "turns.jsonl").read_text(encoding="utf-8").splitlines()
        return [(turn["id"], turn["role"], turn["text"]) for turn in map(json.loads, lines)]

    def wait_for(self, check, what: str) -> None:
        deadline = time.time() + 30
        while not check():
            self.assertLess(time.time(), deadline, what)
            time.sleep(0.02)

    def reset(self, *names: str) -> None:
        for name in names:
            (self.root / name).unlink(missing_ok=True)

    def reply(self, run: Path, **env: str) -> tuple[int, str, str]:
        done = subprocess.run([sys.executable, str(SCRIPT_DIR / "dispatch.py"), "--reply", run.name],
                              env={**self.env, "MM_FAKE": "ok", **env}, stdin=subprocess.DEVNULL,
                              capture_output=True, encoding="utf-8", timeout=60)
        return done.returncode, done.stdout, done.stderr

    def usage(self) -> list[dict[str, object]]:
        lines = (self.home / "logs" / "role-usage.jsonl").read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]

    def test_done_records_everything(self) -> None:
        code, out, err = self.run_cli("ok", "--task-id", "T1", "--reason", "擅长方案")
        self.assertEqual(code, 0, err)
        [run] = self.records()
        folder = Path(json.loads(out)["run_dir"])
        self.assertEqual((run["version"], run["status"], run["task_id"], run["title"], run["reason"], run["can_reply"], run["writable"]),
                         (1, "done", "T1", "检查导出功能", "擅长方案", True, False))
        self.assertEqual(run["usage"], {"input_tokens": 3, "output_tokens": 5})
        self.assertTrue(run["started"] and run["ended"] and Path(run["log"]).is_file())
        self.assertEqual((folder / "answer.md").read_text(encoding="utf-8"), "完整回答")
        sent = self.calls()[0]
        self.assertEqual((folder / "brief.md").read_text(encoding="utf-8"), sent["text"])
        task = (folder / "task.md").read_text(encoding="utf-8")
        self.assertEqual(task, "# 检查导出功能\n\n正文")
        self.assertNotIn(b"\r", (folder / "task.md").read_bytes())
        self.assertIn(task, sent["text"])
        self.assertIn(run["session_id"], sent["argv"])
        self.assertFalse((folder / "turns.jsonl").exists(), "没有插话就没有追加问答")

    def test_failed_and_rejected(self) -> None:
        code, _, err = self.run_cli("fail", "--task-id", "T1")
        self.assertEqual(code, 2, err)
        code, _, err = self.run_cli("ok", "--task-id", "T2")  # 上一次失败后正在冷却
        self.assertEqual(code, 2, err)
        self.assertIn("T2", err)
        failed, rejected = self.records()
        self.assertEqual((failed["status"], "rate_limit" in failed["error"]), ("failed", True))
        self.assertEqual((rejected["status"], "冷却" in rejected["error"], rejected["can_reply"]),
                         ("failed", True, False))

    def test_stop_kills_tree_and_blocks_task(self) -> None:
        code, err = self.stop_running(self.popen("sleep", "--task-id", "T1"))
        self.assertEqual(code, 4, err)
        self.assertIn("用户已停止", err)
        self.assertFalse(alive(int(self.pid_file.read_text())), "子进程应已结束")
        [run] = self.records()
        self.assertEqual((run["status"], run["can_reply"]), ("stopped", True))
        self.assertEqual(json.loads((self.home / "state.json").read_text(encoding="utf-8"))["failed"], {})

        self.assertEqual(self.run_cli("ok", "--task-id", "T1")[0], 4)
        self.assertEqual(self.records()[-1]["error"], "任务已被用户停止，没有派发")
        self.assertEqual(self.run_cli("ok", "--task-id", "T1", "--force")[0], 4)
        self.assertEqual(self.run_cli("ok")[0], 4, "漏带编号也不能绕过")
        self.assertEqual(self.run_cli("ok", "--task-id", "T2")[0], 0, "其他任务不受影响")
        self.assertEqual(self.run_cli("ok", "--task-id", "T1", "--dry-run", "--resume-stopped")[0], 0)
        self.assertEqual(self.run_cli("ok", "--task-id", "T1")[0], 4, "试运行不解除停止")
        self.assertEqual(self.run_cli("ok", "--task-id", "T1", "--resume-stopped")[0], 0)
        self.assertEqual(self.run_cli("ok", "--task-id", "T1")[0], 0)

    def test_stop_implement_lists_changed_files(self) -> None:
        tree = self.worktree()
        code, err = self.stop_running(self.popen("sleep", "--allow-paths", "*", scene="implement", workdir=tree, MM_FAKE_WRITE="1"))
        self.assertEqual(code, 4, err)
        [run] = self.records()
        self.assertEqual((run["status"], run["writable"], run["changed"]), ("stopped", True, ["half.txt"]))

    def test_unwritable_record_folder_does_not_matter(self) -> None:
        (self.home / "runs").write_text("占位，让目录建不出来")
        code, out, err = self.run_cli("ok")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["run_dir"], "")
        self.assertEqual((self.root / "out-1.md").read_text(encoding="utf-8"), "完整回答")

    def test_two_at_once(self) -> None:
        procs = [self.popen("ok", "--task-id", name) for name in ("A", "B")]
        for proc in procs:
            _, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(sorted(run["task_id"] for run in self.records()), ["A", "B"])
        self.assertEqual({run["status"] for run in self.records()}, {"done"})
        self.assertEqual(len(self.usage()), 2)

    def test_generated_task_id_keeps_review_rounds(self) -> None:
        review = {"scene": "cross-check"}
        code, out, err = self.run_cli("review", "--author", "sol", **review)
        self.assertEqual(code, 0, err)
        task_id = json.loads(out)["task_id"]
        code, out, err = self.run_cli("review", "--author", "sol", "--task-id", task_id, **review)
        self.assertEqual((code, json.loads(out)["round"]), (0, 2), err)
        self.assertEqual(self.run_cli("review", "--author", "sol", "--task-id", task_id, **review)[0], 2)
        self.assertIsNone(self.usage()[0]["task_id"], "用量记录保持原样")

    def test_cross_check_counts_each_reviewer(self) -> None:
        (self.home / "models.json").write_text(json.dumps({
            "roles": {"sol": "gpt-6.2-sol", "astra": "gpt-6.3-astra", "opus": "claude-opus-5-6"},
            "tiers": {"light": {"claude": {"id": "claude-sonnet-5-6"}}}}), encoding="utf-8")

        def check(provider: str, model: str, *extra: str) -> tuple[int, int | None, str]:
            code, out, err = self.run_cli("review", "--author", "gemini", "--task-id", "T1", *extra,
                                          scene="cross-check", provider=provider, model=model)
            return code, json.loads(out)["round"] if code == 0 else None, err
        self.assertEqual(check("claude", "sonnet")[:2], (0, 1))
        self.assertEqual(check("codex", "astra")[:2], (0, 1), "两家各算各的")
        self.assertEqual(check("claude", "claude-sonnet-5-6")[:2], (0, 2), "别名和完整型号算同一位")
        self.assertIn("2/2", check("claude", "sonnet")[2])
        self.assertEqual(check("codex", "gpt-6.3-astra")[:2], (0, 2))
        code, _, err = check("claude", "opus")
        self.assertEqual(code, 2)
        self.assertIn("4/4", err, "换新的复核者也不能超过合计上限")
        self.assertEqual(check("claude", "opus", "--force")[0], 0)

    def test_code_review_rounds_shared_by_reviewers(self) -> None:
        with mock.patch.dict(os.environ, {"MULTI_MODEL_HOME": str(self.home)}):
            def limits(reviewer: str) -> list[tuple[str, int]]:
                return state_store.round_limits("task:T1:code-review", "code-review", reviewer, 2)
            state_store.record_review_round(limits("a"))
            state_store.record_review_round(limits("b"))
            with self.assertRaises(state_store.StateError):
                state_store.check_round_limits(limits("c"))

    def test_codex_runner_stops(self) -> None:
        with mock.patch.dict(os.environ, {"MULTI_MODEL_HOME": str(self.home)}):
            run = run_record.RunRecord(provider="codex", scene="plan")
            run.start(self.brief)
            (run.folder / "stop").touch()
            args = mock.Mock(workdir=self.work, timeout=30)
            command = [sys.executable, "-c", "import os, time; print(os.getpid(), flush=True); time.sleep(60)"]
            with self.assertRaises(guard.StoppedByUser):
                codex_role.run_codex(command, "x" * 300_000, args, self.root / "codex.log", run)
        self.assertFalse(alive(int((self.root / "codex.log").read_text() or 0)))

    def test_queued_messages_sent_in_order(self) -> None:
        for provider, model in (("claude", "opus"), ("codex", "astra")):
            with self.subTest(provider):
                self.reset("go", "pid", *(path.name for path in self.root.glob("call-*.json")))
                proc = self.popen("wait", "--task-id", provider, provider=provider, model=model)
                run = self.wait_running()
                self.assertTrue(json.loads((run / "run.json").read_text(encoding="utf-8"))["can_reply"], "运行中能排队")
                self.say(run, "m02", "第二句")
                self.say(run, "m01", "第一句")
                self.say(run, "m03", "不发了")
                os.rename(run / "inbox" / "m03.json", run / "inbox" / "m03.cancelled.json")
                (run / "inbox" / "bad.json").write_text("{", encoding="utf-8")
                (self.root / "go").touch()
                out, err = proc.communicate(timeout=60)
                self.assertEqual(proc.returncode, 0, err)
                result = json.loads(out)
                self.assertEqual([(m["question"], m["answer"]) for m in result["user_messages"]],
                                 [("", None), ("第一句", "答：第一句"), ("第二句", "答：第二句")])
                self.assertIn("以用户的话为准", result["user_note"])
                self.assertEqual(self.inbox(run), ["bad.failed.json", "m01.sent.json", "m02.sent.json", "m03.cancelled.json"])
                self.assertEqual(self.turns(run)[1:], [
                    ("m01", "user", "第一句"), ("m01", "model", "答：第一句"),
                    ("m02", "user", "第二句"), ("m02", "model", "答：第二句")])
                self.assertEqual((run / "answer.md").read_text(encoding="utf-8"), "完整回答")
                first, second, _ = self.calls()
                session = json.loads((run / "run.json").read_text(encoding="utf-8"))["session_id"]
                self.assertEqual(first["cwd"], second["cwd"])
                self.assertIn(session, second["argv"])
                self.assert_read_only(provider, second["argv"])
        self.assertEqual(len(self.usage()), 2, "插话不另记一次派活")

    def assert_read_only(self, provider: str, argv: list[str]) -> None:
        if provider == "codex":
            self.assertEqual(argv[argv.index("-s") + 1], "read-only")
            self.assertLess(argv.index("-s"), argv.index("resume"))
            self.assertIn("skills.include_instructions=false", argv)
        else:
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "plan")
            self.assertIn("--strict-mcp-config", argv)
            self.assertIn("--disallowed-tools", argv)

    def test_context_reaches_only_the_model(self) -> None:
        for provider, model in (("claude", "opus"), ("codex", "astra")):
            with self.subTest(provider):
                self.reset(*(path.name for path in self.root.glob("call-*.json")))
                self.assertEqual(self.run_cli("ok", "--task-id", provider, provider=provider, model=model)[0], 0)
                run = next(run for run in (self.home / "runs").iterdir() if f"-{provider}-" in run.name)
                (run / "inbox" / "m01.json").write_text(json.dumps(
                    {"id": "m01", "time": "2027-01-01T10:00:01", "text": "你怎么看", "context": "另一位的回答"}), encoding="utf-8")
                code, _, err = self.reply(run)
                self.assertEqual(code, 0, err)
                sent = self.calls()[-1]["text"]
                self.assertLess(sent.index("你怎么看"), sent.index("不是用户的话"))
                self.assertLess(sent.index("不是用户的话"), sent.index("另一位的回答"))
                self.assertEqual(self.turns(run)[0], ("m01", "user", "你怎么看"))
                self.assertEqual(json.loads((run / "unread.jsonl").read_text(encoding="utf-8"))["question"], "你怎么看")

    def test_failed_message_keeps_result(self) -> None:
        proc = self.popen("wait", "--task-id", "T1", MM_FAKE_REPLY="fail")
        run = self.wait_running()
        self.say(run, "m01", "为什么")
        (self.root / "go").touch()
        out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self.inbox(run), ["m01.failed.json"])
        self.assertIn("rate_limit", json.loads((run / "inbox" / "m01.failed.json").read_text(encoding="utf-8"))["error"])
        self.assertIn("rate_limit", json.loads(out)["user_messages"][0]["error"])
        self.assertEqual((run / "answer.md").read_text(encoding="utf-8"), "完整回答")
        state = json.loads((self.home / "state.json").read_text(encoding="utf-8")) if (self.home / "state.json").exists() else {}
        self.assertFalse(state.get("failed"), "插话失败不触发冷却")
        self.assertFalse(state.get("rounds"), "插话不占审查轮次")

    def test_failed_run_closes_queue_and_tells_host_later(self) -> None:
        proc = self.popen("wait", "--author", "sol", "--task-id", "T1", scene="cross-check")
        run = self.wait_running()
        self.say(run, "m01", "为什么")
        (self.root / "go").touch()
        proc.communicate(timeout=60)  # wait 模式不给结论，审查失败
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(self.inbox(run), ["m01.failed.json"])
        (self.home / "state.json").unlink()
        _, out, _ = self.run_cli("ok", "--task-id", "T1")
        self.assertEqual(json.loads(out)["earlier_user_messages"][0]["question"], "为什么")

    def test_stop_while_answering_message(self) -> None:
        proc = self.popen("wait", "--task-id", "T1", MM_FAKE_REPLY="sleep")
        run = self.wait_running()
        self.say(run, "m01", "第一句")
        self.say(run, "m02", "第二句")
        self.reset("pid")
        (self.root / "go").touch()
        self.assertEqual(self.stop_running(proc)[0], 4)
        self.assertEqual(self.inbox(run), ["m01.failed.json", "m02.failed.json"])
        self.assertEqual(len(self.calls()), 2, "停止后不再发送")
        self.assertTrue((run / "answer.md").exists())
        self.assertFalse((run / "stop").exists())

        self.say(run, "m03", "刚才做到哪了")  # 停止后仍可追问，只读，不解除停止
        code, _, err = self.reply(run)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.turns(run)[-1], ("m03", "model", "答：刚才做到哪了"))
        self.assert_read_only("claude", self.calls()[-1]["argv"])
        self.assertEqual(self.run_cli("ok", "--task-id", "T1")[0], 4)

    def test_writer_keeps_permission_only_for_queued(self) -> None:
        tree = self.worktree()
        proc = self.popen("wait", "--task-id", "T1", "--allow-paths", "*", scene="implement", workdir=tree,
                          MM_FAKE_WRITE="1", MM_FAKE_REPLY="write")
        run = self.wait_running()
        self.say(run, "m01", "再加一个文件")
        (self.root / "go").touch()
        out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("acceptEdits", self.calls()[-1]["argv"])
        self.assertEqual(self.records()[0]["changed"], ["half.txt", "new.txt"])
        self.say(run, "m02", "顺手改一下")
        self.assertEqual(self.reply(run)[0], 0)
        self.assert_read_only("claude", self.calls()[-1]["argv"])

    def test_parallel_runs_keep_messages_apart(self) -> None:
        procs = [self.popen("wait", "--task-id", "T1") for _ in range(2)]
        self.wait_for(lambda: len(self.calls()) == 2, "没有都启动")
        target, other = sorted((self.home / "runs").iterdir())
        self.say(target, "m01", "只问你")
        (self.root / "go").touch()
        told = []
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
            result = json.loads(out)
            told += result.get("user_messages", []) + result.get("earlier_user_messages", [])
        self.assertEqual([(m["run_id"], m["answer"]) for m in told], [(target.name, "答：只问你")])
        self.assertFalse((other / "turns.jsonl").exists())

    def test_next_dispatch_waits_for_reply(self) -> None:
        _, out, _ = self.run_cli("ok", "--task-id", "T1")
        run = Path(json.loads(out)["run_dir"])
        self.say(run, "m01", "先答我")
        asking = threading.Thread(target=self.reply, args=(run,), kwargs={"MM_FAKE_REPLY": "wait"})
        asking.start()
        self.wait_for(lambda: (run / "inbox" / "m01.sending.json").exists() and self.pid_file.exists(), "没有开始回答")
        later = self.popen("ok", "--task-id", "T1")
        time.sleep(3)
        self.assertEqual(len(self.calls()), 2, "后面的派活应等留言答完")
        (self.root / "go").touch()
        out, err = later.communicate(timeout=60)
        asking.join()
        self.assertEqual(later.returncode, 0, err)
        self.assertEqual(len(self.calls()), 3)
        self.assertEqual(json.loads(out)["earlier_user_messages"][0]["question"], "先答我")

    def test_reply_is_immediate_while_others_run(self) -> None:
        for provider, model in (("claude", "opus"), ("codex", "astra")):
            with self.subTest(provider):
                self.reset("go", "pid", *(path.name for path in self.root.glob("call-*.json")))
                code, out, err = self.run_cli("ok", "--task-id", provider, provider=provider, model=model)
                self.assertEqual(code, 0, err)
                run = Path(json.loads(out)["run_dir"])
                busy = self.popen("wait", "--task-id", provider, provider=provider, model=model)
                other = self.wait_running()
                self.say(run, "m01", "再解释一下")
                code, out, err = self.reply(run)
                self.assertEqual((code, json.loads(out)["sent"]), (0, True), err)
                self.assertIsNone(busy.poll(), "别的模型还在跑")
                self.assertEqual(self.turns(run), [("m01", "user", "再解释一下"), ("m01", "model", "答：再解释一下")])
                self.assert_read_only(provider, self.calls()[-1]["argv"])
                self.assertTrue(json.loads(self.reply(other)[1])["queued"], "还在回答的只排队")
                (self.root / "go").touch()
                out, _ = busy.communicate(timeout=60)
                self.assertEqual(json.loads(out)["earlier_user_messages"][0]["answer"], "答：再解释一下")
                _, out, _ = self.run_cli("ok", "--task-id", provider, provider=provider, model=model)
                self.assertNotIn("earlier_user_messages", json.loads(out), "只带一次")

    def test_messages_during_finish_neither_lost_nor_repeated(self) -> None:
        proc = self.popen("wait", "--task-id", "T1")
        run = self.wait_running()
        names = [f"m{i:02}" for i in range(12)]
        (self.root / "go").touch()
        helpers = []
        for name in names:  # 收尾前后不停地发，每条都像界面那样看状态决定要不要 --reply
            self.say(run, name, name)
            if json.loads((run / "run.json").read_text(encoding="utf-8"))["status"] != "running":
                helpers.append(threading.Thread(target=self.reply, args=(run,)))
                helpers[-1].start()
            time.sleep(0.15 * (len(helpers) + 1) + 0.1 * int(name[1:]))
        proc.communicate(timeout=120)
        for helper in helpers:
            helper.join()
        self.assertEqual(self.inbox(run), [f"{name}.sent.json" for name in names])
        asked = [call["text"].splitlines()[-1] for call in self.calls() if "--resume" in call["argv"]]
        self.assertEqual(sorted(asked), names)
        self.assertTrue(helpers, "应覆盖答完之后的发送")

    def test_interrupted_message_is_not_resent(self) -> None:
        _, out, _ = self.run_cli("ok")
        run = Path(json.loads(out)["run_dir"])
        self.say(run, "m01", "中断的")
        os.rename(run / "inbox" / "m01.json", run / "inbox" / "m01.sending.json")
        self.say(run, "m02", "新的")
        self.assertEqual(self.reply(run)[0], 0)
        self.assertEqual(self.inbox(run), ["m01.failed.json", "m02.sent.json"])
        self.assertEqual(len(self.calls()), 2)

    def test_finish_saves_result_and_unread_messages(self) -> None:
        _, out, _ = self.run_cli("ok", "--task-id", "T1")
        run = Path(json.loads(out)["run_dir"])
        card = self.root / "card.md"
        card.write_text("结论：通过", encoding="utf-8")

        def finish(task_id: str) -> tuple[int, dict[str, object]]:
            done = subprocess.run([sys.executable, str(SCRIPT_DIR / "dispatch.py"), "--finish", "--task-id", task_id,
                                   "--result", str(card)], env=self.env, capture_output=True, encoding="utf-8")
            return done.returncode, json.loads(done.stdout or "{}")
        for round_ in (1, 2):  # 结束后仍可追问，再次收尾时带上
            self.say(run, f"m0{round_}", "还有吗")
            self.assertEqual(self.reply(run)[0], 0)
            code, result = finish("T1")
            self.assertEqual((code, len(result["earlier_user_messages"])), (0, 1))
        self.assertEqual((self.home / "tasks" / "T1" / "result.md").read_text(encoding="utf-8"), "结论：通过")
        self.assertEqual(finish("../T1")[0], 2)

    def test_office_can_start_reply_from_run_json(self) -> None:
        _, out, _ = self.run_cli("ok")
        run = Path(json.loads(out)["run_dir"])
        data = json.loads((run / "run.json").read_text(encoding="utf-8"))

        def ask(name: str, **env: str) -> subprocess.CompletedProcess[str]:
            self.say(run, name, name)  # 后台服务可能带着 Claude Code / Codex 会话的变量，也没有窗口
            host = {key: "1" for key in guard.HOST_SESSION_VARS}
            return subprocess.run([data["python"], data["script"], "--reply", data["run_id"]],
                                  env={**self.env, **host, **env}, cwd=self.root, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, encoding="utf-8",
                                  creationflags=subprocess.CREATE_NO_WINDOW, timeout=60)
        self.assertEqual(ask("m01").returncode, 0)
        failed = ask("m02", MM_FAKE_REPLY="fail")
        self.assertEqual(failed.returncode, 2)
        self.assertRegex(failed.stderr.splitlines()[-1], "^追问失败：.*rate_limit")
        self.assertEqual(self.inbox(run), ["m01.sent.json", "m02.failed.json"])

    def test_bad_run_id_refused(self) -> None:
        for name in ("../x", "..", "没有"):
            self.assertEqual(self.reply(SimpleNamespace(name=name))[0], 2)

    def test_timeout_still_reported(self) -> None:
        code, _, err = self.run_cli("sleep", "--timeout", "2")
        self.assertEqual(code, 2, err)
        self.assertIn("超过 2 秒", err)
        self.assertEqual(self.records()[0]["status"], "failed")
        self.assertFalse(alive(int(self.pid_file.read_text())))


if __name__ == "__main__":
    unittest.main()
