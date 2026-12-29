"""Bounded background writes for IRC chat history."""

from __future__ import annotations

import logging
import queue
import threading
import time

from pyylmao.chat_history import ChatHistoryStore, ChatMessage

logger = logging.getLogger(__name__)


class HistoryWriter:
    """Serialize writes on one daemon thread, dropping new entries when full."""

    def __init__(self, store: ChatHistoryStore, *, queue_size: int = 1000):
        self.store = store
        self._queue = queue.Queue(maxsize=queue_size)
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._thread = None
        self._retry_at = 0.0
        self._warning_lock = threading.Lock()
        self._warning_at = 0.0
        self._dropped = 0

    def submit(self, message: ChatMessage) -> bool:
        """Queue without waiting for SQLite; retry failed worker starts once a minute."""
        with self._lock:
            if self._closed.is_set():
                return False
            reason = "history worker unavailable"
            if self._thread is None and time.monotonic() >= self._retry_at:
                try:
                    worker = threading.Thread(target=self._run, daemon=True, name="irc-history")
                    worker.start()
                except RuntimeError as exc:
                    self._retry_at = time.monotonic() + 60
                    reason = f"could not start history worker: {exc}"
                else:
                    self._thread = worker
            if self._thread is not None:
                try:
                    self._queue.put_nowait(message)
                except queue.Full:
                    reason = "history queue full"
                else:
                    return True
        self._report_drop(reason)
        return False

    def _report_drop(self, reason: str) -> None:
        with self._warning_lock:
            self._dropped += 1
            now = time.monotonic()
            if now < self._warning_at:
                return
            dropped = self._dropped
            self._dropped = 0
            self._warning_at = now + 60
        logger.warning("Dropped %d IRC history message(s): %s", dropped, reason)

    def _run(self) -> None:
        while not self._closed.is_set() or not self._queue.empty():
            try:
                message = self._queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self.store.record(message)
            except Exception as exc:
                self._report_drop(f"history write failed: {exc}")
            finally:
                self._queue.task_done()

    def close(self, timeout: float = 5) -> None:
        """Stop accepting entries and allow queued writes to finish."""
        with self._lock:
            self._closed.set()
            worker = self._thread
        if worker is not None:
            worker.join(timeout)
