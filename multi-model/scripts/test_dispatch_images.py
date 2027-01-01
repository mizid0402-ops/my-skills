"""dispatch.py 图片校验、Claude 一次性目录读图与 Codex 回归单测。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import codex_role  # noqa: E402
import dispatch  # noqa: E402

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 16
WEBP_BYTES = b"RIFF\x10\x00\x00\x00WEBP" + b"\x00" * 8


class DispatchImageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="mm-test-env-")
        self.root = Path(self._tmp.name)
        self.workdir = self.root / "project"
        self.workdir.mkdir()
        self.brief = self.root / "brief.md"
        self.brief.write_text("审查目标：检查截图中的界面文案。", encoding="utf-8")
        self.out = self.root / "report.md"
        self.mm_home = self.root / "mm-home"
        self.mm_home.mkdir()
        self._env = mock.patch.dict(os.environ, {"MULTI_MODEL_HOME": str(self.mm_home)})
        self._env.start()
        self._cfg_patch = mock.patch.object(codex_role, "CONFIG_DIR", self.mm_home)
        self._cfg_patch.start()
        self._log_patch = mock.patch.object(codex_role, "LOG_DIR", self.mm_home / "logs")
        self._log_patch.start()

    def tearDown(self) -> None:
        self._log_patch.stop()
        self._cfg_patch.stop()
        self._env.stop()
        self._tmp.cleanup()

    def _make_same_basename_images(self) -> tuple[Path, Path]:
        d1 = self.root / "目录 一"
        d2 = self.root / "目录 二"
        d1.mkdir()
        d2.mkdir()
        img1 = d1 / "shot.png"
        img2 = d2 / "shot.png"  # 故意重名且实际内容是 JPEG，检验按真实格式命名
        img1.write_bytes(PNG_BYTES)
        img2.write_bytes(JPG_BYTES)
        return img1, img2

    def test_claude_with_same_basename_images_stages_cleanly_and_cleans_up(self) -> None:
        img1, img2 = self._make_same_basename_images()
        captured: dict[str, object] = {}

        def fake_run(cmd: list[str], cwd: Path, prompt: str, log: Path, timeout: int, run=None) -> tuple[int, str]:
            idx = cmd.index("--add-dir")
            add_dir = Path(cmd[idx + 1])
            captured["cmd"] = list(cmd)
            captured["prompt"] = prompt
            captured["add_dir"] = add_dir
            captured["files"] = sorted(p.name for p in add_dir.iterdir())
            captured["inside_workdir"] = add_dir.resolve().is_relative_to(self.workdir.resolve())
            return 0, json.dumps({"result": "已查看两张截图。", "usage": {"input_tokens": 10}})

        args = dispatch.parse_args([
            "ui-review", "--provider", "claude", "--model", "opus",
            "--workdir", str(self.workdir), "--brief", str(self.brief), "--out", str(self.out),
            "--image", str(img1), "--image", str(img2),
        ])
        with mock.patch.object(dispatch, "find_cli", return_value="claude.cmd"), \
             mock.patch.object(dispatch, "_run_subprocess", side_effect=fake_run), \
             mock.patch.object(dispatch.guard, "snapshot", return_value=("", {})):
            summary = dispatch.dispatch(args)

        self.assertTrue(summary["ok"])
        self.assertEqual(summary["images"], ["shot.png", "shot.png"])
        self.assertEqual(captured["files"], ["shot-1.png", "shot-2.jpg"])
        self.assertFalse(captured["inside_workdir"])
        self.assertIn("--permission-mode", captured["cmd"])
        self.assertIn("plan", captured["cmd"])
        self.assertIn("--disallowed-tools", captured["cmd"])
        self.assertIn("shot-1.png", captured["prompt"])
        self.assertIn("shot-2.jpg", captured["prompt"])
        self.assertNotIn("目录 一", captured["prompt"])
        self.assertNotIn("目录 二", captured["prompt"])
        self.assertFalse(captured["add_dir"].exists(), "临时目录应在结束后自动删除")

    def test_claude_cleans_up_temp_dir_on_subprocess_exception(self) -> None:
        img = self.root / "demo.webp"
        img.write_bytes(WEBP_BYTES)
        seen_dir: list[Path] = []

        def fake_fail(cmd: list[str], cwd: Path, prompt: str, log: Path, timeout: int, run=None) -> tuple[int, str]:
            seen_dir.append(Path(cmd[cmd.index("--add-dir") + 1]))
            raise codex_role.DispatchError("模拟子进程超时或崩溃")

        args = dispatch.parse_args([
            "ui-review", "--provider", "claude", "--model", "opus",
            "--workdir", str(self.workdir), "--brief", str(self.brief), "--out", str(self.out),
            "--image", str(img),
        ])
        with mock.patch.object(dispatch, "find_cli", return_value="claude.cmd"), \
             mock.patch.object(dispatch, "_run_subprocess", side_effect=fake_fail), \
             mock.patch.object(dispatch.guard, "snapshot", return_value=("", {})):
            with self.assertRaises(codex_role.DispatchError):
                dispatch.dispatch(args)

        self.assertEqual(len(seen_dir), 1)
        self.assertFalse(seen_dir[0].exists(), "异常时也必须清理临时目录")

    def test_claude_without_images_keeps_command_and_prompt_unchanged(self) -> None:
        captured: dict[str, object] = {}

        def fake_run(cmd: list[str], cwd: Path, prompt: str, log: Path, timeout: int, run=None) -> tuple[int, str]:
            captured["cmd"] = list(cmd)
            captured["prompt"] = prompt
            return 0, json.dumps({"result": "无图审查完成。"})

        args = dispatch.parse_args([
            "ui-review", "--provider", "claude", "--model", "opus",
            "--workdir", str(self.workdir), "--brief", str(self.brief), "--out", str(self.out),
        ])
        with mock.patch.object(dispatch, "find_cli", return_value="claude.cmd"), \
             mock.patch.object(dispatch, "_run_subprocess", side_effect=fake_run), \
             mock.patch.object(dispatch.guard, "snapshot", return_value=("", {})):
            summary = dispatch.dispatch(args)

        self.assertTrue(summary["ok"])
        self.assertNotIn("images", summary)
        self.assertNotIn("--add-dir", captured["cmd"])
        self.assertNotIn("附带验收截图", captured["prompt"])

    def test_dry_run_shows_images_without_invoking_cli(self) -> None:
        img = self.root / "preview.png"
        img.write_bytes(PNG_BYTES)
        args = dispatch.parse_args([
            "ui-review", "--provider", "claude", "--model", "opus", "--dry-run",
            "--workdir", str(self.workdir), "--brief", str(self.brief), "--out", str(self.out),
            "--image", str(img),
        ])
        with mock.patch.object(dispatch, "_run_subprocess") as mocked_run:
            summary = dispatch.dispatch(args)
        mocked_run.assert_not_called()
        self.assertTrue(summary["dry_run"])
        self.assertEqual(summary["images"], ["preview.png"])

    def test_gemini_with_image_rejected(self) -> None:
        img = self.root / "demo.png"
        img.write_bytes(PNG_BYTES)
        args = dispatch.parse_args([
            "ui-review", "--provider", "gemini", "--dry-run",
            "--workdir", str(self.workdir), "--brief", str(self.brief), "--out", str(self.out),
            "--image", str(img),
        ])
        with self.assertRaises(codex_role.DispatchError) as ctx:
            dispatch.dispatch(args)
        self.assertIn("codex", str(ctx.exception))
        self.assertIn("claude", str(ctx.exception))

    def test_rejects_missing_directory_and_fake_extension(self) -> None:
        fake = self.root / "fake.png"
        fake.write_text("not really an image", encoding="utf-8")
        sub = self.root / "subdir"
        sub.mkdir()
        for bad in (self.root / "missing.png", sub, fake):
            with self.assertRaises(codex_role.DispatchError):
                dispatch.detect_image_ext(bad)

    def test_codex_with_image_regression(self) -> None:
        img = self.root / "codex_demo.png"
        img.write_bytes(PNG_BYTES)
        args = dispatch.parse_args([
            "ui-review", "--provider", "codex", "--dry-run",
            "--workdir", str(self.workdir), "--brief", str(self.brief), "--out", str(self.out),
            "--image", str(img),
        ])
        summary = dispatch.dispatch(args)
        self.assertEqual(summary["provider"], "codex")
        self.assertEqual(summary["images"], ["codex_demo.png"])
        cmd = codex_role.build_command(args, "codex.cmd", [], self.root, "gpt-6.3-astra")
        self.assertIn("-i", cmd)
        self.assertIn(str(img.resolve()), cmd)


if __name__ == "__main__":
    unittest.main()
