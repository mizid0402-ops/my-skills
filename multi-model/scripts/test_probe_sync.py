"""probe.py sync / verify / promote / rollback 单元测试（全隔离临时目录，零真实额度消耗）。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import probe  # noqa: E402


def _make_base_doc(old_day: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "updated_at": old_day,
        "cli_tools": {},
        "roles": {"sol": "gpt-6.2-sol", "astra": "gpt-6.3-astra", "opus": "claude-opus-5-6"},
        "tiers": {
            "deep": {
                "gpt": {"id": "gpt-6.3-astra", "status": "verified", "fallback": "gpt-6.2-sol", "last_verified": old_day},
                "claude": {"id": "claude-fable", "status": "placeholder", "fallback": "claude-opus-5-6", "last_verified": None},
                "gemini": {"id": "gemini-carbon", "status": "placeholder", "fallback": "gemini-4-neon", "last_verified": None},
            },
            "main": {
                "gpt": {"id": "gpt-6.2-sol", "status": "verified", "fallback": None, "last_verified": old_day},
                "claude": {"id": "claude-opus-5-6", "status": "verified", "fallback": "claude-opus-5-5", "last_verified": date.today().isoformat()},
                "gemini": {"id": "gemini-4-neon", "status": "host_only", "fallback": "gemini-4-hydrogen", "last_verified": None},
            },
            "light": {
                "claude": {"id": "claude-sonnet-5-5", "status": "host_only", "fallback": None, "last_verified": None},
                "gemini": {"id": "gemini-4-hydrogen", "status": "host_only", "fallback": None, "last_verified": None},
            },
        },
        "candidates": [],
    }


class ProbeSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.old_env = os.environ.get("MULTI_MODEL_HOME")
        os.environ["MULTI_MODEL_HOME"] = str(self.home)
        self.old_day = (date.today() - timedelta(days=10)).isoformat()
        self.today = date.today().isoformat()
        (self.home / "models.json").write_text(json.dumps(_make_base_doc(self.old_day), indent=2), encoding="utf-8")
        (self.home / "logs").mkdir(exist_ok=True)
        self.cache_file = self.home / "models_cache.json"
        self.cache_file.write_text(json.dumps({
            "models": [
                {"slug": "gpt-6.4-astra", "visibility": "list"},
                {"slug": "gpt-6.1-astra", "visibility": "list"},
                {"slug": "gpt-6.5-astra", "visibility": "hidden"},
            ]
        }), encoding="utf-8")

    def tearDown(self) -> None:
        if self.old_env is None:
            os.environ.pop("MULTI_MODEL_HOME", None)
        else:
            os.environ["MULTI_MODEL_HOME"] = self.old_env
        self._tmp.cleanup()

    def _run_main(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = probe.main(argv)
        return code, buf.getvalue()

    def test_sync_offline_refreshes_last_success_and_hints_without_probing(self) -> None:
        log_path = self.home / "logs" / "role-usage.jsonl"
        log_path.write_text("\n".join([
            json.dumps({"time": f"{self.today}T09:00:00", "provider": "codex", "model": "gpt-6.3-astra", "ok": True, "exit_code": 0}),
            json.dumps({"time": f"{self.today}T09:05:00", "provider": "codex", "model": "gpt-6.2-sol", "ok": True, "exit_code": 0}),
            json.dumps({"time": f"{self.today}T09:10:00", "provider": "codex", "model": "gpt-6.2-sol", "ok": False, "exit_code": 1}),
        ]) + "\n", encoding="utf-8")

        with mock.patch.object(probe, "_run_minimal_probe") as mocked_probe:
            code, out = self._run_main(["sync", "--codex-cache", str(self.cache_file)])
        self.assertEqual(code, 0, out)
        mocked_probe.assert_not_called()
        self.assertIn("claude-sonnet-5-6", out)
        self.assertIn("gpt-6.4-astra", out)
        self.assertNotIn("gpt-6.5-astra", out)

        doc = json.loads((self.home / "models.json").read_text(encoding="utf-8"))
        astra = doc["tiers"]["deep"]["gpt"]
        self.assertEqual(astra["last_success"], self.today)
        # 日志成功只刷 last_success，不冒充 last_verified
        self.assertEqual(astra["last_verified"], self.old_day)

    def test_sync_probe_respects_canonical_and_second_run_zero_probes(self) -> None:
        log_path = self.home / "logs" / "role-usage.jsonl"
        log_path.write_text("\n".join([
            json.dumps({"time": f"{self.today}T09:00:00", "provider": "codex", "model": "gpt-6.3-astra", "ok": True, "exit_code": 0}),
            json.dumps({"time": f"{self.today}T09:05:00", "provider": "codex", "model": "gpt-6.2-sol", "ok": True, "exit_code": 0}),
        ]) + "\n", encoding="utf-8")

        calls: list[tuple[str, str]] = []

        def fake_probe(provider: str, model: str, timeout: int):
            calls.append((provider, model))
            if provider == "claude":
                return True, "ok", "正常", model
            return True, "ok", "正常", None

        with mock.patch.object(probe, "_run_minimal_probe", side_effect=fake_probe):
            code, out = self._run_main(["sync", "--probe", "--codex-cache", str(self.cache_file)])
            self.assertEqual(code, 0, out)
            # 猜出来的 claude-sonnet-5-6 绝不进自动探测队列；只测 host_only 的 claude-sonnet-5-5 和 Codex 缓存线索 gpt-6.4-astra
            self.assertEqual(calls, [("claude", "claude-sonnet-5-5"), ("codex", "gpt-6.4-astra")])

            doc = json.loads((self.home / "models.json").read_text(encoding="utf-8"))
            sonnet = doc["tiers"]["light"]["claude"]
            self.assertEqual(sonnet["status"], "verified")
            self.assertEqual(sonnet["last_verified"], self.today)
            cands = doc["candidates"]
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["agent"], "gpt")
            self.assertEqual(cands[0]["id"], "gpt-6.4-astra")
            self.assertEqual(cands[0]["status"], "callable")
            self.assertIsNone(cands[0]["last_verified"])

            # 立刻再跑一次应为 0 次调用
            calls.clear()
            code2, out2 = self._run_main(["sync", "--probe", "--codex-cache", str(self.cache_file)])
            self.assertEqual(code2, 0, out2)
            self.assertEqual(calls, [])

    def test_claude_canonical_mismatch_rejected_and_rate_limit_stops_batch(self) -> None:
        # 1) 验证 _extract_claude_canonical 提取与 mismatch 拒绝
        ok_json = json.dumps({"is_error": False, "modelUsage": {"claude-sonnet-5-5": {"canonicalModel": "claude-sonnet-5-5"}}})
        self.assertEqual(probe._extract_claude_canonical(ok_json), (False, "claude-sonnet-5-5"))

        # 2) 验证 rate_limit 熔断停止后续探测，且不标 unavailable
        calls: list[str] = []

        def fake_rate_limit(provider: str, model: str, timeout: int):
            calls.append(model)
            return False, "rate_limit", "429 too many requests", None

        with mock.patch.object(probe, "_run_minimal_probe", side_effect=fake_rate_limit):
            code, out = self._run_main(["sync", "--probe", "--codex-cache", str(self.cache_file)])
        self.assertEqual(code, 0, out)
        self.assertEqual(len(calls), 1)
        doc = json.loads((self.home / "models.json").read_text(encoding="utf-8"))
        self.assertNotEqual(doc["tiers"]["deep"]["gpt"]["status"], "unavailable")

    def test_concurrent_rollback_during_probe_not_overwritten_and_syncs_tiers(self) -> None:
        # 先预置一个已验证候选并晋升 astra -> gpt-6.4-astra
        doc = json.loads((self.home / "models.json").read_text(encoding="utf-8"))
        doc["candidates"] = [{"agent": "gpt", "provider": "codex", "id": "gpt-6.4-astra", "status": "callable", "last_success": self.today, "last_verified": None}]
        (self.home / "models.json").write_text(json.dumps(doc, indent=2), encoding="utf-8")

        code, out = self._run_main(["promote", "--role", "astra", "--model", "gpt-6.4-astra"])
        self.assertEqual(code, 0, out)
        after_pro = json.loads((self.home / "models.json").read_text(encoding="utf-8"))
        self.assertEqual(after_pro["roles"]["astra"], "gpt-6.4-astra")
        self.assertEqual(after_pro["tiers"]["deep"]["gpt"]["id"], "gpt-6.4-astra")
        self.assertEqual(after_pro["tiers"]["deep"]["gpt"]["fallback"], "gpt-6.3-astra")

        # 模拟：sync --probe 正在锁外探测 claude-sonnet-5-5 时，用户并发执行了 rollback --role astra
        def probe_with_concurrent_rollback(provider: str, model: str, timeout: int):
            if model == "claude-sonnet-5-5":
                rb_code, rb_out = self._run_main(["rollback", "--role", "astra"])
                self.assertEqual(rb_code, 0, rb_out)
                return True, "ok", "正常", model
            return True, "ok", "正常", None

        with mock.patch.object(probe, "_run_minimal_probe", side_effect=probe_with_concurrent_rollback):
            code, out = self._run_main(["sync", "--probe", "--max-probes", "3", "--codex-cache", str(self.home / "no-cache.json")])
        self.assertEqual(code, 0, out)

        final_doc = json.loads((self.home / "models.json").read_text(encoding="utf-8"))
        # 迟到的探测结果绝不能把刚回滚的 astra 又切回 gpt-6.4-astra！
        self.assertEqual(final_doc["roles"]["astra"], "gpt-6.3-astra")
        self.assertEqual(final_doc["tiers"]["deep"]["gpt"]["id"], "gpt-6.3-astra")
        self.assertEqual(final_doc["tiers"]["light"]["claude"]["status"], "verified")


if __name__ == "__main__":
    unittest.main()
