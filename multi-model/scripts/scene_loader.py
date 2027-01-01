"""多模型场景模板加载器：读取同技能目录下 scenes/<role>.md 并校验元数据。

对外接口：load_scene(role, scenes_dir=None), list_scenes(scenes_dir=None), SceneSpec。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

SCENES_DIR = Path(__file__).resolve().parent.parent / "scenes"
ALLOWED_KEYS = frozenset({"name", "sandbox", "web", "verdict", "max_rounds", "effort", "default_role"})
VALID_SANDBOX = frozenset({"read-only", "workspace-write"})
VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
AGAIN_MARKER = "\n=== 再来一轮 ===\n"


class SceneError(Exception):
    """场景文件缺失或格式无效。"""


@dataclass(frozen=True)
class SceneSpec:
    id: str
    name: str
    sandbox: str
    web: bool
    verdict: bool
    max_rounds: int
    effort: str
    default_role: str | None
    first: str
    again: str

    def prompt_body(self, round_no: int) -> str:
        if round_no >= 2 and self.again:
            return self.again
        return self.first


def _parse_bool(raw: str, scene_id: str, key: str) -> bool:
    low = raw.strip().lower()
    if low == "true":
        return True
    if low == "false":
        return False
    raise SceneError(f"场景 {scene_id} 的 {key} 必须是 true 或 false（当前：{raw!r}）")


def parse_scene(scene_id: str, text: str) -> SceneSpec:
    matched = re.fullmatch(r"---\r?\n(.*?)\r?\n---\r?\n(.*)", text, re.S)
    if not matched:
        raise SceneError(f"场景 {scene_id} 缺少合法的 --- 元数据头")
    head, body = matched.groups()
    meta: dict[str, str] = {}
    for line in head.splitlines():
        if not line.strip():
            continue
        if ":" not in line:
            raise SceneError(f"场景 {scene_id} 元数据行非法：{line!r}")
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip()
    unknown = set(meta) - ALLOWED_KEYS
    if unknown:
        raise SceneError(f"场景 {scene_id} 含未定义字段：{', '.join(sorted(unknown))}")
    sandbox = meta.get("sandbox", "")
    if sandbox not in VALID_SANDBOX:
        raise SceneError(f"场景 {scene_id} 的 sandbox 必须是 read-only 或 workspace-write")
    effort = meta.get("effort", "high")
    if effort not in VALID_EFFORTS:
        raise SceneError(f"场景 {scene_id} 的 effort 非法：{effort!r}")
    try:
        max_rounds = int(meta.get("max_rounds", "0"))
    except ValueError:
        raise SceneError(f"场景 {scene_id} 的 max_rounds 必须是整数") from None
    if max_rounds < 0:
        raise SceneError(f"场景 {scene_id} 的 max_rounds 不能为负数")
    raw_role = meta.get("default_role", "")
    default_role = None if raw_role in ("", "by_author") else raw_role
    norm_body = body.replace("\r\n", "\n")
    first, _, again = norm_body.partition(AGAIN_MARKER)
    if not first.strip():
        raise SceneError(f"场景 {scene_id} 正文不能为空")
    return SceneSpec(
        id=scene_id,
        name=meta.get("name") or scene_id,
        sandbox=sandbox,
        web=_parse_bool(meta.get("web", "false"), scene_id, "web"),
        verdict=_parse_bool(meta.get("verdict", "false"), scene_id, "verdict"),
        max_rounds=max_rounds,
        effort=effort,
        default_role=default_role,
        first=first.strip(),
        again=again.strip(),
    )


def list_scenes(scenes_dir: Path | None = None) -> list[str]:
    folder = scenes_dir or SCENES_DIR
    if not folder.is_dir():
        return []
    return sorted(p.stem for p in folder.glob("*.md"))


def load_scene(scene_id: str, scenes_dir: Path | None = None) -> SceneSpec:
    folder = scenes_dir or SCENES_DIR
    path = folder / f"{scene_id}.md"
    if not path.is_file():
        raise SceneError(f"找不到场景模板：{path}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise SceneError(f"读取场景模板 {path} 失败：{error}") from None
    return parse_scene(scene_id, text)
