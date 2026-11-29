"""Lightweight background task manager for long-running Agent operations."""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import threading
from typing import Any, Callable
from uuid import uuid4


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TaskManager:
    """Run blocking agent workflows off the HTTP request path and track status."""

    def __init__(self, max_workers: int = 4, max_history: int = 200):
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="agent-task")
        self._lock = threading.Lock()
        self._tasks: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._max_history = max_history

    def submit(self, kind: str, target: str, fn: Callable[[], Any]) -> dict[str, Any]:
        task_id = str(uuid4())
        record: dict[str, Any] = {
            "task_id": task_id,
            "kind": kind,
            "target": target,
            "status": "pending",
            "created_at": _now(),
            "started_at": None,
            "finished_at": None,
            "result": None,
            "error": None,
        }
        with self._lock:
            self._tasks[task_id] = record
            while len(self._tasks) > self._max_history:
                self._tasks.popitem(last=False)
            snapshot = dict(record)

        def runner():
            with self._lock:
                self._tasks[task_id]["status"] = "running"
                self._tasks[task_id]["started_at"] = _now()
            try:
                out = fn()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._tasks[task_id]["status"] = "failed"
                    self._tasks[task_id]["finished_at"] = _now()
                    self._tasks[task_id]["error"] = str(exc)
            else:
                with self._lock:
                    self._tasks[task_id]["status"] = "completed"
                    self._tasks[task_id]["finished_at"] = _now()
                    self._tasks[task_id]["result"] = out

        self._executor.submit(runner)
        return snapshot

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._tasks.get(task_id)
            return dict(rec) if rec is not None else None

    def list_recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            items = list(reversed(self._tasks.values()))[:limit]
            return [dict(item) for item in items]

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
