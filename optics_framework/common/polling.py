import math
import time
from collections.abc import Callable
from typing import Any

from optics_framework.common.error import Code, OpticsError

POLL_INTERVAL_S = 0.5


def seconds(timeout: str) -> float:
    """A step's ``timeout`` param as seconds: a finite number, 0 or more."""
    try:
        value = float(timeout)
    except (TypeError, ValueError):
        value = math.nan
    if not math.isfinite(value) or value < 0:
        raise OpticsError(Code.E0403, message=f"timeout must be a number of seconds, 0 or more, got '{timeout}'.")
    return value


def wait_until(attempt: Callable[[float], tuple[bool, Any]], timeout_s: float, interval_s: float | None = None) -> tuple[bool, Any, int]:
    """Call ``attempt(seconds_left)`` until it matches or ``timeout_s`` passes; ``0`` looks once.

    Returns whether the last attempt matched, its value and the number of attempts.
    """
    deadline = time.monotonic() + timeout_s
    attempts = 0
    while True:
        attempts += 1
        matched, value = attempt(max(deadline - time.monotonic(), 0.0))
        remaining = deadline - time.monotonic()
        if matched or remaining <= 0:
            return matched, value, attempts
        time.sleep(min(interval_s or POLL_INTERVAL_S, remaining))
