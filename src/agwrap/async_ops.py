"""Shared background thread pools and non-blocking I/O helpers for agwrap."""

from __future__ import annotations

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from typing import Any, Callable, TypeVar

T = TypeVar("T")

# General-purpose thread pool for parallelizable CPU/disk reads (git, file walks, history scans).
_BG_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="agwrap-bg")

# Single-worker serialized pool for ordered persistence writes (conversations, usage, prompt history).
_IO_WRITER_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agwrap-io")


async def run_bg(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Execute a blocking read/CPU function on the background thread pool."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_BG_POOL, partial(fn, *args, **kwargs))


async def run_io(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Execute a blocking write function on the serialized I/O writer thread."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_IO_WRITER_POOL, partial(fn, *args, **kwargs))


def submit_io(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future[Any]:
    """Queue a fire-and-forget persistence write onto the serialized I/O thread."""

    def _safe_run() -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception:
            return None

    return _IO_WRITER_POOL.submit(_safe_run)
