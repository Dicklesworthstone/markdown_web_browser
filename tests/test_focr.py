"""Exercise the v0.10.0 CLI contract with a real child process and isolated files."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import signal
import sys

import pytest

from app.focr import (
    FocrError,
    FocrPartialError,
    probe_focr_identity,
    probe_focr_version,
    run_focr_batch,
)
from app.ocr_client import OCRRequest, submit_tiles
from app.settings import get_settings


@pytest.fixture
def executable(tmp_path, monkeypatch):
    binary = tmp_path / "focr"
    marker = tmp_path / "observed.json"
    monkeypatch.setenv("MDWB_FOCR_TEST_MARKER", str(marker))
    model = tmp_path / "model.focrq"
    model.write_bytes(b"fixture model weights")
    monkeypatch.setenv("MDWB_FOCR_TEST_MODEL", str(model))
    binary.write_text(
        f"#!{sys.executable}\n"
        + """import hashlib, json, os, sys, time
from pathlib import Path

mode = os.getenv("MDWB_FOCR_TEST_MODE", "success")
if sys.argv[1:] == ["--version"]:
    print("focr 0.9.0" if mode == "wrong-version" else "focr 0.10.0")
    print("source_license: notice", file=sys.stderr)
    sys.exit(0)
if sys.argv[1] == "ocr" and "--check" in sys.argv:
    model = Path(os.environ["MDWB_FOCR_TEST_MODEL"])
    if mode == "missing-model" or not model.is_file():
        print("model artifact is missing", file=sys.stderr)
        sys.exit(3)
    print(json.dumps(dict(schema_version=1, command="ocr.check", ok=True,
                         model=dict(id="unlimited-ocr", path=str(model)))))
    sys.exit(0)
if sys.argv[1] != "ocr-batch" or "--json" not in sys.argv:
    sys.exit(2)
names = Path(sys.argv[sys.argv.index("--inputs-from") + 1]).read_text().splitlines()
model = sys.argv[sys.argv.index("--model") + 1]
marker = Path(os.environ["MDWB_FOCR_TEST_MARKER"])
marker.write_text(json.dumps([os.getpid(), str(Path.cwd()), names, model]))
with marker.with_suffix(".calls").open("a") as calls:
    calls.write(json.dumps(names) + "\\n")
if mode == "mutate-model":
    Path(os.environ["MDWB_FOCR_TEST_MODEL"]).write_bytes(b"changed during inference")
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
elif mode == "mixed-nonzero":
    rows[0].update(ok=False, error="position limit", markdown="incomplete")
elif mode == "empty-success":
    rows[0]["markdown"] = ""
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
if mode == "mixed-nonzero":
    sys.exit(6)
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


class Checkpoints:
    def __init__(self):
        self.rows = {}

    async def load(self, **identity):
        return deepcopy(self.rows.get(tuple(sorted(identity.items()))))

    async def save(self, *, result, **identity):
        self.rows[tuple(sorted(identity.items()))] = deepcopy(result)


def checkpoint_settings(executable, tmp_path):
    settings = get_settings()
    return replace(
        settings,
        storage=replace(settings.storage, db_path=tmp_path / "capacity.db"),
        ocr=replace(
            settings.ocr, focr_model="unlimited-ocr", focr_executable=str(executable)
        ).for_focr(),
    )


@pytest.mark.parametrize(
    ("mode", "saved_index"),
    [
        ("row-failure", 0),
        ("mixed-nonzero", 0),
        ("finish-reason", 0),
        ("short", 1),
    ],
)
async def test_checkpoints_preserve_complete_rows_and_retry_only_missing(
    executable,
    tmp_path,
    monkeypatch,
    mode,
    saved_index,
):
    settings = checkpoint_settings(executable, tmp_path)
    checkpoints = Checkpoints()
    monkeypatch.setenv("MDWB_FOCR_TEST_MODE", mode)
    monkeypatch.setenv("MDWB_FOCR_TEST_FINISH_REASON", '"length"')
    progress = []

    def published(done, total, metadata):
        assert len(checkpoints.rows) >= done
        progress.append((done, total))

    with pytest.raises(FocrPartialError):
        await submit_tiles(
            requests=inputs(),
            settings=settings,
            checkpoint_store=checkpoints,
            on_progress=published,
        )
    assert progress == [(1, 2)]
    saved = list(checkpoints.rows.values())
    assert len(saved) == 1
    assert saved[0]["telemetry"]["tile_ids"] == [inputs()[saved_index].tile_id]
    assert saved[0]["markdown"] == hashlib.sha256(inputs()[saved_index].tile_bytes).hexdigest()
    monkeypatch.setenv("MDWB_FOCR_TEST_MODE", "success")
    resumed = await submit_tiles(requests=inputs(), settings=settings, checkpoint_store=checkpoints)
    assert resumed.markdown_chunks == [hashlib.sha256(r.tile_bytes).hexdigest() for r in inputs()]
    assert resumed.reused_tiles == 1
    assert [row.reused for row in resumed.batches] == [True, False]
    assert resumed.served_model is None
    calls = (tmp_path / "observed.calls").read_text().splitlines()
    assert [json.loads(line) for line in calls] == [
        ["tile-000000.png", "tile-000001.png"],
        ["tile-000000.png"],
    ]
    complete = await submit_tiles(
        requests=inputs(), settings=settings, checkpoint_store=checkpoints
    )
    assert complete.markdown_chunks == resumed.markdown_chunks and complete.reused_tiles == 2
    assert complete.local_service is not None
    assert complete.local_service["decode_mode"] == "conservative_recipe"
    assert complete.local_service["tiles"] == [
        {"tile_id": row.tile_id, "seconds": 0.25, "finish_reason": "stop", "warnings": []}
        for row in inputs()
    ]
    assert (tmp_path / "observed.calls").read_text().splitlines() == calls


async def test_the_time_limit_grows_with_the_tiles_left_to_read(executable, tmp_path, monkeypatch):
    settings = checkpoint_settings(executable, tmp_path)
    limits = []

    async def observed(**arguments):
        limits.append(arguments["timeout_seconds"])
        return await run_focr_batch(**arguments)

    monkeypatch.setattr("app.focr.run_focr_batch", observed)
    one = settings.ocr.focr_timeout_seconds
    await submit_tiles(requests=inputs(), settings=settings)
    assert limits == [2 * one]
    checkpoints = Checkpoints()
    await submit_tiles(requests=inputs()[:1], settings=settings, checkpoint_store=checkpoints)
    await submit_tiles(requests=inputs(), settings=settings, checkpoint_store=checkpoints)
    assert limits == [2 * one, one, one]  # The first tile was there already.
    more = [OCRRequest(f"tile {number}", b"%d" % number) for number in range(3)]
    await submit_tiles(requests=more, settings=settings, checkpoint_store=checkpoints)
    assert limits[3:] == [3 * one]


@pytest.mark.parametrize("mode", ["duplicate", "other", "wrong-schema", "broken", "mutate-model"])
async def test_checkpoint_refuses_ambiguous_reports_or_changed_installation(
    executable, tmp_path, monkeypatch, mode
):
    checkpoints = Checkpoints()
    monkeypatch.setenv("MDWB_FOCR_TEST_MODE", mode)
    with pytest.raises(FocrError):
        await submit_tiles(
            requests=inputs(),
            settings=checkpoint_settings(executable, tmp_path),
            checkpoint_store=checkpoints,
        )
    assert checkpoints.rows == {}


@pytest.mark.parametrize("changed", ["model", "tokenizer", "binary", "runtime"])
async def test_checkpoint_is_bound_to_recognizer_contents(
    executable, tmp_path, monkeypatch, changed
):
    checkpoints = Checkpoints()
    settings = checkpoint_settings(executable, tmp_path)
    first = await submit_tiles(requests=inputs(), settings=settings, checkpoint_store=checkpoints)
    if changed == "model":
        model = tmp_path / "model.focrq"
        old = model.stat()
        model.write_bytes(b"different model bytes")
        os.utime(model, ns=(old.st_atime_ns, old.st_mtime_ns))
    elif changed == "tokenizer":
        (tmp_path / "tokenizer.json").write_text('{"new": "tokenizer"}')
    elif changed == "binary":
        executable.write_text(executable.read_text() + "\n# New CLI build\n")
    else:
        monkeypatch.setenv("FOCR_NO_REPEAT_NGRAM", "4")
    second = await submit_tiles(requests=inputs(), settings=settings, checkpoint_store=checkpoints)
    assert second.reused_tiles == 0
    assert first.local_service is not None and second.local_service is not None
    assert second.local_service["recognizer_sha256"] != first.local_service["recognizer_sha256"]
    assert len((tmp_path / "observed.calls").read_text().splitlines()) == 2


async def test_empty_success_is_reused_and_all_rows_precede_preview(
    executable, tmp_path, monkeypatch
):
    from app.ocr_client import OCRPreviewError

    checkpoints = Checkpoints()
    settings = checkpoint_settings(executable, tmp_path)
    monkeypatch.setenv("MDWB_FOCR_TEST_MODE", "empty-success")

    def broken_preview(event, payload):
        if event == "markdown-chunk":
            assert len(checkpoints.rows) == 2
            raise RuntimeError("observer stopped")

    with pytest.raises(OCRPreviewError):
        await submit_tiles(
            requests=inputs(),
            settings=settings,
            checkpoint_store=checkpoints,
            on_preview=broken_preview,
        )
    recovered = await submit_tiles(
        requests=inputs(), settings=settings, checkpoint_store=checkpoints
    )
    assert recovered.reused_tiles == 2 and recovered.markdown_chunks[1] == ""
    assert len((tmp_path / "observed.calls").read_text().splitlines()) == 1


async def test_identity_hashes_every_model_shard(executable, tmp_path, monkeypatch):
    index = tmp_path / "model.safetensors.index.json"
    index.write_text(json.dumps({"weight_map": {"a": "one.safetensors", "b": "two.safetensors"}}))
    (tmp_path / "one.safetensors").write_bytes(b"one")
    shard = tmp_path / "two.safetensors"
    shard.write_bytes(b"two")
    monkeypatch.setenv("MDWB_FOCR_TEST_MODEL", str(index))

    async def identity():
        return await probe_focr_identity(
            executable=executable,
            model="unlimited-ocr",
            input_bytes=b"fixture",
            timeout_seconds=10,
        )

    first = await identity()
    shard.write_bytes(b"new")
    with pytest.raises(FocrError, match="changed"):
        first.verify()
    assert (await identity()).fingerprint != first.fingerprint
    index.write_text(json.dumps({"weight_map": {"a": "../outside.safetensors"}}))
    with pytest.raises(FocrError, match="invalid shard path"):
        await identity()


async def test_corrupt_focr_checkpoint_is_not_a_cache_miss(executable, tmp_path):
    from app.ocr_client import OCRCheckpointError

    checkpoints = Checkpoints()
    settings = checkpoint_settings(executable, tmp_path)
    await submit_tiles(requests=inputs(), settings=settings, checkpoint_store=checkpoints)
    first = next(iter(checkpoints.rows.values()))
    first["local_diagnostics"]["tile"]["finish_reason"] = "length"
    with pytest.raises(OCRCheckpointError, match="invalid"):
        await submit_tiles(requests=inputs(), settings=settings, checkpoint_store=checkpoints)
    assert len((tmp_path / "observed.calls").read_text().splitlines()) == 1


@pytest.mark.parametrize("stop", ["cancel", "timeout"])
async def test_cancelled_identity_hash_drains_before_return(executable, monkeypatch, stop):
    import threading
    from app import focr

    started = threading.Event()
    drained = threading.Event()

    def slow_identity(binary, artifact, model_id, environment, stopped):
        started.set()
        assert stopped.wait(10), "Identity worker did not receive cancellation"
        drained.set()
        raise FocrError("identity cancelled")

    monkeypatch.setattr(focr, "_installation_identity", slow_identity)
    task = asyncio.create_task(
        probe_focr_identity(
            executable=executable,
            model="unlimited-ocr",
            input_bytes=b"fixture",
            timeout_seconds=1 if stop == "timeout" else 20,
        )
    )
    async with asyncio.timeout(10):
        while not started.is_set():
            await asyncio.sleep(0.01)
    if stop == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(FocrError, match="timed out"):
            await task
    assert drained.is_set()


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


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("wrong-version", "0.9.0"),
        ("missing-model", "model artifact is missing"),
        ("all-failed", r"code 5: focr failed 2 of 2 tiles: .*decode stopped"),
        ("row-failure", "hello world: position limit"),
        ("duplicate", "duplicate"),
        ("other", "unexpected image"),
        ("short", "incomplete"),
        ("stopped", "stopped"),
        ("wrong-schema", "Unrecognized"),
        ("broken", "malformed"),
    ],
)
async def test_refuses_unusable_batch(executable, monkeypatch, mode, message):
    monkeypatch.setenv("MDWB_FOCR_TEST_MODE", mode)
    with pytest.raises(FocrError, match=message):
        await invoke(executable)


@pytest.mark.parametrize(
    "finish_reason",
    [
        "length",
        "budget",
        "cancelled",
        "runaway",
        "eos",
        "unknown",
        None,
        False,
        0,
        [],
        {},
    ],
)
async def test_refuses_partial_or_malformed_successful_decode(
    executable, monkeypatch, finish_reason
):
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
async def test_stopping_batch_reaps_child_before_removing_inputs(
    executable, tmp_path, monkeypatch, stop
):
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
        sys.executable,
        "-c",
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
        str(database),
        str(executable),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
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
