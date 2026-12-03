"""Exercise the v0.10.0 CLI contract with a real child process and isolated files."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import signal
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
if mode == "hold-capacity":
    while not marker.with_suffix(".release").exists():
        time.sleep(0.01)
    os._exit(0)
if mode == "missing-model":
    print("model artifact is missing", file=sys.stderr)
    sys.exit(3)
rows = [{"image": name, "ok": True, "markdown": hashlib.sha256(Path(name).read_bytes()).hexdigest(),
         "seconds": 0.25, "finish_reason": "stop", "warnings": []} for name in reversed(names)]
report = {"schema_version": 1, "command": "ocr-batch", "count": len(names),
          "decode_mode": "conservative_recipe", "results": rows}
if mode == "finish-reason":
    rows[0]["finish_reason"] = json.loads(os.environ["MDWB_FOCR_TEST_FINISH_REASON"])
elif mode == "no-decode-report":
    for row in rows:
        row.pop("finish_reason")
elif mode == "warning":
    rows[0]["warnings"] = [{"kind": "ignored_lever", "message": "Unsupported tuning ignored"}]
elif mode == "row-failure":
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
        {"tile_id": t.tile_id, "seconds": 0.25, "finish_reason": "stop", "warnings": []}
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


@pytest.mark.parametrize("finish_reason", [
    "length", "budget", "cancelled", "runaway", "eos", "unknown", None, False, 0, [], {},
])
async def test_refuses_partial_or_malformed_successful_decode(executable, monkeypatch, finish_reason):
    """Upstream can exit zero with ok=true and partial text alongside complete rows."""
    monkeypatch.setenv("MDWB_FOCR_TEST_MODE", "finish-reason")
    monkeypatch.setenv("MDWB_FOCR_TEST_FINISH_REASON", json.dumps(finish_reason))
    with pytest.raises(FocrError, match="failed 1 of 2 tiles: hello world: .*finish_reason"):
        await invoke(executable)


@pytest.mark.parametrize("mode", ["no-decode-report", "warning"])
async def test_accepts_models_without_decode_reports_and_informational_warnings(
    executable, monkeypatch, mode
):
    monkeypatch.setenv("MDWB_FOCR_TEST_MODE", mode)
    result = await invoke(executable)
    assert result.markdown_chunks == [hashlib.sha256(t.tile_bytes).hexdigest() for t in inputs()]
    if mode == "no-decode-report":
        assert all("finish_reason" not in tile for tile in result.diagnostics["tiles"])
    else:
        assert result.diagnostics["tiles"][1]["warnings"] == [
            {"kind": "ignored_lever", "message": "Unsupported tuning ignored"}
        ]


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


@pytest.mark.skipif(os.name != "posix", reason="Inherited flock descriptors require POSIX")
async def test_native_child_retains_capacity_after_python_worker_is_killed(
    executable, tmp_path, monkeypatch
):
    """A surviving model process must fence slots and configuration until exit."""
    from app.worker_capacity import CapacityConfigurationError, SharedResourceCapacity

    monkeypatch.setenv("MDWB_FOCR_TEST_MODE", "hold-capacity")
    database = tmp_path / "runs.db"
    marker = tmp_path / "observed.json"
    parent = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        "import asyncio, sys\n"
        "from dataclasses import replace\n"
        "from pathlib import Path\n"
        "from app.settings import get_settings\n"
        "from app.ocr_client import OCRRequest, submit_tiles\n"
        "async def run():\n"
        "    settings = get_settings()\n"
        "    settings = replace(settings,\n"
        "        storage=replace(settings.storage, db_path=Path(sys.argv[1])),\n"
        "        ocr=replace(settings.ocr, backend='focr', model='unlimited-ocr',\n"
        "            focr_model='unlimited-ocr', focr_executable=sys.argv[2],\n"
        "            global_max_concurrency=1))\n"
        "    await submit_tiles(requests=[OCRRequest('tile', b'pixels')], settings=settings)\n"
        "asyncio.run(run())\n",
        str(database), str(executable),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        cwd=Path(__file__).resolve().parents[1],
    )
    native_pid = None
    native_exited = False
    try:
        async with asyncio.timeout(15):
            while native_pid is None:
                if marker.is_file():
                    try:
                        native_pid = json.loads(marker.read_text())[0]
                    except json.JSONDecodeError:
                        pass
                if native_pid is None:
                    assert parent.returncode is None, "worker exited before native inference"
                    await asyncio.sleep(0.01)
        parent.kill()
        await asyncio.wait_for(parent.wait(), 5)
        os.kill(native_pid, 0)  # The native model process outlives its Python parent.
        for resource in ("ocr", "ocr-local"):
            capacity = SharedResourceCapacity(database, 1, resource=resource)
            lease = None
            try:
                lease = capacity.try_acquire()
                assert lease is None, f"surviving native process lost its {resource} slot"
            finally:
                if lease is not None:
                    lease.close()
                capacity.close()
            # The parent is dead and this test holds no registration. Only the
            # surviving native process can reject a new deployment's limit.
            incompatible = SharedResourceCapacity(database, 2, resource=resource)
            lease = None
            try:
                with pytest.raises(CapacityConfigurationError, match=f"same {resource} limit"):
                    lease = incompatible.try_acquire()
            finally:
                if lease is not None:
                    lease.close()
                incompatible.close()
        marker.with_suffix(".release").touch()
        for resource in ("ocr", "ocr-local"):
            replacement = SharedResourceCapacity(database, 2, resource=resource)
            lease = None
            try:
                async with asyncio.timeout(5):
                    while lease is None:
                        try:
                            lease = replacement.try_acquire()
                        except CapacityConfigurationError:
                            pass
                        if lease is None:
                            await asyncio.sleep(0.01)
            finally:
                if lease is not None:
                    lease.close()
                replacement.close()
        native_exited = True
    finally:
        marker.with_suffix(".release").touch()
        if parent.returncode is None:
            parent.kill()
        await parent.wait()
        if native_pid is not None and not native_exited:
            try:
                os.kill(native_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
