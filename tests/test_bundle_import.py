"""Restore portable capture evidence into an unrelated, owner-scoped Store."""

from __future__ import annotations

from concurrent.futures import CancelledError, ThreadPoolExecutor
from copy import copy
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import tarfile
from threading import Barrier, Event

from PIL import Image
import pytest
from sqlmodel import select
import zstandard

from app import bundle_replay, citations
from app.auth import ResourceOwner, queued_owner
from app.capture import CaptureManifest, ScrollPolicy, SweepStats
from app.schemas import JobCreateRequest
from app.stitch import stitch_markdown
from app.store import (
    CaptureAdmissionConflict,
    CaptureAdmissionRecord,
    CaptureDispatch,
    CaptureSourceCheckpoint,
    JobEventRecord,
    RunPaths,
    RunRecord,
    StorageConfig,
    Store,
)
from app.tiler import TileSlice


@dataclass
class PortableCapture:
    store: Store
    paths: RunPaths
    archive: Path
    markdown: bytes
    tiles: list[TileSlice]
    manifest: dict


@pytest.fixture
def portable_capture(tmp_path):
    source = Store(StorageConfig(tmp_path / "original-cache", tmp_path / "original.db"))
    job_id = "archive-source"
    url = "https://original.example/report"
    paths = source.allocate_run(
        job_id=job_id,
        url=url,
        owner="archive-owner",
        profile_id="original-login",
        cache_key="a" * 64,
        started_at=datetime.now(timezone.utc),
        tags=["original-tag"],
    )
    with source.session() as session:
        session.add(ResourceOwner(resource=f"job:{job_id}", owner_key="archive-owner"))
        session.commit()
    tiles = []
    for index, color in enumerate(("white", "lightblue")):
        output = io.BytesIO()
        Image.new("RGB", (320, 200), color).save(output, format="PNG")
        data = output.getvalue()
        tiles.append(
            TileSlice(
                index=index,
                png_bytes=data,
                sha256=hashlib.sha256(data).hexdigest(),
                width=320,
                height=200,
                scale=1,
                scale_x=1,
                scale_y=1,
                source_y_offset=index * 200,
                viewport_y_offset=index * 200,
                overlap_px=0,
                top_overlap_sha256=None,
                bottom_overlap_sha256=None,
                source_width=320,
                source_height=200,
                source_crop_width=320,
                source_crop_height=200,
                css_y_offset=index * 200,
                css_height=200,
            )
        )
    markdown = (
        stitch_markdown(
            [
                "# Résultats 😀\n\nRevenue is €42.50.\n\n[Next report](https://original.example/next)\n",
                "## Appendix\n\nThe café report is complete.\n",
            ],
            tiles,
        )
        .markdown.replace("\n", "\r\n")
        .encode("utf-8")
    )
    source.write_tiles(job_id=job_id, tiles=tiles)
    paths.markdown_path.write_bytes(markdown)
    source.write_links(
        job_id=job_id,
        links={
            "anchors": [
                {
                    "href": "https://original.example/next",
                    "text": "Next report",
                    "source": "dom",
                }
            ]
        },
    )
    source.write_dom_snapshot(
        job_id=job_id,
        html=b"<html><main><p>Revenue is &#8364;42.50.</p><a href='/next'>Next report</a></main></html>",
    )
    source.write_dom_overlay(
        job_id=job_id,
        overlay=[
            {
                "text": "Revenue is €42.50.",
                "viewport_y_offset": 0,
                "css_box": {"x": 10, "y": 20, "width": 180, "height": 16},
            }
        ],
    )
    request = JobCreateRequest(url=url, profile_id="original-login").model_dump(mode="json")
    manifest = asdict(
        CaptureManifest(
            url=url,
            cft_label="controlled-fixture",
            cft_version="130.0.6723.69",
            playwright_channel="chromium",
            playwright_version="1.51.0",
            browser_transport="cdp",
            screenshot_style_hash="b" * 64,
            viewport_width=320,
            viewport_height=200,
            device_scale_factor=1,
            long_side_px=320,
            capture_ms=12,
            tiles_total=2,
            scroll_policy=ScrollPolicy(0, 10, 0, 200),
            sweep_stats=SweepStats(2, 400, 0, 0, 1, 1.0),
            user_agent="controlled-fixture",
            shrink_retry_limit=2,
            blocklist_version="fixture",
            blocklist_hits={},
            warnings=[],
            overlap_match_ratio=1.0,
            validation_failures=[],
            profile_id="original-login",
            profile_state_sha256="c" * 64,
            cache_seed="d" * 64,
            cache_key="a" * 64,
            request_options=request,
            source_metadata={"title": "Original report"},
            artifact_sha256=source.capture_file_hashes(job_id),
        )
    )
    manifest.update(
        {
            "job_id": job_id,
            "owner_key": "archive-owner",
            "cache_path": "/foreign/private/cache",
            "manifest_path": "/foreign/private/manifest.json",
        }
    )
    with queued_owner("archive-owner"):
        source.write_manifest(job_id=job_id, manifest=manifest)
        source.update_status(job_id=job_id, status="DONE", finished_at=datetime.now(timezone.utc))
        archive = source.build_bundle(job_id=job_id)
    try:
        yield PortableCapture(source, paths, archive, markdown, tiles, manifest)
    finally:
        source.engine.dispose()


@pytest.fixture
def destination(tmp_path):
    store = Store(StorageConfig(tmp_path / "restored-cache", tmp_path / "restored.db"))
    try:
        yield store
    finally:
        store.engine.dispose()


def _run_ids(store: Store) -> set[str]:
    with store.session() as session:
        return set(session.exec(select(RunRecord.id)).all())


def _rewrite_bundle(
    source: PortableCapture,
    output: Path,
    *,
    replacements: dict[str, bytes | None] | None = None,
    extra: tuple[str, bytes, bytes] | None = None,
) -> Path:
    """Make a distinct archive fixture while preserving its public bundle mode."""
    replacements = replacements or {}
    members = []
    with source.archive.open("rb") as compressed:
        with zstandard.ZstdDecompressor().stream_reader(compressed) as reader:
            with tarfile.open(fileobj=reader, mode="r|") as original:
                headers = dict(original.pax_headers)
                for member in original:
                    relative = Path(member.name).relative_to(Path(member.name).parts[0]).as_posix()
                    extracted = original.extractfile(member) if member.isfile() else None
                    data = extracted.read() if extracted is not None else b""
                    if relative in replacements:
                        replacement = replacements[relative]
                        if replacement is None:
                            continue
                        data = replacement
                    item = copy(member)
                    if member.isfile():
                        item.size = len(data)
                    members.append((item, data))
    if extra is not None:
        name, data, kind = extra
        item = tarfile.TarInfo(name)
        item.type = kind
        item.size = len(data) if kind == tarfile.REGTYPE else 0
        if kind == tarfile.SYMTYPE:
            item.linkname = "../../outside"
        members.append((item, data))
    raw = io.BytesIO()
    with tarfile.open(
        fileobj=raw, mode="w", format=tarfile.PAX_FORMAT, pax_headers=headers
    ) as archive:
        for member, data in members:
            archive.addfile(member, io.BytesIO(data) if member.isfile() else None)
    output.write_bytes(zstandard.ZstdCompressor().compress(raw.getvalue()))
    return output


def _assert_refused_without_run(
    destination: Store, archive: Path, *, code="bundle_invalid", status=400
):
    with pytest.raises(bundle_replay.BundleImportError) as caught:
        bundle_replay.import_bundle(destination, archive, owner="alice")
    assert (caught.value.status_code, caught.value.code) == (status, code)
    assert _run_ids(destination) == set()


async def test_import_preserves_owned_publication_and_citation_after_store_restart(
    portable_capture, destination
):
    source = portable_capture
    original_digest = hashlib.sha256(source.archive.read_bytes()).hexdigest()
    receipt = bundle_replay.import_bundle(destination, source.archive, owner="alice")
    job_id = receipt["job_id"]
    assert receipt["schema"] == "mdwb.bundle-import.v1"
    assert job_id != "archive-source"
    assert receipt["url"] == source.manifest["url"] and receipt["state"] == "DONE"
    assert receipt["bundle_sha256"] == original_digest
    assert (
        receipt["source_manifest_sha256"]
        == hashlib.sha256(source.paths.manifest_path.read_bytes()).hexdigest()
    )
    assert receipt["markdown_sha256"] == hashlib.sha256(source.markdown).hexdigest()
    assert receipt["source_job_id"] == "archive-source"
    assert receipt["tiles_verified"] == 2 and receipt["restored_files"] >= 7
    assert receipt["reused"] is False and receipt["partial"] is False
    assert datetime.fromisoformat(receipt["imported_at"]).tzinfo is not None
    assert hashlib.sha256(source.archive.read_bytes()).hexdigest() == original_digest
    assert any("reprocess" in warning.lower() for warning in receipt["warnings"])

    destination.engine.dispose()
    restored = Store(destination.config)
    try:
        with queued_owner("alice"):
            record = restored.fetch_run(job_id)
            assert record is not None and record.status == "DONE"
            assert record.owner_key == "alice" and record.finished_at is not None
            assert record.profile_id is None and record.cache_key is None
            assert not record.cache_hit and record.cache_source_job_id is None
            assert Path(record.cache_path).is_relative_to(destination.config.cache_root)
            assert (
                record.manifest_sha256
                == hashlib.sha256(Path(record.manifest_path).read_bytes()).hexdigest()
            )
            with restored.session() as session:
                grant = session.get(ResourceOwner, f"job:{job_id}")
                assert grant is not None and grant.owner_key == "alice"
                assert session.get(CaptureDispatch, job_id) is None
                assert session.get(CaptureSourceCheckpoint, job_id) is None
            manifest = restored.read_manifest(job_id)
            provenance = manifest["bundle_import"]
            assert provenance["bundle_sha256"] == receipt["bundle_sha256"]
            assert provenance["source_manifest_sha256"] == receipt["source_manifest_sha256"]
            assert restored.resolve_artifact(job_id, "out.md").read_bytes() == source.markdown
            raw_manifest = restored.resolve_artifact(
                job_id, "artifact/imported_manifest.json"
            ).read_bytes()
            assert raw_manifest == source.paths.manifest_path.read_bytes()
            assert (
                manifest["artifact_sha256"]["artifact/imported_manifest.json"]
                == hashlib.sha256(raw_manifest).hexdigest()
            )
            for tile in source.tiles:
                assert (
                    restored.resolve_artifact(
                        job_id, f"artifact/tiles/tile_{tile.index:04d}.png"
                    ).read_bytes()
                    == tile.png_bytes
                )

            def read_and_cite(publication):
                assert publication.markdown.encode("utf-8") == source.markdown
                assert publication.links["anchors"][0]["href"] == "https://original.example/next"
                assert publication.known_sources == {
                    (tile.index, tile.sha256) for tile in source.tiles
                }
                span = "€42.50"
                return citations.cite_span(
                    restored,
                    job_id,
                    span,
                    start_char=publication.markdown.index(span),
                    markdown_sha256=receipt["markdown_sha256"],
                    publication=publication,
                )

            citation = await citations.consume_published_article(restored, job_id, read_and_cite)
            assert citation.job_id == job_id and citation.tile_sha256 == source.tiles[0].sha256
            assert citation.support == "dom_element" and (citation.y0_px, citation.y1_px) == (
                20,
                36,
            )
            assert citation.highlight.startswith(f"/jobs/{job_id}/artifact/highlight?")
            text = source.markdown.decode("utf-8")
            assert text[citation.start_char : citation.end_char] == "€42.50"
    finally:
        restored.engine.dispose()


@pytest.mark.parametrize("reader", [None, "bob", "archive-owner"])
async def test_import_grants_only_the_importing_owner(portable_capture, destination, reader):
    receipt = bundle_replay.import_bundle(destination, portable_capture.archive, owner="alice")
    with queued_owner(reader), pytest.raises(citations.CitationError) as caught:
        await citations.consume_published_article(
            destination, receipt["job_id"], lambda source: source.markdown
        )
    assert (caught.value.status, caught.value.code) == (404, "capture_not_found")


async def test_anonymous_import_remains_readable_without_authentication(
    portable_capture, destination
):
    receipt = bundle_replay.import_bundle(destination, portable_capture.archive, owner=None)
    with queued_owner(None):
        content = await citations.consume_published_article(
            destination, receipt["job_id"], lambda source: source.markdown
        )
    assert content.encode("utf-8") == portable_capture.markdown


def test_import_idempotency_survives_restart_and_is_owner_scoped(portable_capture, destination):
    first = bundle_replay.import_bundle(
        destination, portable_capture.archive, owner="alice", idempotency_key="restore-1"
    )
    destination.engine.dispose()
    reopened = Store(destination.config)
    try:
        replay = bundle_replay.import_bundle(
            reopened, portable_capture.archive, owner="alice", idempotency_key="restore-1"
        )
        assert replay == {**first, "reused": True}
        other = bundle_replay.import_bundle(
            reopened, portable_capture.archive, owner="bob", idempotency_key="restore-1"
        )
        assert other["job_id"] != first["job_id"] and other["reused"] is False
        assert _run_ids(reopened) == {first["job_id"], other["job_id"]}
    finally:
        reopened.engine.dispose()


def test_import_idempotency_rejects_a_different_archive(portable_capture, destination, tmp_path):
    first = bundle_replay.import_bundle(
        destination, portable_capture.archive, owner="alice", idempotency_key="restore-1"
    )
    alternate = _rewrite_bundle(
        portable_capture,
        tmp_path / "other.tar.zst",
        replacements={
            "manifest.json": portable_capture.paths.manifest_path.read_bytes() + b"\n",
        },
    )
    with pytest.raises(CaptureAdmissionConflict):
        bundle_replay.import_bundle(
            destination, alternate, owner="alice", idempotency_key="restore-1"
        )
    assert _run_ids(destination) == {first["job_id"]}


def test_import_refuses_compact_archives(portable_capture, destination):
    with queued_owner("archive-owner"):
        compact = portable_capture.store.build_bundle(job_id="archive-source", include_tiles=False)
    _assert_refused_without_run(destination, compact)


@pytest.mark.parametrize(
    "path",
    [
        "out.md",
        "artifact/tiles/tile_0000.png",
        "artifact/dom.html",
        "artifact/dom_overlay.json",
        "links.json",
    ],
)
@pytest.mark.parametrize("damage", ["changed", "missing"])
def test_import_refuses_tampered_or_missing_published_evidence(
    portable_capture, destination, tmp_path, path, damage
):
    replacement = (
        None if damage == "missing" else (portable_capture.paths.root / path).read_bytes() + b"!"
    )
    archive = _rewrite_bundle(
        portable_capture, tmp_path / "damaged.tar.zst", replacements={path: replacement}
    )
    _assert_refused_without_run(destination, archive)


@pytest.mark.parametrize("missing", ["all", "out.md", "artifact/artifacts.json"])
def test_import_requires_complete_publication_hashes(
    portable_capture, destination, tmp_path, missing
):
    manifest = json.loads(portable_capture.paths.manifest_path.read_bytes())
    if missing == "all":
        manifest.pop("artifact_sha256")
    else:
        manifest["artifact_sha256"].pop(missing)
    archive = _rewrite_bundle(
        portable_capture,
        tmp_path / "unpublished.tar.zst",
        replacements={
            "manifest.json": json.dumps(manifest).encode("utf-8"),
        },
    )
    _assert_refused_without_run(destination, archive)


@pytest.mark.parametrize("case", ["traversal", "absolute", "cross-root", "symlink", "duplicate"])
def test_import_refuses_unsafe_or_ambiguous_archive_members(
    portable_capture, destination, tmp_path, case
):
    root = portable_capture.paths.root.name
    name, kind = {
        "traversal": (f"{root}/../escape.txt", tarfile.REGTYPE),
        "absolute": ("/outside.txt", tarfile.REGTYPE),
        "cross-root": ("other-capture/out.md", tarfile.REGTYPE),
        "symlink": (f"{root}/artifact/shortcut", tarfile.SYMTYPE),
        "duplicate": (f"{root}/out.md", tarfile.REGTYPE),
    }[case]
    archive = _rewrite_bundle(
        portable_capture, tmp_path / "unsafe.tar.zst", extra=(name, b"outside", kind)
    )
    _assert_refused_without_run(destination, archive)
    assert not (tmp_path / "escape.txt").exists()


def test_cancelled_import_does_not_publish_a_run(portable_capture, destination):
    cancelled = Event()
    cancelled.set()
    with pytest.raises(CancelledError):
        bundle_replay.import_bundle(
            destination, portable_capture.archive, owner="alice", cancelled=cancelled
        )
    assert _run_ids(destination) == set()


def test_import_supports_search_and_full_reexport_without_capture_or_inference(
    portable_capture, destination, monkeypatch
):
    import httpx

    from app import capture, embedders, jobs, ocr_client

    forbidden_calls = []

    def refuse(*args, **kwargs):
        forbidden_calls.append((args, kwargs))
        raise AssertionError("Import must not invoke browsers, inference, embeddings, or HTTP")

    monkeypatch.setattr(capture, "capture_tiles", refuse)
    monkeypatch.setattr(jobs, "capture_tiles", refuse)
    monkeypatch.setattr(ocr_client, "submit_tiles", refuse)
    monkeypatch.setattr(bundle_replay, "submit_tiles", refuse)
    monkeypatch.setattr(embedders, "get_embedder", refuse)
    monkeypatch.setattr(Store, "index_markdown", refuse)
    monkeypatch.setattr(httpx.Client, "request", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "request", refuse)
    receipt = bundle_replay.import_bundle(destination, portable_capture.archive, owner="alice")
    job_id = receipt["job_id"]
    with queued_owner("alice"):
        matches = destination.search_markdown(query="Revenue", owner="alice", job_id=job_id)
        assert matches["returned"] == 1
        assert matches["matches"][0]["job_id"] == job_id
        assert matches["matches"][0]["markdown_sha256"] == receipt["markdown_sha256"]
        exported = destination.build_bundle(job_id=job_id)
        independently_read = Store.load_bundle(exported, replay_pixels=True)
        assert independently_read["markdown"].encode("utf-8") == portable_capture.markdown
        assert independently_read["tiles_verified"] == 2
        assert independently_read["pixels"] == {
            f"artifact/tiles/tile_{tile.index:04d}.png": tile.png_bytes
            for tile in portable_capture.tiles
        }
        compact = Store.load_bundle(destination.build_bundle(job_id=job_id, include_tiles=False))
        assert compact["tiles_verified"] == 0
        assert compact["markdown"].encode("utf-8") == portable_capture.markdown
    assert destination.search_markdown(query="Revenue", owner="bob")["returned"] == 0
    assert forbidden_calls == []


def test_import_decodes_png_dimensions_even_when_all_published_hashes_match(
    portable_capture, destination
):
    source = portable_capture
    with queued_owner("archive-owner"):
        source.store.write_tiles(
            job_id="archive-source",
            tiles=[
                replace(source.tiles[0], width=source.tiles[0].width + 1),
                source.tiles[1],
            ],
        )
        manifest = {
            **source.manifest,
            "artifact_sha256": source.store.capture_file_hashes("archive-source"),
        }
        source.store.write_manifest(job_id="archive-source", manifest=manifest)
        archive = source.store.build_bundle(job_id="archive-source")
    # Archive-level hashes are internally consistent; import must also validate
    # the image and its recorded geometry before making it a citable capture.
    assert Store.load_bundle(archive, require_tiles=True)["tiles_verified"] == 2
    _assert_refused_without_run(destination, archive)


@pytest.mark.parametrize(
    "limit",
    [
        "MAX_BUNDLE_IMPORT_BYTES",
        "MAX_BUNDLE_EXPANDED_BYTES",
        "MAX_BUNDLE_METADATA_BYTES",
        "MAX_BUNDLE_TILE_BYTES",
        "MAX_BUNDLE_MEMBERS",
    ],
)
def test_import_accepts_exact_archive_limits_and_refuses_one_unit_over(
    portable_capture,
    destination,
    tmp_path,
    monkeypatch,
    limit,
):
    from app import store as store_module

    with portable_capture.archive.open("rb") as compressed:
        with zstandard.ZstdDecompressor().stream_reader(compressed) as reader:
            expanded = reader.read()
    with tarfile.open(fileobj=io.BytesIO(expanded), mode="r:") as archive:
        members = archive.getmembers()
    # The parser also bounds extension headers, which getmembers intentionally
    # hides. End padding is not an archive member.
    header_count, offset = 0, 0
    while expanded[offset : offset + 512].strip(b"\0"):
        header = tarfile.TarInfo.frombuf(
            expanded[offset : offset + 512], "utf-8", "surrogateescape"
        )
        header_count += 1
        offset += 512 + ((header.size + 511) // 512) * 512
    value = {
        "MAX_BUNDLE_IMPORT_BYTES": portable_capture.archive.stat().st_size,
        "MAX_BUNDLE_EXPANDED_BYTES": len(expanded),
        "MAX_BUNDLE_METADATA_BYTES": max(
            item.size for item in members if item.isfile() and "/tiles/" not in item.name
        ),
        "MAX_BUNDLE_TILE_BYTES": max(item.size for item in members if "/tiles/" in item.name),
        "MAX_BUNDLE_MEMBERS": header_count,
    }[limit]
    monkeypatch.setattr(store_module, limit, value)
    allowed = Store(StorageConfig(tmp_path / "boundary-cache", tmp_path / "boundary.db"))
    try:
        assert (
            bundle_replay.import_bundle(allowed, portable_capture.archive, owner="alice")["state"]
            == "DONE"
        )
    finally:
        allowed.engine.dispose()
    monkeypatch.setattr(store_module, limit, value - 1)
    _assert_refused_without_run(
        destination, portable_capture.archive, code="bundle_too_large", status=413
    )


@pytest.mark.parametrize("reason", ["partial", "truncated", "validation"])
def test_import_preserves_incomplete_capture_provenance(
    portable_capture, destination, tmp_path, reason
):
    manifest = json.loads(portable_capture.paths.manifest_path.read_bytes())
    if reason == "partial":
        manifest["partial"] = True
    elif reason == "truncated":
        manifest["sweep_stats"]["truncated_by_max_steps"] = True
    else:
        manifest["validation_failures"] = ["The last captured sweep was incomplete"]
    archive = _rewrite_bundle(
        portable_capture,
        tmp_path / "partial.tar.zst",
        replacements={
            "manifest.json": json.dumps(manifest).encode("utf-8"),
        },
    )
    receipt = bundle_replay.import_bundle(destination, archive, owner="alice")
    assert receipt["state"] == "DONE" and receipt["partial"] is True
    with queued_owner("alice"):
        restored = destination.resolve_artifact(
            receipt["job_id"], "artifact/imported_manifest.json"
        )
        assert json.loads(restored.read_bytes()) == manifest


def test_cancelled_staged_import_has_no_run_or_consumed_idempotency_key(
    portable_capture, destination, monkeypatch
):
    cancelled = Event()
    real_load = Store.load_bundle

    def cancel_after_verified_staging(*args, **kwargs):
        evidence = real_load(*args, **kwargs)
        cancelled.set()
        return evidence

    with monkeypatch.context() as staged:
        staged.setattr(Store, "load_bundle", staticmethod(cancel_after_verified_staging))
        with pytest.raises(CancelledError):
            bundle_replay.import_bundle(
                destination,
                portable_capture.archive,
                owner="alice",
                idempotency_key="cancelled-upload",
                cancelled=cancelled,
            )
    assert _run_ids(destination) == set()
    receipt = bundle_replay.import_bundle(
        destination,
        portable_capture.archive,
        owner="alice",
        idempotency_key="cancelled-upload",
    )
    assert receipt["state"] == "DONE" and receipt["reused"] is False
    assert _run_ids(destination) == {receipt["job_id"]}


def test_simultaneous_import_retries_publish_one_owned_capture(portable_capture, destination):
    ready = Barrier(2)

    def restore():
        ready.wait(timeout=5)
        return bundle_replay.import_bundle(
            destination,
            portable_capture.archive,
            owner="alice",
            idempotency_key="simultaneous-import",
        )

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = [workers.submit(restore) for _ in range(2)]
        receipts = [first.result(timeout=20), second.result(timeout=20)]
    assert receipts[0]["job_id"] == receipts[1]["job_id"]
    assert sorted(receipt["reused"] for receipt in receipts) == [False, True]
    assert _run_ids(destination) == {receipts[0]["job_id"]}
    with destination.session() as session:
        assert len(session.exec(select(JobEventRecord)).all()) == 1
        assert len(session.exec(select(CaptureAdmissionRecord)).all()) == 1


def test_cancellation_before_commit_rolls_back_run_grant_event_and_key(
    portable_capture, destination, monkeypatch
):
    cancelled = Event()
    append_event = destination._append_event_in_session

    def cancel_after_rows_are_flushed(*args, **kwargs):
        result = append_event(*args, **kwargs)
        cancelled.set()
        return result

    with monkeypatch.context() as finalizing:
        finalizing.setattr(destination, "_append_event_in_session", cancel_after_rows_are_flushed)
        with pytest.raises(CancelledError):
            bundle_replay.import_bundle(
                destination,
                portable_capture.archive,
                owner="alice",
                idempotency_key="cancel-before-commit",
                cancelled=cancelled,
            )
    with destination.session() as session:
        for model in (RunRecord, ResourceOwner, CaptureAdmissionRecord, JobEventRecord):
            assert session.exec(select(model)).all() == []
    receipt = bundle_replay.import_bundle(
        destination,
        portable_capture.archive,
        owner="alice",
        idempotency_key="cancel-before-commit",
    )
    assert receipt["state"] == "DONE" and receipt["reused"] is False


def test_storage_failure_rolls_back_publication_and_leaves_key_retryable(
    portable_capture, destination, monkeypatch
):
    from sqlalchemy.exc import OperationalError

    append_event = destination._append_event_in_session

    def fail_after_publication_rows(*args, **kwargs):
        append_event(*args, **kwargs)
        raise OperationalError("COMMIT", {}, RuntimeError("controlled storage outage"))

    with monkeypatch.context() as failing:
        failing.setattr(destination, "_append_event_in_session", fail_after_publication_rows)
        with pytest.raises(bundle_replay.BundleImportError) as caught:
            bundle_replay.import_bundle(
                destination,
                portable_capture.archive,
                owner="alice",
                idempotency_key="storage-retry",
            )
    assert (caught.value.status_code, caught.value.code) == (503, "import_unavailable")
    with destination.session() as session:
        for model in (RunRecord, ResourceOwner, CaptureAdmissionRecord, JobEventRecord):
            assert session.exec(select(model)).all() == []
    receipt = bundle_replay.import_bundle(
        destination,
        portable_capture.archive,
        owner="alice",
        idempotency_key="storage-retry",
    )
    assert receipt["state"] == "DONE" and receipt["reused"] is False
