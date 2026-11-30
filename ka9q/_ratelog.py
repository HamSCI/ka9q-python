"""Rate-limited logging of unexpected exceptions on a receive thread.

A receive loop must survive any one datagram: a forged or malformed packet
that trips an unexpected exception must not end the thread for every
channel.  The loop catches the exception and carries on.  Logging every
one would let a packet flood fill the log, so ErrorRateLimiter lets one
record per exception type through per interval and counts the rest.
"""
import time
from typing import Dict, Optional, Tuple

#: Seconds between two records of the same exception type.
DEFAULT_INTERVAL_S = 60.0


class ErrorRateLimiter:
    """Decides which exceptions to log: the first of each type, then at
    most one per `interval` seconds, with a count of those suppressed."""

    def __init__(self, interval: float = DEFAULT_INTERVAL_S):
        self.interval = interval
        # type name -> (time of the last record, suppressed since then)
        self._seen: Dict[str, Tuple[float, int]] = {}

    def check(self, exc: BaseException,
              now: Optional[float] = None) -> Optional[int]:
        """None to stay quiet; else the number of exceptions of this type
        suppressed since the last record (0 for the first)."""
        if now is None:
            now = time.monotonic()
        key = type(exc).__name__
        last = self._seen.get(key)
        if last is not None and now - last[0] < self.interval:
            self._seen[key] = (last[0], last[1] + 1)
            return None
        self._seen[key] = (now, 0)
        return 0 if last is None else last[1]
