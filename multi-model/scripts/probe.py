"""多模型全档对账、按需补测、CLI 版本自检、候选池晋升回滚与表现统计报表。

用法：
  py -3.12 probe.py status
  py -3.12 probe.py sync [--probe] [--days 7] [--max-probes 3]
  py -3.12 probe.py check-cli [--online]
  py -3.12 probe.py verify --provider codex|claude|gemini --model <id> [--add-candidate]
  py -3.12 probe.py promote --role sol|astra|opus|sonnet --model <id>
  py -3.12 probe.py rollback --role sol|astra|opus|sonnet
  py -3.12 probe.py stats [--days N]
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
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import agy_runtime  # noqa: E402
import dispatch as disp  # noqa: E402
import guard  # noqa: E402
import state_store  # noqa: E402

MIN_SAMPLE_FOR_COMPARE = 10
DEFAULT_STALE_DAYS = 7
DEFAULT_MAX_PROBES = 3

PROVIDER_TO_AGENT = {"codex": "gpt", "claude": "claude", "gemini": "gemini"}
AGENT_TO_PROVIDER = {"gpt": "codex", "claude": "claude", "gemini": "gemini"}
ROLE_TO_TIER = {
    "astra": ("deep", "gpt"),
    "sol": ("main", "gpt"),
    "opus": ("main", "claude"),
    "sonnet": ("light", "claude"),
    "carbon": ("deep", "gemini"),
    "neon": ("main", "gemini"),
    "hydrogen": ("light", "gemini"),
}
TIER_ORDER = ("deep", "main", "light")
AGENT_ORDER = ("gpt", "claude", "gemini")
STOP_PROBE_KINDS = {"rate_limit", "auth_error", "quota_exceeded"}


class ProbeError(Exception):
    """探测、配置读写或参数校验失败。"""


def models_path() -> Path:
    return state_store.config_dir() / "models.json"


def usage_log_path() -> Path:
    return state_store.config_dir() / "logs" / "role-usage.jsonl"


def codex_cache_path(override: str | None = None) -> Path:
    raw = override or os.environ.get("CODEX_MODELS_CACHE")
    return Path(raw) if raw else Path.home() / ".codex" / "models_cache.json"


def load_models_doc() -> dict[str, object]:
    path = models_path()
    if not path.exists():
        raise ProbeError(f"找不到模型配置文件：{path}，请先运行 probe.py sync 生成")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProbeError(f"无法解析 {path}：{error}") from None
    if not isinstance(data, dict):
        raise ProbeError(f"{path} 根节点必须是 JSON 对象")
    return data


def save_models_doc(data: dict[str, object]) -> None:
    path = models_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data["updated_at"] = datetime.now().date().isoformat()
    fd, tmp_name = tempfile.mkstemp(prefix=".models-", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.05)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def update_models_doc(mutator: Callable[[dict[str, object]], object]) -> object:
    """在共用状态锁内重读、变更并原子写回 models.json，防止并发覆盖。"""
    with state_store.state_lock():
        doc = load_models_doc()
        result = mutator(doc)
        save_models_doc(doc)
        return result


def _parse_iso_date(raw: object) -> date | None:
    if not isinstance(raw, str) or len(raw) < 10:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _max_date_str(a: object, b: object) -> str | None:
    da, db = _parse_iso_date(a), _parse_iso_date(b)
    if da and db:
        return max(da, db).isoformat()
    return (da or db).isoformat() if (da or db) else None


def _candidate_agent(cand: dict[str, object]) -> str | None:
    agent = cand.get("agent")
    if isinstance(agent, str) and agent in AGENT_TO_PROVIDER:
        return agent
    prov = cand.get("provider")
    if isinstance(prov, str) and prov in PROVIDER_TO_AGENT:
        return PROVIDER_TO_AGENT[prov]
    return None


def _extract_claude_canonical(text: str) -> tuple[bool | None, str | None]:
    """解析 Claude CLI JSON 输出中的 is_error 与实际应答型号 canonicalModel。"""
    stripped = text.strip()
    if not stripped:
        return None, None
    payload: object = None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        for line in reversed(stripped.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                payload = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    if isinstance(payload, list):
        payload = next((item for item in reversed(payload) if isinstance(item, dict) and item.get("type") == "result"), None)
    if not isinstance(payload, dict):
        return None, None
    is_error = payload.get("is_error") if isinstance(payload.get("is_error"), bool) else None
    model_usage = payload.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        for key, val in model_usage.items():
            if isinstance(val, dict) and isinstance(val.get("canonicalModel"), str) and val["canonicalModel"].strip():
                return is_error, val["canonicalModel"].strip()
            if isinstance(key, str) and key.strip():
                return is_error, key.strip()
    return is_error, None


def _run_minimal_probe(provider: str, model: str, timeout: int) -> tuple[bool, str, str, str | None]:
    """返回 (ok, kind, detail, canonical_model)。canonical_model 仅在有可靠应答元数据时非空。"""
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        prompt = "只回复两个字：正常"
        if provider == "codex":
            exe = disp.find_cli("codex")
            cmd = [
                exe, "exec", "--json", "--skip-git-repo-check", "-s", "read-only",
                "-c", 'approval_policy="never"', "-m", model,
                "-c", "model_reasoning_effort=low", "-c", 'web_search="disabled"',
                "-c", "skills.include_instructions=false", "-C", tmp, "-",
            ]
        elif provider == "claude":
            exe = disp.find_cli("claude")
            cmd = [exe, "-p", "--output-format", "json", "--strict-mcp-config", "--permission-mode", "plan", "--max-turns", "1"]
            if model and not model.endswith("-default"):
                cmd += ["--model", model]
        else:
            exe = disp.find_cli("gemini")
            if agy_runtime.is_agy_exe(exe):
                log = Path(tmp) / "agy-probe.log"
                try:
                    rc, parsed, out_text = agy_runtime.run_agy_turn(
                        exe, cwd, prompt, model=model or "gemini-4-hydrogen",
                        effort="low", writable=False, log=log, timeout=timeout,
                    )
                except subprocess.TimeoutExpired:
                    return False, "timeout", f"超过 {timeout} 秒无响应", None
                if rc == 0 and parsed.get("status") == "SUCCESS" and "正常" in parsed.get("response", ""):
                    init_model = parsed.get("init_model")
                    canonical = agy_runtime.split_model_effort(init_model)[0] if init_model else None
                    return True, "ok", "正常", canonical
                detail = str(parsed.get("error") or out_text or "").strip()[-260:]
                return False, disp.classify_error_text(detail), detail, None
            cmd = [exe, "-p", "", "-o", "json", "--approval-mode", "plan"]
            if model and not model.endswith("-default"):
                cmd += ["-m", model]

        proc = subprocess.Popen(
            cmd, cwd=cwd, env=guard.child_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            out_bytes, err_bytes = proc.communicate(prompt.encode("utf-8"), timeout=timeout)
        except subprocess.TimeoutExpired:
            guard.terminate_process_tree(proc)
            return False, "timeout", f"超过 {timeout} 秒无响应", None
        out_text = out_bytes.decode("utf-8", errors="replace")
        err_text = err_bytes.decode("utf-8", errors="replace")
        combined = f"{out_text}\n{err_text}"
        if provider == "claude":
            is_error, canonical = _extract_claude_canonical(out_text)
            if proc.returncode == 0 and is_error is False:
                if canonical and model and not model.endswith("-default") and canonical != model:
                    return False, "model_mismatch", f"请求 {model} 但实际回落为 {canonical}", canonical
                return True, "ok", "正常", canonical
        elif proc.returncode == 0 and ("正常" in out_text or '"is_error":false' in out_text.lower()):
            # Codex/Gemini 尚无稳定的应答型号元数据，仅记调用成功，不冒充型号已核实。
            return True, "ok", "正常", None
        kind = disp.classify_error_text(combined)
        return False, kind, combined.strip()[-260:], None


def _scan_usage_successes() -> dict[tuple[str, str], str]:
    """从 role-usage.jsonl 汇总同渠道、明确请求型号且调用成功的最新日期。"""
    path = usage_log_path()
    latest: dict[tuple[str, str], str] = {}
    if not path.exists():
        return latest
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict) or rec.get("ok") is not True:
            continue
        if rec.get("exit_code") not in (None, 0):
            continue
        provider = rec.get("provider")
        model = rec.get("model")
        if not isinstance(provider, str) or provider not in PROVIDER_TO_AGENT:
            continue
        if not isinstance(model, str) or not model.strip() or model.endswith("-default"):
            continue
        day = _parse_iso_date(rec.get("time"))
        if not day:
            continue
        key = (PROVIDER_TO_AGENT[provider], model.strip())
        prev = latest.get(key)
        if not prev or day.isoformat() > prev:
            latest[key] = day.isoformat()
    return latest


def _gpt_series_ver(slug: str) -> tuple[str, tuple[int, ...]] | None:
    m = re.fullmatch(r"gpt-(\d+(?:\.\d+)*)-([a-z0-9]+)", slug.strip().lower())
    if not m:
        return None
    return m.group(2), tuple(int(p) for p in m.group(1).split("."))


def _claude_family_ver(model_id: str) -> tuple[str, tuple[int, ...]] | None:
    m = re.fullmatch(r"claude-(opus|sonnet|haiku)-(\d+)-(\d+)", model_id.strip().lower())
    if not m:
        return None
    return m.group(1), (int(m.group(2)), int(m.group(3)))


def _discover_codex_leads(doc: dict[str, object], cache_file: Path) -> list[str]:
    """从 Codex models_cache.json 发现 visibility=list 且同系列版本高于当前池的新型号线索。"""
    if not cache_file.exists():
        return []
    try:
        cache = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    models = cache.get("models") if isinstance(cache, dict) else None
    if not isinstance(models, list):
        return []
    known_ids: set[str] = set()
    max_by_series: dict[str, tuple[int, ...]] = {}
    tiers = doc.get("tiers") if isinstance(doc.get("tiers"), dict) else {}
    for tier_data in tiers.values():
        if not isinstance(tier_data, dict):
            continue
        entry = tier_data.get("gpt")
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            mid = entry["id"]
            known_ids.add(mid)
            parsed = _gpt_series_ver(mid)
            if parsed:
                series, ver = parsed
                if series not in max_by_series or ver > max_by_series[series]:
                    max_by_series[series] = ver
    for cand in doc.get("candidates") or []:
        if isinstance(cand, dict) and _candidate_agent(cand) == "gpt" and isinstance(cand.get("id"), str):
            known_ids.add(cand["id"])
    leads: list[str] = []
    for item in models:
        if not isinstance(item, dict) or item.get("visibility") != "list":
            continue
        slug = item.get("slug")
        if not isinstance(slug, str) or slug in known_ids:
            continue
        parsed = _gpt_series_ver(slug)
        if not parsed:
            continue
        series, ver = parsed
        if series in max_by_series and ver > max_by_series[series] and slug not in leads:
            leads.append(slug)
    return leads


def _claude_sibling_hints(doc: dict[str, object]) -> list[str]:
    """同门对齐仅生成待核实提示，不进自动探测队列。"""
    tiers = doc.get("tiers") if isinstance(doc.get("tiers"), dict) else {}
    versions: dict[str, tuple[int, ...]] = {}
    for tier_data in tiers.values():
        if not isinstance(tier_data, dict):
            continue
        entry = tier_data.get("claude")
        if not isinstance(entry, dict) or entry.get("status") == "placeholder":
            continue
        mid = entry.get("id")
        if not isinstance(mid, str):
            continue
        parsed = _claude_family_ver(mid)
        if parsed:
            fam, ver = parsed
            if fam not in versions or ver > versions[fam]:
                versions[fam] = ver
    if not versions:
        return []
    highest = max(versions.values())
    hints: list[str] = []
    for fam, ver in versions.items():
        if ver < highest:
            suggested = f"claude-{fam}-{highest[0]}-{highest[1]}"
            hints.append(f"{suggested}（同门已到 {highest[0]}.{highest[1]}，当前 {fam} 仍在 {ver[0]}.{ver[1]}；请确认官方发布后手动 verify）")
    return hints


def _apply_probe_outcome(
    doc: dict[str, object],
    agent: str,
    model_id: str,
    ok: bool,
    kind: str,
    canonical: str | None,
    today: str,
    add_as_candidate: bool = False,
) -> None:
    """按最新证据更新 models.json 中所有匹配的 tiers 与 candidates 条目，不改动默认绑定。"""
    provider = AGENT_TO_PROVIDER[agent]
    tiers = doc.setdefault("tiers", {})
    assert isinstance(tiers, dict)
    matched_tier = False
    for tier_data in tiers.values():
        if not isinstance(tier_data, dict):
            continue
        entry = tier_data.get(agent)
        if isinstance(entry, dict) and entry.get("id") == model_id:
            matched_tier = True
            if ok:
                entry["last_success"] = _max_date_str(entry.get("last_success"), today)
                if canonical == model_id:
                    entry["status"] = "verified"
                    entry["last_verified"] = _max_date_str(entry.get("last_verified"), today)
                else:
                    if entry.get("status") != "verified":
                        entry["status"] = "callable"
            elif kind == "model_not_found":
                entry["status"] = "unavailable"

    cands = doc.setdefault("candidates", [])
    assert isinstance(cands, list)
    existing = next(
        (c for c in cands if isinstance(c, dict) and _candidate_agent(c) == agent and c.get("id") == model_id),
        None,
    )
    if existing is not None:
        existing["agent"] = agent
        existing["provider"] = provider
        if ok:
            existing["last_success"] = _max_date_str(existing.get("last_success"), today)
            if canonical == model_id:
                existing["status"] = "verified"
                existing["last_verified"] = _max_date_str(existing.get("last_verified"), today)
            elif existing.get("status") != "verified":
                existing["status"] = "callable"
        elif kind == "model_not_found":
            existing["status"] = "unavailable"
    elif ok and (add_as_candidate or not matched_tier):
        new_cand: dict[str, object] = {
            "agent": agent,
            "provider": provider,
            "id": model_id,
            "status": "verified" if canonical == model_id else "callable",
            "last_success": today,
            "last_verified": today if canonical == model_id else None,
        }
        cands.append(new_cand)


def cmd_status(_args: argparse.Namespace) -> None:
    doc = load_models_doc()
    state = state_store.load_state()
    print("=== 当前模型池（零额度离线读取）===")
    print("配置文件：", models_path())
    print("角色绑定：", json.dumps(doc.get("roles", {}), ensure_ascii=False))
    cands = doc.get("candidates") or []
    print(f"候选池（{len(cands)}）：", json.dumps(cands, ensure_ascii=False) if cands else "空")
    print("\n=== 本机 CLI 记录 ===")
    for name, info in (doc.get("cli_tools") or {}).items():
        if isinstance(info, dict):
            print(f"- {name:8} version={info.get('version')} auth={info.get('auth_status', 'unknown')} checked={info.get('last_checked')}")
    now = time.time()
    cd = state_store.cooldown_seconds()
    active_cd = {
        k: v for k, v in state["failed"].items()
        if isinstance(v, dict) and 0 <= now - float(v.get("at", 0)) < cd
    }
    print(f"\n=== 活跃冷却（{len(active_cd)}）===")
    for k, v in active_cd.items():
        remain = int(cd - (now - float(v.get("at", 0))))
        print(f"- {k}: {v.get('kind')}（剩 {remain}s）")
    print(f"已记录审查轮次键数：{len(state['rounds'])}")


def npm_latest_version(package: str) -> str | None:
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm:
        return None
    try:
        res = subprocess.run(
            [npm, "view", package, "version"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, timeout=15,
        )
        return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _refresh_local_cli_versions(doc: dict[str, object], online: bool = False) -> list[str]:
    cli_tools = doc.setdefault("cli_tools", {})
    assert isinstance(cli_tools, dict)
    today = datetime.now().date().isoformat()
    lines: list[str] = []
    for provider in disp.PROVIDERS:
        exe = disp.locate_cli(provider)
        if not exe:
            lines.append(f"- {provider:8} 未安装（包名：{disp.CLI_PACKAGES[provider]}）")
            continue
        ver = disp.cli_version(exe)
        pkg = disp.CLI_PACKAGES[provider]
        latest = npm_latest_version(pkg) if online else None
        status = ""
        if latest:
            status = " ✅ 最新" if latest in ver else f" ⚠️ 有新版 {latest}（可手动执行 npm i -g {pkg}@latest）"
        lines.append(f"- {provider:8} 本地={ver}{status}")
        entry = cli_tools.setdefault(provider, {"cmd": provider, "package": pkg})
        if isinstance(entry, dict):
            entry["version"] = ver
            entry["last_checked"] = today
            if latest:
                entry["latest_seen"] = latest
    return lines


def cmd_check_cli(args: argparse.Namespace) -> None:
    lines: list[str] = []
    # 联网查 npm 版本放锁外，仅写回时加锁
    pre_latest: dict[str, str | None] = {}
    pre_ver: dict[str, str | None] = {}
    for provider in disp.PROVIDERS:
        exe = disp.locate_cli(provider)
        if exe:
            pre_ver[provider] = disp.cli_version(exe)
            pre_latest[provider] = npm_latest_version(disp.CLI_PACKAGES[provider]) if args.online else None
        else:
            pre_ver[provider] = None
            pre_latest[provider] = None

    today = datetime.now().date().isoformat()

    def _mutate(doc: dict[str, object]) -> None:
        cli_tools = doc.setdefault("cli_tools", {})
        assert isinstance(cli_tools, dict)
        for provider in disp.PROVIDERS:
            ver = pre_ver[provider]
            pkg = disp.CLI_PACKAGES[provider]
            if not ver:
                lines.append(f"- {provider:8} 未安装（包名：{pkg}）")
                continue
            latest = pre_latest[provider]
            status = ""
            if latest:
                status = " ✅ 最新" if latest in ver else f" ⚠️ 有新版 {latest}（可手动执行 npm i -g {pkg}@latest）"
            lines.append(f"- {provider:8} 本地={ver}{status}")
            entry = cli_tools.setdefault(provider, {"cmd": provider, "package": pkg})
            if isinstance(entry, dict):
                entry["version"] = ver
                entry["last_checked"] = today
                if latest:
                    entry["latest_seen"] = latest

    update_models_doc(_mutate)
    print("=== 本机 CLI 版本自检 ===")
    for line in lines:
        print(line)


# Claude 和 Gemini 没有可查的本机型号列表，新建时用这里的；Codex 的型号从本机读取。
FIRST_MODELS = {
    "claude": {"opus": "claude-opus-5-6", "sonnet": "claude-sonnet-5-6"},
    "gemini": {"neon": "gemini-4-neon", "hydrogen": "gemini-4-hydrogen"},
}


def _first_gpt_models(exe: str) -> dict[str, str]:
    """本机 Codex 列出的各系列最新型号；读不到时用默认型号。"""
    try:
        res = subprocess.run([exe, "debug", "models"], capture_output=True, encoding="utf-8",
                             errors="replace", stdin=subprocess.DEVNULL, timeout=60)
        listed = [m["slug"] for m in json.loads(res.stdout)["models"] if m.get("visibility") == "list"]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        listed = []
    found: dict[str, str] = {}
    for role, default in disp.codex_role.DEFAULT_MODELS.items():
        same = [(parsed[1], slug) for slug in listed if (parsed := _gpt_series_ver(slug)) and parsed[0] == role]
        found[role] = max(same)[1] if same else default
    return found


def _seed_models(installed: dict[str, str]) -> None:
    """没有模型清单时新建；之后新装了一家也补进来。清单里已有的公司不动。都标为未测，不调用模型。"""
    exists = models_path().exists()
    tiers = load_models_doc().get("tiers") if exists else {}
    tiers = tiers if isinstance(tiers, dict) else {}
    listed = {agent for tier in tiers.values() if isinstance(tier, dict) for agent in tier}
    missing = {p: exe for p, exe in installed.items() if PROVIDER_TO_AGENT[p] not in listed}
    if not missing:
        if not exists:
            raise ProbeError("没有找到 claude、codex 或 agy 命令行，请先安装并登录其中一个")
        return
    found = {p: _first_gpt_models(exe) if p == "codex" else FIRST_MODELS[p] for p, exe in missing.items()}
    with state_store.state_lock():
        doc = load_models_doc() if models_path().exists() else {"roles": {}, "tiers": {}, "candidates": [], "cli_tools": {}}
        for provider, picked in found.items():
            for role, model in picked.items():
                tier, agent = ROLE_TO_TIER[role]
                doc.setdefault("roles", {}).setdefault(role, model)
                doc.setdefault("tiers", {}).setdefault(tier, {}).setdefault(agent, {"id": model, "status": "unknown"})
        save_models_doc(doc)
    print(f"{'已补充' if exists else '已新建'}模型清单（{'、'.join(missing)}）：{models_path()}\n")


def cmd_sync(args: argparse.Namespace) -> None:
    today = datetime.now().date()
    today_str = today.isoformat()
    cutoff = today - timedelta(days=args.days)
    usage_successes = _scan_usage_successes()
    cache_file = codex_cache_path(args.codex_cache)

    # 先离线采集本机 CLI 版本（放锁外）
    installed = {p: exe for p in disp.PROVIDERS if (exe := disp.locate_cli(p))}
    local_cli_vers = {provider: disp.cli_version(exe) for provider, exe in installed.items()}
    _seed_models(installed)

    # 第一步：锁内合并免费证据（日志成功日期 + CLI 版本），并读取全档状态
    def _reconcile(doc: dict[str, object]) -> dict[str, object]:
        tiers = doc.setdefault("tiers", {})
        assert isinstance(tiers, dict)
        for tier_data in tiers.values():
            if not isinstance(tier_data, dict):
                continue
            for agent, entry in tier_data.items():
                if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                    continue
                log_day = usage_successes.get((agent, entry["id"]))
                if log_day:
                    entry["last_success"] = _max_date_str(entry.get("last_success"), log_day)
                    if entry.get("status") == "unavailable":
                        entry["status"] = "callable"
        for cand in doc.get("candidates") or []:
            if not isinstance(cand, dict) or not isinstance(cand.get("id"), str):
                continue
            agent = _candidate_agent(cand)
            if not agent:
                continue
            cand["agent"] = agent
            cand["provider"] = AGENT_TO_PROVIDER[agent]
            log_day = usage_successes.get((agent, cand["id"]))
            if log_day:
                cand["last_success"] = _max_date_str(cand.get("last_success"), log_day)
                if cand.get("status") == "unavailable":
                    cand["status"] = "callable"
        cli_tools = doc.setdefault("cli_tools", {})
        assert isinstance(cli_tools, dict)
        for provider, ver in local_cli_vers.items():
            entry = cli_tools.setdefault(provider, {"cmd": provider, "package": disp.CLI_PACKAGES[provider]})
            if isinstance(entry, dict):
                entry["version"] = ver
                entry["last_checked"] = today_str
        return json.loads(json.dumps(doc))

    snapshot = update_models_doc(_reconcile)
    assert isinstance(snapshot, dict)

    tiers = snapshot.get("tiers") if isinstance(snapshot.get("tiers"), dict) else {}
    probe_queue: list[tuple[str, str, str, bool]] = []  # (agent, model_id, reason, is_lead)
    print(f"=== 模型池全档对账（免费本地核查，保鲜期 {args.days} 天）===")
    for tier in TIER_ORDER:
        tier_data = tiers.get(tier)
        if not isinstance(tier_data, dict):
            continue
        for agent in AGENT_ORDER:
            entry = tier_data.get(agent)
            if not isinstance(entry, dict):
                continue
            mid = str(entry.get("id") or "")
            status = str(entry.get("status") or "unknown")
            lv = entry.get("last_verified")
            ls = entry.get("last_success")
            fresh_date = _parse_iso_date(_max_date_str(lv, ls))
            if status == "placeholder":
                note = "跳过（占位未启用）"
            elif agent == "gemini" and status == "host_only":
                note = "跳过（宿主内置）"
            elif status == "unavailable":
                note = "已下线（跳过；有新证据可重测）"
            elif status == "host_only" and agent in ("claude", "gpt"):
                note = "待补测（本机有 CLI，不应标 host_only）"
                probe_queue.append((agent, mid, "未验证(host_only)", False))
            elif fresh_date is None or fresh_date < cutoff:
                note = f"待补测（超 {args.days} 天无核实/成功记录）"
                probe_queue.append((agent, mid, "过期未测", False))
            else:
                label = "型号已核实" if _parse_iso_date(lv) and _parse_iso_date(lv) >= cutoff else "调用成功（实际型号未核实）"
                note = f"保鲜 ✅ {label}"
            print(f"- {tier:5} / {agent:6} | {mid:<18} | status={status:<11} | verified={lv or '-':<10} | success={ls or '-':<10} | {note}")

    codex_leads = _discover_codex_leads(snapshot, cache_file)
    for slug in codex_leads:
        probe_queue.append(("gpt", slug, "Codex缓存新线索", True))
    sibling_hints = _claude_sibling_hints(snapshot)

    if codex_leads:
        print("\n=== Codex 本地缓存新线索（可随 --probe 验证并入候选，不自动改默认）===")
        for slug in codex_leads:
            print(f"- gpt / {slug}")
    if sibling_hints:
        print("\n=== Claude 同门对齐提示（仅提示，不自动探测）===")
        for h in sibling_hints:
            print(f"- {h}")

    if not args.probe:
        if probe_queue:
            print(f"\n待补测项共 {len(probe_queue)} 个（未发任何模型调用）。如需串行补测请显式运行：")
            print("  py -3.12 probe.py sync --probe")
        else:
            print("\n全档均在保鲜期内，无需补测（0 次模型调用）。")
        return

    if not probe_queue:
        print("\n--probe：无可补测项，0 次模型调用。")
        return

    # 第二步：显式 --probe 串行补测，限最多 max_probes 个，锁外调用、锁内重读合并
    limit = max(1, int(args.max_probes))
    batch = probe_queue[:limit]
    print(f"\n=== 开始串行补测（本次上限 {limit} 个，队列 {len(probe_queue)} 个）===")
    probed = 0
    for agent, mid, reason, is_lead in batch:
        provider = AGENT_TO_PROVIDER[agent]
        probed += 1
        ok, kind, detail, canonical = _run_minimal_probe(provider, mid, args.timeout)

        def _commit(doc: dict[str, object]) -> None:
            _apply_probe_outcome(doc, agent, mid, ok, kind, canonical, today_str, add_as_candidate=is_lead)

        update_models_doc(_commit)
        if ok:
            ver_tag = f"型号已核实({canonical})" if canonical == mid else "调用成功（实际型号未核实）"
            print(f"  [{probed}/{len(batch)}] ✅ {agent}/{mid}（{reason}）→ {ver_tag}")
        else:
            print(f"  [{probed}/{len(batch)}] ❌ {agent}/{mid}（{reason}）→ {kind}: {detail}")
            if kind in STOP_PROBE_KINDS:
                print(f"  ⚠️ 触发风控/认证熔断（{kind}），立刻停止剩余补测。")
                break
    if len(probe_queue) > limit:
        print(f"提示：还有 {len(probe_queue) - limit} 项留在队列中，下次再测。")


def cmd_verify(args: argparse.Namespace) -> None:
    ok, kind, detail, canonical = _run_minimal_probe(args.provider, args.model, args.timeout)
    agent = PROVIDER_TO_AGENT[args.provider]
    today_str = datetime.now().date().isoformat()
    if not ok:
        if kind == "model_not_found":
            update_models_doc(lambda doc: _apply_probe_outcome(doc, agent, args.model, False, kind, canonical, today_str))
        hint = ""
        if kind == "model_not_found":
            exe = disp.locate_cli(args.provider)
            ver = disp.cli_version(exe) if exe else "unknown"
            hint = f"（本地 {args.provider} CLI：{ver}，建议先跑 check-cli --online 检查升级）"
        raise ProbeError(f"探测失败 [{args.provider}/{args.model}] 类型={kind}{hint}：{detail}")
    ver_tag = f"型号已核实({canonical})" if canonical == args.model else "调用成功（实际型号未核实）"
    print(f"探测通过 ✅ [{args.provider}/{args.model}] {ver_tag}")
    if args.add_candidate:
        update_models_doc(
            lambda doc: _apply_probe_outcome(doc, agent, args.model, True, kind, canonical, today_str, add_as_candidate=True)
        )
        print(f"已写入候选池（未修改默认模型）：{agent}/{args.model}")


def _sync_tier_for_role(doc: dict[str, object], role: str, new_model: str, old_model: str | None) -> None:
    mapping = ROLE_TO_TIER.get(role)
    if not mapping:
        return
    tier, agent = mapping
    tiers = doc.setdefault("tiers", {})
    assert isinstance(tiers, dict)
    tier_data = tiers.setdefault(tier, {})
    assert isinstance(tier_data, dict)
    entry = tier_data.setdefault(agent, {})
    assert isinstance(entry, dict)
    # 若候选池有验证/成功记录，顺手继承状态与日期
    cand = next(
        (c for c in (doc.get("candidates") or []) if isinstance(c, dict) and _candidate_agent(c) == agent and c.get("id") == new_model),
        None,
    )
    entry["id"] = new_model
    if old_model and old_model != new_model:
        entry["fallback"] = old_model
    if cand is not None:
        if cand.get("status") in ("verified", "callable"):
            entry["status"] = cand["status"]
        if cand.get("last_verified"):
            entry["last_verified"] = cand["last_verified"]
        if cand.get("last_success"):
            entry["last_success"] = cand["last_success"]


def cmd_promote(args: argparse.Namespace) -> None:
    msg_box: list[str] = []

    def _mutate(doc: dict[str, object]) -> None:
        roles = doc.setdefault("roles", {})
        history = doc.setdefault("role_history", {})
        assert isinstance(roles, dict) and isinstance(history, dict)
        cands = doc.get("candidates") or []
        if args.role in ROLE_TO_TIER:  # --force 也不能把一家的型号换给另一家
            agent = ROLE_TO_TIER[args.role][1]
            makers = {_candidate_agent(c) for c in cands if isinstance(c, dict) and c.get("id") == args.model} - {None}
            makers = makers or {name for name in AGENT_ORDER if args.model.lower().startswith(name)}
            if makers and agent not in makers:
                raise ProbeError(f"{args.model} 是 {'、'.join(sorted(makers))} 的型号，不能用作 {args.role}（{agent}）")
        allowed = any(
            isinstance(c, dict) and c.get("id") == args.model and c.get("status") in ("verified", "callable")
            for c in cands
        )
        if not allowed and not args.force:
            raise ProbeError(f"{args.model} 不在已验证/可用候选池中；请先运行 probe.py verify --add-candidate 或加 --force")
        old = roles.get(args.role)
        if old == args.model:
            _sync_tier_for_role(doc, args.role, args.model, None)
            msg_box.append(f"角色 {args.role} 当前已是 {args.model}（已同步 tiers）。")
            return
        if isinstance(old, str) and old:
            history.setdefault(args.role, []).append({"model": old, "replaced_at": datetime.now().isoformat(timespec="seconds")})
        roles[args.role] = args.model
        _sync_tier_for_role(doc, args.role, args.model, old if isinstance(old, str) else None)
        msg_box.append(f"已晋升：{args.role}：{old} → {args.model}（已同步 roles 与 tiers，旧模型保留在 role_history 可回滚）")

    update_models_doc(_mutate)
    print(msg_box[0])


def cmd_rollback(args: argparse.Namespace) -> None:
    msg_box: list[str] = []

    def _mutate(doc: dict[str, object]) -> None:
        roles = doc.setdefault("roles", {})
        history = doc.setdefault("role_history", {})
        assert isinstance(roles, dict) and isinstance(history, dict)
        stack = history.get(args.role) or []
        if not stack:
            raise ProbeError(f"角色 {args.role} 没有可回滚的历史记录")
        prev = stack.pop()
        old = roles.get(args.role)
        roles[args.role] = prev["model"]
        _sync_tier_for_role(doc, args.role, prev["model"], old if isinstance(old, str) else None)
        msg_box.append(f"已回滚：{args.role}：{old} → {prev['model']}（已同步 roles 与 tiers）")

    update_models_doc(_mutate)
    print(msg_box[0])


def cmd_stats(args: argparse.Namespace) -> None:
    path = usage_log_path()
    if not path.exists():
        raise ProbeError(f"暂无调用日志：{path}")
    cutoff = datetime.now() - timedelta(days=args.days) if args.days else None
    rows: list[dict[str, object]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        if cutoff and isinstance(rec.get("time"), str):
            try:
                if datetime.fromisoformat(rec["time"]) < cutoff:
                    continue
            except ValueError:
                pass
        rows.append(rec)

    if not rows:
        print("指定时间范围内没有调用记录。")
        return

    grouped: dict[tuple[str, str], list[dict[str, object]]] = defaultdict(list)
    err_counts: Counter[str] = Counter()
    for r in rows:
        grouped[(str(r.get("model", "unknown")), str(r.get("role", "unknown")))].append(r)
        if not r.get("ok"):
            err_counts[str(r.get("error_kind") or "unclassified")] += 1

    window = f"近 {args.days} 天" if args.days else "全部历史"
    print(f"=== 多模型表现统计（{window}，共 {len(rows)} 次调用，仅作人工参考，不自动改排名）===")
    print(f"{'模型':<18} {'角色':<13} {'次数':>4} {'成功率':>7} {'均耗时':>7} {'PASS/FAIL':>10} {'备注'}")
    print("-" * 76)
    for (model, role), items in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        n = len(items)
        ok_n = sum(1 for x in items if x.get("ok"))
        secs = [x["seconds"] for x in items if isinstance(x.get("seconds"), (int, float))]
        avg_s = f"{round(sum(secs) / len(secs))}s" if secs else "-"
        p_n = sum(1 for x in items if x.get("verdict") == "PASS")
        f_n = sum(1 for x in items if x.get("verdict") == "FAIL")
        vf = f"{p_n}/{f_n}" if (p_n or f_n) else "-"
        note = "样本偏少" if n < MIN_SAMPLE_FOR_COMPARE else ""
        print(f"{model:<18} {role:<13} {n:>4} {ok_n / n * 100:>6.1f}% {avg_s:>7} {vf:>10} {note}")

    if err_counts:
        print("\n失败分类（基础设施失败不计入模型能力）：", dict(err_counts))


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="零额度查看当前模型池、CLI 版本与冷却状态")
    p_sync = sub.add_parser("sync", help="零额度全档本地对账；加 --probe 显式串行补测待测项")
    p_sync.add_argument("--probe", action="store_true", help="显式对有依据的待测项与 Codex 新线索执行串行补测")
    p_sync.add_argument("--days", type=int, default=DEFAULT_STALE_DAYS, help="保鲜天数（默认 7）")
    p_sync.add_argument("--max-probes", type=int, default=DEFAULT_MAX_PROBES, help="单次最多补测数（默认 3）")
    p_sync.add_argument("--timeout", type=int, default=90)
    p_sync.add_argument("--codex-cache", help="覆盖 Codex models_cache.json 路径（测试用）")
    p_cli = sub.add_parser("check-cli", help="检测本机 CLI 版本（加 --online 对比 npm 最新版）")
    p_cli.add_argument("--online", action="store_true")
    p_ver = sub.add_parser("verify", help="最小只读探针验证单个模型是否实际可调用")
    p_ver.add_argument("--provider", required=True, choices=disp.PROVIDERS)
    p_ver.add_argument("--model", required=True)
    p_ver.add_argument("--add-candidate", action="store_true")
    p_ver.add_argument("--timeout", type=int, default=90)
    p_pro = sub.add_parser("promote", help="将已验证候选模型晋升为角色默认（同步 roles 与 tiers）")
    p_pro.add_argument("--role", required=True)
    p_pro.add_argument("--model", required=True)
    p_pro.add_argument("--force", action="store_true")
    p_rb = sub.add_parser("rollback", help="将角色默认回滚到上一个模型（同步 roles 与 tiers）")
    p_rb.add_argument("--role", required=True)
    p_st = sub.add_parser("stats", help="按模型和角色汇总调用统计报表")
    p_st.add_argument("--days", type=int, help="只统计最近 N 天")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parse_args(argv)
    handlers = {
        "status": cmd_status,
        "sync": cmd_sync,
        "check-cli": cmd_check_cli,
        "verify": cmd_verify,
        "promote": cmd_promote,
        "rollback": cmd_rollback,
        "stats": cmd_stats,
    }
    try:
        handlers[args.cmd](args)
    except (ProbeError, state_store.StateError, disp.codex_role.DispatchError) as error:
        print(f"错误：{error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
