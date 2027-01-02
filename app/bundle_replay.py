"""Restore portable captures, or re-run local OCR against their original pixels."""

from __future__ import annotations

import asyncio
from concurrent.futures import CancelledError
import hashlib
import io
import json
import re
import tempfile
import threading
from dataclasses import fields, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any
from uuid import uuid4

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveFloat, PositiveInt
from sqlalchemy.exc import SQLAlchemyError

from app.capture_warnings import describe_failures
from app.ocr_client import OCRRequest, submit_tiles
from app.ocr_policy import settings_for_page, settings_for_policy, settings_for_unsure_lines
from app.settings import get_settings
from app.stitch import stitch_markdown
from app.store import (
    MAX_BUNDLE_IMPORT_BYTES as MAX_BUNDLE_IMPORT_BYTES,
    BundleLimitError,
    CaptureAdmission,
    CaptureAdmissionConflict,
    CaptureAdmissionGone,
    TILE_MANIFEST,
    Store,
    _unique_fields,
)
from app.tesseract import scripts_of
from app.tiler import TileSlice


class _ArchivedTile(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    index: NonNegativeInt
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    width: PositiveInt
    height: PositiveInt
    scale: PositiveFloat
    scale_x: PositiveFloat | None = None
    scale_y: PositiveFloat | None = None
    device_scale_factor: PositiveFloat = 1
    source_y_offset: float
    viewport_y_offset: float
    overlap_px: NonNegativeInt
    top_overlap_px: NonNegativeInt = 0
    bottom_overlap_px: NonNegativeInt = 0
    top_overlap_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    bottom_overlap_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    seam_top_hash: str | None = None
    seam_bottom_hash: str | None = None
    source_rect: tuple[float, float, float, float] | None = None
    source_crop_box: tuple[NonNegativeInt, NonNegativeInt, NonNegativeInt, NonNegativeInt] = (
        0,
        0,
        0,
        0,
    )
    source_width: NonNegativeInt = 0
    source_height: NonNegativeInt = 0
    coordinate_space: str = "CSS document offsets; screenshot physical-pixel source_rect"
    css_y_offset: int = 0
    css_height: NonNegativeInt = 0

    def restore(self, index: int, pixels: dict[str, bytes]) -> TileSlice:
        if (
            self.index != index
            or self.path != f"artifact/tiles/tile_{index:04d}.png"
            or self.path not in pixels
        ):
            raise ValueError("Replay requires contiguous tiles in their published capture order")
        data = pixels[self.path]
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            if image.size != (self.width, self.height):
                raise ValueError(f"Stored PNG dimensions disagree with {self.path}")
            image.verify()
        x, y, width, height = self.source_crop_box
        return TileSlice(
            **self.model_dump(exclude={"path", "source_crop_box"}),
            png_bytes=data,
            source_crop_x=x,
            source_crop_y=y,
            source_crop_width=width,
            source_crop_height=height,
        )


class BundleImportError(ValueError):
    """A bounded, public archive-import failure suitable for API and CLI clients."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code, self.code = status_code, code


def _cancelled(cancelled: threading.Event | None) -> None:
    if cancelled is not None and cancelled.is_set():
        raise CancelledError("Bundle import cancelled")


def _bundle_digest(path: Path, cancelled: threading.Event | None) -> str:
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as source:
        while chunk := source.read(64 * 1024):
            _cancelled(cancelled)
            size += len(chunk)
            if size > MAX_BUNDLE_IMPORT_BYTES:
                raise BundleLimitError("Compressed archive exceeds the 128 MiB import limit")
            digest.update(chunk)
    return digest.hexdigest()


def _import_warnings(manifest: dict[str, Any]) -> tuple[bool, list[str]]:
    sweeps = manifest.get("sweep_stats") or {}
    failures = manifest.get("validation_failures") or []
    source_warnings = manifest.get("warnings") or []
    if (
        not isinstance(sweeps, dict)
        or not isinstance(failures, list)
        or not isinstance(source_warnings, list)
        or ("partial" in manifest and type(manifest["partial"]) is not bool)
    ):
        raise ValueError("Invalid source capture completeness metadata")
    partial = bool(manifest.get("partial") or sweeps.get("truncated_by_max_steps") or failures)
    warnings = []
    for warning in source_warnings[:64]:
        message = (
            warning.get("message") or warning.get("code") if isinstance(warning, dict) else warning
        )
        if isinstance(message, str) and message:
            warnings.append(message[:512])
    if len(source_warnings) > 64:
        warnings.append("Additional original capture warnings are retained in the manifest.")
    if sweeps.get("truncated_by_max_steps"):
        warnings.append(
            "Capture reached its viewport-sweep limit; the original document may be incomplete."
        )
    if failures:
        warnings.append(describe_failures(failures))
    warnings.append(
        "Imported evidence has no server reprocessing checkpoint. Use local bundle replay to rerun OCR on its retained pixels."
    )
    return partial, warnings


def _import_manifest(original: dict[str, Any], *, url: str) -> dict[str, Any]:
    from app.capture import CaptureManifest

    # Only capture evidence fields can enter the active publication. The exact
    # original, including any historical identity, remains separate evidence.
    allowed = {entry.name for entry in fields(CaptureManifest)} | {
        "environment",
        "metadata_checklist",
        "timings",
        "partial",
        "ocr_provider",
    }
    discarded = {
        "profile_id",
        "profile_state_sha256",
        "profile_state_status",
        "request_options",
        "cache_seed",
        "cache_key",
        "cache_hit",
        "source_checkpoint_sha256",
        "source_capture_job_id",
        "capture_reused",
        "artifact_sha256",
        "embedding_model",
        "embedding_dim",
        "sections_embedded",
        "embedding_requested_model",
        "embedding_status",
    }
    manifest = {key: value for key, value in original.items() if key in allowed - discarded}
    manifest.update(
        url=url,
        profile_id=None,
        profile_state_sha256=None,
        cache_key=None,
        cache_seed=None,
        cache_hit=False,
        capture_reused=False,
        request_options={"url": url, "profile_id": None, "reuse_cache": False, "tags": []},
    )
    return manifest


def import_bundle(
    store: Store,
    bundle_path: Path,
    *,
    owner: str | None,
    idempotency_key: str | None = None,
    cancelled: threading.Event | None = None,
) -> dict[str, Any]:
    """Restore verified source evidence without browser, OCR, or embedding IO.

    The caller bounds concurrent workers and drains cancellation. Verification
    writes only private staging files; one Store transaction publishes the
    complete fresh capture and any durable idempotency receipt.
    """
    from app.schemas import BundleImportResponse, JobCreateRequest

    _cancelled(cancelled)
    try:
        if owner is not None and (not isinstance(owner, str) or not owner):
            raise ValueError("Invalid import owner")
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str)
            or re.fullmatch(r"[!-~]{1,200}", idempotency_key) is None
        ):
            raise ValueError(
                "Idempotency-Key must contain 1 to 200 visible ASCII characters without spaces"
            )
        digest = _bundle_digest(bundle_path, cancelled)
        admission = (
            CaptureAdmission(
                key_sha256=hashlib.sha256(idempotency_key.encode("ascii")).hexdigest(),
                request_sha256=digest,
                operation="bundle_import",
            )
            if idempotency_key is not None
            else None
        )
        if admission is not None:
            previous = store.fetch_capture_admission(owner=owner, admission=admission)
            if previous is not None:
                return BundleImportResponse.model_validate(
                    {**previous.result, "reused": True},
                ).model_dump(mode="json", by_alias=True)
        parent = store.config.cache_root.resolve() / "imports"
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if parent.is_symlink():
            raise ValueError("Import directory must not be a symbolic link")
        with tempfile.TemporaryDirectory(prefix=".staged-", dir=parent) as temporary:
            staged = Path(temporary)
            capture = store.load_bundle(bundle_path, restore_root=staged, cancelled=cancelled)
            original = capture["manifest"]
            # JSON publication must never accept non-finite or ambiguous values.
            json.dumps(original, allow_nan=False)
            url = JobCreateRequest(url=original.get("url")).url
            if len(url) > 8192:
                raise ValueError("Archived URL exceeds the 8192-character limit")
            for relative in ("links.json", "artifact/dom_overlay.json", "artifact/ocr_layout.json"):
                path = staged / relative
                if not path.exists():
                    continue
                value = json.loads(path.read_bytes(), object_pairs_hook=_unique_fields)
                json.dumps(value, allow_nan=False)
                if relative == "links.json" and isinstance(value, dict):
                    value = value.get("anchors", value.get("links"))
                if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
                    raise ValueError(f"Invalid archived source evidence: {relative}")
            if len(capture["tiles"]) > 4096:
                raise BundleLimitError("Archive exceeds the 4096-tile import limit")
            for index, row in enumerate(capture["tiles"]):
                _cancelled(cancelled)
                tile = _ArchivedTile.model_validate(row)
                try:
                    tile.restore(index, {tile.path: (staged / tile.path).read_bytes()})
                except (OSError, Image.DecompressionBombError) as exc:
                    raise ValueError(f"Invalid archived PNG: {tile.path}") from exc
            # Bind the response to the bytes actually verified even if a local
            # caller replaces the supplied upload path during processing.
            if _bundle_digest(bundle_path, cancelled) != digest:
                raise ValueError("Archive changed while it was being imported")
            files = {entry["path"]: entry for entry in capture["files"]}
            partial, warnings = _import_warnings(original)
            source_job_id = original.get("job_id")
            if source_job_id is not None and (
                not isinstance(source_job_id, str) or len(source_job_id) > 128
            ):
                source_job_id = None
            result = BundleImportResponse.model_validate(
                {
                    "schema": "mdwb.bundle-import.v1",
                    "job_id": uuid4().hex,
                    "url": url,
                    "state": "DONE",
                    "bundle_sha256": digest,
                    "source_manifest_sha256": files["manifest.json"]["sha256"],
                    "markdown_sha256": files["out.md"]["sha256"],
                    "source_job_id": source_job_id,
                    "imported_at": datetime.now(timezone.utc).isoformat(),
                    "restored_files": len(capture["restored"]) + 2,
                    "tiles_verified": capture["tiles_verified"],
                    "reused": False,
                    "partial": partial,
                    "warnings": warnings,
                }
            ).model_dump(mode="json", by_alias=True)
            manifest = _import_manifest(original, url=url)
            manifest["tiles_total"] = result["tiles_verified"]
            manifest["bundle_import"] = {**result, "reprocess_available": False}
            manifest["artifact_sha256"] = {
                relative: files[relative]["sha256"]
                for relative in capture["restored"]
                if not relative.startswith("artifact/tiles/")
            } | {"artifact/imported_manifest.json": result["source_manifest_sha256"]}
            return store.publish_imported_bundle(
                staged_root=staged,
                manifest=manifest,
                result=result,
                owner=owner,
                admission=admission,
                cancelled=cancelled,
            )
    except (CancelledError, CaptureAdmissionConflict, CaptureAdmissionGone):
        raise
    except BundleLimitError as exc:
        raise BundleImportError(413, "bundle_too_large", str(exc)) from exc
    except (ValueError, UnicodeError, TypeError, KeyError, RecursionError) as exc:
        raise BundleImportError(
            400, "bundle_invalid", str(exc).replace(str(bundle_path), "upload")
        ) from exc
    except (OSError, SQLAlchemyError) as exc:
        raise BundleImportError(
            503,
            "import_unavailable",
            "Capture import storage is unavailable; retry with the same key.",
        ) from exc


def replay_bundle(
    bundle: Path, out: Path, model: str | None = None, *, ocr_policy: str | None = None
) -> dict:
    if bundle.resolve() == out.resolve() or (out.exists() and bundle.samefile(out)):
        raise ValueError("Choose a Markdown output distinct from the input archive")
    settings = get_settings()
    # A portable bundle can come from any provider. Only the local operator
    # selects its replay engine and no archived bytes may go to a remote API.
    default = settings.ocr.backend if settings.ocr.local_engine else "focr"
    policy = ocr_policy.casefold() if ocr_policy is not None else default
    if policy not in {"focr", "tesseract"}:
        raise ValueError("Offline replay requires --ocr-policy focr or tesseract")
    if model is not None:
        if policy != "focr":
            raise ValueError(
                "--model is only available with focr. Set MDWB_TESSERACT_LANGUAGE for Tesseract"
            )
        settings = replace(settings, ocr=replace(settings.ocr, focr_model=model))
    local = settings_for_policy(settings, policy)

    capture = Store.load_bundle(bundle, replay_pixels=True)
    files = {f["path"]: f for f in capture["files"]}
    if "out.md" not in files or not capture["tiles"]:
        raise ValueError(
            "Pixel replay requires the original Markdown and at least one retained tile"
        )
    tiles = [
        _ArchivedTile.model_validate(row).restore(index, capture["pixels"])
        for index, row in enumerate(capture["tiles"])
    ]
    requests = [
        OCRRequest(tile_id=f"tile_{tile.index:04d}", tile_bytes=tile.png_bytes) for tile in tiles
    ]
    # Its first result shows in which script the page is written. Addresses are always Latin.
    text = re.sub(r"<!--.*?-->|\]\([^)]*\)|\w+://\S+", " ", capture["markdown"], flags=re.S)
    metadata = capture["manifest"].get("source_metadata")
    declared = metadata.get("language") if isinstance(metadata, dict) else None
    pdf = capture["manifest"].get("browser_transport") == "pdfium"
    # An older capture may have read the PDF in the wrong language, so its pages decide.
    scripts = [] if pdf else scripts_of(text, declared if isinstance(declared, str) else None)
    pages = [tile.png_bytes for tile in tiles] if pdf else []
    local, unreadable = asyncio.run(settings_for_page(local, scripts, pdf=pages))
    result = asyncio.run(submit_tiles(requests=requests, settings=local))
    if pdf and result.ocr_layouts and not unreadable:
        more, unreadable = asyncio.run(settings_for_unsure_lines(local, pages, result.ocr_layouts))
        if more.ocr.tesseract_language != local.ocr.tesseract_language:
            local = more
            result = asyncio.run(submit_tiles(requests=requests, settings=local))
    content = stitch_markdown(
        result.markdown_chunks,
        tiles,
        deduplicate_overlaps=False if pdf else None,
    ).markdown.encode("utf-8")
    with tempfile.TemporaryDirectory(dir=out.parent) as directory:
        staged = Path(directory) / "out.md"
        staged.write_bytes(content)
        staged.replace(out)
    return {
        "url": capture["manifest"].get("url"),
        "source_manifest_sha256": files["manifest.json"]["sha256"],
        "tile_manifest_sha256": files[TILE_MANIFEST]["sha256"] if TILE_MANIFEST in files else None,
        "capture_file_hashes_verified": bool(capture["manifest"].get("artifact_sha256")),
        "original_markdown_sha256": files["out.md"]["sha256"],
        "markdown_sha256": hashlib.sha256(content).hexdigest(),
        "tile_sha256": [tile.sha256 for tile in tiles],
        "backend": result.backend.backend_id,
        "model": local.ocr.model,
        "inference": result.local_service,
        "warnings": [warning for warning, _ in unreadable],
        "output": str(out),
    }
