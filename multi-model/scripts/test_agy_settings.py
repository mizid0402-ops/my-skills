"""agy_runtime、settings.json、防自审与会议引导留言的单元测试。"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agy_runtime
import codex_role
import dispatch
import run_record
import scene_loader
import settings
import state_store


class AgyAndSettingsTests(unittest.TestCase):
    def test_split_and_resolve_agy_model(self) -> None:
        self.assertEqual(agy_runtime.split_model_effort("gemini-4-neon-high"), ("gemini-4-neon", "high"))
        self.assertEqual(agy_runtime.split_model_effort("gemini-4-neon", "xhigh"), ("gemini-4-neon", "xhigh"))
        self.assertEqual(agy_runtime.resolve_agy_model("gemini-4-neon", "high"), "gemini-4-neon-high")
        # Carbon 最高到 high，xhigh 自动回落 high
        self.assertEqual(agy_runtime.resolve_agy_model("gemini-4-carbon", "xhigh"), "gemini-4-carbon-high")
        self.assertEqual(agy_runtime.resolve_agy_model("gemini-4-hydrogen", None), "gemini-4-hydrogen-medium")

    def test_parse_stream_json_captures_init_and_result(self) -> None:
        out = "\n".join([
            json.dumps({"event": "init", "conversation_id": "conv-123", "init": {"model": "gemini-4-neon-low"}}),
            json.dumps({"event": "step_update", "step_update": {"text_delta": "正常"}}),
            json.dumps({"event": "result", "result": {"conversation_id": "conv-123", "status": "SUCCESS", "response": "正常\n", "usage": {"input_tokens": 100, "output_tokens": 5}}}),
        ])
        parsed = agy_runtime.parse_stream_json(out)
        self.assertEqual(parsed["conversation_id"], "conv-123")
        self.assertEqual(parsed["init_model"], "gemini-4-neon-low")
        self.assertEqual(parsed["status"], "SUCCESS")
        self.assertEqual(parsed["response"], "正常")
        self.assertEqual(parsed["usage"]["input_tokens"], 100)

    def test_settings_defaults_and_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"MULTI_MODEL_HOME": tmp}):
                self.assertEqual(settings.max_subagents(), 5)
                self.assertIn("默认上限 5 个", settings.delegation_note())
                Path(tmp, "settings.json").write_text(json.dumps({"delegation": {"max_subagents": 2}}), encoding="utf-8")
                self.assertEqual(settings.max_subagents(), 2)
                self.assertIn("默认上限 2 个", settings.delegation_note())
                Path(tmp, "settings.json").write_text(json.dumps({"delegation": {"max_subagents": 0}}), encoding="utf-8")
                self.assertEqual(settings.delegation_note(), "")

    def test_anti_self_review_blocks_neon_effort_variant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"MULTI_MODEL_HOME": tmp}):
                args = argparse.Namespace(model="gemini-4-neon-high", author="gemini-4-neon", effort=None)
                scene = mock.Mock(default_role=None)
                with self.assertRaises(codex_role.DispatchError):
                    dispatch.resolve_model(args, "gemini", scene, {"neon": "gemini-4-neon"})

    def test_office_message_skips_unread_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"MULTI_MODEL_HOME": tmp}):
                brief = Path(tmp, "brief.md")
                brief.write_text("测试任务", encoding="utf-8")
                rec = run_record.RunRecord(provider="gemini", scene="plan", task_id="t1")
                rec.start(brief, "prompt")
                assert rec.folder is not None
                inbox = rec.folder / "inbox" / "m1.json"
                inbox.write_text(json.dumps({
                    "id": "m1", "time": "2027-01-02T01:00:00+08:00",
                    "text": "请回应 Opus", "from": "office",
                }), encoding="utf-8")
                msg = rec.take_message()
                assert msg is not None
                self.assertEqual(msg.get("from"), "office")
                rec.add_question(msg)
                rec.close_message(msg, answer="同意", seconds=3)
                self.assertFalse((rec.folder / "unread.jsonl").exists())
                turns = [json.loads(line) for line in (rec.folder / "turns.jsonl").read_text(encoding="utf-8").splitlines()]
                self.assertEqual(turns[0].get("from"), "office")

    def test_build_resume_command_supports_lazy_first_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            cmd_new = codex_role.build_resume_command("codex", [], None, p, p, "gpt-6.2-sol", "medium", False)
            self.assertNotIn("resume", cmd_new)
            self.assertEqual(cmd_new[-1], "-")
            cmd_res = codex_role.build_resume_command("codex", [], "thr-1", p, p, "gpt-6.2-sol", "medium", False)
            self.assertEqual(cmd_res[-3:], ["resume", "thr-1", "-"])

    def test_send_turn_lazy_seat_updates_session_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp, "proj")
            proj.mkdir()
            with mock.patch.dict(os.environ, {"MULTI_MODEL_HOME": tmp}):
                brief = Path(tmp, "brief.md")
                brief.write_text("测试懒入席", encoding="utf-8")
                rec = run_record.RunRecord(provider="gemini", model="gemini-4-neon", scene="plan", task_id="t2", project=str(proj))
                rec.start(brief, "prompt")
                rec.update(session_id=None)
                with mock.patch.object(dispatch, "find_cli", return_value="C:/fake/agy.exe"), \
                     mock.patch.object(agy_runtime, "run_agy_turn", return_value=(0, {"status": "SUCCESS", "response": "入席成功", "conversation_id": "conv-lazy-9"}, "")) as m_turn:
                    ans = dispatch.send_turn(rec, {"id": "m-lazy", "text": "请发表看法"}, writable=False, timeout=60)
                self.assertEqual(ans, "入席成功")
                self.assertIsNone(m_turn.call_args.kwargs["session_id"])
                self.assertEqual(rec.data["session_id"], "conv-lazy-9")

    def test_handoff_scene_loaded_and_allows_project_dir(self) -> None:
        spec = scene_loader.load_scene("handoff")
        self.assertEqual(spec.sandbox, "workspace-write")
        self.assertFalse(spec.verdict)
        self.assertIn("handoff", codex_role.ROLES)
        with tempfile.TemporaryDirectory() as tmp:
            brief = Path(tmp, "brief.md")
            brief.write_text("请接手会议结果", encoding="utf-8")
            args = argparse.Namespace(role="handoff", brief=brief, out=Path(tmp, "out.md"), workdir=Path(tmp), image=[], author=None, base=None, paths=None)
            codex_role.check_request(args)


if __name__ == "__main__":
    unittest.main()
