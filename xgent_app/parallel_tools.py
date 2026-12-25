"""Controlled parallel execution for contiguous read-only Agent tool calls.

When a model emits multiple adjacent read-only tool calls (``read``, ``grep``,
``intel``, ``search``, ``fetch``) in a single response, running their I/O or
CPU-bound probes concurrently cuts wall-clock latency while keeping strict
sequential barriers around every mutating or stateful operation (``edit``,
``file``, ``run``, ``shell``, ``mcp``, ``sendfile``, ``ask``, ``over``, etc.).

Persistence, history ordering, UI delivery, and native tool-call accounting
stay strictly sequential in original ``protocol_index`` order after the wave
completes.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple


PARALLEL_READ_ONLY_TYPES = frozenset({
    "read", "grep", "intel", "search", "fetch",
    "memory_search", "recall_history", "load_skill",
    "browse_web", "mcp_search", "subagent_status",
})
DEFAULT_MAX_PARALLEL_READ_TOOLS = 5


def is_parallel_read_only(block: Mapping[str, Any]) -> bool:
    """Return True if ``block`` is a pure read-only standard operation."""
    return str(block.get("type") or "") in PARALLEL_READ_ONLY_TYPES


def plan_parallel_read_waves(
    protocol_blocks: Sequence[Mapping[str, Any]],
) -> Dict[int, List[Tuple[int, Mapping[str, Any]]]]:
    """Group contiguous read-only runs of length >= 2 keyed by start index.

    Any non-read-only block acts as an ordering barrier so a sequence such as
    ``[read A, read B, edit A, read A, grep X]`` splits into two independent
    parallel waves separated by the mutating ``edit A`` step.
    """
    waves: Dict[int, List[Tuple[int, Mapping[str, Any]]]] = {}
    run: List[Tuple[int, Mapping[str, Any]]] = []

    def _flush() -> None:
        if len(run) >= 2:
            waves[run[0][0]] = list(run)
        run.clear()

    for index, block in enumerate(protocol_blocks):
        if is_parallel_read_only(block):
            run.append((index, block))
        else:
            _flush()
    _flush()
    return waves


def select_runnable_wave_items(
    wave_items: Sequence[Tuple[int, Mapping[str, Any]]],
    *,
    executed_keys: Optional[Set[Tuple[Any, Any]]] = None,
) -> List[Tuple[int, Mapping[str, Any]]]:
    """Filter out already-executed or duplicate native call IDs before dispatch.

    Returns an empty list if fewer than 2 unique runnable operations remain so
    the caller naturally falls back to the regular sequential path.
    """
    seen: Set[Tuple[Any, Any]] = set(executed_keys or ())
    runnable: List[Tuple[int, Mapping[str, Any]]] = []
    for index, block in wave_items:
        cid = block.get("native_call_id")
        if cid:
            key = (block.get("native_response_id"), cid)
            if key in seen:
                continue
            seen.add(key)
        runnable.append((index, block))
    return runnable if len(runnable) >= 2 else []


async def execute_read_only_wave(
    items: Sequence[Tuple[int, Mapping[str, Any]]],
    runner: Callable[[Mapping[str, Any]], Awaitable[Any]],
    *,
    max_concurrency: int = DEFAULT_MAX_PARALLEL_READ_TOOLS,
    stop_event: Optional[asyncio.Event] = None,
    stop_checker: Optional[Callable[[], bool]] = None,
) -> Dict[int, Any]:
    """Run read-only blocks concurrently with bounded concurrency and cancellation.

    Returns a mapping ``{protocol_index: operation_result}`` for every completed
    operation whose result is not ``None``.  If ``stop_event`` fires mid-wave,
    pending tasks are cancelled cleanly and partial results are discarded if the
    caller honors ``stop_checker``.
    """
    if not items:
        return {}

    def _stopped() -> bool:
        return bool(
            (stop_checker is not None and stop_checker())
            or (stop_event is not None and stop_event.is_set())
        )

    if _stopped():
        return {}

    limit = max(1, int(max_concurrency))
    semaphore = asyncio.Semaphore(limit)

    async def _run_one(index: int, block: Mapping[str, Any]) -> Tuple[int, Any]:
        async with semaphore:
            if _stopped():
                return index, None
            return index, await runner(block)

    tasks = [asyncio.create_task(_run_one(index, block)) for index, block in items]
    stop_watcher: Optional[asyncio.Task[Any]] = None
    if stop_event is not None:
        stop_watcher = asyncio.create_task(stop_event.wait())

    try:
        if stop_watcher is None:
            raw_results = await asyncio.gather(*tasks, return_exceptions=True)
        else:
            pending: Set[asyncio.Task[Any]] = set(tasks)
            pending.add(stop_watcher)
            while any(not task.done() for task in tasks):
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                if stop_watcher in done:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    return {}
            raw_results = []
            for task in tasks:
                try:
                    raw_results.append(task.result())
                except BaseException as exc:  # noqa: BLE001
                    raw_results.append(exc)
    finally:
        if stop_watcher is not None and not stop_watcher.done():
            stop_watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await stop_watcher

    if _stopped():
        return {}

    completed: Dict[int, Any] = {}
    for outcome in raw_results:
        if isinstance(outcome, BaseException):
            continue
        index, value = outcome
        if value is not None:
            completed[index] = value
    return completed
