"""Shared exception and helper primitives for workbench domain modules."""
from __future__ import annotations

import time

_WORKBENCH_REQUEST_TTL_SECONDS = 7 * 86400


class WorkbenchError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def task_timing(item, *, task=False):
    start = item.get('last_started_at' if task else 'started_at')
    finish = item.get('last_finished_at' if task else 'finished_at')
    if item.get('status') == 'running':
        finish = None  # A repeated task may still carry the previous finish.
    if not start:
        start = finish = None
    item.update(
        started_at=start,
        finished_at=finish,
        elapsed_seconds=max(0, time.time() - start) if start and not finish else None,
        duration_seconds=max(0, finish - start) if start and finish else None,
    )
    return item
