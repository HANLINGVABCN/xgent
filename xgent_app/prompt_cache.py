"""Anthropic Claude explicit prompt caching helpers with graceful proxy fallback.

Injects up to 4 ``cache_control: {"type": "ephemeral"}`` breakpoints into
Claude Messages API request bodies (``tools``, ``system``, and trailing
conversation prefix) while strictly respecting Anthropic API constraints:

* At most 4 ``cache_control`` breakpoints per request.
* Never attach ``cache_control`` to ``thinking`` / ``redacted_thinking`` blocks
  or empty text blocks.
* Never mutate caller-owned lists or dicts in place when cloning for breakpoints.
* Provide clean detection and stripping so third-party proxies or older gateways
  that reject ``cache_control`` or block-list ``system`` fields transparently
  degrade and retry without failing the user turn.
"""

from __future__ import annotations

import copy
import hashlib
from typing import Any, Dict, List, Optional, Tuple


CACHE_CONTROL_EPHEMERAL: Dict[str, str] = {"type": "ephemeral"}
MAX_CACHE_BREAKPOINTS = 4
_DYNAMIC_SYSTEM_MARKERS = ("\n\n【用户记忆】\n", "\n\n【动态上下文】\n")


def split_system_prompt_for_caching(system_prompt: str) -> Tuple[str, str]:
    """Split a system prompt into ``(stable_prefix, volatile_suffix)``.

    Keeping volatile sections (e.g. frequently updated user memories) after the
    cached static prefix prevents memory updates from invalidating the entire
    LLM prompt cache.
    """
    text = str(system_prompt or "")
    best_idx = -1
    for marker in _DYNAMIC_SYSTEM_MARKERS:
        pos = text.find(marker)
        if pos > 0 and (best_idx < 0 or pos < best_idx):
            best_idx = pos
    if best_idx < 0:
        return text, ""
    return text[:best_idx], text[best_idx:]

_NON_CACHEABLE_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})
_CACHEABLE_BLOCK_TYPES = frozenset({
    "text",
    "tool_use",
    "tool_result",
    "image",
    "document",
})


def _is_cacheable_block(block: Any) -> bool:
    """Return True if a Claude content block may legally carry cache_control."""
    if not isinstance(block, dict):
        return False
    block_type = block.get("type")
    if block_type in _NON_CACHEABLE_BLOCK_TYPES:
        return False
    if block_type not in _CACHEABLE_BLOCK_TYPES:
        return False
    if block_type == "text":
        return bool(str(block.get("text") or ""))
    return True


def _count_existing_breakpoints(body: Dict[str, Any]) -> int:
    count = 0
    system = body.get("system")
    if isinstance(system, list):
        count += sum(1 for item in system if isinstance(item, dict) and "cache_control" in item)
    tools = body.get("tools")
    if isinstance(tools, list):
        count += sum(1 for item in tools if isinstance(item, dict) and "cache_control" in item)
    messages = body.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                count += sum(1 for item in content if isinstance(item, dict) and "cache_control" in item)
    return count


def _find_last_cacheable_block_index(blocks: List[Any]) -> Optional[int]:
    for index in range(len(blocks) - 1, -1, -1):
        if _is_cacheable_block(blocks[index]):
            return index
    return None


def apply_claude_prompt_cache(
    body: Dict[str, Any],
    *,
    max_breakpoints: int = MAX_CACHE_BREAKPOINTS,
) -> Dict[str, Any]:
    """Attach Anthropic ephemeral prompt-cache breakpoints onto ``body``.

    Returns a state dictionary describing what was added/transformed so
    :func:`strip_claude_prompt_cache` can cleanly revert ``body`` if an upstream
    gateway rejects prompt caching.
    """
    state: Dict[str, Any] = {
        "applied": False,
        "breakpoints": 0,
        "converted_system": False,
        "original_system": None,
        "converted_message_indices": [],
    }
    if not isinstance(body, dict):
        return state

    cap = max(0, min(int(max_breakpoints), MAX_CACHE_BREAKPOINTS))
    existing = _count_existing_breakpoints(body)
    remaining = max(0, cap - existing)
    if remaining <= 0:
        return state

    added = 0

    # 1. Tools breakpoint (Anthropic cache hierarchy: tools -> system -> messages).
    tools = body.get("tools")
    if remaining > 0 and isinstance(tools, list) and tools:
        last_tool = tools[-1]
        if isinstance(last_tool, dict) and "cache_control" not in last_tool:
            new_tools = list(tools)
            cloned_tool = dict(last_tool)
            cloned_tool["cache_control"] = dict(CACHE_CONTROL_EPHEMERAL)
            new_tools[-1] = cloned_tool
            body["tools"] = new_tools
            remaining -= 1
            added += 1

    # 2. System prompt breakpoint (keep static prefix cached separately from volatile memory suffix).
    system = body.get("system")
    if remaining > 0 and system:
        if isinstance(system, str) and system.strip():
            state["converted_system"] = True
            state["original_system"] = system
            stable_prefix, volatile_suffix = split_system_prompt_for_caching(system)
            if volatile_suffix and stable_prefix.strip():
                body["system"] = [
                    {
                        "type": "text",
                        "text": stable_prefix,
                        "cache_control": dict(CACHE_CONTROL_EPHEMERAL),
                    },
                    {
                        "type": "text",
                        "text": volatile_suffix,
                    },
                ]
            else:
                body["system"] = [
                    {
                        "type": "text",
                        "text": system,
                        "cache_control": dict(CACHE_CONTROL_EPHEMERAL),
                    }
                ]
            remaining -= 1
            added += 1
        elif isinstance(system, list):
            idx = _find_last_cacheable_block_index(system)
            if idx is not None and "cache_control" not in system[idx]:
                new_system = list(system)
                cloned_block = dict(new_system[idx])
                cloned_block["cache_control"] = dict(CACHE_CONTROL_EPHEMERAL)
                new_system[idx] = cloned_block
                body["system"] = new_system
                remaining -= 1
                added += 1

    # 3. Conversation prefix breakpoints (up to 2 trailing messages, total <= cap).
    messages = body.get("messages")
    if remaining > 0 and isinstance(messages, list) and messages:
        # Collect candidate message indices from the end that have cacheable content.
        candidates: List[Tuple[int, str, Optional[int]]] = []
        for msg_idx in range(len(messages) - 1, -1, -1):
            msg = messages[msg_idx]
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, str):
                if content:
                    candidates.append((msg_idx, "str", None))
            elif isinstance(content, list):
                block_idx = _find_last_cacheable_block_index(content)
                if block_idx is not None:
                    candidates.append((msg_idx, "list", block_idx))

        # Place breakpoints on the latest cacheable message, and (for multi-turn
        # histories) one earlier anchor 2 messages back so iterative tool turns
        # maintain a rolling prefix hit even before the newest turn is warmed.
        selected: List[Tuple[int, str, Optional[int]]] = []
        if candidates:
            selected.append(candidates[0])
        if remaining >= 2 and len(candidates) >= 3:
            selected.append(candidates[2])

        if selected:
            new_messages = list(messages)
            for msg_idx, kind, block_idx in selected:
                if remaining <= 0:
                    break
                msg = dict(new_messages[msg_idx])
                if kind == "str":
                    original_text = msg["content"]
                    msg["content"] = [
                        {
                            "type": "text",
                            "text": original_text,
                            "cache_control": dict(CACHE_CONTROL_EPHEMERAL),
                        }
                    ]
                    new_messages[msg_idx] = msg
                    state["converted_message_indices"].append((msg_idx, original_text))
                    remaining -= 1
                    added += 1
                elif kind == "list" and block_idx is not None:
                    blocks = list(msg["content"])
                    target_block = blocks[block_idx]
                    if isinstance(target_block, dict) and "cache_control" not in target_block:
                        cloned_block = copy.copy(target_block)
                        cloned_block["cache_control"] = dict(CACHE_CONTROL_EPHEMERAL)
                        blocks[block_idx] = cloned_block
                        msg["content"] = blocks
                        new_messages[msg_idx] = msg
                        remaining -= 1
                        added += 1
            body["messages"] = new_messages

    state["applied"] = added > 0
    state["breakpoints"] = added
    return state


def is_prompt_cache_rejection(
    error_text: str,
    cache_state: Optional[Dict[str, Any]] = None,
) -> bool:
    """Detect whether an upstream 4xx error indicates prompt caching is unsupported."""
    if not cache_state or not cache_state.get("applied"):
        return False
    lowered = str(error_text or "").lower()
    if not lowered:
        return False
    direct_markers = (
        "cache_control",
        "prompt caching",
        "prompt_caching",
        "cache breakpoint",
        "cache_breakpoint",
        "ephemeral",
    )
    if any(marker in lowered for marker in direct_markers):
        return True
    if cache_state.get("converted_system") and "system" in lowered:
        system_string_markers = (
            "must be a string",
            "should be a valid string",
            "expected string",
            "type string",
            "string, not",
            "invalid type",
        )
        if any(marker in lowered for marker in system_string_markers):
            return True
    return False


def strip_claude_prompt_cache(
    body: Dict[str, Any],
    cache_state: Optional[Dict[str, Any]],
) -> bool:
    """Remove injected ``cache_control`` fields and restore original string shapes.

    Returns ``True`` when at least one change was reverted (caller should retry),
    or ``False`` when caching had not been applied.
    """
    if not cache_state or not cache_state.get("applied") or not isinstance(body, dict):
        return False

    if cache_state.get("converted_system"):
        body["system"] = cache_state.get("original_system")
    elif isinstance(body.get("system"), list):
        body["system"] = [
            {k: v for k, v in item.items() if k != "cache_control"}
            if isinstance(item, dict)
            else item
            for item in body["system"]
        ]

    if isinstance(body.get("tools"), list):
        body["tools"] = [
            {k: v for k, v in tool.items() if k != "cache_control"}
            if isinstance(tool, dict)
            else tool
            for tool in body["tools"]
        ]

    converted_map = dict(cache_state.get("converted_message_indices") or [])
    if isinstance(body.get("messages"), list):
        restored_messages = []
        for idx, msg in enumerate(body["messages"]):
            if not isinstance(msg, dict):
                restored_messages.append(msg)
                continue
            cloned_msg = dict(msg)
            if idx in converted_map:
                cloned_msg["content"] = converted_map[idx]
            elif isinstance(cloned_msg.get("content"), list):
                cloned_msg["content"] = [
                    {k: v for k, v in block.items() if k != "cache_control"}
                    if isinstance(block, dict)
                    else block
                    for block in cloned_msg["content"]
                ]
            restored_messages.append(cloned_msg)
        body["messages"] = restored_messages

    cache_state["applied"] = False
    cache_state["breakpoints"] = 0
    return True


def apply_openai_prompt_cache(
    body: Dict[str, Any],
    *,
    conversation_id: Optional[str] = None,
    system_prompt: str = "",
) -> Dict[str, Any]:
    """Attach a stable ``prompt_cache_key`` for OpenAI / Responses prefix caching."""
    state: Dict[str, Any] = {"applied": False, "key": None}
    if not isinstance(body, dict) or "prompt_cache_key" in body:
        return state
    stable_prefix, _ = split_system_prompt_for_caching(system_prompt)
    seed = f"{conversation_id or 'default'}:{hashlib.sha256(stable_prefix.encode('utf-8')).hexdigest()[:16]}"
    cache_key = "xgent-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]
    body["prompt_cache_key"] = cache_key
    state["applied"] = True
    state["key"] = cache_key
    return state


def is_openai_prompt_cache_rejection(
    error_text: str,
    cache_state: Optional[Dict[str, Any]] = None,
) -> bool:
    if not cache_state or not cache_state.get("applied"):
        return False
    lowered = str(error_text or "").lower()
    return "prompt_cache_key" in lowered or ("unknown parameter" in lowered and "cache" in lowered)


def strip_openai_prompt_cache(
    body: Dict[str, Any],
    cache_state: Optional[Dict[str, Any]],
) -> bool:
    if not cache_state or not cache_state.get("applied") or not isinstance(body, dict):
        return False
    body.pop("prompt_cache_key", None)
    cache_state["applied"] = False
    return True


def build_gemini_stable_system_parts(system_prompt: str) -> List[Dict[str, str]]:
    """Split Gemini ``systemInstruction.parts`` so static rules precede volatile memory."""
    stable, volatile = split_system_prompt_for_caching(system_prompt)
    parts: List[Dict[str, str]] = []
    if stable:
        parts.append({"text": stable})
    if volatile:
        parts.append({"text": volatile})
    return parts or ([{"text": system_prompt}] if system_prompt else [])
