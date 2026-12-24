"""Elapsed-time budgets independent of wall-clock adjustments."""
import time


class Deadline:
    def __init__(self, ms: int):
        self._end = time.monotonic_ns() + ms * 1_000_000

    def remaining_ms(self) -> int:
        return max(0, (self._end - time.monotonic_ns() + 999_999) // 1_000_000)
