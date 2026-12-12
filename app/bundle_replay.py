"""Re-run local OCR against the original PNG bytes of a portable capture."""
from __future__ import annotations

import asyncio
import hashlib
import io
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Annotated

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveFloat, PositiveInt

from app.ocr_client import OCRRequest, submit_tiles
from app.ocr_policy import settings_for_policy
from app.settings import get_settings
from app.stitch import stitch_markdown
from app.store import TILE_MANIFEST, Store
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
    source_crop_box: tuple[NonNegativeInt, NonNegativeInt, NonNegativeInt, NonNegativeInt] = (0, 0, 0, 0)
    source_width: NonNegativeInt = 0
    source_height: NonNegativeInt = 0
    coordinate_space: str = "CSS document offsets; screenshot physical-pixel source_rect"
    css_y_offset: int = 0
    css_height: NonNegativeInt = 0

    def restore(self, index: int, pixels: dict[str, bytes]) -> TileSlice:
        if self.index != index or self.path != f"artifact/tiles/tile_{index:04d}.png" or self.path not in pixels:
            raise ValueError("Replay requires contiguous tiles in their published capture order")
        data = pixels[self.path]
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            if image.size != (self.width, self.height):
                raise ValueError(f"Stored PNG dimensions disagree with {self.path}")
            image.verify()
        x, y, width, height = self.source_crop_box
        return TileSlice(
            **self.model_dump(exclude={"path", "source_crop_box"}), png_bytes=data,
            source_crop_x=x, source_crop_y=y, source_crop_width=width, source_crop_height=height,
        )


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
            raise ValueError("--model is only available with focr. Set MDWB_TESSERACT_LANGUAGE for Tesseract")
        settings = replace(settings, ocr=replace(settings.ocr, focr_model=model))
    local = settings_for_policy(settings, policy)

    capture = Store.load_bundle(bundle, replay_pixels=True)
    files = {f["path"]: f for f in capture["files"]}
    if "out.md" not in files or not capture["tiles"]:
        raise ValueError("Pixel replay requires the original Markdown and at least one retained tile")
    tiles = [
        _ArchivedTile.model_validate(row).restore(index, capture["pixels"])
        for index, row in enumerate(capture["tiles"])
    ]
    requests = [OCRRequest(tile_id=f"tile_{tile.index:04d}", tile_bytes=tile.png_bytes) for tile in tiles]
    result = asyncio.run(submit_tiles(requests=requests, settings=local))
    pdf = capture["manifest"].get("browser_transport") == "pdfium"
    content = stitch_markdown(
        result.markdown_chunks, tiles, deduplicate_overlaps=False if pdf else None,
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
        "output": str(out),
    }
