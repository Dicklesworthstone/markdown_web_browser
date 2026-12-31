#!/usr/bin/env python3
"""Installer helpers: repair legacy .env residue, fetch the pinned Chrome for Testing and fmd."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path

from app import cft_executable_path, cft_platform
from app.rendering import FMD_VERSION

USER_AGENT = "mdwb-installer (+https://github.com/Dicklesworthstone/markdown_web_browser)"
CFT_URL = (
    "https://storage.googleapis.com/chrome-for-testing-public/"
    "{build}/{platform}/chrome-{platform}.zip"
)
FMD_URL = (
    "https://github.com/Dicklesworthstone/franken_markdown/releases/download/"
    "v{version}/fmd-{target}.tar.gz"
)
# Checksums of the 0.11.1 archives; a new version needs new ones.
FMD_ARCHIVES = {
    "Linux x86_64": (
        "x86_64-unknown-linux-gnu",
        "7a709f9bb9e0d230d51e79b1568c2ba116477db07e6becc34cb401c76a2475d2",
    ),
    "Linux aarch64": (
        "aarch64-unknown-linux-gnu",
        "6d56e0475704b221c63b77697678cf34894dde8355f539b0090742251d213acf",
    ),
    "Darwin x86_64": (
        "x86_64-apple-darwin",
        "d0ab3cb1d247de47e881f7df12a00478991e9e928ce2447b0f5b295ee43bb0a8",
    ),
    "Darwin arm64": (
        "aarch64-apple-darwin",
        "c552f3d110df50fc768baf86eb242208df01caffda8f6769017667e6eb1ca38e",
    ),
}
HOSTED_OCR = "https://ai2endpoints.cirrascale.ai/api"
ESC = "\x1b["
BARE_BUILD = re.compile(r"chrome-\d+\.\d+\.\d+\.\d+")


def repair_legacy_env(path: Path, build: str) -> tuple[Path, int] | None:
    """Remove the log lines that installers before a4585d6 wrote into ``.env``.

    Their detect_cft_version printed colored progress to stdout and the caller captured it as
    CFT_VERSION, so every rerun appended the residue again. Only that residue is touched: lines
    starting with an ANSI escape, the bare build lines it left behind, and an escape-laden
    CFT_VERSION value, which becomes the pinned build. Any other file stays byte-for-byte.
    Returns the backup path and the number of lines removed, or None when nothing changed.
    """
    original = path.read_bytes()
    lines = original.decode("utf-8").splitlines(keepends=True)
    if not any(line.startswith((ESC, "CFT_VERSION=" + ESC)) for line in lines):
        return None
    if path.is_symlink():
        raise RuntimeError(f"{path} is a symlink; remove lines starting with ESC[ by hand")
    kept = []
    for line in lines:
        body = line.rstrip("\r\n")
        if body.startswith(ESC) or BARE_BUILD.fullmatch(body):
            continue
        if body.startswith("CFT_VERSION=" + ESC):
            line = f"CFT_VERSION=chrome-{build}\n"
        kept.append(line)
    backup = _replace_env(path, original, "".join(kept), "legacy-cft")
    return backup, len(lines) - len(kept)


def _replace_env(path: Path, original: bytes, content: str, reason: str) -> Path:
    """Swap in new settings in one step and return the backup of the old ones."""
    mode = stat.S_IMODE(path.stat().st_mode)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup = path.with_name(f"{path.name}.bak-{reason}-{stamp}")
    with backup.open("xb") as stream:
        stream.write(original)
    backup.chmod(mode)
    fd, staged = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "wb") as stream:
        stream.write(content.encode("utf-8"))
    os.chmod(staged, mode)
    os.replace(staged, path)
    return backup


def local_ocr_server_available() -> bool:
    """Whether the server that old settings point at runs, or can be started by the app."""
    if importlib.util.find_spec("vllm") is not None:
        return True
    try:
        socket.create_connection(("localhost", 8001), timeout=2).close()
    except OSError:
        return False
    return True


def repair_ocr_defaults(
    path: Path,
    *,
    tesseract: bool,
    server_available: Callable[[], bool] = local_ocr_server_available,
) -> tuple[Path, bool] | None:
    """Let a capture finish with the OCR settings that installers wrote before 2026-12-30.

    Those pointed at http://localhost:8001, where nobody runs a server, next to a placeholder
    key. The address is cleared when no such server exists. If that leaves no OCR at all,
    Tesseract is selected. Settings that somebody chose are never changed. Returns the backup
    path and whether Tesseract was selected, or None when nothing changed.
    """
    original = path.read_bytes()
    lines = original.decode("utf-8").splitlines(keepends=True)
    values: dict[str, str] = {}
    for line in lines:
        name, separator, value = line.partition("=")
        if separator and not name.lstrip().startswith("#"):
            values[name.strip()] = value.strip()
    if values.get("OCR_LOCAL_URL") != "http://localhost:8001" or server_available():
        return None
    if path.is_symlink():
        raise RuntimeError(f"{path} is a symlink; clear OCR_LOCAL_URL there by hand")
    unconfigured = (
        all(values.get(name, "") in {"", "sk-***"} for name in ("OLMOCR_API_KEY", "OCR_API_KEY"))
        and all(
            values.get(name, HOSTED_OCR) in {"", HOSTED_OCR}
            for name in ("OLMOCR_SERVER", "OCR_SERVER")
        )
        and not values.get("OCR_REMOTE_PROVIDER")
        and values.get("MDWB_OCR_BACKEND", "auto").lower() == "auto"
    )
    select = tesseract and unconfigured
    kept = []
    for line in lines:
        name = line.split("=", 1)[0].strip()
        if name == "OCR_LOCAL_URL":
            line = "OCR_LOCAL_URL=\n"
        elif name == "MDWB_OCR_BACKEND" and select:
            continue
        kept.append(line)
    if select:
        if not kept[-1].endswith("\n"):
            kept[-1] += "\n"
        kept.append("MDWB_OCR_BACKEND=tesseract\n")
    return _replace_env(path, original, "".join(kept), "ocr"), select


def download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=600) as response:
        return response.read()


def install_cft(
    build: str,
    sha256: str,
    root: Path | None = None,
    fetch: Callable[[str], bytes] = download,
) -> Path:
    """Place this processor's verified archive where ``cft_executable_path`` looks for it.

    The archive is hashed in memory and nothing is extracted unless it matches ``sha256``.
    Extraction goes to ``root/.<build>.partial`` and is renamed into place, so an interrupted
    run never looks installed; a leftover staging dir is reported rather than reused.
    """
    executable = cft_executable_path(build, root)
    final = executable.parent.parent
    root = final.parent
    inside = executable.relative_to(final)
    if executable.is_file():
        return executable
    if final.exists():
        raise RuntimeError(f"{final} exists without {inside}; move it aside")
    staging = root / f".{build}.partial"
    if staging.exists():
        raise RuntimeError(f"{staging} is left from an interrupted install; move it aside")
    archive = fetch(CFT_URL.format(build=build, platform=cft_platform()))
    observed = hashlib.sha256(archive).hexdigest()
    if observed != sha256:
        raise RuntimeError(
            f"Chrome for Testing {build} archive checksum mismatch ({observed}); "
            "nothing was extracted"
        )
    root.mkdir(parents=True, exist_ok=True)
    staging.mkdir()
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        for member in bundle.infolist():
            extracted = Path(bundle.extract(member, staging))
            mode = (member.external_attr >> 16) & 0o777
            if mode and not member.is_dir():
                extracted.chmod(mode)
    if not (staging / inside).is_file():
        raise RuntimeError(f"archive has no {inside}; extracted to {staging}")
    staging.rename(final)
    return executable


def _is_pinned_fmd(executable: Path) -> bool:
    try:
        run = subprocess.run([executable, "--version"], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return run.stdout.strip() == f"fmd {FMD_VERSION}".encode()


def install_fmd(directory: Path | None = None, fetch: Callable[[str], bytes] = download) -> Path:
    """Place the verified fmd beside this Python, where exports look for it first.

    The archive is hashed in memory. A program that doesn't start on this system or names
    another version never takes the place of one that was there.
    """
    executable = (directory or Path(sys.executable).parent) / "fmd"
    if _is_pinned_fmd(executable):
        return executable
    system = f"{platform.system()} {platform.machine()}"
    if system not in FMD_ARCHIVES:
        raise RuntimeError(f"fmd {FMD_VERSION} has no build for {system}")
    target, sha256 = FMD_ARCHIVES[system]
    archive = fetch(FMD_URL.format(version=FMD_VERSION, target=target))
    observed = hashlib.sha256(archive).hexdigest()
    if observed != sha256:
        raise RuntimeError(
            f"fmd {FMD_VERSION} archive checksum mismatch ({observed}); nothing was installed"
        )
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as bundle:
        program = bundle.extractfile("fmd")
        if program is None:
            raise RuntimeError(f"fmd {FMD_VERSION} archive holds no program")
        content = program.read()
    with tempfile.TemporaryDirectory(dir=executable.parent, prefix=".fmd.") as folder:
        staged = Path(folder) / "fmd"
        staged.write_bytes(content)
        staged.chmod(0o755)
        if not _is_pinned_fmd(staged):
            raise RuntimeError(f"fmd {FMD_VERSION} does not start on this system")
        staged.replace(executable)
    return executable


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    repair = commands.add_parser("repair-legacy-env", help="remove pre-a4585d6 installer residue")
    repair.add_argument("--env", type=Path, default=Path(".env"))
    repair.add_argument("--build", required=True)
    ocr = commands.add_parser(
        "repair-ocr-defaults", help="replace the OCR defaults that never worked"
    )
    ocr.add_argument("--env", type=Path, default=Path(".env"))
    fetch = commands.add_parser("install-cft", help="fetch the pinned Linux CfT archive")
    fetch.add_argument("--build", required=True)
    fetch.add_argument("--sha256", required=True)
    fetch.add_argument("--root", type=Path)
    commands.add_parser("install-fmd", help="fetch the pinned program for HTML and PDF exports")
    args = parser.parse_args(argv)
    try:
        if args.command == "repair-legacy-env":
            result = repair_legacy_env(args.env, args.build)
            if result is not None:
                backup, removed = result
                print(
                    f"Repaired {args.env}: removed {removed} installer log lines and set "
                    f"CFT_VERSION=chrome-{args.build}; original kept at {backup}"
                )
        elif args.command == "repair-ocr-defaults":
            changed = repair_ocr_defaults(args.env, tesseract=shutil.which("tesseract") is not None)
            if changed is not None:
                backup, selected = changed
                print(
                    f"Repaired {args.env}: no OCR server runs at http://localhost:8001"
                    + ("; pages are now read with Tesseract" if selected else "")
                    + f". Original kept at {backup}"
                )
        elif args.command == "install-fmd":
            print(f"fmd executable: {install_fmd()}")
        else:
            executable = install_cft(args.build, args.sha256, args.root)
            print(f"Chrome for Testing executable: {executable}")
    except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
