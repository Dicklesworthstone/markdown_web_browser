"""Exercise portable capture evidence through the public CLI."""

import hashlib
import io
import json
import shutil
import tarfile
from dataclasses import replace
from datetime import datetime, timezone

import pytest
import zstandard
from PIL import Image, ImageDraw, ImageFont
from typer.testing import CliRunner

from app.store import BundleNotReadyError, StorageConfig, Store
from app.tiler import TileSlice
from scripts.mdwb_cli import cli


@pytest.fixture
def retained_capture(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "db.sqlite"))
    job = "original"
    paths = store.allocate_run(
        job_id=job, url="https://original.invalid", started_at=datetime.now(timezone.utc)
    )
    tiles = []
    for i, color in enumerate(("red", "blue")):
        encoded = io.BytesIO()
        Image.new("RGB", (80, 50), color).save(encoded, format="PNG")
        data = encoded.getvalue()
        tiles.append(
            TileSlice(
                index=i,
                png_bytes=data,
                sha256=hashlib.sha256(data).hexdigest(),
                width=80,
                height=50,
                scale=1,
                source_y_offset=i * 50,
                viewport_y_offset=i * 50,
                overlap_px=0,
                top_overlap_sha256=None,
                bottom_overlap_sha256=None,
                source_width=120,
                source_height=200,
                source_crop_x=10,
                source_crop_y=i * 50,
                seam_top_hash=f"seam-{i}",
                coordinate_space="Screenshot pixels",
            )
        )
    store.write_tiles(job_id=job, tiles=tiles)
    store.write_markdown(job_id=job, content="# Original output", index_sections=False)
    store.write_links(job_id=job, links=[])
    paths.dom_snapshot_path.write_text("<title>Original</title>")
    paths.dom_overlay_path.write_text("[]")
    manifest = {
        "url": "https://original.invalid",
        "tiles_total": 2,
        "artifact_sha256": store.capture_file_hashes(job),
    }
    store.write_manifest(job_id=job, manifest=manifest)
    try:
        yield store, job, paths
    finally:
        store.engine.dispose()


def test_streamed_tile_provenance_is_downloadable_and_replayable(retained_capture):
    from app.bundle_replay import _ArchivedTile

    store, job, _ = retained_capture
    digest = store.read_manifest(job)["artifact_sha256"]["tiles.manifest.jsonl"]
    entry = next(
        item for item in store.inventory_artifacts(job)["files"] if item["kind"] == "tile_manifest"
    )
    assert entry["url"] == f"/jobs/{job}/artifact/tiles.manifest.jsonl"
    data = store.resolve_artifact(job, entry["path"]).read_bytes()
    assert hashlib.sha256(data).hexdigest() == digest == entry["sha256"]
    rows = [json.loads(line) for line in data.splitlines()]
    assert data.endswith(b"\n") and rows == store.read_artifacts(job)
    assert [row["source_crop_box"] for row in rows] == [[10, 0, 80, 50], [10, 50, 80, 50]]

    compact = store.load_bundle(store.build_bundle(job_id=job, include_tiles=False))
    assert compact["tiles_verified"] == 0
    assert any(row["path"] == entry["path"] and row["sha256"] == digest for row in compact["files"])
    capture = store.load_bundle(store.build_bundle(job_id=job), replay_pixels=True)
    tile = _ArchivedTile.model_validate(capture["tiles"][1]).restore(1, capture["pixels"])
    assert (tile.source_width, tile.source_height, tile.source_crop_box) == (
        120,
        200,
        (10, 50, 80, 50),
    )
    assert tile.seam_top_hash == "seam-1" and tile.coordinate_space == "Screenshot pixels"


@pytest.mark.parametrize("case", ["missing", "reordered"])
def test_tile_stream_must_match_published_order_and_hashes(retained_capture, case):
    store, job, paths = retained_capture
    record = store.fetch_run(job)
    assert store._cache_artifacts_intact(record)
    if case == "missing":
        paths.tile_manifest_path.rename(paths.root / "unpublished")
    else:
        lines = paths.tile_manifest_path.read_bytes().splitlines(keepends=True)
        paths.tile_manifest_path.write_bytes(b"".join(reversed(lines)))
        # Even two individually valid hashes cannot describe different orders.
        manifest = store.read_manifest(job)
        manifest["artifact_sha256"] = store.capture_file_hashes(job)
        store.write_manifest(job_id=job, manifest=manifest)
    assert not store._cache_artifacts_intact(record)
    with pytest.raises(ValueError, match="tiles.manifest.jsonl"):
        store.inventory_artifacts(job)
    with pytest.raises(ValueError, match="tiles.manifest.jsonl"):
        store.load_bundle(store.build_bundle(job_id=job, include_tiles=False))


@pytest.mark.parametrize(
    "damaged",
    [
        None,
        "out.md",
        "links.json",
        "artifact/artifacts.json",
        "artifact/dom.html",
        "artifact/dom_overlay.json",
        "tiles.manifest.jsonl",
    ],
)
def test_verify_downloaded_evidence(retained_capture, damaged):
    store, job, paths = retained_capture
    if damaged:
        with (paths.root / damaged).open("ab") as evidence:
            evidence.write(b" ")
    archive = store.build_bundle(job_id=job)
    result = CliRunner().invoke(cli, ["jobs", "artifacts", "verify", str(archive)])
    if damaged:
        assert result.exit_code == 1
        assert damaged in result.output and "SHA256 mismatch" in result.output
    else:
        assert result.exit_code == 0, result.output
        receipt = json.loads(result.output)
        assert receipt["tiles_verified"] == 2 and receipt["capture_file_hashes_verified"]
        assert receipt["markdown_sha256"] == hashlib.sha256(b"# Original output").hexdigest()


@pytest.mark.parametrize("include_tiles", [False, True])
def test_changed_capture_never_replaces_last_good_archive(
    retained_capture, monkeypatch, include_tiles
):
    store, job, paths = retained_capture
    archive = store.build_bundle(job_id=job, include_tiles=include_tiles)
    previous = archive.read_bytes()
    real_add = tarfile.TarFile.add

    def change_during_archive(tar, name, *args, **kwargs):
        result = real_add(tar, name, *args, **kwargs)
        if name == str(paths.manifest_path):
            # manifest.json was archived. out.md would now belong to another revision.
            paths.markdown_path.write_text("# Revised output")
        return result

    monkeypatch.setattr(tarfile.TarFile, "add", change_during_archive)
    with pytest.raises(BundleNotReadyError, match="capture changed"):
        store.build_bundle(job_id=job, include_tiles=include_tiles)
    assert archive.read_bytes() == previous
    assert store.load_bundle(archive)["markdown"] == "# Original output"


def test_full_and_compact_bundles_distinguish_missing_from_omitted_tiles(retained_capture):
    store, job, paths = retained_capture
    paths.tiles_dir.rename(paths.artifacts_dir / "abandoned")
    with pytest.raises(ValueError, match="Missing declared bundle tile"):
        store.load_bundle(store.build_bundle(job_id=job))
    archive = store.build_bundle(job_id=job, include_tiles=False)
    compact = store.load_bundle(archive)
    assert not any(row["path"].endswith(".png") for row in compact["files"])
    with pytest.raises(ValueError, match="Missing declared bundle tile"):
        store.load_bundle(archive, require_tiles=True)


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("legacy", None),
        ("cross-root", "multiple capture roots"),
        ("duplicate-member", "Duplicate bundle member"),
        ("duplicate-field", "Duplicate JSON field"),
        ("wrong-path", "tile order or path"),
        ("wrong-index", "tile order or path"),
        ("extra-pixels", "undeclared screenshot tiles"),
        ("trailing-archive", "after bundle end"),
    ],
)
def test_external_bundles_bind_each_declared_tile_once(tmp_path, case, error):
    pixels = b"retained bytes"
    tile = "artifact/tiles/tile_0000.png"
    row = {"path": tile, "sha256": hashlib.sha256(pixels).hexdigest()}
    if case == "wrong-path":
        row["path"] = "out.md"
    if case == "wrong-index":
        row["index"] = 2
    manifest = (
        b'{"tiles_total":1}' if case != "duplicate-field" else b'{"tiles_total":2,"tiles_total":1}'
    )
    files = [
        ("run/manifest.json", manifest),
        ("other/out.md" if case == "cross-root" else "run/out.md", pixels),
        ("run/artifact/artifacts.json", json.dumps([row]).encode()),
        ("run/" + tile, pixels),
    ]
    if case == "duplicate-member":
        files.append(files[0])
    if case == "extra-pixels":
        files.append(("run/artifact/tiles/tile_0001.png", pixels))
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as tar:
        for name, data in files:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    path = tmp_path / "external.tar.zst"
    data = payload.getvalue()
    if case == "trailing-archive":
        data += data
    path.write_bytes(zstandard.ZstdCompressor().compress(data))
    if error is None:
        assert Store.load_bundle(path, require_tiles=True)["tiles_verified"] == 1
    else:
        with pytest.raises(ValueError, match=error):
            Store.load_bundle(path, require_tiles=True)


@pytest.mark.parametrize(
    "case", ["ok", "corrupt-png", "not-png", "failed-inference", "input-as-output"]
)
def test_replay_bundle_uses_retained_pixels_and_preserves_input(
    retained_capture, tmp_path, monkeypatch, case
):
    from app import bundle_replay
    from app.settings import get_settings

    # Run the regular focr adapter and its subprocess protocol. Return a tile's
    # encoded byte digest as text, so swapped/omitted images are observable.
    import sys

    binary = tmp_path / "focr"
    binary.write_text(
        f"#!{sys.executable}\n"
        + """
import hashlib, json, os, sys
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("focr 0.10.0")
    sys.exit(0)
assert sys.argv[1] == "ocr-batch"
names = Path("inputs.txt").read_text().splitlines()
Path(os.environ["REPLAY_MARKER"]).write_text("ran")
if os.environ["REPLAY_CASE"] == "failed-inference":
    sys.exit(3)
rows = [{"image": name, "ok": True, "markdown": "Pixel " + hashlib.sha256(Path(name).read_bytes()).hexdigest()} for name in reversed(names)]
print(json.dumps({"schema_version": 1, "command": "ocr-batch", "count": len(names), "results": rows}))
"""
    )
    binary.chmod(0o700)
    store, job, paths = retained_capture
    hashes = [row["sha256"] for row in store.read_artifacts(job)]
    if case == "corrupt-png":
        (paths.tiles_dir / "tile_0001.png").write_bytes(b"truncated")
    if case == "not-png":
        # Even internally consistent digests do not make damaged pixels decodable.
        damaged = b"not a PNG"
        (paths.tiles_dir / "tile_0001.png").write_bytes(damaged)
        rows = store.read_artifacts(job)
        rows[1]["sha256"] = hashlib.sha256(damaged).hexdigest()
        store._write_artifacts_manifest(paths, rows)
        manifest = store.read_manifest(job)
        manifest["artifact_sha256"] = store.capture_file_hashes(job)
        store.write_manifest(job_id=job, manifest=manifest)
    archive = store.build_bundle(job_id=job)
    original = archive.read_bytes()
    out = tmp_path / "replayed.md"
    out.write_text("prior output")
    marker = tmp_path / "model-invoked"
    monkeypatch.setenv("REPLAY_CASE", case)
    monkeypatch.setenv("REPLAY_MARKER", str(marker))
    settings = get_settings()
    local = replace(
        settings,
        ocr=replace(settings.ocr, focr_executable=str(binary)),
        storage=replace(settings.storage, db_path=tmp_path / "capacity.db"),
    )
    monkeypatch.setattr(bundle_replay, "get_settings", lambda: local)
    result = CliRunner().invoke(
        cli,
        [
            "jobs",
            "replay",
            "bundle",
            str(archive),
            "--out",
            str(archive if case == "input-as-output" else out),
            "--model",
            "installed-model",
        ],
    )
    assert archive.read_bytes() == original
    if case != "ok":
        assert result.exit_code == 1, (result.output, result.exception)
        assert out.read_text() == "prior output"
        assert marker.exists() == (case == "failed-inference")
        return
    assert result.exit_code == 0, (result.output, result.exception)
    receipt = json.loads(result.output)
    assert receipt["backend"] == "focr" and receipt["model"] == "installed-model"
    assert receipt["tile_sha256"] == hashes
    assert (
        receipt["tile_manifest_sha256"]
        == hashlib.sha256(paths.tile_manifest_path.read_bytes()).hexdigest()
    )
    text = out.read_text()
    assert text.index("Pixel " + hashes[0]) < text.index("Pixel " + hashes[1])
    assert "tile_0000" in text and "tile_0001" in text and "Original output" not in text
    assert receipt["markdown_sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()
    assert receipt["original_markdown_sha256"] == hashlib.sha256(b"# Original output").hexdigest()


@pytest.mark.skipif(not shutil.which("tesseract"), reason="Optional local Tesseract unavailable")
def test_offline_cpu_replay_reads_verified_pixels_in_order(retained_capture, tmp_path, monkeypatch):
    from app import bundle_replay
    from app.settings import get_settings

    store, job, _ = retained_capture
    tiles = []
    for index, label in enumerate(("Invoice number 7359", "The total is 483 dollars")):
        page = Image.new("RGB", (720, 160), "white")
        ImageDraw.Draw(page).text(
            (32, 36), label, font=ImageFont.load_default(size=36), fill="black"
        )
        encoded = io.BytesIO()
        page.save(encoded, format="PNG")
        data = encoded.getvalue()
        tiles.append(
            TileSlice(
                index=index,
                png_bytes=data,
                sha256=hashlib.sha256(data).hexdigest(),
                width=page.width,
                height=page.height,
                scale=1,
                source_y_offset=index * page.height,
                viewport_y_offset=index * page.height,
                overlap_px=0,
                top_overlap_sha256=None,
                bottom_overlap_sha256=None,
            )
        )
    store.write_tiles(job_id=job, tiles=tiles)
    manifest = store.read_manifest(job)
    manifest.update(artifact_sha256=store.capture_file_hashes(job), ocr_policy="gpt-6-luna")
    store.write_manifest(job_id=job, manifest=manifest)
    archive = store.build_bundle(job_id=job)
    original = archive.read_bytes()
    out = tmp_path / "replayed.md"
    settings = get_settings()
    local = replace(
        settings,
        ocr=replace(settings.ocr, backend="auto", tesseract_language="eng"),
        storage=replace(settings.storage, db_path=tmp_path / "capacity.db"),
    )
    monkeypatch.setattr(bundle_replay, "get_settings", lambda: local)
    command = ["jobs", "replay", "bundle", str(archive), "--out", str(out)]
    fingerprints = set()
    for options in (["--ocr-policy", "tesseract"], []):
        if not options:
            local = replace(local, ocr=local.ocr.for_tesseract())
        result = CliRunner().invoke(cli, [*command, *options])
        assert result.exit_code == 0, (result.output, result.exception)
        assert archive.read_bytes() == original
        receipt = json.loads(result.output)
        assert receipt["backend"] == "tesseract" and receipt["model"] == "tesseract:eng"
        assert receipt["capture_file_hashes_verified"]
        assert receipt["tile_sha256"] == [tile.sha256 for tile in tiles]
        inference = receipt["inference"]
        assert inference["language"] == "eng" and inference["cli_version"]
        assert inference["model_inference_verified"]
        assert len(inference["recognizer_sha256"]) == 64
        fingerprints.add(inference["recognizer_sha256"])
        text = out.read_text()
        assert (
            text.index("tile_0000")
            < text.index("7359")
            < text.index("tile_0001")
            < text.index("483 dollars")
        )
        assert "Original output" not in text
        assert receipt["markdown_sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()
    assert len(fingerprints) == 1


@pytest.mark.parametrize(
    ("backend", "options", "message"),
    [
        ("auto", ["--ocr-policy", "gpt-6-luna"], "Offline replay requires"),
        ("auto", ["--ocr-policy", "tesseract", "--model", "got-ocr2"], "--model"),
        ("auto", ["--ocr-policy", "tesseract"], "Tesseract executable unavailable"),
        ("focr", ["--ocr-policy", "tesseract"], "local focr captures only"),
        ("tesseract", ["--ocr-policy", "focr"], "local tesseract captures only"),
        ("tesseract", ["--model", "got-ocr2"], "--model"),
    ],
)
def test_offline_replay_fails_closed(
    retained_capture, tmp_path, monkeypatch, backend, options, message
):
    from app import bundle_replay
    from app.settings import get_settings

    store, job, _ = retained_capture
    archive = store.build_bundle(job_id=job)
    out = tmp_path / "replayed.md"
    out.write_text("prior output")
    settings = get_settings()
    local = replace(
        settings,
        ocr=replace(settings.ocr, backend=backend, tesseract_executable=str(tmp_path / "missing")),
        storage=replace(settings.storage, db_path=tmp_path / "capacity.db"),
    )
    monkeypatch.setattr(bundle_replay, "get_settings", lambda: local)
    result = CliRunner().invoke(
        cli,
        [
            "jobs",
            "replay",
            "bundle",
            str(archive),
            "--out",
            str(out),
            *options,
        ],
    )
    assert result.exit_code == 1 and message in result.output, (result.output, result.exception)
    assert out.read_text() == "prior output"
