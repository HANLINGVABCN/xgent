"""Role-based multi-model routing and automatic provider fallback with cooldowns.

Supports routing distinct tasks (``chat``, ``fast``, ``compression``, ``title``,
``subagent``, ``media``) to dedicated provider/model pairs, plus ordered fallback
chains when an upstream endpoint fails with transient 429 / 5xx / timeout errors.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, TypeVar

T = TypeVar("T")

VALID_MODEL_ROLES = frozenset({"chat", "fast", "compression", "title", "subagent", "media"})
DEFAULT_BASE_COOLDOWN_SECONDS = 30.0
DEFAULT_MAX_COOLDOWN_SECONDS = 300.0

_TRANSIENT_ERROR_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:429|500|502|503|504|529)\b|"
    r"rate[\s_-]?limit|too many requests|quota exceeded|resource_exhausted|"
    r"overloaded|server error|service unavailable|bad gateway|gateway timeout|"
    r"timed? ?out|connection reset|connection refused|temporarily unavailable|upstream"
    r")"
)
_NON_TRANSIENT_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:400|401|403|404|422)\b|"
    r"invalid api key|unauthorized|authentication|permission denied|context length|context window"
    r")"
)


@dataclass(frozen=True)
class ModelTarget:
    provider: str
    model: str
    role: str = "chat"

    @property
    def key(self) -> str:
        return f"{self.provider}::{self.model}"


def is_transient_provider_error(error: Any) -> bool:
    """Return True if an error message/exception warrants trying a fallback model."""
    text = str(error or "")
    if not text:
        return False
    if _NON_TRANSIENT_RE.search(text) and not re.search(r"\b429\b", text):
        return False
    return bool(_TRANSIENT_ERROR_RE.search(text))


class ModelRouter:
    """Routes task roles to preferred models and manages transient fallback cooldowns."""

    def __init__(
        self,
        *,
        base_cooldown: float = DEFAULT_BASE_COOLDOWN_SECONDS,
        max_cooldown: float = DEFAULT_MAX_COOLDOWN_SECONDS,
    ):
        self.base_cooldown = max(1.0, float(base_cooldown))
        self.max_cooldown = max(self.base_cooldown, float(max_cooldown))
        self._failures: Dict[str, Tuple[int, float]] = {}  # key -> (streak, retry_after_monotonic)

    def resolve_role_target(
        self,
        role: str,
        *,
        primary_provider: str,
        primary_model: str,
        role_routes: Optional[Mapping[str, Mapping[str, Any]]] = None,
        available_providers: Optional[Mapping[str, Any]] = None,
    ) -> ModelTarget:
        """Resolve the primary ``ModelTarget`` for a task role, falling back to chat model."""
        norm_role = str(role or "chat").strip().lower()
        if norm_role not in VALID_MODEL_ROLES:
            norm_role = "chat"
        routes = role_routes or {}
        entry = routes.get(norm_role)
        if isinstance(entry, Mapping):
            prov = str(entry.get("provider") or "").strip()
            mod = str(entry.get("model") or "").strip()
            if prov and mod:
                if available_providers is None or prov in available_providers:
                    return ModelTarget(provider=prov, model=mod, role=norm_role)
        return ModelTarget(provider=primary_provider, model=primary_model, role=norm_role)

    def build_candidate_chain(
        self,
        role: str,
        *,
        primary_provider: str,
        primary_model: str,
        role_routes: Optional[Mapping[str, Mapping[str, Any]]] = None,
        fallbacks: Optional[Sequence[Mapping[str, Any]]] = None,
        available_providers: Optional[Mapping[str, Any]] = None,
        now: Optional[float] = None,
    ) -> List[ModelTarget]:
        """Return ordered candidate targets, demoting currently cooled-down targets to the tail."""
        primary = self.resolve_role_target(
            role,
            primary_provider=primary_provider,
            primary_model=primary_model,
            role_routes=role_routes,
            available_providers=available_providers,
        )
        ordered: List[ModelTarget] = [primary]
        seen = {primary.key}

        # If a role has a dedicated target different from chat primary, include chat primary as fallback
        chat_target = ModelTarget(provider=primary_provider, model=primary_model, role=role)
        if chat_target.key not in seen and chat_target.provider and chat_target.model:
            ordered.append(chat_target)
            seen.add(chat_target.key)

        for entry in fallbacks or ():
            if not isinstance(entry, Mapping):
                continue
            prov = str(entry.get("provider") or "").strip()
            mod = str(entry.get("model") or "").strip()
            if not prov or not mod:
                continue
            if available_providers is not None and prov not in available_providers:
                continue
            cand = ModelTarget(provider=prov, model=mod, role=role)
            if cand.key not in seen:
                ordered.append(cand)
                seen.add(cand.key)

        ts = time.monotonic() if now is None else float(now)
        healthy = [c for c in ordered if not self.is_in_cooldown(c, now=ts)]
        cooling = [c for c in ordered if self.is_in_cooldown(c, now=ts)]
        return healthy + cooling

    def is_in_cooldown(self, target: ModelTarget, *, now: Optional[float] = None) -> bool:
        entry = self._failures.get(target.key)
        if not entry:
            return False
        ts = time.monotonic() if now is None else float(now)
        return ts < entry[1]

    def mark_failure(self, target: ModelTarget, *, now: Optional[float] = None) -> float:
        ts = time.monotonic() if now is None else float(now)
        prev_streak = self._failures.get(target.key, (0, 0.0))[0]
        streak = prev_streak + 1
        delay = min(self.max_cooldown, self.base_cooldown * (2 ** (streak - 1)))
        self._failures[target.key] = (streak, ts + delay)
        return delay

    def mark_success(self, target: ModelTarget) -> None:
        self._failures.pop(target.key, None)

    async def execute_with_fallback(
        self,
        candidates: Sequence[ModelTarget],
        runner: Callable[[ModelTarget], Awaitable[T]],
        *,
        on_fallback: Optional[Callable[[ModelTarget, ModelTarget, Exception], None]] = None,
    ) -> Tuple[T, ModelTarget]:
        """Run ``runner`` across ordered candidates on transient failures."""
        if not candidates:
            raise ValueError("没有可用的模型候选节点。")
        last_exc: Optional[Exception] = None
        for idx, target in enumerate(candidates):
            try:
                result = await runner(target)
                self.mark_success(target)
                return result, target
            except Exception as exc:
                last_exc = exc
                has_next = idx + 1 < len(candidates)
                if has_next and is_transient_provider_error(exc):
                    self.mark_failure(target)
                    if on_fallback is not None:
                        on_fallback(target, candidates[idx + 1], exc)
                    continue
                raise
        assert last_exc is not None
        raise last_exc


_GLOBAL_ROUTER = ModelRouter()


def get_model_router() -> ModelRouter:
    return _GLOBAL_ROUTER


__all__ = [
    "ModelRouter",
    "ModelTarget",
    "VALID_MODEL_ROLES",
    "get_model_router",
    "is_transient_provider_error",
]
