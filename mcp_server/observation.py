"""Bound caller waiting for read-only work, without cancelling a native write."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable
from typing import TypeVar

T = TypeVar("T")


async def bounded_read(work: Awaitable[T], timeout: float) -> T:
    """Cancel only the read waiter at its deadline; never drain shielded work."""
    if (
        isinstance(timeout, bool)
        or not math.isfinite(timeout)
        or not 0 < timeout <= 600
    ):
        if hasattr(work, "close"):
            work.close()
        raise ValueError("timeout_seconds must be finite and in (0, 600].")
    task = asyncio.ensure_future(work)
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if task in done:
        return task.result()
    task.cancel()
    # A thread already executing a native getter cannot be killed safely. It
    # retains its transport ownership; no retry, bootstrap or guard release.
    task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
    raise TimeoutError("Native observation is still pending; liveness is unknown.")
