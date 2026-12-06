#!/usr/bin/env -S uv run --script --python 3.13
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""通过 Rex 调度 rex-cowork 预设 Agent（支持交互式、一次性后台运行与 init.lua 统一入口）。"""

from __future__ import annotations

import argparse
import json
import os
import re
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
import tomllib
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

SKILL_DIR = Path(__file__).resolve().parent.parent
PRESETS_PATH = SKILL_DIR / "presets.toml"
LAUNCH_SCRIPT = Path(__file__).resolve()
TMP_ROOT = Path("/tmp/rex-cowork")

EXTRA_BIN_DIRS = (
    Path.home() / ".local" / "bin",
    Path.home() / ".gemini" / "antigravity-cli" / "bin",
    Path("/opt/homebrew/bin"),
    Path("/usr/local/bin"),
)

REX_FALLBACK_PATHS = (
    Path.home()
    / "Library/Application Support/com.superlogical.rex/RexServer/Versions/Current/Rex Server.app/Contents/MacOS/rex",
    Path("/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex"),
)

STRIP_ENV_PREFIXES = (
    "ANTIGRAVITY_",
    "AGY_",
    "CLAUDE_CODE_",
    "CODEX_SANDBOX",
    "CODEX_MANAGED_BY",
)

STRIP_ENV_EXACT = (
    "CLAUDECODE",
    "CODEX_THREAD_ID",
    "CODEX_CI",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)

VALID_PERMISSIONS: dict[str, set[str]] = {
    "claude": {"readonly", "supervise", "auto"},
    "codex": {"readonly", "auto"},
    "agy": {"readonly", "accept-edits", "auto"},
}

WRITABLE_PERMISSIONS = {"auto", "accept-edits"}

# 严格收紧的只读工具白名单（与 3top-cocheck 保持对齐，不放行可写或可执行任意命令的规则）
CLAUDE_READONLY_TOOLS_LIST = [
    "Read",
    "Glob",
    "Grep",
    "WebSearch",
    "WebFetch",
    "Bash(ls *)",
    "Bash(ls)",
    "Bash(cat *)",
    "Bash(head *)",
    "Bash(tail *)",
    "Bash(wc *)",
    "Bash(stat *)",
    "Bash(file *)",
    "Bash(tree *)",
    "Bash(pwd)",
    "Bash(which *)",
    "Bash(uname *)",
    "Bash(git status*)",
    "Bash(git diff*)",
    "Bash(git log*)",
    "Bash(git show*)",
    "Bash(git branch --list*)",
    "Bash(git branch -a*)",
    "Bash(git rev-parse*)",
    "Bash(git ls-files*)",
    "Bash(git ls-tree*)",
    "Bash(git grep*)",
    "Bash(git tag -l*)",
]
CLAUDE_READONLY_ALLOWED_TOOLS = ",".join(CLAUDE_READONLY_TOOLS_LIST)

CLAUDE_SUPERVISE_ALLOWED_TOOLS = ",".join(
    CLAUDE_READONLY_TOOLS_LIST
    + [
        f"Bash(uv run --script --python 3.13 {LAUNCH_SCRIPT} *)",
        "Bash(uv run --script --python 3.13 ~/.agents/skills/rex-cowork/scripts/launch.py *)",
        "Bash(rex wait *)",
        "Bash(rex block close *)",
        "Bash(rex block ls*)",
        "Bash(rex window ls*)",
        "Bash(rex capture *)",
    ]
)
CLAUDE_DISALLOWED_WRITE_TOOLS = "Edit,Write,NotebookEdit"


class CoworkError(Exception):
    """用户配置或调用错误。"""


def load_config() -> dict[str, Any]:
    if not PRESETS_PATH.is_file():
        raise CoworkError(f"找不到预设配置文件：{PRESETS_PATH}")
    with PRESETS_PATH.open("rb") as fh:
        return tomllib.load(fh)


def extended_path() -> str:
    parts = [str(p) for p in EXTRA_BIN_DIRS]
    current = os.environ.get("PATH", "")
    if current:
        parts.append(current)
    return ":".join(parts)


def resolve_binary(name: str) -> str | None:
    return shutil.which(name, path=extended_path())


def resolve_rex_binary() -> str:
    found = resolve_binary("rex")
    if found:
        return found
    for candidate in REX_FALLBACK_PATHS:
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        except OSError:
            continue
    raise CoworkError("未找到 rex CLI，请确认 Rex 已安装并在 PATH 中。")


def parse_non_negative_int(raw: str | None, var_name: str, default: int = 0) -> int:
    if raw is None or raw.strip() == "":
        return default
    try:
        val = int(raw.strip())
    except ValueError as exc:
        raise CoworkError(f"环境变量 {var_name}={raw!r} 不是合法整数。") from exc
    if val < 0:
        raise CoworkError(f"环境变量 {var_name}={val} 不能为负数。")
    return val


def validate_preset_config(preset_id: str, preset_cfg: dict[str, Any]) -> None:
    cli = str(preset_cfg.get("cli", "")).strip()
    perm = str(preset_cfg.get("permission", "")).strip()
    if cli not in VALID_PERMISSIONS:
        raise CoworkError(f"预设 {preset_id} 的 cli={cli!r} 不受支持。")
    if perm not in VALID_PERMISSIONS[cli]:
        allowed = ", ".join(sorted(VALID_PERMISSIONS[cli]))
        raise CoworkError(
            f"预设 {preset_id} 的 permission={perm!r} 对 {cli} 无效（允许：{allowed}）。"
        )
    rel = str(preset_cfg.get("prompt_file", "") or "").strip()
    if rel:
        p = (SKILL_DIR / rel).resolve()
        if not p.is_file():
            raise CoworkError(f"预设 {preset_id} 的角色提示词文件不存在：{p}")
    if cli == "codex":
        profile = str(preset_cfg.get("codex_profile", "") or "").strip()
        if profile:
            codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
            prof_path = codex_home / f"{profile}.config.toml"
            if not prof_path.is_file():
                raise CoworkError(f"预设 {preset_id} 引用的 Codex profile 不存在：{prof_path}")
            with prof_path.open("rb") as fh:
                prof_data = tomllib.load(fh)
            for p_key, c_key in (
                ("model", "model"),
                ("effort", "model_reasoning_effort"),
                ("service_tier", "service_tier"),
            ):
                expected = str(preset_cfg.get(p_key, "") or "").strip()
                actual = str(prof_data.get(c_key, "") or "").strip()
                if expected and actual != expected:
                    raise CoworkError(
                        f"预设 {preset_id} 与 {prof_path} 配置漂移："
                        f"presets.toml {p_key}={expected!r}，但 profile {c_key}={actual!r}，请同步后再启动。"
                    )


def resolve_preset(cfg: dict[str, Any], name: str) -> tuple[str, dict[str, Any]]:
    presets = cfg.get("presets", {})
    key_map = {k.lower(): k for k in presets}
    canonical = key_map.get(name.strip().lower())
    if not canonical:
        valid = ", ".join(presets.keys())
        raise CoworkError(f"未知预设 '{name}'，可选：{valid}")
    preset_cfg = presets[canonical]
    validate_preset_config(canonical, preset_cfg)
    return canonical, preset_cfg


def read_role_prompt(preset_cfg: dict[str, Any]) -> str:
    rel = str(preset_cfg.get("prompt_file", "") or "").strip()
    if not rel:
        return ""
    return (SKILL_DIR / rel).resolve().read_text(encoding="utf-8").strip()


def read_task_prompt(args: argparse.Namespace) -> str:
    if getattr(args, "prompt_file", None):
        if args.prompt_file == "-":
            return sys.stdin.read().strip()
        p = Path(args.prompt_file)
        if not p.is_file():
            raise CoworkError(f"任务提示词文件不存在：{p}")
        return p.read_text(encoding="utf-8").strip()
    if getattr(args, "prompt", None):
        return str(args.prompt).strip()
    return ""


def write_private_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def ensure_private_run_dir(run_id: str) -> Path:
    if TMP_ROOT.exists():
        st = os.lstat(TMP_ROOT)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise CoworkError(f"临时根目录异常（非普通目录）：{TMP_ROOT}")
        if st.st_uid != os.getuid():
            raise CoworkError(f"临时根目录属主不匹配：{TMP_ROOT}")
        os.chmod(TMP_ROOT, 0o700)
    else:
        os.mkdir(TMP_ROOT, 0o700)
    run_dir = TMP_ROOT / run_id
    os.mkdir(run_dir, 0o700)
    return run_dir


def summarize_task_title(preset_id: str, task_prompt: str, explicit_summary: str | None) -> str:
    raw = (explicit_summary or "").strip()
    if not raw and task_prompt:
        first_line = next((ln.strip() for ln in task_prompt.splitlines() if ln.strip()), "")
        first_line = re.sub(r"^[#>*\-\d.\s]+", "", first_line)
        first_line = re.sub(r"^(请|帮我|帮忙|对|针对)\s*", "", first_line)
        first_line = re.split(r"[。！？!?；;\n]", first_line, maxsplit=1)[0].strip()
        raw = first_line
    if not raw:
        raw = preset_id
    raw = re.sub(r"\s+", " ", raw)
    if len(raw) > 18:
        raw = raw[:18].rstrip()
    return f"BG-{raw}"


def build_clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in STRIP_ENV_EXACT:
        env.pop(key, None)
    for key in list(env):
        if any(key.startswith(prefix) for prefix in STRIP_ENV_PREFIXES):
            env.pop(key, None)
    env["PATH"] = extended_path()
    if extra:
        env.update(extra)
    return env


def build_interactive_command(
    preset_id: str,
    preset_cfg: dict[str, Any],
    task_prompt: str,
    brief_file: Path | None,
    result_file: Path | None,
) -> list[str]:
    cli = str(preset_cfg["cli"])
    model = str(preset_cfg.get("model", "")).strip()
    effort = str(preset_cfg.get("effort", "")).strip()
    permission = str(preset_cfg.get("permission", "")).strip()
    role_prompt_rel = str(preset_cfg.get("prompt_file", "") or "").strip()
    role_prompt_path = (SKILL_DIR / role_prompt_rel).resolve() if role_prompt_rel else None

    effective_task = task_prompt
    if effective_task and len(effective_task) > 1500 and brief_file is not None:
        effective_task = f"请先完整读取 `{brief_file}` 并严格按其中的任务要求执行。"
    if effective_task and result_file is not None and permission in WRITABLE_PERMISSIONS:
        effective_task = (
            f"{effective_task}\n\n完成后请将结构化最终结论写入 `{result_file}`。"
        )

    binary = resolve_binary(cli) or cli

    if cli == "claude":
        cmd = [binary, "--model", model]
        if effort:
            cmd.extend(["--effort", effort])
        if permission == "readonly":
            cmd.extend(["--permission-mode", "plan"])
        elif permission == "supervise":
            cmd.extend(
                [
                    "--permission-mode",
                    "default",
                    "--allowedTools",
                    CLAUDE_SUPERVISE_ALLOWED_TOOLS,
                    "--disallowedTools",
                    CLAUDE_DISALLOWED_WRITE_TOOLS,
                ]
            )
        elif permission == "auto":
            cmd.extend(["--permission-mode", "auto"])
        if role_prompt_path is not None:
            cmd.extend(["--append-system-prompt-file", str(role_prompt_path)])
        if effective_task:
            cmd.extend(["--", effective_task])
        return cmd

    if cli == "codex":
        profile = str(preset_cfg.get("codex_profile", "")).strip()
        cmd = [binary]
        if profile:
            cmd.extend(["-p", profile])
        else:
            cmd.extend(["-m", model])
            if effort:
                cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
            tier = str(preset_cfg.get("service_tier", "")).strip()
            if tier:
                cmd.extend(["-c", f'service_tier="{tier}"'])
            if permission == "readonly":
                cmd.extend(["-s", "read-only", "-c", 'approval_policy="never"'])
            elif permission == "auto":
                cmd.extend(
                    [
                        "-s",
                        "workspace-write",
                        "-c",
                        'approval_policy="on-request"',
                        "-c",
                        'approvals_reviewer="auto_review"',
                    ]
                )
        if effective_task:
            cmd.extend(["--", effective_task])
        return cmd

    if cli == "agy":
        cmd = [binary, "--model", model]
        if permission == "readonly":
            cmd.extend(["--mode", "plan", "--sandbox"])
        elif permission == "accept-edits":
            cmd.extend(["--mode", "accept-edits"])
        elif permission == "auto":
            cmd.append("--dangerously-skip-permissions")
        role_text = read_role_prompt(preset_cfg)
        if effective_task:
            full_text = f"{role_text}\n\n{effective_task}" if role_text else effective_task
            cmd.append(f"-i={full_text}")
        return cmd

    raise CoworkError(f"不支持的 CLI 类型：{cli}")


def build_print_wrapper_script(
    preset_id: str,
    preset_cfg: dict[str, Any],
    brief_file: Path,
    result_file: Path,
    stderr_log: Path,
    target_cwd: Path,
) -> str:
    cli = str(preset_cfg["cli"])
    model = str(preset_cfg.get("model", "")).strip()
    effort = str(preset_cfg.get("effort", "")).strip()
    permission = str(preset_cfg.get("permission", "")).strip()
    role_prompt_rel = str(preset_cfg.get("prompt_file", "") or "").strip()
    role_prompt_path = (SKILL_DIR / role_prompt_rel).resolve() if role_prompt_rel else None

    binary = resolve_binary(cli) or cli
    extra_path = ":".join(str(p) for p in EXTRA_BIN_DIRS)
    strip_exact = " ".join(STRIP_ENV_EXACT)
    prefix_regex = "|".join(STRIP_ENV_PREFIXES)

    header = f"[rex-cowork] role={preset_id} cli={cli} model={model} permission={permission} mode=print"
    lines = [
        "#!/usr/bin/env bash",
        "set -uo pipefail",
        "umask 077",
        f'export PATH={shlex.quote(extra_path)}"${{PATH:+:$PATH}}"',
        f"unset {strip_exact} REX_COWORK_RESULT",
        f"while IFS= read -r _v; do unset \"$_v\"; done < <(compgen -e | grep -E {shlex.quote('^(' + prefix_regex + ')')} || true)",
        f"cd {shlex.quote(str(target_cwd))} || exit 1",
        f"printf '%s\\n' {shlex.quote(header)}",
        f"printf '%s\\n' {shlex.quote('[rex-cowork] result=' + str(result_file))}",
        "printf '%s\\n' '------------------------------------------------------------'",
    ]

    if cli == "claude":
        cmd = [
            binary,
            "-p",
            "--no-session-persistence",
            "--output-format",
            "text",
            "--model",
            model,
        ]
        if effort:
            cmd.extend(["--effort", effort])
        if permission == "readonly":
            cmd.extend(
                [
                    "--permission-mode",
                    "dontAsk",
                    "--allowedTools",
                    CLAUDE_READONLY_ALLOWED_TOOLS,
                    "--disallowedTools",
                    CLAUDE_DISALLOWED_WRITE_TOOLS,
                    "--strict-mcp-config",
                ]
            )
        elif permission == "supervise":
            cmd.extend(
                [
                    "--permission-mode",
                    "dontAsk",
                    "--allowedTools",
                    CLAUDE_SUPERVISE_ALLOWED_TOOLS,
                    "--disallowedTools",
                    CLAUDE_DISALLOWED_WRITE_TOOLS,
                    "--strict-mcp-config",
                ]
            )
        elif permission == "auto":
            cmd.extend(["--permission-mode", "auto"])
        if role_prompt_path is not None:
            cmd.extend(["--append-system-prompt-file", str(role_prompt_path)])
        quoted = " ".join(shlex.quote(x) for x in cmd)
        lines.append(
            f"{quoted} < {shlex.quote(str(brief_file))} 2> {shlex.quote(str(stderr_log))} | tee {shlex.quote(str(result_file))}"
        )
        lines.append('ps=("${PIPESTATUS[@]}")')
        lines.append('rc="${ps[0]}"; tee_rc="${ps[1]:-0}"')
        lines.append('if [ "$rc" -eq 0 ] && [ "$tee_rc" -ne 0 ]; then rc="$tee_rc"; fi')
    elif cli == "codex":
        profile = str(preset_cfg.get("codex_profile", "")).strip()
        cmd = [
            binary,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "-C",
            str(target_cwd),
            "-o",
            str(result_file),
        ]
        if profile:
            cmd.extend(["-p", profile])
        else:
            cmd.extend(["-m", model])
            if effort:
                cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
            tier = str(preset_cfg.get("service_tier", "")).strip()
            if tier:
                cmd.extend(["-c", f'service_tier="{tier}"'])
            if permission == "readonly":
                cmd.extend(["-s", "read-only", "-c", 'approval_policy="never"'])
            elif permission == "auto":
                cmd.extend(
                    [
                        "-s",
                        "workspace-write",
                        "-c",
                        'approval_policy="on-request"',
                        "-c",
                        'approvals_reviewer="auto_review"',
                    ]
                )
        cmd.append("-")
        quoted = " ".join(shlex.quote(x) for x in cmd)
        lines.append(
            f"{quoted} < {shlex.quote(str(brief_file))} 2> {shlex.quote(str(stderr_log))}"
        )
        lines.append('rc="$?"')
    elif cli == "agy":
        # 通过 stdin (stream-json) 传入任务，避免 ARG_MAX 与 ps 泄露，同时实时渲染并落盘正文
        agy_stdin = brief_file.with_name("agy.stdin.jsonl")
        cmd = [
            binary,
            "-p=",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            model,
        ]
        if permission == "readonly":
            cmd.extend(["--mode", "plan", "--sandbox"])
        elif permission == "accept-edits":
            cmd.extend(["--mode", "accept-edits"])
        elif permission == "auto":
            cmd.append("--dangerously-skip-permissions")
        quoted_agy = " ".join(shlex.quote(x) for x in cmd)
        renderer = " ".join(
            shlex.quote(x)
            for x in [
                "uv",
                "run",
                "--script",
                "--python",
                "3.13",
                str(LAUNCH_SCRIPT),
                "render-agy",
                str(result_file),
            ]
        )
        lines.append(
            f"{quoted_agy} < {shlex.quote(str(agy_stdin))} 2> {shlex.quote(str(stderr_log))} | {renderer}"
        )
        lines.append('ps=("${PIPESTATUS[@]}")')
        lines.append('rc="${ps[0]}"; ren_rc="${ps[1]:-0}"')
        lines.append('if [ "$rc" -eq 0 ] && [ "$ren_rc" -ne 0 ]; then rc="$ren_rc"; fi')
    else:
        raise CoworkError(f"不支持的 CLI 类型：{cli}")

    lines.append('printf "\\n[rex-cowork] exit_code=%s\\n" "$rc"')
    lines.append('exit "$rc"')
    return "\n".join(lines) + "\n"


def cmd_render_agy(result_file: str) -> int:
    """消费 agy stream-json stdout：实时向终端渲染可读内容，同时将最终正文写入 result_file。"""
    out_path = Path(result_file)
    agent_texts: list[str] = []
    final_response = ""
    printed_tools: set[int] = set()

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("event")
        if kind == "step_update":
            su = ev.get("step_update") or {}
            idx = su.get("step_index")
            stype = su.get("step_type")
            if stype == "tool" and isinstance(idx, int) and idx not in printed_tools:
                tname = su.get("tool_name") or (su.get("tool_info") or {}).get("name")
                if tname:
                    printed_tools.add(idx)
                    sys.stdout.write(f"\n[tool] {tname}\n")
                    sys.stdout.flush()
            delta = su.get("text_delta")
            if stype == "agent_response" and delta:
                s = str(delta)
                agent_texts.append(s)
                sys.stdout.write(s)
                sys.stdout.flush()
        elif kind == "result":
            res = ev.get("result") or {}
            if isinstance(res.get("response"), str):
                final_response = res["response"].strip()

    body = final_response or "".join(agent_texts).strip()
    write_private_text(out_path, body + ("\n" if body else ""))
    return 0


def parse_rex_wait_exit(stdout_text: str, stderr_text: str, wait_rc: int) -> tuple[int, bool]:
    """返回 (exit_code, is_timeout)。"""
    combined = (stdout_text + "\n" + stderr_text).lower()
    is_timeout = ("deadline exceeded" in combined) or ("timed out" in combined)
    if stdout_text:
        candidates = [stdout_text] + list(reversed(stdout_text.splitlines()))
        for chunk in candidates:
            chunk = chunk.strip()
            if not chunk:
                continue
            try:
                payload = json.loads(chunk)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                code = payload.get("exit_code")
                if isinstance(code, int) and not isinstance(code, bool):
                    return code, False
                if payload.get("timed_out") is True:
                    return 124, True
    if is_timeout:
        return 124, True
    return wait_rc, False


def close_rex_block_safe(rex_bin: str, block_id: str, session_id: str | None) -> None:
    if not block_id:
        return
    cmd = [rex_bin, "--autostart=false", "block", "close"]
    if session_id:
        cmd.extend(["-s", session_id])
    cmd.append(block_id)
    try:
        subprocess.run(cmd, capture_output=True, timeout=5)
    except Exception:
        pass


def parse_duration_seconds(raw: str) -> float:
    text = raw.strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|m|h)?", text)
    if not m:
        raise CoworkError(f"无法解析时长 '{raw}'，示例：30s、15m、1h。")
    value = float(m.group(1))
    unit = m.group(2) or "s"
    factor = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}[unit]
    secs = value * factor
    if secs <= 0:
        raise CoworkError(f"时长必须大于 0：{raw}")
    return secs


def resolve_session_id(rex_bin: str, explicit_session: str | None) -> str:
    if explicit_session and explicit_session.strip():
        return explicit_session.strip()
    env_block = os.environ.get("REX_BLOCK", "").strip()
    if env_block:
        return env_block
    proc = subprocess.run(
        [rex_bin, "--autostart=false", "whoami", "--json"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if proc.returncode != 0:
        raise CoworkError(
            f"无法确定 Rex session（请传 -s）：{proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        data = json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        raise CoworkError(f"无法解析 rex whoami 输出：{proc.stdout.strip()}") from exc
    sid = str(data.get("session_id") or "").strip()
    if not sid:
        raise CoworkError("rex whoami 未返回 session_id，请显式传入 -s。")
    return sid


def capture_block_tail(
    rex_bin: str, session_id: str, block_id: str, max_lines: int = 30
) -> str:
    try:
        proc = subprocess.run(
            [rex_bin, "--autostart=false", "capture", "-s", session_id, "-b", block_id, "--trim"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return ""
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        return "\n".join(lines[-max_lines:])
    except Exception:
        return ""


def query_block_program_status(
    rex_bin: str, session_id: str, block_id: str
) -> list[dict[str, Any]]:
    try:
        proc = subprocess.run(
            [
                rex_bin,
                "--autostart=false",
                "block",
                "call",
                "-s",
                session_id,
                "-b",
                block_id,
                "program_status",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return []
        data = json.loads(proc.stdout.strip())
        recs = data.get("records")
        return recs if isinstance(recs, list) else []
    except Exception:
        return []


def query_block_process(rex_bin: str, session_id: str, block_id: str) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            [
                rex_bin,
                "--autostart=false",
                "block",
                "call",
                "-s",
                session_id,
                "-b",
                block_id,
                "process",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return {}
        data = json.loads(proc.stdout.strip())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def looks_settled_idle(screen_tail: str) -> bool:
    if not screen_tail:
        return False
    lower = screen_tail.lower()
    active_markers = ("working (", "esc to interrupt", "thinking...", "running ")
    if any(m in lower for m in active_markers):
        return False
    idle_markers = ("ask codex", "? for shortcuts", "enter to send", "❯")
    return any(m in lower for m in idle_markers)


def terminate_proc_group_safe(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=3)
    except Exception:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def emit_watch_result(payload: dict[str, Any], as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        ev = payload.get("event", "")
        bid = payload.get("block_id", "")
        kind = payload.get("kind", "")
        msg = payload.get("msg", "")
        head = f"[rex-cowork watch] event={ev} block={bid}"
        if kind:
            head += f" kind={kind}"
        if msg:
            head += f" msg={msg}"
        print(head)
        if payload.get("screen_tail"):
            print("--- screen tail ---")
            print(payload["screen_tail"])
    ev = payload.get("event")
    if ev == "timeout":
        return 124
    if ev == "error":
        return 1
    if ev == "exited" and payload.get("exit_code") not in (None, 0):
        return int(payload["exit_code"])
    return 0


def run_watch_loop(
    rex_bin: str,
    session_id: str,
    targets: list[str],
    timeout_str: str,
    settle_seconds: float,
    capture_lines: int,
    since_map: dict[str, str] | None,
    as_json: bool,
) -> int:
    timeout_secs = parse_duration_seconds(timeout_str)
    settle_secs = max(0.0, float(settle_seconds))
    target_set = set(targets)
    since_ts = since_map or {}

    ev_proc = subprocess.Popen(
        [rex_bin, "--autostart=false", "events", "-s", session_id, "--json"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    assert ev_proc.stdout is not None

    seen_working: dict[str, bool] = {b: False for b in targets}
    last_activity: dict[str, float] = {b: time.monotonic() for b in targets}
    last_app: dict[str, str] = {b: "" for b in targets}
    prev_tail: dict[str, str] = {b: "" for b in targets}
    last_settle_probe: dict[str, float] = {b: 0.0 for b in targets}

    def is_stale(bid: str, updated_at: str) -> bool:
        cutoff = since_ts.get(bid) or since_ts.get("*") or ""
        return bool(cutoff and updated_at and updated_at <= cutoff)

    try:
        # 1. 启动事件流后立即拍一次初始快照，结合 since 时间戳既避免竞态又不误吞旧状态
        for bid in targets:
            recs = query_block_program_status(rex_bin, session_id, bid)
            for rec in recs:
                st = str(rec.get("state") or "")
                app = str(rec.get("app") or rec.get("effective_app") or "")
                upd = str(rec.get("updated_at") or "")
                if app:
                    last_app[bid] = app
                if st == "working":
                    seen_working[bid] = True
                elif st == "blocked" and not is_stale(bid, upd):
                    return emit_watch_result(
                        {
                            "event": "blocked",
                            "block_id": bid,
                            "app": app,
                            "record_id": str(rec.get("id") or ""),
                            "kind": str(rec.get("kind") or ""),
                            "msg": str(rec.get("msg") or ""),
                            "updated_at": upd,
                            "screen_tail": capture_block_tail(rex_bin, session_id, bid, capture_lines),
                        },
                        as_json,
                    )
                elif st in ("done", "error") and not is_stale(bid, upd):
                    return emit_watch_result(
                        {
                            "event": st,
                            "block_id": bid,
                            "app": app,
                            "record_id": str(rec.get("id") or ""),
                            "msg": str(rec.get("msg") or ""),
                            "updated_at": upd,
                            "screen_tail": capture_block_tail(rex_bin, session_id, bid, capture_lines),
                        },
                        as_json,
                    )
            pinfo = query_block_process(rex_bin, session_id, bid)
            if pinfo and pinfo.get("running") is False:
                return emit_watch_result(
                    {
                        "event": "exited",
                        "block_id": bid,
                        "exit_code": pinfo.get("last_exit"),
                        "screen_tail": capture_block_tail(rex_bin, session_id, bid, capture_lines),
                    },
                    as_json,
                )

        # 2. 事件驱动循环（selectors 非阻塞读取）
        fd = ev_proc.stdout.fileno()
        os.set_blocking(fd, False)
        sel = selectors.DefaultSelector()
        sel.register(fd, selectors.EVENT_READ)
        buf = b""
        deadline = time.monotonic() + timeout_secs

        while True:
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                return emit_watch_result(
                    {
                        "event": "timeout",
                        "blocks": targets,
                        "timeout": timeout_str,
                    },
                    as_json,
                )

            ready = sel.select(timeout=min(1.0, remaining))
            if ready:
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    chunk = b""
                if not chunk:
                    if ev_proc.poll() is not None:
                        err_msg = ""
                        if ev_proc.stderr is not None:
                            err_msg = ev_proc.stderr.read().decode("utf-8", errors="replace").strip()
                        raise CoworkError(f"rex events 连接中断：{err_msg or 'EOF'}")
                else:
                    buf += chunk
                    while b"\n" in buf:
                        raw_line, buf = buf.split(b"\n", 1)
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if ev.get("type") != "session_event":
                            continue
                        inner = (ev.get("payload") or {}).get("event") or {}
                        itype = inner.get("type")
                        ip = inner.get("payload") or {}

                        if itype == "block_closed":
                            bid = str(ip.get("block_id") or "")
                            if bid in target_set:
                                return emit_watch_result(
                                    {"event": "closed", "block_id": bid}, as_json
                                )
                            continue

                        if itype != "block_event":
                            continue
                        bid = str(ip.get("block_id") or "")
                        if bid not in target_set:
                            continue
                        last_activity[bid] = time.monotonic()
                        prev_tail[bid] = ""
                        ename = str(ip.get("name") or "")
                        ep = ip.get("payload") or {}

                        if ename == "child_exited":
                            return emit_watch_result(
                                {
                                    "event": "exited",
                                    "block_id": bid,
                                    "app": last_app.get(bid, ""),
                                    "exit_code": ep.get("exit_code"),
                                    "screen_tail": capture_block_tail(
                                        rex_bin, session_id, bid, capture_lines
                                    ),
                                },
                                as_json,
                            )

                        if ename == "program_status_changed":
                            rec = ep.get("record") or {}
                            st = str(rec.get("state") or "")
                            app = str(rec.get("app") or rec.get("effective_app") or last_app.get(bid, ""))
                            upd = str(rec.get("updated_at") or "")
                            if app:
                                last_app[bid] = app
                            rid = str(ep.get("id") or rec.get("id") or "")
                            if st == "working":
                                seen_working[bid] = True
                            elif st == "blocked" and not is_stale(bid, upd):
                                return emit_watch_result(
                                    {
                                        "event": "blocked",
                                        "block_id": bid,
                                        "app": app,
                                        "record_id": rid,
                                        "kind": str(rec.get("kind") or ""),
                                        "msg": str(rec.get("msg") or ""),
                                        "updated_at": upd,
                                        "screen_tail": capture_block_tail(
                                            rex_bin, session_id, bid, capture_lines
                                        ),
                                    },
                                    as_json,
                                )
                            elif st in ("done", "error") and not is_stale(bid, upd):
                                return emit_watch_result(
                                    {
                                        "event": st,
                                        "block_id": bid,
                                        "app": app,
                                        "record_id": rid,
                                        "msg": str(rec.get("msg") or ""),
                                        "updated_at": upd,
                                        "screen_tail": capture_block_tail(
                                            rex_bin, session_id, bid, capture_lines
                                        ),
                                    },
                                    as_json,
                                )
                            elif st == "idle" and seen_working.get(bid):
                                return emit_watch_result(
                                    {
                                        "event": "done",
                                        "block_id": bid,
                                        "app": app,
                                        "record_id": rid,
                                        "msg": "returned to idle",
                                        "updated_at": upd,
                                        "screen_tail": capture_block_tail(
                                            rex_bin, session_id, bid, capture_lines
                                        ),
                                    },
                                    as_json,
                                )

            # 3. 兜底检测（主要针对 codex 回到空闲提示符但未切 done 的场景）
            if settle_secs > 0:
                now2 = time.monotonic()
                for bid in targets:
                    if not seen_working.get(bid):
                        continue
                    if now2 - last_activity[bid] < settle_secs:
                        continue
                    if now2 - last_settle_probe[bid] < 5.0:
                        continue
                    last_settle_probe[bid] = now2
                    tail = capture_block_tail(rex_bin, session_id, bid, capture_lines)
                    if tail and tail == prev_tail[bid] and looks_settled_idle(tail):
                        return emit_watch_result(
                            {
                                "event": "settled_idle",
                                "block_id": bid,
                                "app": last_app.get(bid, ""),
                                "msg": "screen settled at idle prompt",
                                "screen_tail": tail,
                            },
                            as_json,
                        )
                    prev_tail[bid] = tail
    except KeyboardInterrupt:
        return emit_watch_result({"event": "cancelled", "blocks": targets}, as_json)
    finally:
        terminate_proc_group_safe(ev_proc)


def cmd_watch(args: argparse.Namespace) -> int:
    rex_bin = resolve_rex_binary()
    session_id = resolve_session_id(rex_bin, args.session)
    targets = list(dict.fromkeys(b.strip() for b in args.blocks if b.strip()))
    if not targets:
        raise CoworkError("至少需要指定一个 block_id。")
    since_map = {"*": args.since.strip()} if args.since else {}
    return run_watch_loop(
        rex_bin=rex_bin,
        session_id=session_id,
        targets=targets,
        timeout_str=args.timeout,
        settle_seconds=args.settle_seconds,
        capture_lines=args.capture_lines,
        since_map=since_map,
        as_json=args.json,
    )


def latest_updated_at(recs: list[dict[str, Any]]) -> str:
    stamps = [str(r.get("updated_at") or "") for r in recs if r.get("updated_at")]
    return max(stamps) if stamps else ""


def cmd_reply(args: argparse.Namespace) -> int:
    text = ""
    if args.text_file:
        if args.text_file == "-":
            text = sys.stdin.read()
        else:
            p = Path(args.text_file)
            if not p.is_file():
                raise CoworkError(f"回复文本文件不存在：{p}")
            text = p.read_text(encoding="utf-8")
    elif args.text is not None:
        text = args.text

    keys = list(args.key or [])
    if not text and not keys:
        raise CoworkError("至少需要提供 --text、--text-file 或 --key 之一。")

    rex_bin = resolve_rex_binary()
    session_id = resolve_session_id(rex_bin, args.session)
    prev_ts = latest_updated_at(query_block_program_status(rex_bin, session_id, args.block))
    delay_s = max(0.0, args.delay_ms / 1000.0)
    sent_actions: list[str] = []

    if text:
        p = subprocess.run(
            [rex_bin, "--autostart=false", "send", "-s", session_id, "-b", args.block, "--", text],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if p.returncode != 0:
            raise CoworkError(f"rex send 失败：{p.stderr.strip() or p.stdout.strip()}")
        sent_actions.append(f"text({len(text)} chars)")
        if not args.no_enter:
            if delay_s > 0:
                time.sleep(delay_s)
            pk = subprocess.run(
                [rex_bin, "--autostart=false", "send-key", "-s", session_id, "-b", args.block, "enter"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if pk.returncode != 0:
                raise CoworkError(f"rex send-key enter 失败：{pk.stderr.strip() or pk.stdout.strip()}")
            sent_actions.append("key(enter)")

    for idx, k in enumerate(keys):
        if (text or idx > 0) and delay_s > 0:
            time.sleep(delay_s)
        pk = subprocess.run(
            [rex_bin, "--autostart=false", "send-key", "-s", session_id, "-b", args.block, k],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if pk.returncode != 0:
            raise CoworkError(f"rex send-key {k} 失败：{pk.stderr.strip() or pk.stdout.strip()}")
        sent_actions.append(f"key({k})")

    if args.watch:
        return run_watch_loop(
            rex_bin=rex_bin,
            session_id=session_id,
            targets=[args.block],
            timeout_str=args.timeout,
            settle_seconds=args.settle_seconds,
            capture_lines=args.capture_lines,
            since_map={args.block: prev_ts} if prev_ts else {},
            as_json=args.json,
        )

    result = {
        "block_id": args.block,
        "session_id": session_id,
        "previous_updated_at": prev_ts,
        "actions": sent_actions,
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"已发送到 {args.block}：{', '.join(sent_actions)}")
    return 0


def cmd_list(cfg: dict[str, Any], as_json: bool) -> int:
    presets = cfg.get("presets", {})
    if as_json:
        print(json.dumps(presets, ensure_ascii=False, indent=2))
        return 0
    print("| 预设 | CLI | 模型 | 思考强度/档位 | 权限 | 说明 |")
    print("| --- | --- | --- | --- | --- | --- |")
    for pid, p in presets.items():
        effort = str(p.get("effort", "") or "-")
        tier = str(p.get("service_tier", "") or "")
        spec = f"{effort} ({tier})" if tier else effort
        print(
            f"| {pid} | {p.get('cli', '')} | {p.get('model', '')} | {spec} | "
            f"{p.get('permission', '')} | {p.get('description', '')} |"
        )
    return 0


def cmd_cmd(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    preset_id, preset_cfg = resolve_preset(cfg, args.preset)
    task_prompt = read_task_prompt(args)
    result_file = Path(args.result_file).resolve() if args.result_file else None
    cmd = build_interactive_command(preset_id, preset_cfg, task_prompt, None, result_file)
    payload = {
        "preset": preset_id,
        "cli": preset_cfg.get("cli"),
        "model": preset_cfg.get("model"),
        "permission": preset_cfg.get("permission"),
        "command": cmd,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_exec(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    """供 ~/.config/rex/init.lua 统一调用：按 presets.toml 解析并以 os.execvp 直接启动目标 CLI。"""
    preset_id, preset_cfg = resolve_preset(cfg, args.preset)
    max_depth = int(cfg.get("max_depth", 2))
    current_depth = parse_non_negative_int(os.environ.get("REX_COWORK_DEPTH"), "REX_COWORK_DEPTH", 0)
    cocheck_depth = parse_non_negative_int(os.environ.get("COCHECK_DEPTH"), "COCHECK_DEPTH", 0)
    if cocheck_depth >= 1:
        raise CoworkError("检测到处于 3top-cocheck 只读子会话（COCHECK_DEPTH>=1），禁止拉起 rex-cowork 预设。")
    if current_depth > max_depth:
        raise CoworkError(
            f"当前嵌套深度 {current_depth} 超出上限 {max_depth}（最多 3 级堆叠），拒绝启动 {preset_id}。"
        )
    cmd = build_interactive_command(preset_id, preset_cfg, "", None, None)
    clean_env = build_clean_env(
        {
            "REX_COWORK_ROLE": preset_id,
            "REX_COWORK_DEPTH": str(max(1, current_depth)),
        }
    )
    os.execvpe(cmd[0], cmd, clean_env)
    return 0


def cmd_spawn(cfg: dict[str, Any], args: argparse.Namespace) -> int:
    preset_id, preset_cfg = resolve_preset(cfg, args.preset)
    max_depth = int(cfg.get("max_depth", 2))
    current_depth = parse_non_negative_int(os.environ.get("REX_COWORK_DEPTH"), "REX_COWORK_DEPTH", 0)
    cocheck_depth = parse_non_negative_int(os.environ.get("COCHECK_DEPTH"), "COCHECK_DEPTH", 0)

    if cocheck_depth >= 1 and not args.force_depth:
        raise CoworkError("检测到处于 3top-cocheck 只读审查上下文（COCHECK_DEPTH>=1），禁止拉起 rex-cowork。")

    next_depth = current_depth + 1
    if next_depth > max_depth and not args.force_depth:
        raise CoworkError(
            f"当前嵌套深度已为 {current_depth}（上限 {max_depth}，最多 3 级堆叠），禁止继续向下派发 {preset_id}。"
        )
    if preset_id == "SS" and next_depth >= max_depth and not args.force_depth:
        raise CoworkError(
            f"SS 处于深度 {next_depth} 时已无法继续派发下级 Subsession，请直接派发具体执行或审查角色。"
        )

    if not (1 <= args.ratio <= 99):
        raise CoworkError("--ratio 必须是 1 到 99 之间的整数。")
    if args.mode == "interactive" and args.wait:
        raise CoworkError("interactive 模式下不支持 --wait（避免无限期等待人工退出），一次性回收请改用 --mode print。")

    target_cwd = Path(args.cwd).resolve()
    if not target_cwd.is_dir():
        raise CoworkError(f"目标工作目录不存在：{target_cwd}")

    task_prompt = read_task_prompt(args)
    if args.mode == "print" and not task_prompt:
        raise CoworkError("print 模式必须通过 --prompt 或 --prompt-file 提供任务内容。")

    run_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{preset_id.lower()}-{uuid.uuid4().hex[:5]}"
    preview_run_dir = TMP_ROOT / run_id
    result_file = (
        Path(args.result_file).resolve()
        if args.result_file
        else (preview_run_dir / "result.md")
    )
    stderr_log = preview_run_dir / "stderr.log"
    brief_file = preview_run_dir / "brief.md"

    default_layout = "tab" if args.mode == "print" else str(preset_cfg.get("default_layout", "split"))
    layout = args.layout or default_layout
    split_dir = args.split or "right"
    if args.label:
        label = args.label
    elif layout == "tab" and not args.focus:
        label = summarize_task_title(preset_id, task_prompt, args.summary)
    else:
        label = f"{preset_id}-{run_id[-5:]}"

    permission = str(preset_cfg.get("permission", ""))
    need_keep_open = args.keep_open or (args.mode == "print" and args.wait)

    # 先构建预览命令（在 --dry-run 时不落盘、不强制依赖 rex 二进制）
    if args.mode == "print":
        child_cmd = ["bash", str(preview_run_dir / "run.sh")]
    else:
        child_cmd = build_interactive_command(
            preset_id,
            preset_cfg,
            task_prompt,
            brief_file if task_prompt else None,
            result_file if (task_prompt and permission in WRITABLE_PERMISSIONS) else None,
        )

    rex_bin_preview = resolve_binary("rex") or "rex"
    if not args.dry_run:
        rex_bin = resolve_rex_binary()
    else:
        rex_bin = rex_bin_preview

    rex_cmd = [rex_bin]
    if layout == "tab":
        rex_cmd.extend(["window", "new", label])
    else:
        rex_cmd.extend(["run", "--label", label])
    if args.session:
        rex_cmd.extend(["-s", args.session])
    if layout == "split":
        anchor = args.block or os.environ.get("REX_BLOCK", "").strip()
        if anchor:
            rex_cmd.extend(["-b", anchor])
        rex_cmd.extend(["--split", split_dir, "--ratio", str(args.ratio)])
    rex_cmd.extend(
        [
            "-c",
            str(target_cwd),
            f"--focus={'true' if args.focus else 'false'}",
            "--env",
            f"REX_COWORK_DEPTH={next_depth}",
            "--env",
            f"REX_COWORK_ROLE={preset_id}",
            "--json",
        ]
    )
    if args.mode == "interactive" and permission in WRITABLE_PERMISSIONS and task_prompt:
        rex_cmd.extend(["--env", f"REX_COWORK_RESULT={result_file}"])
    if need_keep_open:
        rex_cmd.append("--keep-open")
    rex_cmd.append("--")
    rex_cmd.extend(child_cmd)

    if args.dry_run:
        print(
            json.dumps(
                {
                    "run_id": run_id,
                    "preset": preset_id,
                    "mode": args.mode,
                    "depth": next_depth,
                    "layout": layout,
                    "label": label,
                    "cwd": str(target_cwd),
                    "result_file": str(result_file),
                    "rex_command": rex_cmd,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    run_dir = ensure_private_run_dir(run_id)
    result_file.parent.mkdir(parents=True, exist_ok=True)
    if args.mode == "print":
        role_text = read_role_prompt(preset_cfg)
        full_brief = (
            f"{role_text}\n\n{task_prompt}"
            if (preset_cfg.get("cli") == "agy" and role_text)
            else task_prompt
        )
        write_private_text(brief_file, full_brief + "\n")
        if preset_cfg.get("cli") == "agy":
            agy_stdin_payload = (
                json.dumps(
                    {"event": "user", "message": {"role": "user", "content": full_brief}},
                    ensure_ascii=False,
                )
                + "\n"
            )
            write_private_text(brief_file.with_name("agy.stdin.jsonl"), agy_stdin_payload)
        wrapper_path = run_dir / "run.sh"
        write_private_text(
            wrapper_path,
            build_print_wrapper_script(
                preset_id=preset_id,
                preset_cfg=preset_cfg,
                brief_file=brief_file,
                result_file=result_file,
                stderr_log=stderr_log,
                target_cwd=target_cwd,
            ),
            mode=0o700,
        )
    elif task_prompt:
        write_private_text(brief_file, task_prompt + "\n")

    try:
        proc = subprocess.run(rex_cmd, capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired as exc:
        raise CoworkError(f"调用 Rex 启动窗格超时（20s）：{exc}") from exc
    if proc.returncode != 0:
        raise CoworkError(
            f"Rex 启动失败（rc={proc.returncode}）：{proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        created = json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        raise CoworkError(f"无法解析 Rex 返回 JSON：{proc.stdout.strip()}") from exc

    block_ids = created.get("block_ids") or []
    block_id = str(block_ids[0]) if block_ids else ""
    window_id = str(created.get("window_id") or "")
    summary: dict[str, Any] = {
        "run_id": run_id,
        "preset": preset_id,
        "mode": args.mode,
        "depth": next_depth,
        "cwd": str(target_cwd),
        "layout": layout,
        "label": label,
        "block_id": block_id,
        "window_id": window_id,
        "run_dir": str(run_dir),
        "result_file": str(result_file),
        "result_exists": result_file.is_file(),
    }

    exit_rc = 0
    if args.wait and block_id:
        wait_cmd = [rex_bin, "wait", block_id, "--for", args.timeout, "--json"]
        if args.session:
            wait_cmd.extend(["-s", args.session])
        old_sigterm = signal.getsignal(signal.SIGTERM)
        interrupted = False

        def _handle_sigterm(signum: int, frame: Any) -> None:
            nonlocal interrupted
            interrupted = True
            raise KeyboardInterrupt()

        signal.signal(signal.SIGTERM, _handle_sigterm)
        try:
            wait_proc = subprocess.run(wait_cmd, capture_output=True, text=True)
            child_rc, is_timeout = parse_rex_wait_exit(
                wait_proc.stdout.strip(), wait_proc.stderr.strip(), wait_proc.returncode
            )
            exit_rc = 124 if is_timeout else child_rc
            summary["wait_returncode"] = exit_rc
            summary["timed_out"] = is_timeout
            summary["wait_output"] = wait_proc.stdout.strip() or wait_proc.stderr.strip()
        except KeyboardInterrupt:
            exit_rc = 143 if interrupted else 130
            summary["wait_returncode"] = exit_rc
            summary["cancelled"] = True
        finally:
            signal.signal(signal.SIGTERM, old_sigterm)
            if not args.keep_open:
                close_rex_block_safe(rex_bin, block_id, args.session)
            summary["result_exists"] = result_file.is_file()

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(
            f"已启动 {preset_id}（mode={args.mode}, depth={next_depth}, label={label}, block={block_id}）\n"
            f"运行目录：{run_dir}\n"
            f"结果文件：{result_file}"
        )
        if args.wait:
            print(f"子进程退出码：{summary.get('wait_returncode')}（result_exists={summary['result_exists']}）")
    return exit_rc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="launch.py", description="Rex 多 Agent 预设调度器")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_list = sub.add_parser("list", help="列出所有预设")
    p_list.add_argument("--json", action="store_true", help="输出 JSON")

    p_cmd = sub.add_parser("cmd", help="查看某个预设解析后的交互启动命令")
    p_cmd.add_argument("preset", help="预设名称，如 SS / SR1 / GW / SDE / FD")
    cmd_prompt = p_cmd.add_mutually_exclusive_group()
    cmd_prompt.add_argument("-p", "--prompt", default=None, help="可选初始任务")
    cmd_prompt.add_argument("-f", "--prompt-file", default=None, help="可选任务文件")
    p_cmd.add_argument("--result-file", default=None, help="可选结果输出路径")

    p_exec = sub.add_parser("exec", help="按 presets.toml 直接 exec 启动交互式预设（供 init.lua 调用）")
    p_exec.add_argument("preset", help="预设名称，如 SS / SR1 / GW / SDE / FD")

    p_render = sub.add_parser("render-agy", help=argparse.SUPPRESS)
    p_render.add_argument("result_file")

    p_spawn = sub.add_parser("spawn", help="通过 Rex 启动预设 Agent")
    p_spawn.add_argument("preset", help="预设名称，如 SS / SR1 / GW / SDE / FD")
    p_spawn.add_argument("-C", "--cwd", default=".", help="工作目录，默认当前目录")
    p_spawn.add_argument("--layout", choices=["split", "tab"], default=None, help="布局：split 或 tab")
    p_spawn.add_argument("--split", choices=["right", "left", "above", "below"], default=None, help="分屏方向")
    p_spawn.add_argument("--ratio", type=int, default=50, help="分屏占比（1-99）")
    p_spawn.add_argument("-b", "--block", default=None, help="分屏锚点 block ID，默认 $REX_BLOCK")
    p_spawn.add_argument("-s", "--session", default=None, help="目标 Rex session")
    p_spawn.add_argument("--label", default=None, help="自定义标签名（覆盖默认命名）")
    p_spawn.add_argument("--summary", default=None, help="后台标签页任务概要，自动拼为 BG-<概要>")
    p_spawn.add_argument("--focus", action="store_true", help="是否抢占焦点（默认后台不抢焦点）")
    p_spawn.add_argument("--mode", choices=["interactive", "print"], default="interactive", help="交互模式或一次性后台运行")
    spawn_prompt = p_spawn.add_mutually_exclusive_group()
    spawn_prompt.add_argument("-p", "--prompt", default=None, help="任务提示词")
    spawn_prompt.add_argument("-f", "--prompt-file", default=None, help="任务提示词文件（- 表示 stdin）")
    p_spawn.add_argument("--result-file", default=None, help="指定结果文件路径")
    p_spawn.add_argument("--wait", action="store_true", help="等待目标退出（仅限 print 模式，结束后自动关闭窗格）")
    p_spawn.add_argument("--timeout", default="15m", help="等待超时，如 10m、300s")
    p_spawn.add_argument("--keep-open", action="store_true", help="退出后保留窗格")
    p_spawn.add_argument("--force-depth", action="store_true", help=argparse.SUPPRESS)
    p_spawn.add_argument("--dry-run", action="store_true", help="仅打印解析结果，不落盘、不启动")
    p_spawn.add_argument("--json", action="store_true", help="输出 JSON")

    p_watch = sub.add_parser("watch", help="基于 rex events 监听一个或多个交互式窗格，在 blocked/done/error/exited 时立即唤醒")
    p_watch.add_argument("blocks", nargs="+", help="要监听的一个或多个 block_id")
    p_watch.add_argument("-s", "--session", default=None, help="目标 Rex session（默认自动检测）")
    p_watch.add_argument("--timeout", default="15m", help="最长等待时间，如 90s、15m")
    p_watch.add_argument(
        "--settle-seconds",
        type=float,
        default=25.0,
        help="针对未发 done 的终端（如 Codex）静默兜底秒数，设为 0 关闭（默认 25）",
    )
    p_watch.add_argument("--capture-lines", type=int, default=30, help="唤醒时附带的末屏非空行数（默认 30）")
    p_watch.add_argument(
        "--since",
        default=None,
        help="忽略 updated_at 不晚于该 RFC3339 时间戳的旧终态或旧阻塞状态",
    )
    p_watch.add_argument("--json", action="store_true", help="输出 JSON")

    p_reply = sub.add_parser("reply", help="安全向交互式窗格发送回复文本或按键序列")
    p_reply.add_argument("block", help="目标 block_id")
    p_reply.add_argument("-s", "--session", default=None, help="目标 Rex session（默认自动检测）")
    reply_text = p_reply.add_mutually_exclusive_group()
    reply_text.add_argument("-t", "--text", default=None, help="发送的文本内容")
    reply_text.add_argument("-f", "--text-file", default=None, help="从文件读取文本（- 表示 stdin）")
    p_reply.add_argument("-k", "--key", action="append", default=[], help="发送按键名，可重复，如 -k down -k enter")
    p_reply.add_argument("--no-enter", action="store_true", help="发送 --text 后不自动补发 enter")
    p_reply.add_argument("--delay-ms", type=int, default=150, help="文本与回车或连续按键间隔毫秒数（默认 150）")
    p_reply.add_argument("--watch", action="store_true", help="发送后自动基于发前时间戳无缝继续 watch 下一轮结果")
    p_reply.add_argument("--timeout", default="15m", help="配合 --watch 使用的最长等待时间（默认 15m）")
    p_reply.add_argument("--settle-seconds", type=float, default=25.0, help="配合 --watch 使用的静默兜底秒数（默认 25）")
    p_reply.add_argument("--capture-lines", type=int, default=30, help="配合 --watch 使用的末屏行数（默认 30）")
    p_reply.add_argument("--json", action="store_true", help="输出 JSON")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.subcommand == "render-agy":
            return cmd_render_agy(args.result_file)
        if args.subcommand == "watch":
            return cmd_watch(args)
        if args.subcommand == "reply":
            return cmd_reply(args)
        cfg = load_config()
        if args.subcommand == "list":
            return cmd_list(cfg, args.json)
        if args.subcommand == "cmd":
            return cmd_cmd(cfg, args)
        if args.subcommand == "exec":
            return cmd_exec(cfg, args)
        if args.subcommand == "spawn":
            return cmd_spawn(cfg, args)
        return 2
    except CoworkError as exc:
        print(f"rex-cowork 错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
