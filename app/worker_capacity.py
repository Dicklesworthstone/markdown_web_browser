"""Crash-safe execution slots for workers sharing the same run database.

Files are retained and their inodes reused. Advisory locks, rather than time
leases, keep a paused worker fenced and release capacity when its process dies.
The database and this directory must live on a filesystem supporting OS locks.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4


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
    """A slot remains occupied until the corresponding Arq task has finished."""

    def __init__(self, capacity: SharedCaptureCapacity, handle: BinaryIO) -> None:
        self._capacity = capacity
        self._handle = handle

    def close(self) -> None:
        self._handle.close()
        self._capacity._leases.discard(self)


class SharedCaptureCapacity:
    """A process-independent bound with compatible live-worker configuration.

    Live workers retain a registration lock even while idle. A new worker must
    use the same limit as every live participant. After all old workers exit,
    the next deployment can choose a different limit without deleting files.
    """

    def __init__(self, db_path: Path, limit: int) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("Shared capture capacity must be a positive integer")
        database = db_path.resolve()
        self.directory = database.parent / (database.name + ".worker-capacity")
        self.limit = limit
        self._registration: BinaryIO | None = None
        self._leases: set[CapacityLease] = set()
        self._closed = False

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
                    raise RuntimeError("Invalid capture capacity registration") from exc
                handle = _try_lock(path)
                if handle is not None:
                    if reusable is None and peer_limit == self.limit:
                        reusable = handle
                    else:
                        handle.close()
                    continue
                if peer_limit != self.limit:
                    raise ValueError(
                        "Workers sharing a run database must use the same capture limit; "
                        "stop existing workers before changing QUEUE_MAX_JOBS or "
                        "MAX_CONCURRENT_BROWSERS"
                    )
            if reusable is None:
                path = self.directory / f"worker-{self.limit}-{uuid4().hex}.lock"
                reusable = _try_lock(path)
                if reusable is None:
                    raise RuntimeError("Could not register capture capacity")
            self._registration = reusable
            reusable = None
        finally:
            if reusable is not None:
                reusable.close()

    def try_acquire(self) -> CapacityLease | None:
        """Return a slot, or leave the caller queued when capacity is occupied."""
        if self._closed:
            raise RuntimeError("Capture capacity is closed")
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
        if self._leases:
            raise RuntimeError("Cannot close capture capacity with active jobs")
        if self._registration is not None:
            self._registration.close()
            self._registration = None
        self._closed = True
