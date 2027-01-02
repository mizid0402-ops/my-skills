"""全局多模型派发：按角色派一次 Codex 新会话（规则见同技能的 SKILL.md）。

py -3.12 codex_role.py <角色> --workdir <项目> --brief <任务书> --out <报告> …

角色决定模型和沙箱，调用方不能放宽：
- 审查类角色一律 read-only；implement 只能写一个干净的链接工作树。
- 只有 search 开联网搜索，其他角色一律关掉；shell 联网沿用 Codex 默认的关闭。
- 每次都是新会话，审查者看不到写作者的对话。
- 沙箱只管 shell，管不到 MCP 和插件，所以派发前逐个关闭并核对，关不干净就不派。
- 审查链接工作树里的完整提交时，另写一份 <报告>.receipt.json，merge_checked.py 据此自动合并。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import guard  # noqa: E402
import scene_loader  # noqa: E402
import settings  # noqa: E402
import state_store  # noqa: E402

CONFIG_DIR = Path(os.environ.get("MULTI_MODEL_HOME", Path.home() / ".config" / "multi-model"))
LOG_DIR = CONFIG_DIR / "logs"
MODELS_FILE = CONFIG_DIR / "models.json"
DEFAULT_MODELS = {"sol": "gpt-6.2-sol", "astra": "gpt-6.3-astra"}
# 写的人不审自己的代码；Gemini / Claude 写的由 Sol 审，Sol 写的由 Astra 审。
REVIEWER_FOR_AUTHOR = {"gemini": "sol", "claude": "sol", "astra": "sol", "sol": "astra"}
# 关 plugins 会连带去掉插件自带的 MCP（cua_repl 等），逐个关插件实测无效。
DISABLED_FEATURES = (
    "plugins", "apps", "browser_use", "computer_use", "memories", "image_generation",
    "multi_agent", "goals",
)
VERDICT_ROLES = ("code-review", "cross-check")
WEB_ROLES = ("search",)
# 收尾要用的时间，也算在审查占住的名额里。
SLOT_MARGIN = 900
VERDICT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["verdict", "report"],
    "properties": {"verdict": {"type": "string", "enum": ["PASS", "FAIL"]},
                   "report": {"type": "string"}},
}
SETUP_TIMEOUT_SECONDS = 60


class DispatchError(Exception):
    """派发条件不满足或派发失败；消息直接给用户看。"""


@dataclass(frozen=True)
class Role:
    model: str | None  # None 表示按 --author 选
    sandbox: str
    effort: str
    preamble: str


COMMON_RULES = (
    "这是非交互派发，没有人能回答你：不停下来等确认，直接完成任务；"
    "缺信息时按最保守的理解做，并写进报告。"
    "只读取任务需要的、本项目目录内的文件；不读取 .env、凭据和个人数据文件。不提交，不运行 git 写操作。"
    "需要其他模型协助时，在报告末尾写明找谁、做什么、为什么，由主控代叫。"
    "区分已确认的事实与推测；最后单列“不确定的地方”和“没有验证的项目”。"
)
READ_ONLY_RULES = "你处于只读沙箱：不修改任何文件。测试因不能写临时文件而跑不了时，写明命令，由主控跑。"
REVIEW_RULES = (
    "只按需求、验收标准和项目规则文件（如有）判断，不需要认同作者。"
    "“必须改”只限：任务书或项目规则没满足，或正常使用会碰到的错误。"
    "正常使用碰不到的极端输入写进建议，不算必须改。"
    "安全问题按项目规则定级，项目没写就算必须改。"
    "verdict 填 PASS 或 FAIL，有任何必须改就是 FAIL。report 用 Markdown 写："
    "1. 必须改（现象、文件:行、触发条件、日常使用为什么会碰到、建议修法）；"
    "2. 建议（不阻塞）；3. 不确定的地方和没有验证的项目。"
    "证据最小充分，不要求哈希绑定。"
)
ROLES = {
    "plan": Role("astra", "read-only", "high",
                 "你独立出一份方案，不参考别人的方案。写明做法、取舍、风险和验收方式。"),
    "ui-review": Role("astra", "read-only", "high",
                      "你审交互和文案：操作步骤、状态、出错提示、用词是否清楚。逐条给位置和改法。"),
    "code-review": Role(None, "read-only", "high", "你是独立评审者。" + REVIEW_RULES),
    "cross-check": Role(None, "read-only", "high",
                        "你独立验证任务书里的结论，重点找反例。" + REVIEW_RULES),
    "search": Role("sol", "read-only", "medium",
                   "你负责找现成的轮子：联网搜 GitHub 等处和任务书需求同类的开源项目，挑 3–5 个。"
                   "每个写：仓库地址、做什么、星数、最近更新时间、许可证、"
                   "能直接用 / 能借鉴哪一块 / 为什么不合适。只写你实际打开核对过的仓库，没打开的不写。"
                   "最后给结论：直接用、借鉴后自己写、还是从零写，推荐哪个、为什么。"),
    "cold-read": Role("astra", "read-only", "high",
                      "你是第一次接触这个项目的新人，手里只有任务书给的交接文档。"
                      "照文档说的顺序读文件，然后报告：哪里看不懂；缺什么才能开工；"
                      "文档说法和代码对不上的地方（文件:行）；你会从哪一步开始做。不评价设计好坏。"),
    "implement": Role("sol", "workspace-write", "high",
                      "你是实现者。只改任务书允许的路径，只跑任务书点名的测试模块。"
                      "最后报告：改了哪些文件、跑了哪些命令和原始结果、没做到什么。"),
    "handoff": Role("sol", "workspace-write", "medium",
                    "你是从办公室会议一键唤起的接手执行者。先读会议交接文档，再按会议共识检查并合入待采纳的补丁或继续实现；"
                    "有未决项时先整理清晰给用户拍板，不提交、不推送。"),
}


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("role", choices=sorted(ROLES))
    parser.add_argument("--brief", required=True, type=Path, help="任务书（UTF-8）")
    parser.add_argument("--out", required=True, type=Path, help="报告路径，必须不存在")
    parser.add_argument("--workdir", required=True, type=Path, help="项目目录或工作树")
    parser.add_argument("--author", choices=sorted(REVIEWER_FOR_AUTHOR),
                        help="被审产物的作者；code-review / cross-check 必填")
    parser.add_argument("--base", help="code-review 必填：对比的提交")
    parser.add_argument("--paths", nargs="+", help="审主工作区时必填；审链接工作树里的完整提交时不给")
    parser.add_argument("--round", type=int, choices=(1, 2), default=None, help="审查最多 2 轮（默认由状态自动递增）")
    parser.add_argument("--model", help="可选：显式指定模型 ID 或别名（sol/astra），覆盖角色默认")
    parser.add_argument("--task-id", help="稳定任务标识，用于 2 轮硬计数")
    parser.add_argument("--force", action="store_true", help="跳过冷却或轮次上限拦截")
    parser.add_argument("--image", action="append", type=Path, default=[], help="可重复")
    parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"))
    parser.add_argument("--timeout", type=int, default=1800, help="秒")
    parser.add_argument("--dry-run", action="store_true", help="只检查，不调用模型")
    return parser.parse_args(argv)


def run_git(workdir: Path, *args: str) -> str:
    result = subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=workdir,
                            capture_output=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise DispatchError(f"git {' '.join(args)} 失败：{result.stderr.strip()}")
    return result.stdout


def check_request(args: argparse.Namespace) -> None:
    if not args.brief.is_file():
        raise DispatchError(f"任务书不存在：{args.brief}")
    if not args.workdir.is_dir():
        raise DispatchError(f"工作目录不存在：{args.workdir}")
    if args.out.exists():
        raise DispatchError(f"报告已存在，不覆盖：{args.out}")
    for image in args.image:
        if not image.is_file():
            raise DispatchError(f"图片不存在：{image}")
    if ROLES[args.role].model is None and not args.author:
        raise DispatchError(f"{args.role} 必须给 --author，否则无法保证不自审")
    if args.role in ("code-review", "implement"):
        check_git_root(args.workdir)
    if args.role == "code-review":
        check_review_scope(args)
    if args.role == "implement":
        check_linked_clean_worktree(args.workdir)


def check_git_root(workdir: Path) -> None:
    # 没有 git init 的目录会被上级仓库（例如用户主目录）认领，diff 和工作树就都错了。
    root = Path(run_git(workdir, "rev-parse", "--show-toplevel").strip())
    if not root.samefile(workdir):
        raise DispatchError(f"--workdir 不是 Git 仓库的根目录，它属于 {root}")


def check_review_scope(args: argparse.Namespace) -> None:
    if not args.base:
        raise DispatchError("code-review 必须给 --base")
    if not args.paths:
        # 不给路径 = 审整个提交，只有干净的链接工作树才分得清哪些是本次改动。
        check_linked_clean_worktree(args.workdir)


def check_linked_clean_worktree(workdir: Path) -> None:
    git_dir = run_git(workdir, "rev-parse", "--path-format=absolute", "--git-dir").strip()
    common = run_git(workdir, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    if Path(git_dir) == Path(common):
        raise DispatchError("只能用链接工作树，不能用主工作区（见 git worktree add）")
    if run_git(workdir, "status", "--porcelain").strip():
        raise DispatchError("工作树必须干净，否则分不清哪些是本次改动")


def load_models() -> dict[str, str]:
    """从统一配置 ~/.config/multi-model/models.json 读取角色模型；文件不存在时用默认，损坏则报错。"""
    if not MODELS_FILE.exists():
        return dict(DEFAULT_MODELS)
    try:
        data = json.loads(MODELS_FILE.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise DispatchError(f"无法解析模型配置 {MODELS_FILE}：{error}") from None
    roles = data.get("roles") if isinstance(data, dict) else None
    if not isinstance(roles, dict) or not roles or not all(
        isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
        for k, v in roles.items()
    ):
        raise DispatchError(f"模型配置 {MODELS_FILE} 缺少有效的 roles 映射")
    return {**DEFAULT_MODELS, **roles}


def canonical_model(model: str) -> str:
    """把别名归一成完整型号，只用于计轮：sonnet 和 claude-sonnet-5-6 算同一位。"""
    name = load_models().get(model, model).strip().lower()
    try:
        tiers = json.loads(MODELS_FILE.read_text(encoding="utf-8")).get("tiers", {})
        known = [entry["id"] for tier in tiers.values() for entry in tier.values()]
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        known = []
    return next((full for full in known if re.fullmatch(rf"claude-{re.escape(name)}(-\d+)*", full)), name)


def pick_model(args: argparse.Namespace, models: dict[str, str]) -> str:
    if args.model:
        chosen = models.get(args.model, args.model)
    else:
        chosen = models[ROLES[args.role].model or REVIEWER_FOR_AUTHOR[args.author]]
    if args.author:
        author_resolved = models.get(args.author, args.author)
        if chosen == author_resolved or args.author in chosen:
            raise DispatchError(
                f"作者（{args.author} → {author_resolved}）与审查模型（{chosen}）相同，不能自审"
            )
    return chosen


def classify_failure(log: Path) -> str:
    """从日志尾部粗分失败类别，便于区分 CLI/模型/限额/认证/网络问题。"""
    try:
        tail = log.read_text(encoding="utf-8", errors="replace")[-4000:].lower()
    except OSError:
        return "unknown"
    if "model_not_found" in tail or "model_not_in_accessible_catalog" in tail or "not supported when using codex" in tail:
        return "model_not_found"
    if "rate_limit" in tail or "too many requests" in tail or "429" in tail or "quota" in tail:
        return "rate_limit"
    if "unauthorized" in tail or "not logged in" in tail or "authentication" in tail or "401" in tail:
        return "auth_error"
    if "econnreset" in tail or "etimedout" in tail or "enotfound" in tail or "network" in tail:
        return "network_error"
    return "unknown"


def codex_version(codex: str) -> str:
    try:
        res = subprocess.run([codex, "--version"], capture_output=True, encoding="utf-8",
                             errors="replace", stdin=subprocess.DEVNULL, timeout=5)
        return (res.stdout or res.stderr).strip() or "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def build_prompt(args: argparse.Namespace) -> str:
    try:
        scene = scene_loader.load_scene(args.role)
        preamble, sandbox = scene.prompt_body(args.round), scene.sandbox
    except scene_loader.SceneError:
        role = ROLES[args.role]
        preamble, sandbox = role.preamble, role.sandbox
    parts = [preamble, COMMON_RULES]
    if sandbox == "read-only":
        parts.append(READ_ONLY_RULES)
    if args.role == "code-review" and "再来一轮" not in preamble and "第 2 轮" not in preamble:
        parts.append(f"这是第 {args.round} 轮，最多 2 轮。"
                     + ("本轮只复核上轮必须改的项和修复引入的问题。" if args.round == 2 else ""))
    brief = args.brief.read_text(encoding="utf-8-sig")
    if not brief.strip():
        raise DispatchError(f"任务书为空：{args.brief}")
    parts.append("# 任务书\n\n" + brief)
    if args.role == "code-review":
        parts.append(collect_diff(args))
    return "\n\n".join(parts)


def collect_diff(args: argparse.Namespace) -> str:
    # 未跟踪的新文件不会出现在 git diff 里，单独列出让评审者直接读。
    paths = args.paths or []
    diff = run_git(args.workdir, "diff", "--no-color", args.base, "--", *paths)
    untracked = run_git(args.workdir, "ls-files", "--others", "--exclude-standard", "--", *paths)
    if not diff.strip() and not untracked.strip():
        raise DispatchError("给定范围没有任何改动可审")
    text = f"# 改动（对比 {args.base}）\n\n```diff\n{diff}\n```"
    if untracked.strip():
        text += "\n\n未跟踪的新文件，请直接读：\n" + untracked
    return text


def find_codex() -> str:
    codex = shutil.which("codex.cmd") or shutil.which("codex")
    if codex is None:
        raise DispatchError("找不到 codex CLI")
    return codex


def isolation_args(role: str) -> list[str]:
    config_path = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "config.toml"
    # 新装的 Codex 可能还没有这个文件。
    config = tomllib.loads(config_path.read_text(encoding="utf-8-sig")) if config_path.is_file() else {}
    result: list[str] = []
    for name in config.get("mcp_servers", {}):
        result += ["-c", f"mcp_servers.{name}.enabled=false"]
    allow_multi = settings.max_subagents() > 0
    for feature in DISABLED_FEATURES:
        if feature == "multi_agent" and allow_multi:
            continue
        result += ["--disable", feature]
    # 实测：brainstorming 技能会让实现者停下来等确认，提示词里禁用压不住，只能整段不给。
    web_search = "live" if role in WEB_ROLES else "disabled"
    return result + ["-c", f'web_search="{web_search}"', "-c", "skills.include_instructions=false"]


def check_no_mcp(codex: str, isolation: list[str], workdir: Path) -> None:
    # 在目标目录里查，才能看到项目级 .codex/config.toml 带来的服务。
    result = subprocess.run([codex, *isolation, "mcp", "list", "--json"], cwd=workdir,
                            capture_output=True, encoding="utf-8", errors="replace",
                            stdin=subprocess.DEVNULL, timeout=SETUP_TIMEOUT_SECONDS)
    if result.returncode != 0:
        raise DispatchError(f"无法核对 MCP 状态：{result.stderr.strip()[-300:]}")
    enabled = [server["name"] for server in json.loads(result.stdout) if server.get("enabled")]
    if enabled:
        raise DispatchError(f"仍有 MCP 启用，沙箱管不到它们，不派发：{', '.join(enabled)}")


def check_no_skills(codex: str, isolation: list[str], workdir: Path) -> None:
    # debug prompt-input 只渲染模型看到的提示词，不调用模型。
    result = subprocess.run([codex, "debug", "prompt-input", *isolation, "x"], cwd=workdir,
                            capture_output=True, encoding="utf-8", errors="replace",
                            stdin=subprocess.DEVNULL, timeout=SETUP_TIMEOUT_SECONDS)
    if result.returncode != 0:
        raise DispatchError(f"无法核对技能状态：{result.stderr.strip()[-300:]}")
    if "<skills_instructions>" in result.stdout:
        raise DispatchError("技能没有关掉，会让模型停下来等确认，不派发")


def run_codex(command: list[str], prompt: str, args: argparse.Namespace, log: Path, run=None) -> int:
    with log.open("wb") as stream:
        process = subprocess.Popen(command, cwd=args.workdir, env=guard.child_env(),
                                   stdin=subprocess.PIPE, stdout=stream, stderr=subprocess.STDOUT)
        try:
            guard.communicate(process, prompt.encode("utf-8"), args.timeout, run)
        except subprocess.TimeoutExpired:
            raise DispatchError(f"超过 {args.timeout} 秒，已结束进程树") from None
    return process.returncode


def read_usage(log: Path) -> dict[str, int]:
    total: dict[str, int] = {}
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue  # 日志里混有普通诊断行
        if isinstance(event, dict) and event.get("type") == "turn.completed":
            for key, value in (event.get("usage") or {}).items():
                if isinstance(value, int):
                    total[key] = total.get(key, 0) + value
    return total


def read_session(log: Path) -> str | None:
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        if '"thread.started"' in line:
            try:
                return json.loads(line).get("thread_id")
            except json.JSONDecodeError:
                continue
    return None


def build_resume_command(codex: str, isolation: list[str], session: str | None, folder: Path, workdir: Path,
                         model: str, effort: str, writable: bool) -> list[str]:
    # resume 自己不认 -s / -C，要写在它前面；不写就会沿用原会话的权限。
    command = [codex, "exec", *isolation, "--json", "--skip-git-repo-check",
               "-s", "workspace-write" if writable else "read-only", "-c", 'approval_policy="never"',
               "-m", model, "-c", f"model_reasoning_effort={effort}",
               "-C", str(workdir), "-o", str(folder / "last.md")]
    if os.name == "nt" and not writable:
        command += ["-c", 'windows.sandbox="unelevated"']
    if session:
        return [*command, "resume", session, "-"]
    return [*command, "-"]


def read_verdict(last: Path) -> tuple[str, str]:
    try:
        data = json.loads(last.read_text(encoding="utf-8"))
        verdict, report = data["verdict"], data["report"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise DispatchError(f"审查结果不是约定的 JSON，不能当作结论：{error}") from None
    if verdict not in ("PASS", "FAIL") or not isinstance(report, str) or not report.strip():
        raise DispatchError("审查结果缺少有效的 verdict 或 report，不能当作结论")
    return verdict, report


def mergeable_receipt(args: argparse.Namespace, summary: dict[str, object],
                      head: str) -> dict[str, object]:
    # 审查期间工作树变了，结论就不对应这个提交。
    check_linked_clean_worktree(args.workdir)
    if run_git(args.workdir, "rev-parse", "HEAD").strip() != head:
        raise DispatchError("审查期间工作树的提交变了，这次结论作废")
    base = run_git(args.workdir, "rev-parse", f"{args.base}^{{commit}}").strip()
    return {"kind": "code-review", "verdict": summary["verdict"], "base": base, "commit": head,
            "task_id": args.task_id or "",
            "author": args.author, "author_model": summary.get("author_model", args.author),
            "model": summary["model"], "round": args.round,
            "time": summary["time"], "report": str(args.out)}


def publish_text(text: str, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=out.parent, suffix=".tmp")
    staged = Path(name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(text.encode("utf-8"))
        os.link(staged, out)  # 目标已存在即原子失败
    except FileExistsError:
        raise DispatchError(f"报告在派发期间被别人创建，不覆盖：{out}") from None
    finally:
        staged.unlink()


def build_command(args: argparse.Namespace, codex: str, isolation: list[str],
                  folder: Path, model: str) -> list[str]:
    role = ROLES[args.role]
    command = [codex, "exec", *isolation, "--json", "--skip-git-repo-check",
               "-s", role.sandbox, "-c", 'approval_policy="never"', "-m", model,
               "-c", f"model_reasoning_effort={args.effort or role.effort}",
               "-C", str(args.workdir), "-o", str(folder / "last.md")]
    if os.name == "nt" and role.sandbox == "read-only":
        command += ["-c", 'windows.sandbox="unelevated"']
    if args.role in VERDICT_ROLES:
        schema = folder / "schema.json"
        schema.write_text(json.dumps(VERDICT_SCHEMA), encoding="utf-8")
        command += ["--output-schema", str(schema)]
    for image in args.image:
        command += ["-i", str(image.resolve())]
    return [*command, "-"]


def append_usage(summary: dict[str, object]) -> None:
    with (LOG_DIR / "role-usage.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(summary, ensure_ascii=False) + "\n")


def finish(args: argparse.Namespace, summary: dict[str, object], last: Path,
           head: str, log: Path, codex: str) -> None:
    """判产物，不判退出码；结果写进 summary。"""
    summary["ok"] = False
    if not last.is_file() or not last.read_text(encoding="utf-8").strip():
        kind = classify_failure(log)
        summary["error_kind"] = kind
        hint = ""
        if kind == "model_not_found":
            ver = codex_version(codex)
            hint = (f"（模型不可用；当前本地 codex CLI 版本：{ver}，"
                    "可能是 CLI 未升级到最新版或 ~/.config/multi-model/models.json 中模型名过期）")
        elif kind == "auth_error":
            hint = "（认证失败，请先在终端重新登录 codex）"
        elif kind == "rate_limit":
            hint = "（触发限额/频率限制，建议切换其他模型或稍后重试）"
        raise DispatchError(f"模型没有产出报告（退出码 {summary['exit_code']}，类型 {kind}）{hint}")
    if args.role in VERDICT_ROLES:
        summary["verdict"], report = read_verdict(last)
        publish_text(f"结论：{summary['verdict']}（{summary['model']}，第 {args.round} 轮）\n\n"
                     + report + "\n", args.out)
    else:
        publish_text(last.read_text(encoding="utf-8"), args.out)
    if args.role == "implement":
        summary["changed"] = run_git(args.workdir, "status", "--porcelain").splitlines()
        if not summary["changed"]:  # 实测：实现者可能只写报告不动手
            raise DispatchError(f"实现者没有改动任何文件，原因见报告：{args.out}")
    if args.role == "code-review" and not args.paths:
        receipt = args.out.with_name(args.out.name + ".receipt.json")
        publish_text(json.dumps(mergeable_receipt(args, summary, head), ensure_ascii=False,
                                indent=2) + "\n", receipt)
        summary["receipt"] = str(receipt)
    summary["ok"] = True


def dispatch(args: argparse.Namespace) -> dict[str, object]:
    guard.check_not_nested()
    args.brief, args.out, args.workdir = (
        path.resolve() for path in (args.brief, args.out, args.workdir))
    check_request(args)
    models = load_models()
    model = pick_model(args, models)
    max_rounds = 2 if args.role in VERDICT_ROLES else 0
    rkey = state_store.task_round_key(
        args.workdir, args.role, args.base, args.task_id, brief=args.brief, paths=args.paths
    )
    try:
        state_store.check_stopped(args.task_id, args.workdir)
        state_store.check_switched_on("codex")
        state_store.check_cooldown("codex", model, force=args.force)
        limits = state_store.round_limits(rkey, args.role, canonical_model(model), max_rounds)
        auto_round = state_store.check_round_limits(limits, force=args.force)
    except state_store.StateError as error:
        raise DispatchError(str(error)) from None
    if args.round is not None and max_rounds > 0 and args.round != auto_round and not args.force:
        raise DispatchError(
            f"指定轮次 --round {args.round} 与持久化状态（应为第 {auto_round} 轮）冲突，请移除 --round 或加 --force"
        )
    args.round = args.round or min(auto_round, 2)
    head = ""
    if args.role == "code-review":
        head = run_git(args.workdir, "rev-parse", "HEAD").strip()
    prompt = build_prompt(args)
    codex, isolation = find_codex(), isolation_args(args.role)
    check_no_mcp(codex, isolation, args.workdir)
    check_no_skills(codex, isolation, args.workdir)
    summary: dict[str, object] = {
        "time": datetime.now().isoformat(timespec="seconds"), "provider": "codex",
        "role": args.role, "model": model, "sandbox": ROLES[args.role].sandbox,
        "author": args.author, "round": args.round, "task_id": args.task_id,
        "prompt_characters": len(prompt), "ok": False,
    }
    if args.author:
        summary["author_model"] = models.get(args.author, args.author)
    if args.dry_run:
        return {**summary, "dry_run": True}
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = LOG_DIR / f"role-{args.role}-{datetime.now():%Y%m%d-%H%M%S-%f}.jsonl"
    summary["log"] = str(log)
    with tempfile.TemporaryDirectory() as folder:
        command = build_command(args, codex, isolation, Path(folder), model)
        try:
            slot = state_store.take_slot(limits, args.timeout + SLOT_MARGIN, force=args.force)
        except state_store.StateError as error:
            raise DispatchError(str(error)) from None
        started = time.monotonic()
        try:
            summary["exit_code"] = run_codex(command, prompt, args, log)
            finish(args, summary, Path(folder) / "last.md", head, log, codex)
            state_store.clear_failure("codex", model)
            if max_rounds > 0 and summary.get("verdict") in ("PASS", "FAIL"):
                state_store.record_review_round(limits)
        except DispatchError as error:
            if "超过" in str(error) and "已结束进程树" in str(error):
                summary["error_kind"] = "timeout"
            else:
                summary.setdefault("error_kind", "unknown")
            state_store.record_failure("codex", model, str(summary["error_kind"]), str(error))
            raise DispatchError(f"{error}。日志：{log}") from None
        finally:
            state_store.free_slot(slot)
            summary["seconds"] = round(time.monotonic() - started)
            summary["usage"] = read_usage(log)
            append_usage(summary)
    return {**summary, "out": str(args.out)}


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    try:
        summary = dispatch(parse_args(argv))
    except DispatchError as error:
        print(f"派发失败：{error}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
