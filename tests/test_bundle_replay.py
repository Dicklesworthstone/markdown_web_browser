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
