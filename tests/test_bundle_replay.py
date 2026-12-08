"""Exercise portable capture evidence through the public CLI."""
import hashlib
import io
import json
from datetime import datetime, timezone

import pytest
from PIL import Image
from typer.testing import CliRunner

from app.store import StorageConfig, Store
from app.tiler import TileSlice
from scripts.mdwb_cli import cli


@pytest.fixture
def retained_capture(tmp_path):
    store = Store(StorageConfig(tmp_path / "cache", tmp_path / "db.sqlite"))
    job = "original"
    paths = store.allocate_run(job_id=job, url="https://original.invalid", started_at=datetime.now(timezone.utc))
    tiles = []
    for i, color in enumerate(("red", "blue")):
        encoded = io.BytesIO()
        Image.new("RGB", (80, 50), color).save(encoded, format="PNG")
        data = encoded.getvalue()
        tiles.append(TileSlice(
            index=i, png_bytes=data, sha256=hashlib.sha256(data).hexdigest(),
            width=80, height=50, scale=1, source_y_offset=i * 50, viewport_y_offset=i * 50,
            overlap_px=0, top_overlap_sha256=None, bottom_overlap_sha256=None,
        ))
    store.write_tiles(job_id=job, tiles=tiles)
    store.write_markdown(job_id=job, content="# Original output", index_sections=False)
    store.write_links(job_id=job, links=[])
    paths.dom_snapshot_path.write_text("<title>Original</title>")
    paths.dom_overlay_path.write_text("[]")
    manifest = {"url": "https://original.invalid", "tiles_total": 2, "artifact_sha256": store.capture_file_hashes(job)}
    store.write_manifest(job_id=job, manifest=manifest)
    try:
        yield store, job, paths
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("damaged", [None, "out.md", "links.json", "artifact/artifacts.json", "artifact/dom.html", "artifact/dom_overlay.json"])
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


@pytest.mark.parametrize("case", ["ok", "corrupt-png", "failed-inference", "input-as-output"])
def test_replay_bundle_uses_retained_pixels_and_preserves_input(retained_capture, tmp_path, monkeypatch, case):
    from dataclasses import replace

    from app import bundle_replay
    from app.settings import get_settings

    # Run the regular focr adapter and its subprocess protocol. Return a tile's
    # encoded byte digest as text, so swapped/omitted images are observable.
    import sys
    binary = tmp_path / "focr"
    binary.write_text(f"#!{sys.executable}\n" + """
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
""")
    binary.chmod(0o700)
    store, job, paths = retained_capture
    hashes = [row["sha256"] for row in store.read_artifacts(job)]
    if case == "corrupt-png":
        (paths.tiles_dir / "tile_0001.png").write_bytes(b"truncated")
    archive = store.build_bundle(job_id=job)
    original = archive.read_bytes()
    out = tmp_path / "replayed.md"
    out.write_text("prior output")
    marker = tmp_path / "model-invoked"
    monkeypatch.setenv("REPLAY_CASE", case)
    monkeypatch.setenv("REPLAY_MARKER", str(marker))
    settings = get_settings()
    local = replace(
        settings, ocr=replace(settings.ocr, focr_executable=str(binary)),
        storage=replace(settings.storage, db_path=tmp_path / "capacity.db"),
    )
    monkeypatch.setattr(bundle_replay, "get_settings", lambda: local)
    result = CliRunner().invoke(cli, [
        "jobs", "replay", "bundle", str(archive), "--out", str(archive if case == "input-as-output" else out),
        "--model", "installed-model",
    ])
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
    text = out.read_text()
    assert text.index("Pixel " + hashes[0]) < text.index("Pixel " + hashes[1])
    assert "tile_0000" in text and "tile_0001" in text and "Original output" not in text
    assert receipt["markdown_sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()
    assert receipt["original_markdown_sha256"] == hashlib.sha256(b"# Original output").hexdigest()
