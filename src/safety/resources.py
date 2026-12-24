"""Task-scoped physical RAM and wall-clock cutoffs. No configuration changes."""
from __future__ import annotations

import threading
import time
from typing import Callable

import psutil

MIN_AVAILABLE_MB = 500


def available_mb() -> float:
    return psutil.virtual_memory().available / 1048576


class TaskBudget:
    def __init__(self, timeout_s: float, stop: Callable[[], None], ready: Callable[[], bool]):
        self.deadline = time.monotonic() + timeout_s
        self.stop = stop
        self.ready = ready
        self.reason = ""
        self.minimum = float("inf")
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._watch, daemon=True, name="SwiftDeskResourceGuard")

    def check(self) -> bool:
        try:
            self.minimum = min(self.minimum, available_mb())
            if self.minimum < MIN_AVAILABLE_MB:
                self.reason = "low_ram"
            elif time.monotonic() >= self.deadline:
                self.reason = "timeout"
            elif not self.ready():
                self.reason = "watchdog_unavailable"
        except Exception:
            self.reason = "resource_probe_failed"
        return not self.reason

    def _watch(self):
        while not self.done.wait(0.05):
            if not self.check():
                self.stop()
                return

    def __enter__(self):
        if self.check():
            self.thread.start()
        return self

    def __exit__(self, *exc):
        self.done.set()
        if self.thread.ident is not None:
            self.thread.join()
