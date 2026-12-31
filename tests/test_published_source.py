"""Bounded article reads use real SQLite grants and published filesystem bytes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from threading import BoundedSemaphore, Event, get_ident
from typing import Any

import pytest

from app import citations
from app.auth import ResourceOwner, current_owner, queued_owner
from app.citations import CitationError
from app.store import RunRecord, StorageConfig, Store


@pytest.fixture
def store(tmp_path):
    value = Store(StorageConfig(tmp_path / "cache", tmp_path / "runs.db"))
    yield value
    value.engine.dispose()


def _publish(store: Store, *, owner: str | None = None, links: bool = True, state: str = "DONE"):
    paths = store.allocate_run(
        job_id="article",
        url="https://example.org/report",
        owner=owner,
        started_at=datetime.now(timezone.utc),
    )
    if owner is not None:
        with store.session() as session:
            session.add(ResourceOwner(resource="job:article", owner_key=owner))
            session.commit()
    # Reading source identities needs the published inventory, not a PNG decode.
    tile_digest = hashlib.sha256(b"retained tile identity").hexdigest()
    markdown = (
        f"<!-- source: tile_0, y=0, sha256={tile_digest}, scale=1 -->\r\n"
        "# Résultats 😀\r\n\r\nRevenue is €42.50 and rose 12%.\r\n"
        "- [ ] Verify the café report.\r\n"
    ).encode("utf-8")
    paths.markdown_path.write_bytes(markdown)
    paths.artifacts_manifest_path.write_text(
        json.dumps(
            [
                {
                    "index": 0,
                    "path": "artifact/tiles/tile_0000.png",
                    "sha256": tile_digest,
                    "width": 600,
                    "height": 900,
                }
            ]
        ),
        encoding="utf-8",
    )
    if links:
        paths.links_path.write_text(
            json.dumps(
                {
                    "anchors": [
                        {
                            "href": "https://example.org/next",
                            "text": "Next report",
                            "source": "dom",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
    hashes = {
        "out.md": hashlib.sha256(markdown).hexdigest(),
        "artifact/artifacts.json": hashlib.sha256(
            paths.artifacts_manifest_path.read_bytes()
        ).hexdigest(),
    }
    if links:
        hashes["links.json"] = hashlib.sha256(paths.links_path.read_bytes()).hexdigest()
    manifest: dict[str, Any] = {
        "url": "https://example.org/report",
        "artifact_sha256": hashes,
        "tiles_total": 1,
    }
    with queued_owner(owner):
        store.write_manifest(job_id="article", manifest=manifest)
    store.update_status(job_id="article", status=state, finished_at=datetime.now(timezone.utc))
    return paths, markdown, manifest


async def test_article_consumer_receives_one_exact_published_unicode_crlf_revision(store):
    _paths, raw, manifest = _publish(store, owner="alice")
    request_thread = get_ident()

    def consume(source):
        assert get_ident() != request_thread
        assert current_owner() == "alice"
        assert source.job_id == "article" and source.url == "https://example.org/report"
        assert source.markdown.encode("utf-8") == raw
        assert source.markdown_sha256 == hashlib.sha256(raw).hexdigest()
        assert source.manifest == manifest
        assert source.known_sources == {(0, source.artifacts[0]["sha256"])}
        assert source.links["anchors"][0]["text"] == "Next report"
        quote = "€42.50"
        start = source.markdown.index(quote)
        assert source.markdown[start : start + len(quote)] == quote
        assert "\r\n" in source.markdown and "😀" in source.markdown
        return source.markdown_sha256, start, quote

    with queued_owner("alice"):
        digest, start, quote = await citations.consume_published_article(store, "article", consume)
    assert digest == manifest["artifact_sha256"]["out.md"]
    assert raw.decode("utf-8")[start : start + len(quote)] == quote


@pytest.mark.parametrize("reader", [None, "bob"])
async def test_private_article_requires_exact_owner_and_current_grant(store, reader):
    _publish(store, owner="alice")
    with queued_owner(reader), pytest.raises(CitationError) as caught:
        await citations.consume_published_article(store, "article", lambda source: source.markdown)
    assert caught.value.status == 404


async def test_anonymous_capture_promoted_by_a_grant_is_no_longer_anonymous(store):
    _publish(store)
    with store.session() as session:
        session.add(ResourceOwner(resource="job:article", owner_key="alice"))
        session.commit()
    with pytest.raises(CitationError) as caught:
        await citations.consume_published_article(store, "article", lambda source: source.markdown)
    assert caught.value.status == 404


@pytest.mark.parametrize("state", ["CAPTURING", "FAILED", "CANCELLED"])
async def test_article_refuses_uncompleted_runs_even_with_all_published_files(store, state):
    _publish(store, state=state)
    with pytest.raises(CitationError) as caught:
        await citations.consume_published_article(store, "article", lambda source: source.markdown)
    assert (caught.value.status, caught.value.code) == (409, "capture_incomplete")


@pytest.mark.parametrize(
    "change", ["legacy", "markdown-hash", "inventory-hash", "invalid-hash", "receipt"]
)
async def test_article_requires_complete_publication_hashes_and_independent_receipt(store, change):
    _paths, _raw, manifest = _publish(store)
    hashes = manifest["artifact_sha256"]
    if change == "receipt":
        with store.session() as session:
            record = session.get(RunRecord, "article")
            assert record is not None
            record.manifest_sha256 = None
            session.add(record)
            session.commit()
    else:
        if change == "legacy":
            manifest.pop("artifact_sha256")
        elif change == "invalid-hash":
            hashes["out.md"] = "not a sha256"
        else:
            hashes.pop("out.md" if change == "markdown-hash" else "artifact/artifacts.json")
        store.write_manifest(job_id="article", manifest=manifest)
    with pytest.raises(CitationError) as caught:
        await citations.consume_published_article(store, "article", lambda source: source.markdown)
    expected = "source_mismatch" if change == "invalid-hash" else "source_unverified"
    assert (caught.value.status, caught.value.code) == (409, expected)


@pytest.mark.parametrize(
    "artifact", ["out.md", "artifact/artifacts.json", "links.json", "manifest"]
)
@pytest.mark.parametrize("change", ["tampered", "missing"])
async def test_published_article_refuses_changed_or_missing_files_before_consuming(
    store, artifact, change
):
    paths, _raw, _manifest = _publish(store)
    target = paths.manifest_path if artifact == "manifest" else paths.root / artifact
    if change == "tampered":
        target.write_bytes(target.read_bytes() + b" ")
    else:
        target.rename(target.with_suffix(target.suffix + ".held"))
    consumed = []
    with pytest.raises(CitationError) as caught:
        await citations.consume_published_article(
            store, "article", lambda source: consumed.append(source)
        )
    assert (caught.value.status, caught.value.code) == (409, "source_mismatch")
    assert consumed == []


async def test_mutating_text_and_its_manifest_hash_cannot_forge_a_publication(store):
    paths, raw, manifest = _publish(store)
    changed = raw.replace(b"12%", b"99%")
    paths.markdown_path.write_bytes(changed)
    manifest["artifact_sha256"]["out.md"] = hashlib.sha256(changed).hexdigest()
    paths.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(CitationError) as caught:
        await citations.consume_published_article(store, "article", lambda source: source.markdown)
    assert (caught.value.status, caught.value.code) == (409, "source_mismatch")


async def test_absent_links_are_empty_but_unpublished_existing_links_are_refused(store):
    paths, _raw, _manifest = _publish(store, links=False)
    assert (
        await citations.consume_published_article(store, "article", lambda source: source.links)
        == []
    )
    paths.links_path.write_text("[]", encoding="utf-8")
    with pytest.raises(CitationError) as caught:
        await citations.consume_published_article(store, "article", lambda source: source.links)
    assert (caught.value.status, caught.value.code) == (409, "source_unverified")


@pytest.mark.parametrize("bound", ["MAX_ARTICLE_SOURCE_BYTES", "MAX_ARTICLE_METADATA_BYTES"])
async def test_article_limits_count_exact_file_bytes_before_decoding(store, monkeypatch, bound):
    paths, raw, _manifest = _publish(store)
    size = (
        len(raw)
        if bound == "MAX_ARTICLE_SOURCE_BYTES"
        else max(
            len(path.read_bytes())
            for path in (paths.manifest_path, paths.artifacts_manifest_path, paths.links_path)
        )
    )
    monkeypatch.setattr(citations, bound, size)
    assert (
        await citations.consume_published_article(store, "article", lambda source: source.markdown)
        == raw.decode()
    )
    monkeypatch.setattr(citations, bound, size - 1)
    with pytest.raises(CitationError) as caught:
        await citations.consume_published_article(store, "article", lambda source: source.markdown)
    assert (caught.value.status, caught.value.code) == (413, "source_too_large")


@pytest.mark.parametrize("invalid", ["utf8", "manifest-json", "inventory-json"])
async def test_article_rejects_unreadable_published_content(store, invalid):
    paths, _raw, manifest = _publish(store)
    if invalid == "manifest-json":
        paths.manifest_path.write_bytes(b"{not JSON")
    else:
        relative = "out.md" if invalid == "utf8" else "artifact/artifacts.json"
        payload = b"\xff\xfe" if invalid == "utf8" else b"{not JSON"
        (paths.root / relative).write_bytes(payload)
        manifest["artifact_sha256"][relative] = hashlib.sha256(payload).hexdigest()
        store.write_manifest(job_id="article", manifest=manifest)
    with pytest.raises(CitationError) as caught:
        await citations.consume_published_article(store, "article", lambda source: source.markdown)
    assert caught.value.status == 409
    assert str(paths.root) not in str(caught.value)


def _publish_auxiliary_evidence(store: Store):
    paths, _raw, manifest = _publish(store)
    relative = "artifact/dom_overlay.json"
    payload = b'[{"text":"Verified auxiliary evidence"}]'
    path = paths.root / relative
    path.write_bytes(payload)
    manifest["artifact_sha256"][relative] = hashlib.sha256(payload).hexdigest()
    store.write_manifest(job_id="article", manifest=manifest)
    return relative, path, payload


async def test_auxiliary_evidence_read_by_consumer_is_rechecked_before_returning(store):
    relative, path, payload = _publish_auxiliary_evidence(store)

    def consume(source):
        assert source.read_artifact(relative, limit=len(payload)) == payload
        changed = payload.replace(b"Verified", b"Modified")
        assert len(changed) == len(payload)
        path.write_bytes(changed)
        return "must not return changed citation evidence"

    with pytest.raises(CitationError) as caught:
        await citations.consume_published_article(store, "article", consume)
    assert (caught.value.status, caught.value.code) == (409, "source_changed")


async def test_auxiliary_evidence_reader_honors_its_explicit_byte_limit(store):
    relative, _path, payload = _publish_auxiliary_evidence(store)
    assert (
        await citations.consume_published_article(
            store,
            "article",
            lambda source: source.read_artifact(relative, limit=len(payload)),
        )
        == payload
    )
    with pytest.raises(CitationError) as caught:
        await citations.consume_published_article(
            store,
            "article",
            lambda source: source.read_artifact(relative, limit=len(payload) - 1),
        )
    assert (caught.value.status, caught.value.code) == (413, "source_too_large")


@pytest.mark.parametrize(
    "change",
    [
        "source",
        "same-bytes-replacement",
        "manifest",
        "links-appeared",
        "grant",
        "run-identity",
        "root",
    ],
)
async def test_article_rechecks_files_and_authorization_after_consumer(store, change):
    paths, raw, manifest = _publish(store, owner="alice", links=change != "links-appeared")

    def consume(source):
        assert source.markdown.encode() == raw
        if change == "source":
            paths.markdown_path.write_bytes(raw + b"Changed while extracting")
        elif change == "same-bytes-replacement":
            paths.markdown_path.rename(paths.markdown_path.with_suffix(".held"))
            paths.markdown_path.write_bytes(raw)
        elif change == "manifest":
            paths.manifest_path.write_text(
                json.dumps({**manifest, "validation_failures": ["changed"]}), encoding="utf-8"
            )
        elif change == "links-appeared":
            paths.links_path.write_text("[]", encoding="utf-8")
        elif change == "root":
            held = paths.root.with_name(paths.root.name + ".held")
            paths.root.rename(held)
            paths.root.symlink_to(held, target_is_directory=True)
        else:
            with store.session() as session:
                if change == "grant":
                    grant = session.get(ResourceOwner, "job:article")
                    assert grant is not None
                    session.delete(grant)
                else:
                    record = session.get(RunRecord, "article")
                    assert record is not None
                    record.started_at += timedelta(days=1)
                    session.add(record)
                session.commit()
        return "must not escape as a verified result"

    with queued_owner("alice"), pytest.raises(CitationError) as caught:
        await citations.consume_published_article(store, "article", consume)
    assert caught.value.status == (404 if change == "grant" else 409)
    if change != "grant":
        assert caught.value.code == "source_changed"
    assert str(paths.root) not in str(caught.value)


async def test_article_refuses_fifo_source_without_waiting_for_a_writer(store):
    paths, _raw, _manifest = _publish(store)
    paths.markdown_path.rename(paths.markdown_path.with_suffix(".held"))
    os.mkfifo(paths.markdown_path)
    with pytest.raises(CitationError) as caught:
        await asyncio.wait_for(
            citations.consume_published_article(
                store,
                "article",
                lambda source: source.markdown,
            ),
            timeout=5,
        )
    assert caught.value.status == 409


async def test_repeated_cancellation_drains_consumer_before_releasing_read_capacity(
    store, monkeypatch
):
    _publish(store)
    entered, leave, finished = Event(), Event(), Event()
    monkeypatch.setattr(citations, "_ARTICLE_READ_SLOTS", BoundedSemaphore(1))

    def blocked_consumer(source):
        entered.set()
        try:
            assert leave.wait(10), "The test must release the article consumer"
            return source.markdown
        finally:
            finished.set()

    task = asyncio.create_task(
        citations.consume_published_article(store, "article", blocked_consumer)
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and not finished.is_set()
        monkeypatch.setattr(citations, "_ARTICLE_READ_WAIT_SECONDS", 0.05)
        with pytest.raises(CitationError) as caught:
            await citations.consume_published_article(
                store, "article", lambda source: source.markdown
            )
        assert (caught.value.status, caught.value.code) == (429, "article_capacity")
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and not finished.is_set()
    finally:
        leave.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()
    assert (
        await citations.consume_published_article(store, "article", lambda source: source.job_id)
        == "article"
    )


async def test_readers_wait_for_their_turn(store, monkeypatch):
    """Several agents that cite at the same moment must all get their answer."""
    _publish(store)
    entered, leave = Event(), Event()
    monkeypatch.setattr(citations, "_ARTICLE_READ_SLOTS", BoundedSemaphore(1))

    def slow(source):
        entered.set()
        assert leave.wait(10), "The test must release the first reader"
        return source.job_id

    first = asyncio.create_task(citations.consume_published_article(store, "article", slow))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        others = [
            asyncio.create_task(
                citations.consume_published_article(store, "article", lambda source: source.job_id)
            )
            for _ in range(6)
        ]
        await asyncio.sleep(0.1)
        assert not any(task.done() for task in others)
    finally:
        leave.set()
    assert await asyncio.gather(first, *others) == ["article"] * 7


async def test_refused_reader_learns_when_to_try_again(store, monkeypatch):
    """The command line waits only if the answer names a time."""
    from fastapi import HTTPException

    from app import main

    occupied = BoundedSemaphore(1)
    assert occupied.acquire(blocking=False)
    monkeypatch.setattr(citations, "_ARTICLE_READ_SLOTS", occupied)
    monkeypatch.setattr(citations, "_ARTICLE_READ_WAIT_SECONDS", 0)
    monkeypatch.setattr(main, "_active_store", lambda: store)
    with pytest.raises(HTTPException) as refused:
        await main._article_extraction_input("article", lambda source: source.job_id)
    assert refused.value.status_code == 429
    assert refused.value.headers == {"Retry-After": "1"}


async def test_failed_consumer_releases_read_capacity(store, monkeypatch):
    _publish(store)
    monkeypatch.setattr(citations, "_ARTICLE_READ_SLOTS", BoundedSemaphore(1))

    def failed_consumer(_source):
        raise RuntimeError("Consumer failed")

    with pytest.raises(RuntimeError, match="Consumer failed"):
        await citations.consume_published_article(store, "article", failed_consumer)
    assert (
        await citations.consume_published_article(store, "article", lambda source: source.job_id)
        == "article"
    )
