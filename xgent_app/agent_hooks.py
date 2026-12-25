"""Tool permission policy engine and deterministic lifecycle hooks (PreToolUse/PostToolUse/Stop).

Permission modes:
- ``full_auto`` (default): preserves existing XGent behavior while still honoring explicit Hooks.
- ``approve_writes``: auto-allows read-only tools; requires explicit approval callback for mutating/exec tools.
- ``read_only``: auto-allows read-only tools; deterministically denies all mutating/exec tools.

Lifecycle hooks (loaded from ``hooks.json`` or ``XGENT_HOOKS_FILE``):
  JSON schema:
  {
    "PreToolUse": [{"matcher": "^(exec_command|write_file)$", "command": ["python3", "guard.py"], "timeout": 10}],
    "PostToolUse": [...],
    "Stop": [...]
  }
  Hook protocol: receives JSON payload on stdin; exit code 2 or stdout JSON
  ``{"decision": "deny", "reason": "..."}`` blocks execution cleanly and feeds
  the reason back to the model.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence

VALID_PERMISSION_MODES = frozenset({"full_auto", "approve_writes", "read_only"})

_READ_ONLY_KINDS = frozenset({
    "read", "grep", "intel", "search", "fetch",
    "memory_search", "recall_history", "load_skill",
    "browse_web", "mcp_search", "subagent_status", "ask",
})
_WRITE_KINDS = frozenset({"edit", "file", "file_base64", "memory_upsert", "memory_delete"})
_EXEC_KINDS = frozenset({"run", "shell", "stdin", "shellkill"})
_EXTERNAL_KINDS = frozenset({"mcp", "mcp_call", "sendfile", "media", "spawn_subagent", "subagent_cancel", "subagent_delete", "subagent_report"})

_DESTRUCTIVE_SHELL_RE = re.compile(
    r"(?i)(?:^|[;&|]\s*)(?:"
    r"rm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+/|"
    r"mkfs\b|dd\s+if=|shutdown\b|reboot\b|poweroff\b|"
    r"chmod\s+-R\s+777\s+/|chown\s+-R\s+\S+\s+/|"
    r"DROP\s+(?:DATABASE|TABLE)\b|git\s+push\s+--force\b|git\s+reset\s+--hard\b"
    r")"
)


def classify_tool_risk(block: Mapping[str, Any]) -> str:
    """Classify an operation block into ``read``, ``write``, ``exec``, ``external``, or ``destructive``."""
    kind = str(block.get("type") or "")
    if kind in _READ_ONLY_KINDS:
        return "read"
    if kind in _EXEC_KINDS:
        cmd = str(block.get("body") or "")
        if _DESTRUCTIVE_SHELL_RE.search(cmd):
            return "destructive"
        return "exec"
    if kind in _WRITE_KINDS:
        return "write"
    if kind in _EXTERNAL_KINDS:
        return "external"
    return "exec"


@dataclass
class HookDecision:
    allowed: bool = True
    reason: str = ""
    updated_input: Optional[Dict[str, Any]] = None
    notes: List[str] = field(default_factory=list)


@dataclass
class HookSpec:
    event: str
    command: List[str]
    matcher: Optional[str] = None
    timeout: float = 10.0
    fail_closed: bool = False


def load_hook_specs(config_path: Optional[str | Path] = None) -> Dict[str, List[HookSpec]]:
    """Load lifecycle hooks from ``config_path`` or ``XGENT_HOOKS_FILE``."""
    resolved = config_path or os.environ.get("XGENT_HOOKS_FILE")
    if not resolved:
        return {}
    path = Path(resolved)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}

    result: Dict[str, List[HookSpec]] = {}
    for event in ("PreToolUse", "PostToolUse", "Stop"):
        entries = raw.get(event)
        if not isinstance(entries, list):
            continue
        specs: List[HookSpec] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            cmd = entry.get("command")
            if isinstance(cmd, str) and cmd.strip():
                argv = ["/bin/bash", "-c", cmd]
            elif isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd):
                argv = list(cmd)
            else:
                continue
            specs.append(
                HookSpec(
                    event=event,
                    command=argv,
                    matcher=str(entry["matcher"]) if entry.get("matcher") else None,
                    timeout=max(0.5, min(60.0, float(entry.get("timeout", 10.0)))),
                    fail_closed=bool(entry.get("fail_closed", False)),
                )
            )
        if specs:
            result[event] = specs
    return result


async def run_lifecycle_hooks(
    event: str,
    payload: Mapping[str, Any],
    *,
    hooks: Optional[Mapping[str, Sequence[HookSpec]]] = None,
    config_path: Optional[str | Path] = None,
    tool_name: str = "",
) -> HookDecision:
    """Execute matching lifecycle hooks sequentially and aggregate their decision."""
    registry = hooks if hooks is not None else load_hook_specs(config_path)
    specs = list(registry.get(event) or [])
    if not specs:
        return HookDecision(allowed=True)

    decision = HookDecision(allowed=True)
    encoded = json.dumps(dict(payload), ensure_ascii=False, default=str).encode("utf-8")

    for spec in specs:
        if spec.matcher and tool_name:
            try:
                if not re.search(spec.matcher, tool_name):
                    continue
            except re.error:
                continue
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *spec.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(encoded), timeout=spec.timeout)
            out_text = (stdout or b"").decode("utf-8", errors="replace").strip()
            err_text = (stderr or b"").decode("utf-8", errors="replace").strip()

            if proc.returncode == 2:
                decision.allowed = False
                decision.reason = err_text or out_text or f"被 {event} Hook 拦截"
                return decision

            if out_text:
                try:
                    parsed = json.loads(out_text)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    if parsed.get("note"):
                        decision.notes.append(str(parsed["note"]))
                    if isinstance(parsed.get("updated_input"), dict):
                        decision.updated_input = parsed["updated_input"]
                    if str(parsed.get("decision") or "").lower() == "deny":
                        decision.allowed = False
                        decision.reason = str(parsed.get("reason") or f"被 {event} Hook 拒绝")
                        return decision
            if proc.returncode != 0 and spec.fail_closed:
                decision.allowed = False
                decision.reason = err_text or f"{event} Hook 退出码 {proc.returncode}（fail_closed）"
                return decision
        except asyncio.TimeoutError:
            if proc is not None and proc.returncode is None:
                proc.kill()
                await proc.wait()
            if spec.fail_closed:
                decision.allowed = False
                decision.reason = f"{event} Hook 执行超时（{spec.timeout}s）"
                return decision
        except Exception as exc:
            if spec.fail_closed:
                decision.allowed = False
                decision.reason = f"{event} Hook 异常: {exc}"
                return decision

    return decision


async def authorize_tool_execution(
    block: Mapping[str, Any],
    *,
    permission_mode: str = "full_auto",
    approval_callback: Optional[Callable[[Mapping[str, Any], str], Awaitable[bool]]] = None,
    hooks: Optional[Mapping[str, Sequence[HookSpec]]] = None,
    config_path: Optional[str | Path] = None,
) -> HookDecision:
    """Enforce permission mode + ``PreToolUse`` lifecycle hooks for a tool call."""
    mode = str(permission_mode or "full_auto").strip().lower()
    if mode not in VALID_PERMISSION_MODES:
        mode = "full_auto"
    risk = classify_tool_risk(block)
    tool_name = str(block.get("mcp_wire_name") or block.get("type") or "")

    # 1. Permission mode gate
    if mode == "read_only" and risk != "read":
        return HookDecision(
            allowed=False,
            reason=f"当前权限模式为 read_only，已拦截 {risk} 类操作（{tool_name}）。",
        )
    if mode == "approve_writes" and risk != "read":
        if approval_callback is None:
            return HookDecision(
                allowed=False,
                reason=f"当前权限模式为 approve_writes，{risk} 类操作（{tool_name}）需要人工确认，但未配置审批通道。",
            )
        approved = await approval_callback(block, risk)
        if not approved:
            return HookDecision(
                allowed=False,
                reason=f"用户拒绝了 {risk} 类操作（{tool_name}）。",
            )

    # 2. Deterministic PreToolUse hooks
    return await run_lifecycle_hooks(
        "PreToolUse",
        {
            "event": "PreToolUse",
            "tool": tool_name,
            "kind": str(block.get("type") or ""),
            "risk": risk,
            "path": str(block.get("path") or ""),
            "body": str(block.get("body") or "")[:4000],
        },
        hooks=hooks,
        config_path=config_path,
        tool_name=tool_name,
    )


__all__ = [
    "HookDecision",
    "HookSpec",
    "VALID_PERMISSION_MODES",
    "authorize_tool_execution",
    "classify_tool_risk",
    "load_hook_specs",
    "run_lifecycle_hooks",
]
