"""Cross-process writer ownership for durable capture deliveries."""

import asyncio
from pathlib import Path
import sys

from arq import Retry
import pytest

from app.queue import capture_writer_lock


async def test_worker_death_releases_only_its_capture_lock(tmp_path):
    database = tmp_path / "runs.db"
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "from app.queue import capture_writer_lock\n"
        "import sys, time\n"
        "from pathlib import Path\n"
        "with capture_writer_lock(Path(sys.argv[1]), 'same/job', retry_delay=5):\n"
        "    print('locked', flush=True)\n"
        "    time.sleep(90)\n",
        str(database),
        stdout=asyncio.subprocess.PIPE,
        cwd=Path(__file__).resolve().parents[1],
    )
    try:
        assert child.stdout is not None
        assert await asyncio.wait_for(child.stdout.readline(), 30) == b"locked\n"
        with pytest.raises(Retry), capture_writer_lock(database, "same/job", retry_delay=5):
            pytest.fail("two workers entered the same capture")
        with capture_writer_lock(database, "another/job", retry_delay=5):
            pass
    finally:
        if child.returncode is None:
            child.kill()
        await child.wait()

    with capture_writer_lock(database, "same/job", retry_delay=5):
        with pytest.raises(Retry), capture_writer_lock(database, "same/job", retry_delay=5):
            pytest.fail("overlapping deliveries within one process entered the same capture")
