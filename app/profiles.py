"""Owner-scoped browser authentication state with atomic, revisioned updates.

Only metadata leaves this module's public management operations. Capture keeps
an immutable private snapshot and publishes refreshed credentials only if that
same revision is still current. Lock files are stable across atomic replaces.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any, Generator, NoReturn
from urllib.parse import urlsplit

from app.auth import current_owner
from app.schemas import validate_profile_id

MAX_PROFILE_STATE_BYTES = 2 * 1024 * 1024
_MAX_JSON_DEPTH = 32
_MAX_JSON_NODES = 100_000


class ProfileError(ValueError):
    """A safe error suitable for an API response or a persisted job event."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class ProfileMetadata:
    id: str
    revision: str
    updated_at: str
    cookie_count: int
    origin_count: int


@dataclass(frozen=True, slots=True)
class ProfileSnapshot:
    profile_id: str
    owner: str | None
    revision: str | None
    metadata: ProfileMetadata | None
    _state_json: bytes | None = field(repr=False)

    @property
    def storage_state(self) -> dict[str, Any] | None:
        """Return a fresh copy; browser-side mutation cannot change the revision."""
        return json.loads(self._state_json) if self._state_json is not None else None


def _invalid(message: str = "Invalid Playwright storage state") -> NoReturn:
    raise ProfileError("invalid_state", message)


def _object(value: Any, required: set[str], optional: set[str] | None = None) -> dict:
    if not isinstance(value, dict) or not required <= value.keys():
        _invalid()
    if value.keys() - required - (optional or set()):
        _invalid("Unsupported storage-state fields; use cookies, local storage, and IndexedDB")
    return value


def _array(value: Any, maximum: int) -> list:
    if not isinstance(value, list):
        _invalid()
    if len(value) > maximum:
        raise ProfileError("too_large", "Storage state exceeds the supported entry limit")
    return value


def _string(value: Any) -> None:
    if not isinstance(value, str):
        _invalid()


def _boolean(value: Any) -> None:
    if type(value) is not bool:
        _invalid()


def _json_bounds(value: Any) -> None:
    pending = [(value, 0)]
    count = 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if depth > _MAX_JSON_DEPTH or count > _MAX_JSON_NODES:
            raise ProfileError(
                "too_large", "Storage state exceeds the supported nesting or entry limit"
            )
        if isinstance(item, dict):
            if not all(isinstance(key, str) for key in item):
                _invalid()
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
        elif item is None or isinstance(item, (str, bool, int)):
            continue
        elif isinstance(item, float) and math.isfinite(item):
            continue
        else:
            _invalid()


def _key_path(item: dict) -> None:
    if "keyPath" in item:
        _string(item["keyPath"])
    if "keyPathArray" in item:
        for key in _array(item["keyPathArray"], 64):
            _string(key)
    if "keyPath" in item and "keyPathArray" in item:
        _invalid()


def _indexed_db(databases: Any) -> None:
    # Mirrors Playwright's IndexedDBDatabase wire structure. Record values may
    # contain either plain JSON or Playwright's encoded structured-clone JSON.
    for database in _array(databases, 64):
        database = _object(database, {"name", "version", "stores"})
        _string(database["name"])
        if type(database["version"]) is not int or database["version"] < 1:
            _invalid()
        for store in _array(database["stores"], 256):
            store = _object(
                store,
                {"name", "autoIncrement", "records", "indexes"},
                {"keyPath", "keyPathArray"},
            )
            _string(store["name"])
            _boolean(store["autoIncrement"])
            _key_path(store)
            for record in _array(store["records"], 20_000):
                record = _object(record, set(), {"key", "keyEncoded", "value", "valueEncoded"})
                if ("value" in record) == ("valueEncoded" in record):
                    _invalid()
                if "key" in record and "keyEncoded" in record:
                    _invalid()
            for index in _array(store["indexes"], 256):
                index = _object(
                    index, {"name", "multiEntry", "unique"}, {"keyPath", "keyPathArray"}
                )
                _string(index["name"])
                _boolean(index["multiEntry"])
                _boolean(index["unique"])
                _key_path(index)


def _state_bytes(state: Any) -> bytes:
    _json_bounds(state)
    try:
        encoded = bytearray()
        for part in json.JSONEncoder(
            sort_keys=True, separators=(",", ":"), allow_nan=False
        ).iterencode(state):
            encoded.extend(part.encode("utf-8"))
            if len(encoded) > MAX_PROFILE_STATE_BYTES:
                raise ProfileError("too_large", "Storage state exceeds the 2 MiB limit")
    except ProfileError:
        raise
    except (TypeError, ValueError, UnicodeError, RecursionError):
        _invalid()
    state = _object(state, set(), {"cookies", "origins", "credentials"})
    if "credentials" in state and state["credentials"] != []:
        _invalid("Passkey state is not supported; use cookies, local storage, and IndexedDB")
    for cookie in _array(state.get("cookies", []), 4096):
        cookie = _object(
            cookie,
            {"name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite"},
            {"partitionKey", "_crHasCrossSiteAncestor"},
        )
        for key in ("name", "value", "domain", "path"):
            _string(cookie[key])
        if not cookie["domain"] or any(
            char.isspace() or char in "/\\@?#\x00" for char in cookie["domain"]
        ):
            _invalid("Cookie domains must be hostnames")
        if not cookie["path"].startswith("/") or "\x00" in cookie["path"]:
            _invalid("Cookie paths must start with a slash")
        if type(cookie["expires"]) not in (int, float) or cookie["expires"] < -1:
            _invalid()
        for key in ("httpOnly", "secure"):
            _boolean(cookie[key])
        if cookie["sameSite"] not in ("Lax", "None", "Strict"):
            _invalid()
        if "partitionKey" in cookie:
            _string(cookie["partitionKey"])
        if "_crHasCrossSiteAncestor" in cookie:
            _boolean(cookie["_crHasCrossSiteAncestor"])
    for origin in _array(state.get("origins", []), 256):
        origin = _object(origin, {"origin", "localStorage"}, {"indexedDB", "opfs"})
        if "opfs" in origin and origin["opfs"] != []:
            _invalid("OPFS state is not supported; use cookies, local storage, and IndexedDB")
        _string(origin["origin"])
        try:
            url = urlsplit(origin["origin"])
            if (
                url.scheme not in ("http", "https")
                or not url.hostname
                or url.username is not None
                or url.password is not None
                or url.path
                or url.query
                or url.fragment
                or any(char.isspace() or ord(char) < 32 for char in origin["origin"])
            ):
                _invalid(
                    "Storage origins must be HTTP or HTTPS origins without paths or credentials"
                )
            _ = url.port
        except ValueError:
            _invalid("Storage origins must be HTTP or HTTPS origins without paths or credentials")
        for entry in _array(origin["localStorage"], 20_000):
            entry = _object(entry, {"name", "value"})
            _string(entry["name"])
            _string(entry["value"])
        if "indexedDB" in origin:
            _indexed_db(origin["indexedDB"])
    return bytes(encoded)


def profile_state_path(base: Path, profile_id: str, *, owner: str | None = None) -> Path:
    try:
        if not isinstance(profile_id, str):
            raise ValueError
        safe = validate_profile_id(profile_id)
    except (TypeError, ValueError):
        raise ProfileError("invalid_profile", "Invalid profile identifier") from None
    root = Path(base).resolve()
    resolved_owner = owner if owner is not None else current_owner()
    namespace = (
        hashlib.sha256(resolved_owner.encode()).hexdigest() if resolved_owner else "anonymous"
    )
    target = root / namespace / safe / "storage_state.json"
    if target.resolve() != target:
        raise ProfileError(
            "invalid_profile", "Profile storage path escapes its assigned owner or profile"
        )
    return target


def _read(path: Path, profile_id: str, owner: str | None) -> ProfileSnapshot:
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ProfileError("invalid_state", "Profile state must be a private regular file")
            if info.st_size > MAX_PROFILE_STATE_BYTES:
                raise ProfileError("too_large", "Storage state exceeds the 2 MiB limit")
            raw = handle.read(MAX_PROFILE_STATE_BYTES + 1)
        if len(raw) > MAX_PROFILE_STATE_BYTES:
            raise ProfileError("too_large", "Storage state exceeds the 2 MiB limit")
        try:
            state = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            raise ProfileError("invalid_state", "Stored profile is not valid JSON") from None
        encoded = _state_bytes(state)
        revision = hashlib.sha256(encoded).hexdigest()
        metadata = ProfileMetadata(
            id=profile_id,
            revision=revision,
            updated_at=datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(),
            cookie_count=len(state.get("cookies", [])),
            origin_count=len(state.get("origins", [])),
        )
        return ProfileSnapshot(profile_id, owner, revision, metadata, encoded)
    except FileNotFoundError:
        return ProfileSnapshot(profile_id, owner, None, None, None)
    except OSError:
        raise ProfileError("unavailable", "Profile storage is unavailable") from None


def read_profile(base: Path, profile_id: str, *, owner: str | None = None) -> ProfileSnapshot:
    """Read one complete atomic revision; an absent profile is an empty snapshot."""
    resolved_owner = owner if owner is not None else current_owner()
    return _read(
        profile_state_path(base, profile_id, owner=resolved_owner), profile_id, resolved_owner
    )


def profile_metadata(base: Path, profile_id: str, *, owner: str | None = None) -> ProfileMetadata:
    snapshot = read_profile(base, profile_id, owner=owner)
    if snapshot.metadata is None:
        raise ProfileError("not_found", "Profile not found")
    return snapshot.metadata


def list_profiles(base: Path, *, owner: str | None = None) -> list[ProfileMetadata]:
    namespace = profile_state_path(base, "namespace-probe", owner=owner).parent.parent
    try:
        entries = sorted(namespace.iterdir(), key=lambda path: path.name)
    except FileNotFoundError:
        return []
    except OSError:
        raise ProfileError("unavailable", "Profile storage is unavailable") from None
    profiles = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            profiles.append(profile_metadata(base, entry.name, owner=owner))
        except ProfileError as exc:
            if exc.code not in {"invalid_profile", "not_found"}:
                raise
    return profiles


@contextmanager
def _profile_lock(path: Path) -> Generator[None]:
    """Keep one OS lock inode for the lifetime of a profile, across processes."""
    try:
        path.parent.parent.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.parent.parent.mkdir(exist_ok=True, mode=0o700)
        path.parent.mkdir(exist_ok=True, mode=0o700)
        lock_path = path.parent / ".profile.lock"
        if lock_path.resolve() != lock_path or path.resolve() != path:
            raise ProfileError(
                "invalid_profile", "Profile storage path escapes its assigned owner or profile"
            )
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(lock_path, flags, 0o600), "a+b") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ProfileError("invalid_profile", "Profile lock must be a private regular file")
            os.fchmod(handle.fileno(), 0o600)
            if os.name == "nt":  # pragma: no cover - Windows operator installs
                import msvcrt

                if not info.st_size:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
    except OSError:
        raise ProfileError("unavailable", "Profile storage is unavailable") from None


def import_profile(
    base: Path,
    profile_id: str,
    storage_state: Any,
    *,
    expected_revision: str | None,
    owner: str | None = None,
) -> ProfileMetadata:
    """Create with a null revision or replace precisely the revision reviewed."""
    if expected_revision is not None and (
        not isinstance(expected_revision, str)
        or not re.fullmatch(r"[0-9a-f]{64}", expected_revision)
    ):
        raise ProfileError("invalid_state", "Expected revision must be a SHA-256 revision or null")
    encoded = _state_bytes(storage_state)
    resolved_owner = owner if owner is not None else current_owner()
    path = profile_state_path(base, profile_id, owner=resolved_owner)
    with _profile_lock(path):
        # Recheck after acquiring the stable lock, never the replaceable state inode.
        path = profile_state_path(base, profile_id, owner=resolved_owner)
        previous = _read(path, profile_id, resolved_owner)
        if previous.revision != expected_revision:
            raise ProfileError(
                "conflict", "Profile changed; reload its metadata before replacing it"
            )
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".storage-state-", delete=False
        ) as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
            temporary = Path(handle.name)
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        saved = _read(path, profile_id, resolved_owner)
        assert saved.metadata is not None
        return saved.metadata


def publish_profile(base: Path, snapshot: ProfileSnapshot, storage_state: Any) -> bool:
    """Refresh a capture's input revision without clobbering a newer session."""
    try:
        import_profile(
            base,
            snapshot.profile_id,
            storage_state,
            expected_revision=snapshot.revision,
            owner=snapshot.owner,
        )
    except ProfileError as exc:
        if exc.code == "conflict":
            return False
        raise
    return True
