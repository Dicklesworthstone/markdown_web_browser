"""Markdown Web Browser application package."""

from pathlib import Path


def bundled_path(directory: str) -> Path:
    """Locate static resources in an installed wheel or a source checkout."""
    package = Path(__file__).resolve().parent
    installed = package / directory
    return installed if installed.is_dir() else package.parent / directory
