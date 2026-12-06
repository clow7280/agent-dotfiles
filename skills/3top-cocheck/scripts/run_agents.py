#!/usr/bin/env -S uv run --script --python 3.13
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""并行调用 Antigravity CLI、Claude Code 与 Codex 执行只读交叉审查并归集过程与结果。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import tomllib
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = Path(__file__).resolve()
PRESETS_PATH = SKILL_DIR / "presets.toml"
TMP_ROOT = Path("/tmp/3top-cocheck")
ALL_AGENTS = ("agy", "claude", "codex")
DEPTH_ENV_VAR = "COCHECK_DEPTH"
COWORK_DEPTH_ENV_VAR = "REX_COWORK_DEPTH"

READONLY_GUARDRAIL = (
    "[只读模式约束] 当前为严格只读审查模式，严禁创建、修改、重命名或删除任何文件，"
    "严禁执行会改变 Git 状态、系统环境或外部状态的命令；"
    "仅允许查阅代码、检索信息和执行只读查询命令，并直接输出完整分析结果。\n\n"
)

# Claude Code 只读模式（dontAsk）下的允许工具与只读命令白名单（与 rex-cowork 保持同步）
CLAUDE_READONLY_ALLOWED_TOOLS = ",".join(
    [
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
)

CLAUDE_READONLY_DISALLOWED_TOOLS = "Edit,Write,NotebookEdit"

STRIP_ENV_PREFIXES = (
    "ANTIGRAVITY_",
    "AGY_",
    "CLAUDE_CODE_",
    "CODEX_SANDBOX",
    "CODEX_MANAGED_BY",
)

STRIP_ENV_EXACT = {
    "CLAUDECODE",
    "CODEX_THREAD_ID",
    "CODEX_CI",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
}

# 按声明顺序优先查找的可执行目录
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


class UserInputError(Exception):
    """用户输入或配置错误，应友好提示而不打印调用栈。"""


@dataclass
class AgentSpec:
    name: str
    model: str
    effort: str


@dataclass
class AgentResult:
    agent: str
    model: str
    effort: str
    cwd: str
    command: list[str]
    status: str  # ok | warn | failed | timeout | cancelled | missing
    exit_code: int | None
    duration_seconds: float
    output_file: str
    transcript_file: str
    events_file: str
    stderr_log: str
    warnings: list[str] | None = None
    error_excerpt: str | None = None


def load_presets(path: Path = PRESETS_PATH) -> dict[str, Any]:
    if not path.exists():
        raise UserInputError(f"未找到配置文件：{path}")
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise UserInputError(f"配置文件解析失败 ({path})：{exc}") from exc


def resolve_tier(presets: dict[str, Any], raw_tier: str | None) -> tuple[str, dict[str, Any]]:
    tiers: dict[str, Any] = presets.get("tiers", {})
    if not tiers:
        raise UserInputError("presets.toml 中未定义任何档位。")

    key = (raw_tier or presets.get("default_tier", "norm")).strip()
    key_lower = key.lower()

    if key_lower in tiers:
        return key_lower, tiers[key_lower]

    for tier_id, cfg in tiers.items():
        aliases = [str(a).lower() for a in cfg.get("aliases", [])]
        label = str(cfg.get("label", "")).lower()
        if key_lower == label or key_lower in aliases:
            return tier_id, cfg

    valid = ", ".join(f"{tid}({cfg.get('label', tid)})" for tid, cfg in tiers.items())
    raise UserInputError(f"未知档位 '{key}'，可选值：{valid}")


def build_child_env(current_depth: int) -> dict[str, str]:
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k in STRIP_ENV_EXACT or any(k.startswith(p) for p in STRIP_ENV_PREFIXES):
            continue
        env[k] = v

    existing_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    preferred = [str(d) for d in EXTRA_BIN_DIRS if d.exists()]
    merged: list[str] = []
    for p in [*preferred, *existing_parts]:
        if p not in merged:
            merged.append(p)
    env["PATH"] = os.pathsep.join(merged)
    env[DEPTH_ENV_VAR] = str(current_depth + 1)
    env[COWORK_DEPTH_ENV_VAR] = "2"
    return env


def resolve_binary(name: str, env: dict[str, str]) -> str | None:
    return shutil.which(name, path=env.get("PATH"))


def git_status_snapshot(cwd: Path, env: dict[str, str]) -> bytes | None:
    """捕获只读绊线快照；非 Git 仓库或探测失败时返回 None。"""
    top = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(cwd), "rev-parse", "--show-toplevel"],
        capture_output=True,
        env=env,
        check=False,
    )
    if top.returncode != 0:
        return None
    status = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(cwd),
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
        ],
        capture_output=True,
        env=env,
        check=False,
    )
    if status.returncode != 0:
        return None
    return status.stdout


def parse_git_porcelain_z(raw: bytes) -> dict[str, str]:
    entries: dict[str, str] = {}
    parts = raw.split(b"\x00")
    i = 0
    while i < len(parts):
        item = parts[i]
        i += 1
        if not item:
            continue
        text = item.decode("utf-8", errors="replace")
        if len(text) < 4:
            continue
        code = text[:2]
        path = text[3:]
        if code and code[0] in ("R", "C") and i < len(parts):
            i += 1
        entries[path] = code
    return entries


def diff_git_snapshots(before: bytes | None, after: bytes | None) -> list[str]:
    if before is None or after is None or before == after:
        return []
    b_map = parse_git_porcelain_z(before)
    a_map = parse_git_porcelain_z(after)
    changed: list[str] = []
    for path in sorted(set(b_map) | set(a_map)):
        if b_map.get(path) != a_map.get(path):
            changed.append(f"{path} ({b_map.get(path, 'clean')!r} -> {a_map.get(path, 'clean')!r})")
    return changed


def ensure_private_run_dir(run_id: str) -> Path:
    if TMP_ROOT.exists():
        if TMP_ROOT.is_symlink():
            raise UserInputError(f"临时根目录不应为软链接：{TMP_ROOT}")
        st = TMP_ROOT.stat()
        if not TMP_ROOT.is_dir() or st.st_uid != os.getuid():
            raise UserInputError(f"临时根目录类型或属主异常：{TMP_ROOT}")
    else:
        TMP_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(TMP_ROOT, 0o700)

    run_dir = (TMP_ROOT / run_id).resolve()
    run_dir.mkdir(mode=0o700, exist_ok=False)
    os.chmod(run_dir, 0o700)
    return run_dir


def write_private_text(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def write_private_bytes(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def build_agent_command(
    spec: AgentSpec,
    binary: str,
    agent_cwd: Path,
    prompt_text: str,
    output_file: Path,
) -> tuple[list[str], bytes]:
    """返回 (argv, stdin_bytes)，三家均通过 stdin 传提示词以避免超长 argv 溢出与 ps 暴露。"""
    effective_prompt = f"{READONLY_GUARDRAIL}{prompt_text}"

    if spec.name == "agy":
        cmd = [
            binary,
            "-p=",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--model",
            spec.model,
            "--sandbox",
        ]
        if spec.effort:
            cmd.extend(["--effort", spec.effort])
        payload = {
            "event": "user",
            "message": {"role": "user", "content": effective_prompt},
        }
        stdin_bytes = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        return cmd, stdin_bytes

    if spec.name == "claude":
        cmd = [
            binary,
            "-p",
            "--no-session-persistence",
            "--output-format",
            "stream-json",
            "--verbose",
            "--disable-slash-commands",
            "--model",
            spec.model,
            "--permission-mode",
            "dontAsk",
            "--allowedTools",
            CLAUDE_READONLY_ALLOWED_TOOLS,
            "--disallowedTools",
            CLAUDE_READONLY_DISALLOWED_TOOLS,
            "--strict-mcp-config",
        ]
        if spec.effort:
            cmd.extend(["--effort", spec.effort])
        return cmd, effective_prompt.encode("utf-8")

    if spec.name == "codex":
        cmd = [
            binary,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--json",
            "--color",
            "never",
            "-C",
            str(agent_cwd),
            "-o",
            str(output_file),
            "-m",
            spec.model,
            "-s",
            "read-only",
            "-c",
            'approval_policy="never"',
        ]
        if spec.effort:
            cmd.extend(["-c", f'model_reasoning_effort="{spec.effort}"'])
        cmd.append("-")
        return cmd, effective_prompt.encode("utf-8")

    raise UserInputError(f"不支持的 Agent：{spec.name}")


def _safe_int(value: Any, default: int = -1) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _fence_for(text: str, lang: str = "") -> tuple[str, str]:
    longest = 0
    current = 0
    for ch in text:
        if ch == "`":
            current += 1
            if current > longest:
                longest = current
        else:
            current = 0
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}", fence


def _append_fenced_block(lines: list[str], text: str, lang: str = "") -> None:
    open_f, close_f = _fence_for(text, lang)
    lines.append(open_f)
    lines.append(text)
    lines.append(close_f)


def _truncate_block(text: str, limit: int = 4000) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...（已截断，总长 {len(text)} 字符）"


def _format_json(value: Any, limit: int = 2000) -> str:
    try:
        rendered = json.dumps(value, ensure_ascii=False, indent=2)
    except TypeError:
        rendered = str(value)
    return _truncate_block(rendered, limit)


def parse_jsonl_bytes(raw_bytes: bytes) -> tuple[list[dict[str, Any]], int]:
    """严格按 LF 字节切分，避免合法 JSON 中的 U+2028/U+2029 被 splitlines 拆断。"""
    events: list[dict[str, Any]] = []
    bad_lines = 0
    for raw_line in raw_bytes.split(b"\n"):
        line = raw_line.rstrip(b"\r").strip()
        if not line:
            continue
        text = line.decode("utf-8", errors="replace")
        if not text.startswith("{"):
            bad_lines += 1
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            bad_lines += 1
            continue
        if isinstance(obj, dict):
            events.append(obj)
        else:
            bad_lines += 1
    return events, bad_lines


def extract_agy_transcript(
    raw_bytes: bytes, spec: AgentSpec
) -> tuple[str, str, dict[str, Any]]:
    """返回 (final_output, transcript_markdown, meta)。"""
    events, bad_lines = parse_jsonl_bytes(raw_bytes)
    lines: list[str] = [
        f"# agy 对话过程（{spec.model}{f' / {spec.effort}' if spec.effort else ''}，只读模式）",
        "",
    ]

    step_order: list[int] = []
    step_data: dict[int, dict[str, Any]] = {}
    final_response = ""
    has_result = False
    result_meta: dict[str, Any] = {}
    init_permission_mode = ""

    for ev in events:
        kind = ev.get("event")
        if kind == "init":
            init_info = ev.get("init") or {}
            init_permission_mode = str(init_info.get("permission_mode", ""))
            lines.append(f"- 会话 ID：`{ev.get('conversation_id', '')}`")
            lines.append(f"- 实际模型：`{init_info.get('model', spec.model)}`")
            lines.append(f"- 权限模式：`{init_permission_mode}`")
            lines.append("")
        elif kind == "step_update":
            su = ev.get("step_update") or {}
            idx = _safe_int(su.get("step_index"), len(step_order))
            if idx not in step_data:
                step_order.append(idx)
                step_data[idx] = {
                    "step_type": str(su.get("step_type") or ""),
                    "state": str(su.get("state") or ""),
                    "text_parts": [],
                    "thinking_parts": [],
                    "error_parts": [],
                    "tool_name": str(su.get("tool_name") or ""),
                    "tool_info": None,
                }
            entry = step_data[idx]
            if su.get("step_type"):
                entry["step_type"] = str(su["step_type"])
            if su.get("state"):
                entry["state"] = str(su["state"])
            if su.get("text_delta"):
                entry["text_parts"].append(str(su["text_delta"]))
            if su.get("thinking_delta"):
                entry["thinking_parts"].append(str(su["thinking_delta"]))
            if su.get("error_message") or su.get("error"):
                entry["error_parts"].append(str(su.get("error_message") or su.get("error")))
            if su.get("tool_name"):
                entry["tool_name"] = str(su["tool_name"])
            if su.get("tool_info"):
                entry["tool_info"] = su["tool_info"]
        elif kind == "result":
            has_result = True
            res = ev.get("result") or {}
            result_meta = res
            if isinstance(res.get("response"), str):
                final_response = res["response"].strip()

    agent_texts: list[str] = []
    for idx in step_order:
        entry = step_data[idx]
        stype = entry["step_type"]
        if stype == "user_input":
            continue
        thinking = "".join(entry["thinking_parts"]).strip()
        text = "".join(entry["text_parts"]).strip()
        err_msg = "\n".join(entry["error_parts"]).strip()
        if thinking:
            lines.append(f"## Step {idx}：思考过程")
            lines.append("")
            lines.append(_truncate_block(thinking, 6000))
            lines.append("")
        if stype == "agent_response" and text:
            agent_texts.append(text)
            lines.append(f"## Step {idx}：Agent 回复")
            lines.append("")
            lines.append(text)
            lines.append("")
        elif stype == "error_message" or err_msg:
            lines.append(f"## Step {idx}：错误信息")
            lines.append("")
            _append_fenced_block(lines, _truncate_block(err_msg or text or "(空错误)"), "text")
            lines.append("")
        elif stype == "tool":
            tinfo = entry["tool_info"] if isinstance(entry["tool_info"], dict) else {}
            tname = entry["tool_name"] or str(tinfo.get("name", "tool"))
            lines.append(f"## Step {idx}：工具调用 `{tname}`（{entry['state']}）")
            lines.append("")
            if tinfo.get("parameters") is not None:
                lines.append("参数：")
                _append_fenced_block(lines, _format_json(tinfo["parameters"]), "json")
            if tinfo.get("output") is not None:
                lines.append("输出：")
                _append_fenced_block(lines, _truncate_block(str(tinfo["output"])), "text")
            elif tinfo.get("result") is not None:
                lines.append("结果：")
                _append_fenced_block(lines, _truncate_block(str(tinfo["result"])), "text")
            if tinfo.get("error"):
                lines.append("错误：")
                _append_fenced_block(lines, _format_json(tinfo["error"]), "json")
            lines.append("")

    if has_result:
        usage = result_meta.get("usage") or {}
        lines.append("## 结束统计")
        lines.append("")
        lines.append(f"- 状态：`{result_meta.get('status', '')}`")
        if result_meta.get("finished_reason"):
            lines.append(f"- 结束原因：`{result_meta['finished_reason']}`")
        if result_meta.get("error"):
            lines.append(f"- 错误详情：`{result_meta['error']}`")
        if result_meta.get("num_turns") is not None:
            lines.append(f"- 轮次：{result_meta['num_turns']}")
        if usage:
            lines.append(f"- Token 统计：`{json.dumps(usage, ensure_ascii=False)}`")
        if result_meta.get("denied_actions"):
            lines.append(
                f"- 被拦截操作：`{json.dumps(result_meta['denied_actions'], ensure_ascii=False)}`"
            )
        lines.append("")

    result_status = str(result_meta.get("status", "")) if has_result else ""
    is_error = (not has_result) or (result_status.upper() != "SUCCESS")
    if not final_response and agent_texts:
        final_response = agent_texts[-1]
    if is_error and final_response:
        final_response = f"（注意：本次运行未正常结束，以下为中断前已生成的中间内容）\n\n{final_response}"

    meta = {
        "has_terminal_event": has_result,
        "is_error": is_error,
        "result_status": result_status or ("missing_result" if not has_result else ""),
        "result_error": str(result_meta.get("error") or ""),
        "denied_actions": result_meta.get("denied_actions") or [],
        "permission_mode": init_permission_mode,
        "bad_lines": bad_lines,
    }
    return final_response, "\n".join(lines).rstrip() + "\n", meta


def extract_claude_transcript(
    raw_bytes: bytes, spec: AgentSpec
) -> tuple[str, str, dict[str, Any]]:
    """返回 (final_output, transcript_markdown, meta)。"""
    events, bad_lines = parse_jsonl_bytes(raw_bytes)
    lines: list[str] = [
        f"# claude 对话过程（{spec.model}{f' / {spec.effort}' if spec.effort else ''}，只读模式）",
        "",
    ]

    final_response = ""
    assistant_texts: list[str] = []
    has_result = False
    result_meta: dict[str, Any] = {}
    init_permission_mode = ""
    step_no = 0

    for ev in events:
        etype = ev.get("type")
        if etype == "system" and ev.get("subtype") == "init":
            init_permission_mode = str(ev.get("permissionMode", ""))
            lines.append(f"- 会话 ID：`{ev.get('session_id', '')}`")
            lines.append(f"- 实际模型：`{ev.get('model', spec.model)}`")
            lines.append(f"- 权限模式：`{init_permission_mode}`")
            lines.append("")
        elif etype == "assistant":
            msg = ev.get("message") or {}
            content = msg.get("content") or []
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "thinking":
                    ttext = str(block.get("thinking", "")).strip()
                    if ttext:
                        step_no += 1
                        lines.append(f"## Step {step_no}：思考过程")
                        lines.append("")
                        lines.append(_truncate_block(ttext, 6000))
                        lines.append("")
                elif btype == "text":
                    text = str(block.get("text", "")).strip()
                    if text:
                        step_no += 1
                        assistant_texts.append(text)
                        lines.append(f"## Step {step_no}：Agent 回复")
                        lines.append("")
                        lines.append(text)
                        lines.append("")
                elif btype == "tool_use":
                    step_no += 1
                    tname = block.get("name", "tool")
                    lines.append(f"## Step {step_no}：工具调用 `{tname}`")
                    lines.append("")
                    _append_fenced_block(lines, _format_json(block.get("input", {})), "json")
                    lines.append("")
        elif etype == "user":
            msg = ev.get("message") or {}
            content = msg.get("content") or []
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        step_no += 1
                        is_err = block.get("is_error", False)
                        lines.append(
                            f"## Step {step_no}：工具返回（{'error' if is_err else 'ok'}）"
                        )
                        lines.append("")
                        raw_c = block.get("content", "")
                        if isinstance(raw_c, list):
                            rendered = "\n".join(
                                str(item.get("text", item)) if isinstance(item, dict) else str(item)
                                for item in raw_c
                            )
                        else:
                            rendered = str(raw_c)
                        _append_fenced_block(lines, _truncate_block(rendered), "text")
                        lines.append("")
        elif etype == "result":
            has_result = True
            result_meta = ev
            if isinstance(ev.get("result"), str):
                final_response = ev["result"].strip()
            lines.append("## 结束统计")
            lines.append("")
            lines.append(f"- 状态：`{ev.get('subtype', '')}`（is_error={ev.get('is_error')}）")
            if ev.get("num_turns") is not None:
                lines.append(f"- 轮次：{ev['num_turns']}")
            if ev.get("usage"):
                lines.append(f"- Token 统计：`{json.dumps(ev['usage'], ensure_ascii=False)}`")
            if ev.get("permission_denials"):
                lines.append(
                    f"- 被拦截操作：`{json.dumps(ev['permission_denials'], ensure_ascii=False)}`"
                )
            lines.append("")

    subtype = str(result_meta.get("subtype", "")) if has_result else ""
    is_error = (not has_result) or bool(result_meta.get("is_error")) or (subtype != "success")
    if not final_response and assistant_texts:
        final_response = assistant_texts[-1]
    if is_error and final_response:
        final_response = f"（注意：本次运行未正常结束，以下为中断前已生成的中间内容）\n\n{final_response}"

    meta = {
        "has_terminal_event": has_result,
        "is_error": is_error,
        "result_status": subtype or ("missing_result" if not has_result else ""),
        "result_error": str(result_meta.get("result") or "") if is_error else "",
        "denied_actions": result_meta.get("permission_denials") or [],
        "permission_mode": init_permission_mode,
        "bad_lines": bad_lines,
    }
    return final_response, "\n".join(lines).rstrip() + "\n", meta


def extract_codex_transcript(
    raw_bytes: bytes, output_file: Path, spec: AgentSpec
) -> tuple[str, str, dict[str, Any]]:
    """返回 (final_output, transcript_markdown, meta)。"""
    events, bad_lines = parse_jsonl_bytes(raw_bytes)
    lines: list[str] = [
        f"# codex 对话过程（{spec.model}{f' / {spec.effort}' if spec.effort else ''}，只读模式）",
        "",
    ]

    agent_messages: list[str] = []
    started_items: dict[str, dict[str, Any]] = {}
    completed_ids: set[str] = set()
    turn_completed = False
    turn_failed_msg = ""
    top_errors: list[str] = []
    step_no = 0

    for ev in events:
        etype = ev.get("type")
        if etype == "thread.started":
            lines.append(f"- 线程 ID：`{ev.get('thread_id', '')}`")
            lines.append("")
        elif etype == "item.started":
            item = ev.get("item") or {}
            item_id = str(item.get("id", ""))
            if item_id:
                started_items[item_id] = item
        elif etype == "item.completed":
            item = ev.get("item") or {}
            item_id = str(item.get("id", ""))
            if item_id:
                completed_ids.add(item_id)
            itype = str(item.get("type", ""))
            if itype == "reasoning":
                text = str(item.get("text", "")).strip()
                if text:
                    step_no += 1
                    lines.append(f"## Step {step_no}：思考过程")
                    lines.append("")
                    lines.append(_truncate_block(text, 6000))
                    lines.append("")
            elif itype == "agent_message":
                text = str(item.get("text", "")).strip()
                if text:
                    step_no += 1
                    agent_messages.append(text)
                    lines.append(f"## Step {step_no}：Agent 回复")
                    lines.append("")
                    lines.append(text)
                    lines.append("")
            elif itype == "command_execution":
                step_no += 1
                cmd_str = str(item.get("command", ""))
                exit_code = item.get("exit_code")
                lines.append(f"## Step {step_no}：命令执行（exit_code={exit_code}）")
                lines.append("")
                _append_fenced_block(lines, cmd_str, "bash")
                out = str(item.get("aggregated_output", "")).strip()
                if out:
                    lines.append("输出：")
                    _append_fenced_block(lines, _truncate_block(out), "text")
                lines.append("")
            else:
                step_no += 1
                lines.append(f"## Step {step_no}：事件 `{itype}`")
                lines.append("")
                _append_fenced_block(lines, _format_json(item), "json")
                lines.append("")
        elif etype == "turn.completed":
            turn_completed = True
            usage = ev.get("usage") or {}
            lines.append("## 结束统计")
            lines.append("")
            lines.append("- 状态：`turn.completed`")
            if usage:
                lines.append(f"- Token 统计：`{json.dumps(usage, ensure_ascii=False)}`")
            lines.append("")
        elif etype == "turn.failed":
            err = ev.get("error") or ev.get("message") or ev
            turn_failed_msg = (
                str(err.get("message", err)) if isinstance(err, dict) else str(err)
            )
            lines.append("## 结束统计")
            lines.append("")
            lines.append("- 状态：`turn.failed`")
            _append_fenced_block(lines, _truncate_block(turn_failed_msg), "text")
            lines.append("")
        elif etype == "error":
            msg = str(ev.get("message") or ev.get("error") or ev)
            top_errors.append(msg)
            step_no += 1
            lines.append(f"## Step {step_no}：错误事件")
            lines.append("")
            _append_fenced_block(lines, _truncate_block(msg), "text")
            lines.append("")

    unfinished = [
        item for item_id, item in started_items.items() if item_id not in completed_ids
    ]
    if unfinished:
        lines.append("## 未完成操作")
        lines.append("")
        _append_fenced_block(lines, _format_json(unfinished), "json")
        lines.append("")

    is_error = bool(turn_failed_msg) or (not turn_completed)
    final_response = ""
    if output_file.exists():
        final_response = output_file.read_text(encoding="utf-8", errors="replace").strip()
    if not final_response and not is_error and agent_messages:
        final_response = agent_messages[-1]
    elif not final_response and is_error and agent_messages:
        final_response = (
            f"（注意：本次运行未正常结束，以下为中断前已生成的中间内容）\n\n{agent_messages[-1]}"
        )

    err_summary = turn_failed_msg or ("; ".join(top_errors) if top_errors else "")
    meta = {
        "has_terminal_event": turn_completed or bool(turn_failed_msg),
        "is_error": is_error,
        "result_status": "turn.failed"
        if turn_failed_msg
        else ("turn.completed" if turn_completed else "missing_turn_completed"),
        "result_error": err_summary,
        "denied_actions": [],
        "permission_mode": "read-only",
        "bad_lines": bad_lines,
    }
    return final_response, "\n".join(lines).rstrip() + "\n", meta


def excerpt_text(text: str, limit: int = 600) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[-limit:]


async def terminate_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return

    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return

    try:
        await asyncio.wait_for(proc.wait(), timeout=5.0)
        return
    except asyncio.TimeoutError:
        pass

    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return

    try:
        await asyncio.wait_for(proc.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        pass


def resolve_rex_binary() -> str | None:
    search_path = os.pathsep.join(
        [*[str(d) for d in EXTRA_BIN_DIRS if d.exists()], os.environ.get("PATH", "")]
    )
    found = shutil.which("rex", path=search_path)
    if found:
        return found
    for candidate in REX_FALLBACK_PATHS:
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        except OSError:
            continue
    return None


def detect_rex_context(explicit: bool = False) -> tuple[str | None, str | None, str]:
    """检测本机活跃 Rex 服务，返回 (rex_binary, session_id, error_reason)。"""
    if not explicit and not os.environ.get("REX_BLOCK") and not os.environ.get("REX_SERVER"):
        # 非 Rex 终端内且未显式指定 --runner rex 时仍允许非自启动探测已运行的本地 server
        pass
    rex_bin = resolve_rex_binary()
    if not rex_bin:
        return None, None, "未找到 rex 可执行文件"
    try:
        proc = subprocess.run(
            [rex_bin, "--autostart=false", "whoami", "--json"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit_code={proc.returncode}"
            return None, None, f"rex whoami 失败：{detail}"
        data = json.loads(proc.stdout.strip())
        session_id = str(data.get("session_id") or "").strip()
        if not session_id:
            return None, None, "rex whoami 未返回 session_id"
        return rex_bin, session_id, ""
    except Exception as exc:
        return None, None, f"{type(exc).__name__}: {exc}"


def summarize_bg_title(tier_id: str, prompt_text: str, explicit_summary: str | None) -> str:
    raw = (explicit_summary or "").strip()
    if not raw and prompt_text:
        first_line = next((ln.strip() for ln in prompt_text.splitlines() if ln.strip()), "")
        first_line = re.sub(r"^[#>*\-\d.\s]+", "", first_line)
        first_line = re.sub(r"^(请|帮我|帮忙|对|针对)\s*", "", first_line)
        first_line = re.split(r"[。！？!?；;\n]", first_line, maxsplit=1)[0].strip()
        raw = first_line
    if not raw:
        raw = f"3top-{tier_id}"
    raw = re.sub(r"\s+", " ", raw)
    if len(raw) > 18:
        raw = raw[:18].rstrip()
    return f"BG-{raw}"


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


def close_rex_window_safe(rex_bin: str, window_id: str, session_id: str | None) -> None:
    if not window_id:
        return
    cmd = [rex_bin, "--autostart=false", "window", "close"]
    if session_id:
        cmd.extend(["-s", session_id])
    cmd.append(window_id)
    try:
        subprocess.run(cmd, capture_output=True, timeout=5)
    except Exception:
        pass


def build_rex_window_layout(
    agent_specs: list[tuple[AgentSpec, Path]],
    target_cwd: Path,
) -> dict[str, Any]:
    """构建 1 路单格、2 路左右分、3 路左一右二上下分屏布局。"""
    path_prepend = [str(d) for d in EXTRA_BIN_DIRS if d.exists()]

    def make_block(spec: AgentSpec, wrapper_file: Path) -> dict[str, Any]:
        return {
            "block": {
                "flavor": "com.superlogical.terminal.shell",
                "label": spec.name,
                "options": {
                    "command": ["bash", str(wrapper_file)],
                    "cwd": str(target_cwd),
                    "path_prepend": path_prepend,
                    "exit": {"on_completion": False},
                },
            }
        }

    nodes = [make_block(spec, wf) for spec, wf in agent_specs]
    if len(nodes) == 1:
        return nodes[0]
    if len(nodes) == 2:
        return {
            "split": {
                "direction": "horizontal",
                "ratio": 0.5,
                "before": nodes[0],
                "after": nodes[1],
            }
        }
    return {
        "split": {
            "direction": "horizontal",
            "ratio": 0.5,
            "before": nodes[0],
            "after": {
                "split": {
                    "direction": "vertical",
                    "ratio": 0.5,
                    "before": nodes[1],
                    "after": nodes[2],
                }
            },
        }
    }


def launch_rex_window_atomic(
    rex_bin: str,
    session_id: str,
    window_label: str,
    agent_specs: list[tuple[AgentSpec, Path]],
    target_cwd: Path,
) -> tuple[str, dict[str, str]]:
    payload = {
        "session_id": session_id,
        "window_label": window_label,
        "focus": False,
        "layout": build_rex_window_layout(agent_specs, target_cwd),
    }
    proc = subprocess.run(
        [rex_bin, "--autostart=false", "api", "call", "-s", session_id, "session.new_window", "-"],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit_code={proc.returncode}"
        raise UserInputError(f"Rex 原子创建审查标签页失败：{detail}")
    try:
        resp = json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        raise UserInputError(f"无法解析 Rex session.new_window 响应：{proc.stdout.strip()}") from exc
    window_id = str(resp.get("window_id") or "").strip()
    block_ids = [str(b) for b in (resp.get("block_ids") or []) if b]
    if not window_id or len(block_ids) != len(agent_specs):
        if window_id:
            close_rex_window_safe(rex_bin, window_id, session_id)
        raise UserInputError(
            f"Rex 返回窗格数与预期不符（期望 {len(agent_specs)}，实际 {len(block_ids)}）。"
        )
    block_map = {spec.name: bid for (spec, _), bid in zip(agent_specs, block_ids, strict=True)}
    return window_id, block_map


def parse_rex_wait_result(
    stdout_text: str, stderr_text: str, wait_rc: int
) -> tuple[int | None, bool]:
    """返回 (parsed_exit_code, is_timeout)。"""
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
                    return None, True
    return None, is_timeout


def cmd_stream_render(agent_name: str, events_file_str: str) -> int:
    """将三家 stream-json 原始流无损落盘，同时向 Rex 终端实时渲染人类可读进度与正文。"""
    events_path = Path(events_file_str)
    fd = os.open(events_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    seen_tools: set[Any] = set()
    need_nl = False

    def emit_line(msg: str) -> None:
        nonlocal need_nl
        if need_nl:
            sys.stdout.write("\n")
            need_nl = False
        sys.stdout.write(msg + "\n")
        sys.stdout.flush()

    def emit_delta(text: str) -> None:
        nonlocal need_nl
        sys.stdout.write(text)
        sys.stdout.flush()
        need_nl = not text.endswith("\n")

    with os.fdopen(fd, "wb") as ev_fh:
        for raw_bytes in sys.stdin.buffer:
            ev_fh.write(raw_bytes)
            ev_fh.flush()
            line = raw_bytes.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue

            if agent_name == "agy":
                kind = ev.get("event")
                if kind == "step_update":
                    su = ev.get("step_update") or {}
                    idx = su.get("step_index")
                    stype = su.get("step_type")
                    if stype == "tool" and idx not in seen_tools:
                        tname = su.get("tool_name") or (su.get("tool_info") or {}).get("name")
                        if tname:
                            seen_tools.add(idx)
                            emit_line(f"[tool] {tname}")
                    if stype == "agent_response" and su.get("text_delta"):
                        emit_delta(str(su["text_delta"]))
                    elif stype == "error_message" and (su.get("error_message") or su.get("error")):
                        emit_line(f"[error] {su.get('error_message') or su.get('error')}")
                elif kind == "result":
                    res = ev.get("result") or {}
                    emit_line(f"\n[done] status={res.get('status', '')}")
            elif agent_name == "claude":
                etype = ev.get("type")
                if etype == "assistant":
                    for blk in (ev.get("message") or {}).get("content") or []:
                        if not isinstance(blk, dict):
                            continue
                        btype = blk.get("type")
                        if btype == "tool_use":
                            tid = blk.get("id") or blk.get("name")
                            if tid not in seen_tools:
                                seen_tools.add(tid)
                                emit_line(f"[tool] {blk.get('name', 'tool')}")
                        elif btype == "thinking":
                            t = str(blk.get("thinking", "")).strip()
                            if t:
                                first = t.splitlines()[0][:120]
                                emit_line(f"[thinking] {first}")
                        elif btype == "text":
                            t = str(blk.get("text", "")).strip()
                            if t:
                                emit_line(t)
                elif etype == "result":
                    emit_line(f"[done] subtype={ev.get('subtype', '')} is_error={ev.get('is_error', False)}")
            elif agent_name == "codex":
                etype = ev.get("type")
                if etype == "item.completed":
                    item = ev.get("item") or {}
                    itype = item.get("type")
                    if itype == "command_execution":
                        cmd_str = str(item.get("command", "")).strip()[:120]
                        emit_line(f"[cmd rc={item.get('exit_code')}] {cmd_str}")
                    elif itype == "reasoning":
                        t = str(item.get("text", "")).strip()
                        if t:
                            emit_line(f"[thinking] {t.splitlines()[0][:120]}")
                    elif itype == "agent_message":
                        t = str(item.get("text", "")).strip()
                        if t:
                            emit_line(t)
                elif etype == "error":
                    emit_line(f"[error] {ev.get('message') or ev.get('error') or ''}")
                elif etype == "turn.completed":
                    emit_line("[done] turn.completed")
    if need_nl:
        sys.stdout.write("\n")
        sys.stdout.flush()
    return 0


def build_rex_wrapper_script(
    spec: AgentSpec,
    cmd: list[str],
    agent_cwd: Path,
    stdin_file: Path,
    events_file: Path,
    stderr_log: Path,
    next_depth: int,
) -> str:
    quoted_cmd = " ".join(shlex.quote(arg) for arg in cmd)
    extra_path = ":".join(str(p) for p in EXTRA_BIN_DIRS)
    strip_exact = " ".join(sorted(STRIP_ENV_EXACT))
    prefix_regex = "|".join(STRIP_ENV_PREFIXES)
    header = f"[3top-cocheck] agent={spec.name} model={spec.model} effort={spec.effort or '-'} (readonly)"
    renderer_cmd = " ".join(
        shlex.quote(x)
        for x in [
            "uv",
            "run",
            "--script",
            "--python",
            "3.13",
            str(SCRIPT_PATH),
            "stream-render",
            spec.name,
            str(events_file),
        ]
    )
    return "\n".join(
        [
            "#!/usr/bin/env bash",
            "set -uo pipefail",
            "umask 077",
            f'export PATH={shlex.quote(extra_path)}"${{PATH:+:$PATH}}"',
            f"unset {strip_exact}",
            f"while IFS= read -r _v; do unset \"$_v\"; done < <(compgen -e | grep -E {shlex.quote('^(' + prefix_regex + ')')} || true)",
            f"export {DEPTH_ENV_VAR}={next_depth}",
            f"export {COWORK_DEPTH_ENV_VAR}=2",
            f"cd {shlex.quote(str(agent_cwd))} || exit 1",
            f"printf '%s\\n' {shlex.quote(header)}",
            "printf '%s\\n' '------------------------------------------------------------'",
            f"{quoted_cmd} < {shlex.quote(str(stdin_file))} 2> {shlex.quote(str(stderr_log))} | {renderer_cmd}",
            'ps=("${PIPESTATUS[@]}")',
            'rc="${ps[0]}"; ren_rc="${ps[1]:-0}"',
            'if [ "$rc" -eq 0 ] && [ "$ren_rc" -ne 0 ]; then rc="$ren_rc"; fi',
            f"printf '\\n[3top-cocheck] finished agent=%s exit_code=%s\\n' {shlex.quote(spec.name)} \"$rc\"",
            'exit "$rc"',
            "",
        ]
    )


async def run_single_agent(
    spec: AgentSpec,
    agent_cwd: Path,
    prompt_text: str,
    run_dir: Path,
    timeout_seconds: int,
    env: dict[str, str],
    rex_block_id: str | None = None,
    rex_bin: str | None = None,
    rex_session_id: str | None = None,
) -> AgentResult:
    output_file = run_dir / f"{spec.name}.md"
    transcript_file = run_dir / f"{spec.name}.transcript.md"
    events_file = run_dir / f"{spec.name}.events.jsonl"
    stderr_log = run_dir / f"{spec.name}.stderr.log"

    binary = resolve_binary(spec.name, env)
    if not binary:
        msg = f"未找到可执行文件：{spec.name}"
        write_private_text(stderr_log, msg + "\n")
        write_private_text(events_file, "")
        write_private_text(transcript_file, f"# {spec.name} 对话过程\n\n{msg}\n")
        write_private_text(output_file, "")
        return AgentResult(
            agent=spec.name,
            model=spec.model,
            effort=spec.effort,
            cwd=str(agent_cwd),
            command=[],
            status="missing",
            exit_code=None,
            duration_seconds=0.0,
            output_file=str(output_file),
            transcript_file=str(transcript_file),
            events_file=str(events_file),
            stderr_log=str(stderr_log),
            error_excerpt=msg,
        )

    cmd, stdin_bytes = build_agent_command(
        spec=spec,
        binary=binary,
        agent_cwd=agent_cwd,
        prompt_text=prompt_text,
        output_file=output_file,
    )

    started = time.monotonic()
    proc: asyncio.subprocess.Process | None = None
    status = "ok"
    exit_code: int | None = None
    runtime_error = ""

    if rex_block_id and rex_bin:
        need_close_block = False
        try:
            wait_cmd = [
                rex_bin,
                "--autostart=false",
                "wait",
                rex_block_id,
                "--for",
                f"{timeout_seconds}s",
                "--json",
            ]
            if rex_session_id:
                wait_cmd.extend(["-s", rex_session_id])
            proc = await asyncio.create_subprocess_exec(
                *wait_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_seconds + 15
            )
            wait_rc = proc.returncode
            out_text = stdout_b.decode("utf-8", errors="replace").strip()
            err_text = stderr_b.decode("utf-8", errors="replace").strip()
            parsed_exit, is_timeout = parse_rex_wait_result(out_text, err_text, wait_rc or 0)
            if parsed_exit is not None:
                exit_code = parsed_exit
                if exit_code != 0:
                    status = "failed"
            elif is_timeout:
                status = "timeout"
                exit_code = wait_rc
                need_close_block = True
            else:
                exit_code = wait_rc
                if wait_rc != 0:
                    status = "failed"
                    if err_text:
                        runtime_error = err_text
        except asyncio.TimeoutError:
            status = "timeout"
            need_close_block = True
            if proc is not None and proc.returncode is None:
                await terminate_process_group(proc)
        except asyncio.CancelledError:
            status = "cancelled"
            need_close_block = True
            if proc is not None and proc.returncode is None:
                await terminate_process_group(proc)
        except Exception as exc:
            status = "failed"
            runtime_error = f"{type(exc).__name__}: {exc}"
            need_close_block = True
            if proc is not None and proc.returncode is None:
                await terminate_process_group(proc)
        finally:
            if need_close_block:
                await asyncio.to_thread(
                    close_rex_block_safe, rex_bin, rex_block_id, rex_session_id
                )
    else:
        events_fd = os.open(events_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        stderr_fd = os.open(stderr_log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)

        try:
            with os.fdopen(events_fd, "wb") as ev_fh, os.fdopen(stderr_fd, "wb") as err_fh:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(agent_cwd),
                    env=env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=ev_fh,
                    stderr=err_fh,
                    start_new_session=True,
                )
                if proc.stdin is not None:
                    try:
                        proc.stdin.write(stdin_bytes)
                        await proc.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        proc.stdin.close()
                        try:
                            await proc.stdin.wait_closed()
                        except (BrokenPipeError, ConnectionResetError):
                            pass

                try:
                    exit_code = await asyncio.wait_for(proc.wait(), timeout=timeout_seconds)
                    if exit_code != 0:
                        status = "failed"
                except asyncio.TimeoutError:
                    status = "timeout"
                    await terminate_process_group(proc)
                    exit_code = proc.returncode
                except asyncio.CancelledError:
                    status = "cancelled"
                    await terminate_process_group(proc)
                    exit_code = proc.returncode
        except Exception as exc:
            status = "failed"
            runtime_error = f"{type(exc).__name__}: {exc}"
            if proc is not None and proc.returncode is None:
                await terminate_process_group(proc)
                exit_code = proc.returncode

    duration = round(time.monotonic() - started, 2)
    raw_events = events_file.read_bytes() if events_file.exists() else b""
    stderr_text = (
        stderr_log.read_text(encoding="utf-8", errors="replace")
        if stderr_log.exists()
        else ""
    )

    warnings: list[str] = []
    result_meta: dict[str, Any] = {}
    try:
        if spec.name == "agy":
            final_text, transcript_md, result_meta = extract_agy_transcript(raw_events, spec)
            write_private_text(output_file, final_text + ("\n" if final_text else ""))
        elif spec.name == "claude":
            final_text, transcript_md, result_meta = extract_claude_transcript(raw_events, spec)
            write_private_text(output_file, final_text + ("\n" if final_text else ""))
        else:
            final_text, transcript_md, result_meta = extract_codex_transcript(
                raw_events, output_file, spec
            )
            if not output_file.exists() or not output_file.read_text(
                encoding="utf-8", errors="replace"
            ).strip():
                write_private_text(output_file, final_text + ("\n" if final_text else ""))
            else:
                os.chmod(output_file, 0o600)
        write_private_text(transcript_file, transcript_md)
    except Exception as exc:
        warnings.append(f"事件流解析异常（已保留原始 events.jsonl）：{type(exc).__name__}: {exc}")
        if not transcript_file.exists():
            write_private_text(
                transcript_file,
                f"# {spec.name} 对话过程\n\n事件流解析失败：{exc}\n",
            )
        if not output_file.exists():
            write_private_text(output_file, "")

    if result_meta.get("bad_lines"):
        warnings.append(f"事件流中跳过 {result_meta['bad_lines']} 行非 JSON 或损坏记录")

    if status == "ok" and result_meta.get("is_error"):
        status = "failed"
        warnings.append(
            f"结构化结果未正常完成：{result_meta.get('result_status')}"
            + (
                f"（{result_meta['result_error']}）"
                if result_meta.get("result_error")
                else ""
            )
        )

    denied = result_meta.get("denied_actions") or []
    if denied:
        warnings.append(f"存在被权限拦截的操作：{json.dumps(denied, ensure_ascii=False)}")
        if status == "ok":
            status = "warn"

    if (
        spec.name == "claude"
        and result_meta.get("permission_mode")
        and result_meta["permission_mode"] != "dontAsk"
    ):
        warnings.append(f"实际权限模式为 {result_meta['permission_mode']}（预期 dontAsk）")

    err_excerpt: str | None = None
    if runtime_error:
        err_excerpt = runtime_error
    elif status == "timeout":
        err_excerpt = f"执行超时（超过 {timeout_seconds} 秒）。" + excerpt_text(stderr_text, 400)
    elif status == "cancelled":
        err_excerpt = "运行被外部信号中止，已落盘中断前的事件流与日志。"
    elif status not in ("ok", "warn"):
        err_excerpt = (
            str(result_meta.get("result_error") or "").strip()
            or excerpt_text(stderr_text)
            or f"状态异常：{result_meta.get('result_status', status)}"
        )

    return AgentResult(
        agent=spec.name,
        model=spec.model,
        effort=spec.effort,
        cwd=str(agent_cwd),
        command=cmd,
        status=status,
        exit_code=exit_code,
        duration_seconds=duration,
        output_file=str(output_file),
        transcript_file=str(transcript_file),
        events_file=str(events_file),
        stderr_log=str(stderr_log),
        warnings=warnings or None,
        error_excerpt=err_excerpt,
    )


def compute_overall_status(results: list[AgentResult]) -> str:
    good = sum(1 for r in results if r.status in ("ok", "warn"))
    if good == len(results) and results:
        return "all_ok"
    if good > 0:
        return "partial_ok"
    return "all_failed"


def render_summary_markdown(
    manifest: dict[str, Any],
    results: list[AgentResult],
    tripwire_changes: list[str],
    inline_limit: int = 8000,
) -> str:
    lines: list[str] = []
    lines.append("# 3top-cocheck 运行汇总")
    lines.append("")
    lines.append(f"- 运行目录：`{manifest['run_dir']}`")
    lines.append(f"- 档位：`{manifest['tier']}`（{manifest['tier_label']}）")
    lines.append(f"- 调度后端：`{manifest.get('runner', 'local')}`")
    if manifest.get("absent_agents"):
        lines.append(f"- 缺席 Agent：{', '.join(manifest['absent_agents'])}")
    lines.append("- 权限模式：`readonly`（只读）")
    lines.append(f"- 目标目录：`{manifest['cwd']}`")
    lines.append(f"- 整体状态：`{manifest['overall_status']}`")
    lines.append("")

    if tripwire_changes:
        lines.append("## 工作区只读绊线告警")
        lines.append("")
        lines.append("检测到只读运行前后 Git 工作区状态发生变化，请核查以下路径：")
        lines.append("")
        for item in tripwire_changes:
            lines.append(f"- `{item}`")
        lines.append("")

    lines.append("## 执行状态与归档文件")
    lines.append("")
    lines.append("| Agent | 模型 | 思考强度 | 状态 | 耗时（秒） | 对话过程 | 最终输出 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for r in results:
        effort_display = r.effort or "-"
        lines.append(
            f"| {r.agent} | {r.model} | {effort_display} | {r.status} | "
            f"{r.duration_seconds} | {r.transcript_file} | {r.output_file} |"
        )
    lines.append("")
    lines.append(
        "提示：每个 Agent 的原始结构化事件流（`*.events.jsonl`）、可读对话过程（`*.transcript.md`）"
        "与最终输出（`*.md`）均保存在上述运行目录中；主 Agent 汇报最终结论时应向用户列出这些路径。"
    )
    lines.append("")

    lines.append("## 各 Agent 最终输出")
    lines.append("")
    for r in results:
        lines.append(f"### {r.agent}（{r.model}{f' / {r.effort}' if r.effort else ''}）")
        lines.append("")
        lines.append(f"- 对话过程：`{r.transcript_file}`（原始事件流：`{r.events_file}`）")
        lines.append(f"- 最终输出：`{r.output_file}`")
        if r.warnings:
            for w in r.warnings:
                lines.append(f"- 警告：{w}")
        if r.status not in ("ok", "warn"):
            lines.append(f"- 异常状态：`{r.status}`（exit_code={r.exit_code}）")
            lines.append(f"- 完整错误日志：`{r.stderr_log}`")
            if r.error_excerpt:
                lines.append("")
                lines.append("错误摘录：")
                _append_fenced_block(lines, r.error_excerpt, "text")
        lines.append("")

        out_path = Path(r.output_file)
        content = (
            out_path.read_text(encoding="utf-8", errors="replace").strip()
            if out_path.exists()
            else ""
        )
        if not content:
            lines.append("（无正文输出，请查看对话过程或错误日志定位原因。）")
        elif len(content) > inline_limit:
            lines.append(f"（正文共 {len(content)} 字符，超出内联上限，请直接读取 `{r.output_file}` 全文。）")
        else:
            lines.append(content)
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def read_prompt_input(args: argparse.Namespace) -> str:
    if args.prompt_file:
        if args.prompt_file == "-":
            text = sys.stdin.read()
        else:
            p = Path(args.prompt_file)
            if not p.is_file():
                raise UserInputError(f"提示词文件不存在：{p}")
            text = p.read_text(encoding="utf-8")
    elif args.prompt is not None:
        text = args.prompt
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        raise UserInputError("必须通过 --prompt、--prompt-file 或 stdin 提供任务内容。")

    text = text.strip()
    if not text:
        raise UserInputError("任务内容不能为空。")
    return text


def cmd_tiers(presets: dict[str, Any]) -> int:
    default_tier = presets.get("default_tier", "norm")
    print(f"默认档位：{default_tier}（配置文件：{PRESETS_PATH}）\n")
    print("| 档位 | 中文名 | 别名 | 超时（秒） | agy | claude | codex |")
    print("| --- | --- | --- | --- | --- | --- | --- |")
    for tier_id, cfg in presets.get("tiers", {}).items():
        aliases = ", ".join(str(a) for a in cfg.get("aliases", [])) or "-"
        timeout = cfg.get("timeout_seconds", presets.get("default_timeout_seconds", 1200))
        cols = []
        for agent in ALL_AGENTS:
            acfg = cfg.get(agent, {})
            model = str(acfg.get("model", "")).strip()
            effort = str(acfg.get("effort", "")).strip()
            cols.append(f"{model} ({effort})" if effort else model)
        print(
            f"| {tier_id} | {cfg.get('label', '')} | {aliases} | {timeout} | "
            f"{cols[0]} | {cols[1]} | {cols[2]} |"
        )
    return 0


def parse_selected_agents(
    raw: str, raw_excludes: list[str] | None = None
) -> tuple[list[str], list[str]]:
    """返回 (selected_agents, absent_agents)。"""
    items = [a.strip().lower() for a in raw.split(",") if a.strip()]
    if not items:
        raise UserInputError("--agents 不能为空。")
    seen: set[str] = set()
    for a in items:
        if a not in ALL_AGENTS:
            raise UserInputError(f"不支持的 Agent '{a}'，可选：{', '.join(ALL_AGENTS)}")
        if a in seen:
            raise UserInputError(f"--agents 中存在重复项：'{a}'")
        seen.add(a)

    excluded: set[str] = set()
    for entry in raw_excludes or []:
        for token in entry.split(","):
            name = token.strip().lower()
            if not name:
                continue
            if name not in ALL_AGENTS:
                raise UserInputError(f"--exclude 中不支持的 Agent '{name}'，可选：{', '.join(ALL_AGENTS)}")
            excluded.add(name)

    selected = [a for a in items if a not in excluded]
    if not selected:
        raise UserInputError("排除缺席 Agent 后没有剩余可执行的 Agent。")
    absent = [a for a in ALL_AGENTS if a not in selected]
    return selected, absent


async def cmd_run(args: argparse.Namespace, presets: dict[str, Any]) -> int:
    current_depth = _safe_int(os.environ.get(DEPTH_ENV_VAR), 0)
    if current_depth >= 1:
        raise UserInputError(
            f"检测到嵌套递归调用（{DEPTH_ENV_VAR}={current_depth}），已拒绝再次触发 3top-cocheck。"
        )
    cowork_depth = _safe_int(os.environ.get(COWORK_DEPTH_ENV_VAR), 0)
    if cowork_depth >= 2:
        raise UserInputError(
            f"检测到已处于第 3 级 Subsession（{COWORK_DEPTH_ENV_VAR}={cowork_depth}），已拒绝继续触发 3top-cocheck。"
        )

    tier_id, tier_cfg = resolve_tier(presets, args.tier)
    prompt_text = read_prompt_input(args)
    target_cwd = Path(args.cwd).resolve()
    if not target_cwd.is_dir():
        raise UserInputError(f"目标目录不存在：{target_cwd}")

    selected_agents, absent_agents = parse_selected_agents(args.agents, args.exclude)

    specs: list[AgentSpec] = []
    for a in selected_agents:
        acfg = tier_cfg.get(a, {})
        model = str(acfg.get("model", "")).strip()
        effort = str(acfg.get("effort", "")).strip()
        if not model:
            raise UserInputError(f"档位 '{tier_id}' 中未配置 '{a}' 的模型名称。")
        specs.append(AgentSpec(name=a, model=model, effort=effort))

    if args.timeout is not None:
        if args.timeout <= 0:
            raise UserInputError("--timeout 必须是大于 0 的整数。")
        timeout_seconds = args.timeout
    else:
        timeout_seconds = int(
            tier_cfg.get("timeout_seconds", presets.get("default_timeout_seconds", 1200))
        )
        if timeout_seconds <= 0:
            raise UserInputError(f"档位 '{tier_id}' 的 timeout_seconds 必须大于 0。")

    run_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    env = build_child_env(current_depth)

    rex_ctx: tuple[str, str] | None = None
    if args.runner in ("auto", "rex"):
        rex_bin, rex_sid, rex_err = detect_rex_context(explicit=(args.runner == "rex"))
        if rex_bin and rex_sid:
            rex_ctx = (rex_bin, rex_sid)
        elif args.runner == "rex":
            raise UserInputError(f"已指定 --runner rex，但无法连接 Rex 服务（{rex_err}）。")
    active_runner = "rex" if rex_ctx is not None else "local"
    window_label = summarize_bg_title(tier_id, prompt_text, args.summary)

    if args.dry_run:
        preview_dir = (TMP_ROOT / run_id).resolve()
        preview = {
            "tier": tier_id,
            "tier_label": tier_cfg.get("label", tier_id),
            "runner": active_runner,
            "window_label": window_label if active_runner == "rex" else "",
            "mode": "readonly",
            "cwd": str(target_cwd),
            "timeout_seconds": timeout_seconds,
            "absent_agents": absent_agents,
            "agents": [],
        }
        for spec in specs:
            binary = resolve_binary(spec.name, env) or f"<missing:{spec.name}>"
            cmd, _ = build_agent_command(
                spec, binary, target_cwd, "<PROMPT>", preview_dir / f"{spec.name}.md"
            )
            preview["agents"].append(
                {
                    "agent": spec.name,
                    "model": spec.model,
                    "effort": spec.effort,
                    "cwd": str(target_cwd),
                    "command": cmd,
                }
            )
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return 0

    run_dir = ensure_private_run_dir(run_id)
    write_private_text(run_dir / "prompt.txt", prompt_text + "\n")

    manifest: dict[str, Any] = {
        "run_id": run_id,
        "run_dir": str(run_dir),
        "tier": tier_id,
        "tier_label": tier_cfg.get("label", tier_id),
        "runner": active_runner,
        "mode": "readonly",
        "cwd": str(target_cwd),
        "timeout_seconds": timeout_seconds,
        "agents": selected_agents,
        "absent_agents": absent_agents,
        "overall_status": "running",
    }
    write_private_text(
        run_dir / "manifest.json",
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
    )

    before_snapshot = await asyncio.to_thread(git_status_snapshot, target_cwd, env)

    rex_window_id = ""
    rex_block_map: dict[str, str] = {}
    try:
        if rex_ctx is not None:
            rex_bin, rex_session_id = rex_ctx
            launch_items: list[tuple[AgentSpec, Path]] = []
            for spec in specs:
                binary = resolve_binary(spec.name, env)
                if not binary:
                    continue
                output_file = run_dir / f"{spec.name}.md"
                events_file = run_dir / f"{spec.name}.events.jsonl"
                stderr_log = run_dir / f"{spec.name}.stderr.log"
                stdin_file = run_dir / f"{spec.name}.stdin.txt"
                wrapper_file = run_dir / f"{spec.name}.run.sh"
                cmd, stdin_bytes = build_agent_command(
                    spec=spec,
                    binary=binary,
                    agent_cwd=target_cwd,
                    prompt_text=prompt_text,
                    output_file=output_file,
                )
                write_private_bytes(stdin_file, stdin_bytes)
                write_private_text(
                    wrapper_file,
                    build_rex_wrapper_script(
                        spec=spec,
                        cmd=cmd,
                        agent_cwd=target_cwd,
                        stdin_file=stdin_file,
                        events_file=events_file,
                        stderr_log=stderr_log,
                        next_depth=current_depth + 1,
                    ),
                )
                os.chmod(wrapper_file, 0o700)
                launch_items.append((spec, wrapper_file))
            if launch_items:
                try:
                    rex_window_id, rex_block_map = launch_rex_window_atomic(
                        rex_bin=rex_bin,
                        session_id=rex_session_id,
                        window_label=window_label,
                        agent_specs=launch_items,
                        target_cwd=target_cwd,
                    )
                    manifest["rex_window_id"] = rex_window_id
                    manifest["rex_window_label"] = window_label
                    manifest["rex_blocks"] = rex_block_map
                    write_private_text(
                        run_dir / "manifest.json",
                        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                    )
                except UserInputError:
                    if args.runner == "rex":
                        raise
                    rex_ctx = None
                    active_runner = "local"
                    manifest["runner"] = "local"
                    write_private_text(
                        run_dir / "manifest.json",
                        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                    )

        loop = asyncio.get_running_loop()
        tasks = [
            asyncio.create_task(
                run_single_agent(
                    spec=spec,
                    agent_cwd=target_cwd,
                    prompt_text=prompt_text,
                    run_dir=run_dir,
                    timeout_seconds=timeout_seconds,
                    env=env,
                    rex_block_id=rex_block_map.get(spec.name),
                    rex_bin=rex_ctx[0] if rex_ctx else None,
                    rex_session_id=rex_ctx[1] if rex_ctx else None,
                )
            )
            for spec in specs
        ]

        signal_fired = False

        def _on_signal() -> None:
            nonlocal signal_fired
            if signal_fired:
                return
            signal_fired = True
            for t in tasks:
                if not t.done():
                    t.cancel()

        installed_signals: list[signal.Signals] = []
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _on_signal)
                installed_signals.append(sig)
            except (NotImplementedError, RuntimeError):
                pass

        try:
            raw_results = await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            for sig in installed_signals:
                loop.remove_signal_handler(sig)

        results: list[AgentResult] = []
        for spec, item in zip(specs, raw_results, strict=True):
            if isinstance(item, AgentResult):
                results.append(item)
            else:
                results.append(
                    AgentResult(
                        agent=spec.name,
                        model=spec.model,
                        effort=spec.effort,
                        cwd=str(target_cwd),
                        command=[],
                        status="failed",
                        exit_code=None,
                        duration_seconds=0.0,
                        output_file=str(run_dir / f"{spec.name}.md"),
                        transcript_file=str(run_dir / f"{spec.name}.transcript.md"),
                        events_file=str(run_dir / f"{spec.name}.events.jsonl"),
                        stderr_log=str(run_dir / f"{spec.name}.stderr.log"),
                        error_excerpt=f"未捕获异常：{type(item).__name__}: {item}",
                    )
                )

        after_snapshot = await asyncio.to_thread(git_status_snapshot, target_cwd, env)
        tripwire_changes = diff_git_snapshots(before_snapshot, after_snapshot)

        manifest["overall_status"] = compute_overall_status(results)
        manifest["tripwire_changes"] = tripwire_changes

        write_private_text(
            run_dir / "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        )

        summary_payload = {
            "manifest": manifest,
            "results": [asdict(r) for r in results],
        }
        write_private_text(
            run_dir / "summary.json",
            json.dumps(summary_payload, ensure_ascii=False, indent=2) + "\n",
        )

        summary_md = render_summary_markdown(manifest, results, tripwire_changes)
        write_private_text(run_dir / "summary.md", summary_md)

        if args.json:
            print(json.dumps(summary_payload, ensure_ascii=False, indent=2))
        else:
            print(summary_md)

        return 0 if manifest["overall_status"] != "all_failed" else 1
    finally:
        if rex_ctx is not None and rex_window_id and not args.keep_rex_window:
            close_rex_window_safe(rex_ctx[0], rex_window_id, rex_ctx[1])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_agents.py",
        description="并发运行 Antigravity、Claude Code 和 Codex 执行只读审查并归档过程与结果。",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_run = sub.add_parser("run", help="并发执行只读任务")
    p_run.add_argument(
        "-t",
        "--tier",
        default=None,
        help="档位：ext/极致、pro/高级、norm/普通（默认读取 presets.toml）",
    )
    prompt_group = p_run.add_mutually_exclusive_group()
    prompt_group.add_argument("-p", "--prompt", default=None, help="直接传入任务提示词")
    prompt_group.add_argument(
        "-f", "--prompt-file", default=None, help="从文件读取任务提示词（传 - 表示从 stdin 读取）"
    )
    p_run.add_argument("-C", "--cwd", default=".", help="目标工作目录，默认为当前目录")
    p_run.add_argument(
        "--agents",
        default=",".join(ALL_AGENTS),
        help="指定运行的 Agent 子集，逗号分隔（默认 agy,claude,codex）",
    )
    p_run.add_argument(
        "-x",
        "--exclude",
        action="append",
        default=[],
        help="指定缺席（跳过）的 Agent，支持逗号分隔或重复传入（如 --exclude codex）",
    )
    p_run.add_argument("--timeout", type=int, default=None, help="单个 Agent 超时秒数（必须大于 0）")
    p_run.add_argument(
        "--runner",
        choices=["auto", "rex", "local"],
        default="auto",
        help="执行后端：auto（Rex 可用时自动用 Rex 后台分屏调度）、rex 或 local",
    )
    p_run.add_argument(
        "--summary",
        default=None,
        help="Rex 后台标签页任务概要，自动格式化为 BG-<概要>",
    )
    p_run.add_argument(
        "--keep-rex-window",
        action="store_true",
        help="通过 Rex 调度并在运行结束后保留临时审查标签页（默认无论成败均自动关闭）",
    )
    p_run.add_argument("--dry-run", action="store_true", help="仅打印解析后的命令与配置，不实际执行")
    p_run.add_argument("--json", action="store_true", help="以 JSON 格式输出汇总结果")

    sub.add_parser("tiers", help="查看当前 presets.toml 中的三档模型、别名与超时配置")
    p_render = sub.add_parser("stream-render", help=argparse.SUPPRESS)
    p_render.add_argument("agent")
    p_render.add_argument("events_file")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.subcommand == "stream-render":
            return cmd_stream_render(args.agent, args.events_file)
        presets = load_presets()
        if args.subcommand == "tiers":
            return cmd_tiers(presets)
        if args.subcommand == "run":
            return asyncio.run(cmd_run(args, presets))
        return 2
    except UserInputError as exc:
        print(f"参数或配置错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
