"""Exercise the v0.10.0 CLI contract with a real child process and isolated files."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

from app.focr import FocrError, probe_focr_version, run_focr_batch
from app.ocr_client import OCRRequest


@pytest.fixture
def executable(tmp_path, monkeypatch):
    binary = tmp_path / "focr"
    marker = tmp_path / "observed.json"
    monkeypatch.setenv("MDWB_FOCR_TEST_MARKER", str(marker))
    binary.write_text(
        f"#!{sys.executable}\n"
        + """import hashlib, json, os, sys, time
from pathlib import Path

mode = os.getenv("MDWB_FOCR_TEST_MODE", "success")
if sys.argv[1:] == ["--version"]:
    print("focr 0.9.0" if mode == "wrong-version" else "focr 0.10.0")
    print("source_license: notice", file=sys.stderr)
    sys.exit(0)
if sys.argv[1] != "ocr-batch" or "--json" not in sys.argv:
    sys.exit(2)
names = Path(sys.argv[sys.argv.index("--inputs-from") + 1]).read_text().splitlines()
model = sys.argv[sys.argv.index("--model") + 1]
marker = Path(os.environ["MDWB_FOCR_TEST_MARKER"])
marker.write_text(json.dumps([os.getpid(), str(Path.cwd()), names, model]))
if mode == "hang":
    time.sleep(90)
if mode == "missing-model":
    print("model artifact is missing", file=sys.stderr)
    sys.exit(3)
rows = [{"image": name, "ok": True, "markdown": hashlib.sha256(Path(name).read_bytes()).hexdigest(),
         "seconds": 0.25, "finish_reason": "eos", "warnings": []} for name in reversed(names)]
report = {"schema_version": 1, "command": "ocr-batch", "count": len(names),
          "decode_mode": "conservative_recipe", "results": rows}
if mode == "row-failure":
    rows[0].update(ok=False, error="position limit", markdown="incomplete")
elif mode == "all-failed":
    for row in rows:
        row.update(ok=False, error="decode stopped")
elif mode == "duplicate":
    rows[0]["image"] = rows[1]["image"]
elif mode == "other":
    rows[0]["image"] = "../wrong.png"
elif mode == "short":
    rows.pop()
elif mode == "stopped":
    report["stopped"] = "cancelled"
elif mode == "wrong-schema":
    report["schema_version"] = True
elif mode == "broken":
    print("not JSON")
    sys.exit(0)
print(json.dumps(report))
if mode == "all-failed":
    sys.exit(5)
"""
    )
    binary.chmod(0o700)
    return binary


def inputs():
    return [OCRRequest("../../outside.png", b"left tile"), OCRRequest("hello world", b"right tile")]


async def invoke(executable, *, timeout=30.0):
    return await run_focr_batch(
        requests=inputs(), executable=executable, model="unlimited-ocr", timeout_seconds=timeout
    )


async def test_batch_correlates_all_images_by_identity(executable, tmp_path):
    assert await probe_focr_version(executable=executable) == "0.10.0"
    result = await invoke(executable)
    assert result.markdown_chunks == [hashlib.sha256(t.tile_bytes).hexdigest() for t in inputs()]
    assert result.diagnostics["cli_version"] == "0.10.0"
    assert result.diagnostics["requested_model"] == "unlimited-ocr"
    assert result.diagnostics["tiles"] == [
        {"tile_id": t.tile_id, "seconds": 0.25, "finish_reason": "eos", "warnings": []}
        for t in inputs()
    ]
    _, directory, names, model = json.loads((tmp_path / "observed.json").read_text())
    assert all(Path(name).name == name for name in names)
    assert len(set(names)) == len(inputs())
    assert model == "unlimited-ocr"
    assert not Path(directory).exists()


@pytest.mark.parametrize(("mode", "message"), [
    ("wrong-version", "0.9.0"), ("missing-model", "model artifact is missing"),
    ("all-failed", r"code 5: focr failed 2 of 2 tiles: .*decode stopped"),
    ("row-failure", "hello world: position limit"), ("duplicate", "duplicate"),
    ("other", "unexpected image"), ("short", "incomplete"), ("stopped", "stopped"),
    ("wrong-schema", "Unrecognized"), ("broken", "malformed"),
])
async def test_refuses_unusable_batch(executable, monkeypatch, mode, message):
    monkeypatch.setenv("MDWB_FOCR_TEST_MODE", mode)
    with pytest.raises(FocrError, match=message):
        await invoke(executable)


async def test_missing_binary_and_duplicate_ids(tmp_path, executable):
    with pytest.raises(FocrError, match="executable unavailable"):
        await probe_focr_version(executable=tmp_path / "absent")
    repeated = inputs()[0]
    with pytest.raises(FocrError, match="unique"):
        await run_focr_batch(
            requests=[repeated, repeated], executable=executable, model="model", timeout_seconds=5
        )


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
async def test_stopping_batch_reaps_child_before_removing_inputs(executable, tmp_path, monkeypatch, stop):
    monkeypatch.setenv("MDWB_FOCR_TEST_MODE", "hang")
    task = asyncio.create_task(invoke(executable, timeout=3 if stop == "timeout" else 30))
    marker = tmp_path / "observed.json"
    async with asyncio.timeout(10):
        while not marker.is_file():
            if task.done():
                await task
            await asyncio.sleep(0.01)
    pid, directory, _, _ = json.loads(marker.read_text())
    assert Path(directory).is_dir()
    if stop == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(FocrError, match="timed out"):
            await task
    assert not Path(directory).exists()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
