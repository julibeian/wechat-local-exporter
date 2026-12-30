"""Per-account persistent database cache for fast subsequent starts on Windows."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
from collections.abc import Callable, Iterable
from ctypes import wintypes
from pathlib import Path

from .config import app_data_dir
from .crypto import (
    DatabaseKeys,
    DatabaseTarget,
    apply_wal,
    copy_consistent_database_snapshot,
    database_source_signature,
    decrypt_database,
    validate_sqlite,
    verify_key,
)
from .models import AccountLocation


_CACHE_VERSION = 1
_CACHE_FOLDER = "database-cache"
_KEY_ENTROPY_PREFIX = b"wechat-exporter-database-cache-v1\0"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _blob(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buffer = ctypes.create_string_buffer(data or b"\0")
    value = _DataBlob(
        len(data),
        ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)),
    )
    return value, buffer


def protect_for_current_user(data: bytes, *, entropy: bytes) -> bytes:
    """Protect bytes with Windows DPAPI for the current Windows user."""

    if os.name != "nt":
        raise OSError("持久密钥缓存仅支持 Windows DPAPI。")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    source, source_buffer = _blob(data)
    entropy_blob, entropy_buffer = _blob(entropy)
    destination = _DataBlob()
    _ = source_buffer, entropy_buffer
    if not crypt32.CryptProtectData(
        ctypes.byref(source),
        "微信聊天本地导出工具账号缓存",
        ctypes.byref(entropy_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(destination),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(destination.pbData, destination.cbData)
    finally:
        kernel32.LocalFree(destination.pbData)


def unprotect_for_current_user(data: bytes, *, entropy: bytes) -> bytes:
    """Unprotect current-user DPAPI bytes without displaying Windows UI."""

    if os.name != "nt":
        raise OSError("持久密钥缓存仅支持 Windows DPAPI。")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    source, source_buffer = _blob(data)
    entropy_blob, entropy_buffer = _blob(entropy)
    destination = _DataBlob()
    _ = source_buffer, entropy_buffer
    if not crypt32.CryptUnprotectData(
        ctypes.byref(source),
        None,
        ctypes.byref(entropy_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(destination),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(destination.pbData, destination.cbData)
    finally:
        kernel32.LocalFree(destination.pbData)


class AccountDatabaseCache:
    """Securely retain validated keys and reusable read-only DB snapshots."""

    def __init__(
        self,
        account: AccountLocation,
        *,
        root: Path | None = None,
        protect: Callable[..., bytes] = protect_for_current_user,
        unprotect: Callable[..., bytes] = unprotect_for_current_user,
    ):
        self.account = account
        self.identity = self._identity(account)
        digest = hashlib.sha256(self.identity.encode("utf-8")).hexdigest()[:32]
        self._cache_parent = Path(root) if root is not None else app_data_dir() / _CACHE_FOLDER
        self.root = self._cache_parent / digest
        self.keys_path = self.root / "keys.dpapi"
        self.image_keys_path = self.root / "image-keys.dpapi"
        self.emoticon_key_path = self.root / "emoticon-key.dpapi"
        self.workspace_root = self.root / "workspace"
        self._protect = protect
        self._unprotect = unprotect
        self._entropy = _KEY_ENTROPY_PREFIX + digest.encode("ascii")

    @staticmethod
    def _identity(account: AccountLocation) -> str:
        return f"{account.wxid.casefold()}\n{str(account.db_dir.resolve()).casefold()}"

    def load_image_keys(self, wxid: str) -> tuple[bytes, int] | None:
        """Unprotect account-bound image keys; the caller must validate a DAT probe."""
        try:
            if self.image_keys_path.stat().st_size > 16 * 1024:
                return None
            payload = json.loads(self._unprotect(
                self.image_keys_path.read_bytes(),
                entropy=self._entropy + b"\0images\0" + wxid.encode("utf-8"),
            ).decode("utf-8"))
            if (
                payload.get("version") != _CACHE_VERSION
                or payload.get("identity") != self.identity
                or payload.get("wxid") != wxid
            ):
                return None
            aes_key = bytes.fromhex(payload.get("aes_key", ""))
            xor_key = payload.get("xor_key")
            if len(aes_key) == 16 and type(xor_key) is int and 0 <= xor_key <= 255:
                return aes_key, xor_key
        except (OSError, ValueError, TypeError, UnicodeError, AttributeError):
            pass
        return None

    def save_image_keys(self, wxid: str, keys: tuple[bytes, int]) -> bool:
        """Best-effort DPAPI persistence after validation against a local DAT file."""
        aes_key, xor_key = keys
        if len(aes_key) != 16 or type(xor_key) is not int or not 0 <= xor_key <= 255:
            return False
        temporary: Path | None = None
        try:
            payload = json.dumps({
                "version": _CACHE_VERSION,
                "identity": self.identity,
                "wxid": wxid,
                "aes_key": aes_key.hex(),
                "xor_key": xor_key,
            }, separators=(",", ":")).encode("utf-8")
            protected = self._protect(
                payload,
                entropy=self._entropy + b"\0images\0" + wxid.encode("utf-8"),
            )
            self.root.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=self.root, prefix="image-keys-", suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                stream.write(protected)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.image_keys_path)
            return True
        except (OSError, ValueError):
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def load_emoticon_key(self, wxid: str) -> bytes | None:
        """Return an account-bound sticker key; callers validate it on a cache file."""
        try:
            if self.emoticon_key_path.stat().st_size > 16 * 1024:
                return None
            payload = json.loads(self._unprotect(
                self.emoticon_key_path.read_bytes(),
                entropy=self._entropy + b"\0emoticons\0" + wxid.encode("utf-8"),
            ).decode("utf-8"))
            if (payload.get("version") != _CACHE_VERSION or payload.get("identity") != self.identity
                    or payload.get("wxid") != wxid):
                return None
            key = bytes.fromhex(payload.get("aes_key", ""))
            return key if len(key) == 16 else None
        except (OSError, ValueError, TypeError, UnicodeError, AttributeError):
            return None

    def save_emoticon_key(self, wxid: str, key: bytes) -> bool:
        """Persist only the validated AES key using Windows user protection."""
        if len(key) != 16:
            return False
        temporary: Path | None = None
        try:
            payload = json.dumps({"version": _CACHE_VERSION, "identity": self.identity,
                                  "wxid": wxid, "aes_key": key.hex()}, separators=(",", ":")).encode()
            protected = self._protect(payload, entropy=self._entropy + b"\0emoticons\0" + wxid.encode("utf-8"))
            self.root.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.root, prefix="emoticon-key-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(protected)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.emoticon_key_path)
            return True
        except (OSError, ValueError):
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def load_keys(self, targets: Iterable[DatabaseTarget]) -> DatabaseKeys | None:
        target_list = list(targets)
        if not target_list:
            return None
        try:
            if self.keys_path.stat().st_size > 1024 * 1024:
                return None
            decrypted = self._unprotect(
                self.keys_path.read_bytes(),
                entropy=self._entropy,
            )
            payload = json.loads(decrypted.decode("utf-8"))
            if (
                payload.get("version") != _CACHE_VERSION
                or payload.get("identity") != self.identity
                or not isinstance(payload.get("keys"), dict)
            ):
                return None
            values: dict[str, bytes] = {}
            entries = payload["keys"]
            for target in target_list:
                entry = entries.get(target.relative_path)
                if not isinstance(entry, dict) or entry.get("salt") != target.salt.hex():
                    return None
                key = bytes.fromhex(str(entry.get("key", "")))
                if not verify_key(key, target.first_page):
                    return None
                values[target.relative_path] = key
            return DatabaseKeys(values)
        except (OSError, ValueError, TypeError, UnicodeError, AttributeError):
            return None

    def save_keys(
        self,
        keys: DatabaseKeys,
        targets: Iterable[DatabaseTarget],
    ) -> None:
        entries: dict[str, dict[str, str]] = {}
        for target in targets:
            if target.relative_path not in keys:
                continue
            entries[target.relative_path] = {
                "salt": target.salt.hex(),
                "key": keys[target.relative_path].hex(),
            }
        if not entries:
            return
        payload = json.dumps(
            {
                "version": _CACHE_VERSION,
                "identity": self.identity,
                "keys": entries,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        protected = self._protect(payload, entropy=self._entropy)
        self.root.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.root,
                prefix="keys-",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                stream.write(protected)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.keys_path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def workspace(self, keys: DatabaseKeys) -> PersistentDecryptedWorkspace:
        return PersistentDecryptedWorkspace(
            self.account.db_dir,
            keys,
            self.workspace_root,
            identity=self.identity,
        )


_MESSAGE_SHARD_RE = re.compile(r"message\\message_\d+\.db", re.IGNORECASE)


def _message_tables_in_sqlite(path: Path) -> list[str]:
    uri = f"file:{path.as_posix()}?mode=ro&immutable=1"
    connection = None
    try:
        connection = sqlite3.connect(uri, uri=True)
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND lower(name) LIKE 'msg_%'"
        ).fetchall()
        return sorted(str(row[0]).lower() for row in rows if row and row[0])
    except (OSError, sqlite3.Error):
        return []
    finally:
        if connection is not None:
            connection.close()


class PersistentDecryptedWorkspace:
    """Reusable per-account SQLite snapshots with incremental refresh."""

    def __init__(
        self,
        db_dir: Path,
        keys: DatabaseKeys,
        root: Path,
        *,
        identity: str,
    ):
        self.db_dir = db_dir.resolve()
        self.keys = keys
        self.root = root
        self.decrypted_dir = root / "decrypted"
        self.manifest_path = root / "manifest.json"
        self.identity = identity
        self.reused_count = 0
        self.refreshed_count = 0
        self._temp_fallbacks: list[tempfile.TemporaryDirectory[str]] = []
        self._override_paths: dict[str, Path] = {}
        self._refresh_lock = threading.RLock()

    def close(self) -> None:
        with self._refresh_lock:
            self.keys = DatabaseKeys({})
            self._override_paths.clear()
            for temp_dir in self._temp_fallbacks:
                try:
                    temp_dir.cleanup()
                except OSError:
                    pass
            self._temp_fallbacks.clear()

    def decrypted_path(self, relative_path: str | Path) -> Path:
        raw_norm = str(relative_path).replace("/", "\\").lstrip("\\")
        override = self._override_paths.get(raw_norm)
        if override is not None:
            return override
        normalized = Path(raw_norm.replace("\\", os.sep))
        destination = (self.decrypted_dir / normalized).resolve()
        if not destination.is_relative_to(self.decrypted_dir.resolve()):
            raise ValueError("数据库缓存路径越界。")
        return destination

    def prepare(
        self,
        relative_paths: Iterable[str] | None = None,
        *,
        progress: Callable[[str, float], None] | None = None,
    ) -> None:
        with self._refresh_lock:
            self._prepare_locked(relative_paths, progress=progress)

    def _prepare_locked(
        self,
        relative_paths: Iterable[str] | None = None,
        *,
        progress: Callable[[str, float], None] | None = None,
    ) -> None:
        selected = list(relative_paths) if relative_paths is not None else list(self.keys.paths())
        manifest = self._read_manifest()
        entries = manifest.setdefault("entries", {})
        assert isinstance(entries, dict)
        total = max(1, len(selected))
        self.root.mkdir(parents=True, exist_ok=True)
        self.decrypted_dir.mkdir(parents=True, exist_ok=True)
        for index, relative in enumerate(selected):
            normalized = str(relative).replace("/", "\\").lstrip("\\")
            if normalized not in self.keys:
                continue
            source = self.db_dir / Path(normalized.replace("\\", os.sep))
            destination = self.decrypted_path(normalized)
            is_message_shard = bool(_MESSAGE_SHARD_RE.fullmatch(normalized))
            current_signature = database_source_signature(source)
            cached_entry = entries.get(normalized)
            if (
                isinstance(cached_entry, dict)
                and cached_entry.get("signature") == current_signature
                and destination.is_file()
            ):
                try:
                    validate_sqlite(destination)
                    if is_message_shard and not isinstance(cached_entry.get("tables"), list):
                        cached_entry["tables"] = _message_tables_in_sqlite(destination)
                    self.reused_count += 1
                    if progress:
                        progress(f"已复用缓存 {normalized}", (index + 1) / total)
                    continue
                except (OSError, ValueError):
                    pass

            destination.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="refresh-", dir=self.root) as temporary:
                temporary_root = Path(temporary)
                encrypted_copy = temporary_root / "encrypted.db"
                wal_copy, snapshot_signature = copy_consistent_database_snapshot(
                    source,
                    encrypted_copy,
                )
                decrypted_copy = temporary_root / "decrypted.db"
                decrypt_database(
                    encrypted_copy,
                    decrypted_copy,
                    self.keys[normalized],
                )
                if wal_copy.is_file():
                    apply_wal(wal_copy, decrypted_copy, self.keys[normalized])
                validate_sqlite(decrypted_copy)
                os.replace(decrypted_copy, destination)
            entry_data: dict[str, object] = {"signature": snapshot_signature}
            if is_message_shard:
                entry_data["tables"] = _message_tables_in_sqlite(destination)
            entries[normalized] = entry_data
            self.refreshed_count += 1
            if progress:
                progress(f"已刷新缓存 {normalized}", (index + 1) / total)
        self._write_manifest(manifest)

    def prepare_fast(
        self,
        relative_paths: Iterable[str],
        *,
        validate_reused: bool = False,
    ) -> None:
        """Selectively sync only requested shards without blocking on a locked GUI cache."""
        with self._refresh_lock:
            self._prepare_fast_locked(
                relative_paths,
                validate_reused=validate_reused,
            )

    def refresh_if_changed(self, relative_paths: Iterable[str]) -> bool:
        """Refresh only requested cached databases whose live DB/WAL/SHM signature changed."""
        with self._refresh_lock:
            normalized_paths = [
                str(relative).replace("/", "\\").lstrip("\\")
                for relative in relative_paths
            ]
            normalized_paths = [relative for relative in normalized_paths if relative in self.keys]
            if not normalized_paths:
                return False
            entries = self._read_manifest().get("entries", {})
            if not isinstance(entries, dict):
                entries = {}
            changed: list[str] = []
            for normalized in normalized_paths:
                source = self.db_dir / Path(normalized.replace("\\", os.sep))
                if not source.is_file():
                    continue
                destination = self.decrypted_path(normalized)
                try:
                    current_signature = database_source_signature(source)
                except OSError:
                    continue
                cached_entry = entries.get(normalized)
                if (
                    not isinstance(cached_entry, dict)
                    or cached_entry.get("signature") != current_signature
                    or not destination.is_file()
                    or destination.stat().st_size < 4096
                ):
                    changed.append(normalized)
            if not changed:
                return False
            self._prepare_fast_locked(changed, validate_reused=False)
            return True

    def _prepare_fast_locked(
        self,
        relative_paths: Iterable[str],
        *,
        validate_reused: bool = False,
    ) -> None:
        selected = [
            str(relative).replace("/", "\\").lstrip("\\")
            for relative in relative_paths
        ]
        selected = [relative for relative in selected if relative in self.keys]
        if not selected:
            return
        manifest = self._read_manifest()
        entries = manifest.setdefault("entries", {})
        assert isinstance(entries, dict)
        manifest_dirty = False
        for normalized in selected:
            source = self.db_dir / Path(normalized.replace("\\", os.sep))
            if not source.is_file():
                continue
            destination = (self.decrypted_dir / Path(normalized.replace("\\", os.sep))).resolve()
            if not destination.is_relative_to(self.decrypted_dir.resolve()):
                raise ValueError("数据库缓存路径越界。")
            is_message_shard = bool(_MESSAGE_SHARD_RE.fullmatch(normalized))
            current_signature = database_source_signature(source)
            cached_entry = entries.get(normalized)
            if (
                isinstance(cached_entry, dict)
                and cached_entry.get("signature") == current_signature
                and destination.is_file()
            ):
                try:
                    if destination.stat().st_size >= 4096:
                        if validate_reused:
                            validate_sqlite(destination)
                        self._override_paths.pop(normalized, None)
                        if is_message_shard and not isinstance(cached_entry.get("tables"), list):
                            cached_entry["tables"] = _message_tables_in_sqlite(destination)
                            manifest_dirty = True
                        self.reused_count += 1
                        continue
                except (OSError, ValueError):
                    pass

            temp_dir: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory(
                prefix="fast-refresh-"
            )
            kept_temp = False
            try:
                temporary_root = Path(temp_dir.name)
                encrypted_copy = temporary_root / "encrypted.db"
                wal_copy, snapshot_signature = copy_consistent_database_snapshot(
                    source,
                    encrypted_copy,
                )
                decrypted_copy = temporary_root / "decrypted.db"
                decrypt_database(
                    encrypted_copy,
                    decrypted_copy,
                    self.keys[normalized],
                )
                if wal_copy.is_file():
                    apply_wal(wal_copy, decrypted_copy, self.keys[normalized])
                validate_sqlite(decrypted_copy)
                tables = _message_tables_in_sqlite(decrypted_copy) if is_message_shard else None
                try:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile(
                        dir=destination.parent,
                        prefix="publish-",
                        suffix=".tmp",
                        delete=False,
                    ) as stage:
                        stage_path = Path(stage.name)
                    try:
                        shutil.copyfile(decrypted_copy, stage_path)
                        os.replace(stage_path, destination)
                    except BaseException:
                        try:
                            stage_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise
                    self._override_paths.pop(normalized, None)
                    entry_data: dict[str, object] = {"signature": snapshot_signature}
                    if tables is not None:
                        entry_data["tables"] = tables
                    entries[normalized] = entry_data
                    manifest_dirty = True
                except (PermissionError, OSError):
                    # GUI or another reader currently locks destination; serve our
                    # validated private snapshot instead of failing with BUSY.
                    self._temp_fallbacks.append(temp_dir)
                    self._override_paths[normalized] = decrypted_copy
                    kept_temp = True
                self.refreshed_count += 1
            finally:
                if not kept_temp:
                    try:
                        temp_dir.cleanup()
                    except OSError:
                        pass
        if manifest_dirty:
            try:
                self._write_manifest(manifest)
            except (PermissionError, OSError):
                pass

    def shards_for_conversation(self, conversation_username: str) -> list[str]:
        """Prune unchanged message shards known not to hold this conversation's table."""
        expected_table = (
            "msg_" + hashlib.md5(conversation_username.encode("utf-8")).hexdigest().lower()
        )
        entries = self._read_manifest().get("entries", {})
        if not isinstance(entries, dict):
            entries = {}
        message_shards = sorted(
            path for path in self.keys.paths() if _MESSAGE_SHARD_RE.fullmatch(path)
        )
        selected: list[str] = []
        for relative in message_shards:
            source = self.db_dir / Path(relative.replace("\\", os.sep))
            if not source.is_file():
                continue
            cached = entries.get(relative)
            destination = self.decrypted_path(relative)
            if (
                isinstance(cached, dict)
                and cached.get("signature") == database_source_signature(source)
                and isinstance(cached.get("tables"), list)
                and destination.is_file()
            ):
                if expected_table in cached["tables"]:
                    selected.append(relative)
            else:
                selected.append(relative)
        return selected

    def _read_manifest(self) -> dict[str, object]:
        try:
            if self.manifest_path.stat().st_size > 4 * 1024 * 1024:
                raise ValueError("缓存清单过大")
            payload = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            if (
                payload.get("version") != _CACHE_VERSION
                or payload.get("identity") != self.identity
                or not isinstance(payload.get("entries"), dict)
            ):
                raise ValueError("缓存清单不匹配")
            return payload
        except (OSError, ValueError, TypeError, AttributeError):
            return {
                "version": _CACHE_VERSION,
                "identity": self.identity,
                "entries": {},
            }

    def _write_manifest(self, manifest: dict[str, object]) -> None:
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.root,
                prefix="manifest-",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump(manifest, stream, ensure_ascii=False, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.manifest_path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
