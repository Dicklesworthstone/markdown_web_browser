"""Markdown Web Browser application package."""

import platform
from pathlib import Path

from decouple import Config, RepositoryEmpty


def bundled_path(directory: str) -> Path:
    """Locate static resources in an installed wheel or a source checkout."""
    package = Path(__file__).resolve().parent
    installed = package / directory
    return installed if installed.is_dir() else package.parent / directory


def config_root() -> Path:
    """Return the folder that holds the settings file and that its relative paths start from.

    The `mdwb` launcher names its checkout in MDWB_HOME. The command then works in any
    folder and never takes the .env of the project it is typed in for its own. Without
    the launcher this is the working directory.
    """
    return Path(Config(RepositoryEmpty())("MDWB_HOME", default=""))


def cft_platform() -> str:
    """Name Google's Chrome for Testing build for this Linux processor.

    ARM builds exist from version 153.0.8001.0 on.
    """
    return "linux-arm64" if platform.machine() == "aarch64" else "linux64"


def cft_executable_path(build: str, root: Path | None = None) -> Path:
    """Return where the installer places a Chrome for Testing build."""
    root = root or Path.home() / ".cache/mdwb/cft"
    return root / build / f"chrome-{cft_platform()}" / "chrome"
