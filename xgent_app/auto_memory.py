"""Opt-in turn-end automatic memory extraction (default OFF).

Extracts durable user preferences, constraints, or stable environment facts from
a completed conversation turn and stores them via ``MemoryStore.upsert_memory``.
Never runs unless the user explicitly enables ``auto_memory_extract`` in Settings,
and strictly filters out credentials/API keys/secrets before persisting.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from xgent_app.memory_store import MemoryStore, VALID_SCOPES

_SECRET_PATTERN = re.compile(
    r"(?i)(?:"
    r"\bsk-[A-Za-z0-9_-]{16,}\b|"
    r"\bgh[pousr]_[A-Za-z0-9]{20,}\b|"
    r"\bAIza[0-9A-Za-z_-]{20,}\b|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"(?:api[_-]?key|password|passwd|secret|access[_-]?token)\s*[:=]\s*['\"]?[^\s'\"]{8,}"
    r")"
)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.I)

AUTO_MEMORY_SYSTEM_PROMPT = (
    "你是一个克制的长期记忆提取器。仅在用户的最新消息中明确包含长期有效的个人偏好、"
    "行为约束、固定环境/服务器约定或明确修正旧设定的事实时提取记忆。"
    "忽略一次性问答、寒暄、临时调试日志、以及任何密钥/密码/Token。"
    "若没有值得长期记住的新事实，直接返回 {\"facts\": []}。"
    "严格只输出 JSON 对象：{\"facts\": [{\"key\": \"简短英文或中文稳定键\", "
    "\"content\": \"简洁明确的事实描述\", \"scope\": \"global|project|ephemeral\", "
    "\"tags\": [\"标签\"], \"importance\": 3}]}，最多 3 条。"
)


def contains_sensitive_secret(text: str) -> bool:
    return bool(_SECRET_PATTERN.search(str(text or "")))


def parse_extracted_facts(raw_text: str) -> List[Dict[str, Any]]:
    """Parse and validate JSON memory facts returned by the extractor model."""
    text = str(raw_text or "").strip()
    if not text:
        return []
    m = _JSON_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    # Find outermost JSON object if extra prose surrounds it
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        payload = json.loads(text[start : end + 1])
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []
    raw_facts = payload.get("facts")
    if not isinstance(raw_facts, list):
        return []

    cleaned: List[Dict[str, Any]] = []
    for item in raw_facts[:3]:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        if len(content) < 4 or len(content) > 600:
            continue
        if contains_sensitive_secret(content):
            continue
        scope = str(item.get("scope") or "global").strip().lower()
        if scope not in VALID_SCOPES:
            scope = "global"
        key = str(item.get("key") or "").strip()[:80] or None
        raw_tags = item.get("tags")
        tags = [str(t).strip()[:32] for t in raw_tags if isinstance(t, str) and t.strip()][:6] if isinstance(raw_tags, list) else []
        if "auto" not in tags:
            tags.append("auto")
        try:
            imp = max(1, min(5, int(item.get("importance") or 3)))
        except (TypeError, ValueError):
            imp = 3
        cleaned.append({
            "key": key,
            "content": content,
            "scope": scope,
            "tags": tags,
            "importance": imp,
        })
    return cleaned


async def extract_and_store_turn_memories(
    memory_dir: str | Path,
    user_text: str,
    assistant_text: str,
    *,
    llm_call: Callable[[str, List[Dict[str, Any]]], Awaitable[Optional[str]]],
) -> List[Dict[str, Any]]:
    """Run opt-in fact extraction and upsert non-sensitive facts into ``MemoryStore``."""
    u_text = str(user_text or "").strip()
    if len(u_text) < 6 or u_text.startswith("/"):
        return []
    if contains_sensitive_secret(u_text):
        return []
    prompt_user = (
        f"用户消息：\n{u_text[:2000]}\n\n"
        f"助手回复摘要：\n{str(assistant_text or '')[:1200]}"
    )
    raw = await llm_call(AUTO_MEMORY_SYSTEM_PROMPT, [{"role": "user", "content": prompt_user}])
    facts = parse_extracted_facts(raw or "")
    if not facts:
        return []
    store = MemoryStore(memory_dir)
    saved: List[Dict[str, Any]] = []
    for fact in facts:
        action, item = store.upsert_memory(
            fact["content"],
            key=fact["key"],
            scope=fact["scope"],
            tags=fact["tags"],
            pinned=False,
            importance=fact["importance"],
        )
        if action in {"added", "updated"}:
            saved.append({"action": action, "item": item.to_dict()})
    return saved


__all__ = [
    "AUTO_MEMORY_SYSTEM_PROMPT",
    "contains_sensitive_secret",
    "extract_and_store_turn_memories",
    "parse_extracted_facts",
]
