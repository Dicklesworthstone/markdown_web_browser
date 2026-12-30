from __future__ import annotations

import hashlib
import io
import stat
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from app import cft_executable_path
from app.rendering import FMD_VERSION
from scripts import install_helpers
from scripts.install_helpers import (
    install_cft,
    install_fmd,
    repair_legacy_env,
    repair_ocr_defaults,
)

BUILD = "130.0.6723.69"
DETECTING = "\x1b[0;34mDetecting Playwright Chromium version...\x1b[0m"
DETECTED = "\x1b[0;32m✓ Detected Playwright Chromium: chrome-143.0.7499.4\x1b[0m"


def _legacy_env() -> str:
    # Shape of a .env after several pre-a4585d6 installer reruns (ts2, 2026-10-15).
    residue = f"{DETECTED}\nchrome-143.0.7499.4\n" * 3
    return (
        "# --- Required for mdwb CLI + ops automation ---\n"
        "API_BASE_URL=http://localhost:8000\n"
        "CFT_LABEL=Stable-1\n"
        "PLAYWRIGHT_CHANNEL=cft\n"
        f"{residue}"
        "OLMOCR_API_KEY=sk-test\n"
        f"CFT_VERSION={DETECTING}\n"
    )


def test_repair_legacy_env_strips_installer_residue_and_keeps_backup(tmp_path: Path):
    env = tmp_path / ".env"
    env.write_text(_legacy_env(), encoding="utf-8")
    env.chmod(0o640)
    original = env.read_bytes()

    result = repair_legacy_env(env, BUILD)

    assert result is not None
    backup, removed = result
    assert removed == 6
    assert backup.read_bytes() == original
    assert stat.S_IMODE(backup.stat().st_mode) == 0o640
    assert stat.S_IMODE(env.stat().st_mode) == 0o640
    assert env.read_text(encoding="utf-8") == (
        "# --- Required for mdwb CLI + ops automation ---\n"
        "API_BASE_URL=http://localhost:8000\n"
        "CFT_LABEL=Stable-1\n"
        "PLAYWRIGHT_CHANNEL=cft\n"
        "OLMOCR_API_KEY=sk-test\n"
        f"CFT_VERSION=chrome-{BUILD}\n"
    )
    assert repair_legacy_env(env, BUILD) is None


def test_repair_legacy_env_leaves_clean_env_byte_for_byte(tmp_path: Path):
    env = tmp_path / ".env"
    clean = b"CFT_VERSION=chrome-131.0.6778.85\nPLAYWRIGHT_CHANNEL=cft\nchrome-note=kept\n"
    env.write_bytes(clean)

    assert repair_legacy_env(env, BUILD) is None
    assert env.read_bytes() == clean
    assert sorted(path.name for path in tmp_path.iterdir()) == [".env"]


def test_repair_legacy_env_refuses_symlinked_env(tmp_path: Path):
    target = tmp_path / "real.env"
    target.write_text(_legacy_env(), encoding="utf-8")
    env = tmp_path / ".env"
    env.symlink_to(target)

    with pytest.raises(RuntimeError, match="symlink"):
        repair_legacy_env(env, BUILD)
    assert env.is_symlink()
    assert target.read_text(encoding="utf-8") == _legacy_env()


SHIPPED_OCR = (
    "OLMOCR_SERVER=https://ai2endpoints.cirrascale.ai/api\n"
    "OLMOCR_API_KEY=sk-***\n"
    "OCR_LOCAL_URL=http://localhost:8001\n"
    "MDWB_OCR_BACKEND=auto\n"
    "RUNS_DB_PATH=runs.db\n"
)


@pytest.mark.parametrize(
    ("old", "new", "tesseract", "selected"),
    [
        ("", "", True, True),
        ("", "", False, False),
        ("sk-***", "sk-real", True, False),
        ("https://ai2endpoints.cirrascale.ai/api", "http://gpu-box:9000", True, False),
        ("MDWB_OCR_BACKEND=auto", "MDWB_OCR_BACKEND=focr", True, False),
        ("RUNS_DB_PATH", "OCR_REMOTE_PROVIDER=gemini\nRUNS_DB_PATH", True, False),
    ],
)
def test_repair_ocr_defaults_picks_tesseract_only_when_nobody_configured_ocr(
    tmp_path: Path, old: str, new: str, tesseract: bool, selected: bool
):
    env = tmp_path / ".env"
    original = SHIPPED_OCR.replace(old, new) if old else SHIPPED_OCR
    env.write_text(original, encoding="utf-8")
    env.chmod(0o600)

    result = repair_ocr_defaults(env, tesseract=tesseract, server_available=lambda: False)

    assert result is not None
    backup, chosen = result
    assert chosen is selected
    assert backup.read_text(encoding="utf-8") == original
    expected = original.replace("OCR_LOCAL_URL=http://localhost:8001", "OCR_LOCAL_URL=")
    if selected:
        expected = expected.replace("MDWB_OCR_BACKEND=auto\n", "") + "MDWB_OCR_BACKEND=tesseract\n"
    assert env.read_text(encoding="utf-8") == expected
    assert stat.S_IMODE(env.stat().st_mode) == stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert repair_ocr_defaults(env, tesseract=tesseract, server_available=lambda: False) is None


@pytest.mark.parametrize(
    ("content", "available"),
    [
        (SHIPPED_OCR, True),
        (SHIPPED_OCR.replace("8001", "9001"), False),
        ("MDWB_OCR_BACKEND=auto\n", False),
    ],
)
def test_repair_ocr_defaults_leaves_a_working_or_chosen_server_alone(
    tmp_path: Path, content: str, available: bool
):
    env = tmp_path / ".env"
    env.write_text(content, encoding="utf-8")
    assert repair_ocr_defaults(env, tesseract=True, server_available=lambda: available) is None
    assert env.read_text(encoding="utf-8") == content
    assert sorted(path.name for path in tmp_path.iterdir()) == [".env"]


def _cft_archive(folder: str = "chrome-linux64") -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as bundle:
        for name, mode, body in (
            (f"{folder}/chrome", 0o755, b"#!/bin/sh\necho 'Google Chrome for Testing'\n"),
            (f"{folder}/resources.pak", 0o644, b"data"),
        ):
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFREG | mode) << 16
            bundle.writestr(info, body)
    return stream.getvalue()


@pytest.mark.parametrize(
    ("machine", "build_platform"), [("x86_64", "linux64"), ("aarch64", "linux-arm64")]
)
def test_install_cft_extracts_verified_archive_with_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, machine: str, build_platform: str
):
    monkeypatch.setattr("platform.machine", lambda: machine)
    archive = _cft_archive(f"chrome-{build_platform}")
    urls: list[str] = []

    def fetch(url: str) -> bytes:
        urls.append(url)
        return archive

    executable = install_cft(BUILD, hashlib.sha256(archive).hexdigest(), tmp_path, fetch)

    assert executable == tmp_path / BUILD / f"chrome-{build_platform}" / "chrome"
    assert urls == [
        f"https://storage.googleapis.com/chrome-for-testing-public/{BUILD}/{build_platform}/"
        f"chrome-{build_platform}.zip"
    ]
    assert stat.S_IMODE(executable.stat().st_mode) == 0o755
    assert stat.S_IMODE((executable.parent / "resources.pak").stat().st_mode) == 0o644
    assert sorted(path.name for path in tmp_path.iterdir()) == [BUILD]


def test_install_cft_refuses_digest_mismatch_before_extracting(tmp_path: Path):
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        install_cft(BUILD, "0" * 64, tmp_path / "cft", lambda _url: _cft_archive())
    assert not (tmp_path / "cft").exists()


def test_install_cft_reuses_present_build_without_fetching(tmp_path: Path):
    executable = cft_executable_path(BUILD, tmp_path)
    executable.parent.mkdir(parents=True)
    executable.write_text("present")

    def fetch(_url: str) -> bytes:
        raise AssertionError("must not download an installed build")

    assert install_cft(BUILD, "0" * 64, tmp_path, fetch) == executable


@pytest.mark.parametrize("leftover", [BUILD, f".{BUILD}.partial"])
def test_install_cft_reports_incomplete_dirs_without_fetching(tmp_path: Path, leftover: str):
    (tmp_path / leftover).mkdir()

    def fetch(_url: str) -> bytes:
        raise AssertionError("must not download over an incomplete install")

    with pytest.raises(RuntimeError, match="move it aside"):
        install_cft(BUILD, "0" * 64, tmp_path, fetch)
    assert sorted(path.name for path in tmp_path.iterdir()) == [leftover]


def _fmd_archive(monkeypatch: pytest.MonkeyPatch, answer: str) -> bytes:
    """Pack a program that gives this answer to `--version` and expect its checksum."""
    program = f"#!/bin/sh\necho '{answer}'\n".encode()
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as bundle:
        member = tarfile.TarInfo("fmd")
        member.size = len(program)
        bundle.addfile(member, io.BytesIO(program))
    archive = stream.getvalue()
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.machine", lambda: "aarch64")
    monkeypatch.setitem(
        install_helpers.FMD_ARCHIVES,
        "Linux aarch64",
        ("aarch64-unknown-linux-gnu", hashlib.sha256(archive).hexdigest()),
    )
    return archive


def test_install_fmd_replaces_another_version_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    archive = _fmd_archive(monkeypatch, f"fmd {FMD_VERSION}")
    (tmp_path / "fmd").write_text("#!/bin/sh\necho 'fmd 0.9.0'\n")
    (tmp_path / "fmd").chmod(0o755)
    urls: list[str] = []

    def fetch(url: str) -> bytes:
        urls.append(url)
        return archive

    for _ in range(2):
        executable = install_fmd(tmp_path, fetch)
        answer = subprocess.run([executable, "--version"], capture_output=True, timeout=30)
        assert answer.stdout == f"fmd {FMD_VERSION}\n".encode()
    assert urls == [
        "https://github.com/Dicklesworthstone/franken_markdown/releases/download/"
        f"v{FMD_VERSION}/fmd-aarch64-unknown-linux-gnu.tar.gz"
    ]
    assert [path.name for path in tmp_path.iterdir()] == ["fmd"]


@pytest.mark.parametrize(
    ("answer", "sent", "reason"),
    [
        ("fmd 0.0.1", None, "does not start"),
        (f"fmd {FMD_VERSION}", b"something else", "checksum mismatch"),
    ],
)
def test_install_fmd_keeps_what_was_there_when_the_download_is_unusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, sent: bytes | None, reason: str
):
    archive = _fmd_archive(monkeypatch, answer)
    (tmp_path / "fmd").write_text("earlier")
    with pytest.raises(RuntimeError, match=reason):
        install_fmd(tmp_path, lambda _url: sent or archive)
    assert [path.name for path in tmp_path.iterdir()] == ["fmd"]
    assert (tmp_path / "fmd").read_text() == "earlier"


def test_install_fmd_says_when_there_is_no_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("platform.machine", lambda: "riscv64")

    with pytest.raises(RuntimeError, match="no build for .* riscv64"):
        install_fmd(tmp_path, lambda _url: b"")
