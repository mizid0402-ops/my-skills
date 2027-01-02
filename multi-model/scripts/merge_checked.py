"""全局自动合并关卡：检验全过才把工作树分支合进本地主分支（规则见同技能的 SKILL.md）。

py -3.12 merge_checked.py --workdir <工作树> --receipt <审查收据> --message <信息文件>

主分支和测试命令来自 ~/.config/multi-model/projects.json；没登记的项目一律不合并。
只做本地合并：不 push、不发布、不删工作树。
任何一项不满足就退出 2 并保持主分支不变，没有跳过检查的参数。
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("MULTI_MODEL_HOME", Path.home() / ".config" / "multi-model"))
REGISTRY = CONFIG_DIR / "projects.json"
MODELS_FILE = CONFIG_DIR / "models.json"
# 关卡不能放行对关卡自己和常驻规则的修改，这些由用户看过再合。
PROTECTED = (
    "agents.md", "*/agents.md", "claude.md", "*/claude.md", "gemini.md", "*/gemini.md",
    ".claude/*", "*/.claude/*", ".codex/*", "*/.codex/*", ".gemini/*", "*/.gemini/*", ".mcp.json", "*/.mcp.json",
    ".gitignore", "*/.gitignore", ".gitattributes", "*/.gitattributes", ".gitmodules", ".npmrc", "*/.npmrc",
    ".github/*", "*/.github/*", ".husky/*", "*/.husky/*", ".env*", "*/.env*", "*.local.yaml", "*.local.json",
)
RECEIPT_KEYS = ("kind", "verdict", "base", "commit", "author", "model")
TEST_TIMEOUT_SECONDS = 3600


class MergeRefused(Exception):
    """检验没过；消息直接给用户看。"""


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workdir", required=True, type=Path, help="被合并的链接工作树")
    parser.add_argument("--receipt", required=True, type=Path, help="code-review 写的收据")
    parser.add_argument("--message", required=True, type=Path, help="合并提交信息（UTF-8）")
    parser.add_argument("--dry-run", action="store_true", help="跑完全部检验但不合并")
    return parser.parse_args(argv)


def run_git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=cwd,
                            capture_output=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise MergeRefused(f"git {' '.join(args)} 失败：{result.stderr.strip()}")
    return result.stdout


def git_paths(cwd: Path, *args: str) -> list[str]:
    return [path for path in run_git(cwd, *args, "-z").split("\0") if path]


def load_receipt(path: Path) -> dict[str, str]:
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise MergeRefused(f"读不了审查收据 {path}：{error}") from None
    missing = [key for key in RECEIPT_KEYS if not isinstance(receipt.get(key), str)]
    if missing:
        raise MergeRefused(f"审查收据缺少：{', '.join(missing)}")
    return receipt


def load_project(main: Path) -> dict[str, object]:
    """登记项：branch、test（命令数组）、可选 protected。用户确认过测试命令后才登记。"""
    try:
        projects = json.loads(REGISTRY.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise MergeRefused(f"读不了项目登记 {REGISTRY}：{error}") from None
    wanted = os.path.normcase(main.resolve())
    for path, project in projects.items():
        if os.path.normcase(Path(path).resolve()) == wanted:
            break
    else:
        raise MergeRefused(f"项目没有登记测试命令，不自动合并：{main}")
    test, protected = project.get("test"), project.get("protected", [])
    if not (isinstance(project.get("branch"), str) and project["branch"]
            and is_text_list(test) and test and is_text_list(protected)):
        raise MergeRefused(f"项目登记不完整（要 branch、非空的 test 数组）：{path}")
    return project


def is_text_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def load_role_models() -> dict[str, str]:
    if not MODELS_FILE.exists():
        return {}
    try:
        data = json.loads(MODELS_FILE.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise MergeRefused(f"读不了模型配置 {MODELS_FILE}：{error}") from None
    roles = data.get("roles") if isinstance(data, dict) else None
    return roles if isinstance(roles, dict) else {}


def check_review(receipt: dict[str, str], head: str, master: str) -> None:
    if receipt["kind"] != "code-review" or receipt["verdict"] != "PASS":
        raise MergeRefused(f"审查没有通过：{receipt['kind']} {receipt['verdict']}")
    role_models = load_role_models()
    author_model = receipt.get("author_model") or role_models.get(receipt["author"], receipt["author"])
    if receipt["model"].endswith("-default"):
        raise MergeRefused(f"审查收据模型为未解析占位符（{receipt['model']}），无法核验是否自审")
    if receipt["author"] in receipt["model"] or author_model == receipt["model"]:
        raise MergeRefused(f"作者（{receipt['author']} → {author_model}）和审查者（{receipt['model']}）是同一个模型")
    if receipt["commit"] != head:
        raise MergeRefused("审查的提交不是工作树当前提交，改过之后要重新审")
    if receipt["base"] != master:
        raise MergeRefused("审查的基线不是主分支当前提交，要更新分支后重审")


def check_changed_paths(changed: list[str], extra: list[str]) -> None:
    if not changed:
        raise MergeRefused("没有可合并的改动")
    # Windows 文件名不分大小写，按小写比较。
    patterns = [*PROTECTED, *(pattern.lower() for pattern in extra)]
    blocked = [path for path in changed
               if any(fnmatch.fnmatchcase(path.lower(), pattern) for pattern in patterns)]
    if blocked:
        raise MergeRefused(f"含受保护文件，需要用户看过再合：{', '.join(blocked)}")


def check_worktree(workdir: Path) -> None:
    git_dir = run_git(workdir, "rev-parse", "--path-format=absolute", "--git-dir").strip()
    common = run_git(workdir, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    if Path(git_dir) == Path(common):
        raise MergeRefused("--workdir 必须是链接工作树")
    root = Path(run_git(workdir, "rev-parse", "--show-toplevel").strip())
    if not root.samefile(workdir):
        raise MergeRefused(f"--workdir 不是工作树的根目录，它属于 {root}")
    if run_git(workdir, "status", "--porcelain").strip():
        raise MergeRefused("工作树有未提交的内容，合并的就不是审过的内容")


def find_main(workdir: Path) -> Path:
    # worktree list 的第一条固定是主工作区。
    first = run_git(workdir, "worktree", "list", "--porcelain").splitlines()[0]
    return Path(first.removeprefix("worktree "))


def check_main(main: Path, main_branch: str, changed: list[str]) -> None:
    branch = run_git(main, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if branch != main_branch:
        raise MergeRefused(f"主工作区在 {branch}，不在 {main_branch}")
    if git_paths(main, "diff", "--cached", "--name-only"):
        raise MergeRefused("主工作区有已暂存的内容，可能有人正在提交")
    # 主工作区常有别人未提交的改动：不重叠就原样保留，重叠就不合。
    local = set(git_paths(main, "diff", "--name-only", "--no-renames"))
    local |= set(git_paths(main, "ls-files", "--others", "--exclude-standard"))
    overlap = sorted(local & set(changed))
    if overlap:
        raise MergeRefused(f"与主工作区未提交的改动重叠：{', '.join(overlap)}")


def run_tests(workdir: Path, test: list[str]) -> None:
    # 分支是主分支的直接后代，所以工作树里的内容就是合并后的内容。
    program = shutil.which(test[0])  # npm 之类在 Windows 上是 .cmd，要先解析
    if program is None:
        raise MergeRefused(f"找不到测试程序：{test[0]}")
    process = subprocess.Popen([program, *test[1:]], cwd=workdir, stdin=subprocess.DEVNULL)
    try:
        code = process.wait(timeout=TEST_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
        process.wait()
        raise MergeRefused(f"测试超过 {TEST_TIMEOUT_SECONDS} 秒") from None
    if code != 0:
        raise MergeRefused(f"测试没有通过（退出码 {code}）")


def verify(args: argparse.Namespace, receipt: dict[str, str]
           ) -> tuple[Path, str, dict[str, object]]:
    """合并前的静态检验；测试前后各跑一次，防止测试期间状态变化。"""
    check_worktree(args.workdir)
    main = find_main(args.workdir)
    project = load_project(main)
    branch = project["branch"]
    head = run_git(args.workdir, "rev-parse", "HEAD").strip()
    master = run_git(main, "rev-parse", f"refs/heads/{branch}").strip()
    check_review(receipt, head, master)
    if run_git(args.workdir, "merge-base", head, master).strip() != master:
        raise MergeRefused(f"分支不是 {branch} 的直接后代，要先更新分支")
    changed = changed_paths(args.workdir, master, head)
    check_changed_paths(changed, project.get("protected", []))
    check_main(main, branch, changed)
    return main, head, project


def changed_paths(workdir: Path, master: str, head: str) -> list[str]:
    return git_paths(workdir, "diff", "--name-only", "--no-renames", master, head)


def merge(args: argparse.Namespace) -> dict[str, object]:
    args.workdir, args.message = args.workdir.resolve(), args.message.resolve()
    if not args.workdir.is_dir():
        raise MergeRefused(f"工作树不存在：{args.workdir}")
    if not args.message.is_file() or not args.message.read_text(encoding="utf-8").strip():
        raise MergeRefused(f"合并信息不存在或为空：{args.message}")
    receipt = load_receipt(args.receipt)
    main, head, project = verify(args, receipt)
    run_tests(args.workdir, project["test"])
    verify(args, receipt)
    if args.dry_run:
        return {"merged": False, "dry_run": True, "commit": head}
    run_git(main, "merge", "--no-ff", "-F", str(args.message), head)
    merged = run_git(main, "rev-parse", "HEAD").strip()
    if run_git(main, "rev-parse", "HEAD^{tree}") != run_git(main, "rev-parse", f"{head}^{{tree}}"):
        raise MergeRefused(f"已合并为 {merged}，但内容与测过的不一致，请立即检查")
    return {"merged": True, "commit": head, "merge_commit": merged,
            "rollback": f"git revert -m 1 {merged}"}


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    try:
        result = merge(parse_args(argv))
    except MergeRefused as error:
        print(f"没有合并：{error}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
