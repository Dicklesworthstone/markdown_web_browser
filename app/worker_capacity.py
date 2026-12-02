"""Crash-safe capture and OCR slots for workers sharing the same run database.

Files are retained and their inodes reused. Advisory locks, rather than time
leases, keep a paused worker fenced and release capacity when its process dies.
The database and this directory must live on a filesystem supporting OS locks.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
import errno
import math
import os
from pathlib import Path
from threading import Lock
from typing import BinaryIO, Literal
from uuid import uuid4


class CapacityConfigurationError(ValueError):
    """Active processes disagree about a server-owned resource ceiling."""


def _try_lock(path: Path) -> BinaryIO | None:
    """Open and exclusively lock one stable file without waiting."""
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
            return None
        raise
    except BaseException:
        handle.close()
        raise
    return handle


class CapacityLease:
    """A slot remains occupied until the admitted operation has finished."""

    def __init__(self, capacity: SharedResourceCapacity, handle: BinaryIO) -> None:
        self._capacity = capacity
        self._handle = handle

    def close(self) -> None:
        with self._capacity._lock:
            self._handle.close()
            self._capacity._leases.discard(self)


class SharedResourceCapacity:
    """A process-independent bound with compatible live-worker configuration.

    Live workers retain a registration lock even while idle. A new worker must
    use the same limit as every live participant. After all old workers exit,
    the next deployment can choose a different limit without deleting files.
    """

    def __init__(
        self,
        db_path: Path,
        limit: int,
        *,
        resource: Literal["capture", "ocr"] = "capture",
    ) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("Shared capacity must be a positive integer")
        if resource not in {"capture", "ocr"}:
            raise ValueError("Shared capacity resource must be capture or ocr")
        database = db_path.resolve()
        suffix = ".worker-capacity" if resource == "capture" else ".ocr-capacity"
        self.directory = database.parent / (database.name + suffix)
        self.limit = limit
        self.resource = resource
        self._registration: BinaryIO | None = None
        self._leases: set[CapacityLease] = set()
        self._closed = False
        self._lock = Lock()

    def _register_locked(self) -> None:
        """Register while holding the short-lived admission mutex."""
        reusable: BinaryIO | None = None
        try:
            for path in sorted(self.directory.glob("worker-*.lock")):
                # The immutable filename carries the limit so Windows workers
                # need not read a byte range exclusively locked by a peer.
                try:
                    peer_limit = int(path.stem.split("-")[1])
                except (IndexError, ValueError) as exc:
                    raise RuntimeError(f"Invalid {self.resource} capacity registration") from exc
                handle = _try_lock(path)
                if handle is not None:
                    if reusable is None and peer_limit == self.limit:
                        reusable = handle
                    else:
                        handle.close()
                    continue
                if peer_limit != self.limit:
                    setting = (
                        "QUEUE_MAX_JOBS or MAX_CONCURRENT_BROWSERS"
                        if self.resource == "capture"
                        else "OCR_GLOBAL_MAX_CONCURRENCY"
                    )
                    raise CapacityConfigurationError(
                        f"Workers sharing a run database must use the same {self.resource} limit; "
                        f"stop existing workers before changing {setting}"
                    )
            if reusable is None:
                path = self.directory / f"worker-{self.limit}-{uuid4().hex}.lock"
                reusable = _try_lock(path)
                if reusable is None:
                    raise RuntimeError(f"Could not register {self.resource} capacity")
            self._registration = reusable
            reusable = None
        finally:
            if reusable is not None:
                reusable.close()

    def try_acquire(self) -> CapacityLease | None:
        """Return a slot, or leave the caller queued when capacity is occupied."""
        # Several OCR request coroutines can share this object and acquire from
        # executor threads. Serialize its bookkeeping as well as the OS locks.
        with self._lock:
            if self._closed:
                raise RuntimeError(f"{self.resource.capitalize()} capacity is closed")
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            admission = _try_lock(self.directory / "admission.lock")
            if admission is None:
                return None
            with admission:
                if self._registration is None:
                    self._register_locked()
                for index in range(self.limit):
                    handle = _try_lock(self.directory / f"slot-{index}.lock")
                    if handle is not None:
                        lease = CapacityLease(self, handle)
                        self._leases.add(lease)
                        return lease
        return None

    def close(self) -> None:
        """Unregister only after every admitted job has actually stopped."""
        with self._lock:
            if self._leases:
                raise RuntimeError(f"Cannot close {self.resource} capacity with active jobs")
            if self._registration is not None:
                self._registration.close()
                self._registration = None
            self._closed = True


@asynccontextmanager
async def async_capacity_slot(
    capacity: SharedResourceCapacity, *, poll_interval: float = 0.05
) -> AsyncGenerator[None, None]:
    """Wait off-loop for a slot and retain it through the admitted operation.

    The caller supplies its operation deadline and drains child work before
    leaving the context. Acquisition and release both run off-loop and drain
    their executor threads before cancellation propagates, even after repeated
    cancels. A release may wait on another admission's filesystem operations.
    """
    if not math.isfinite(poll_interval) or poll_interval <= 0:
        raise ValueError("Capacity poll interval must be finite and positive")
    lease: CapacityLease | None = None
    try:
        while lease is None:
            admission = asyncio.create_task(asyncio.to_thread(capacity.try_acquire))
            try:
                lease = await asyncio.shield(admission)
            except asyncio.CancelledError:
                while not admission.done():
                    try:
                        await asyncio.shield(admission)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not admission.cancelled():
                    try:
                        lease = admission.result()
                    except Exception:
                        # Cancellation remains the caller's outcome, while the
                        # completed thread's exception has still been observed.
                        pass
                raise
            if lease is None:
                await asyncio.sleep(poll_interval)
        yield
    finally:
        if lease is not None:
            release = asyncio.create_task(asyncio.to_thread(lease.close))
            cancelled = False
            while not release.done():
                try:
                    await asyncio.shield(release)
                except asyncio.CancelledError:
                    cancelled = True
            release.result()
            if cancelled:
                raise asyncio.CancelledError
