"""Low-overhead, locked-path Agent data channel over validated local WeChat caches.

Designed for low-spec Windows machines: zero GPU, zero background daemon, zero UI
automation, selective shard sync, and non-blocking read-only access while the
desktop GUI/tray is open. Heavy media/PDF modules are imported only when
extracting files or images.
"""
from __future__ import annotations

from collections import Counter, deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
import hashlib
import heapq
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import time

from . import __version__
from .config import LocalConfig, app_data_dir
from .content import (
    WECHAT_VOICE_TEXT_PREFIX,
    extract_message_details,
)
from .crypto import (
    DatabaseKeys,
    collect_required_databases,
    database_source_signature,
)
from .database_cache import AccountDatabaseCache, PersistentDecryptedWorkspace
from .faces import normalize_wechat_faces
from .jsonl_exporter import understandable_message_type
from .models import AccountLocation, Conversation, Message
from .windows import account_from_path, discover_accounts, list_wechat_processes


CHANNEL_SCHEMA_VERSION = 1
_MESSAGE_SHARD_RE = re.compile(r"message\\message_\d+\.db", re.IGNORECASE)
_SYSTEM_TYPES = frozenset({10_000, 10_002, 266_287_972_401})
_IMAGE_EXT_MAP = {
    "JPEG": "jpg",
    "JPG": "jpg",
    "PNG": "png",
    "GIF": "gif",
    "WEBP": "webp",
    "BMP": "bmp",
    "AVIF": "avif",
}


class KeyNotReadyError(RuntimeError):
    """Raised when no validated DPAPI key cache exists for the requested account."""


class FastQueryError(RuntimeError):
    """Structured error carrying a machine-readable code and optional extra fields."""

    def __init__(
        self,
        code: str,
        message: str,
        exit_code: int = 2,
        *,
        extra: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.extra = dict(extra or {})


def channel_manifest_path() -> Path:
    return app_data_dir() / "agent-channel.json"


def resolve_locked_cli_command() -> list[str]:
    """Return the canonical executable invocation for the locked Agent channel."""
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        stem = exe.stem.lower()
        if stem in {"wce", "wechatexporter", "wechat-exporter-cli"} or "cli" in stem:
            return [str(exe)]
        for sibling in (
            exe.parent / "wce" / "wce.exe",
            exe.parent / "wce.exe",
            exe.parent / "wechatexporter.exe",
        ):
            if sibling.is_file():
                return [str(sibling.resolve())]
        return [str(exe), "--cli"]

    scripts_dir = Path(sys.executable).resolve().parent
    for name in ("wce.exe", "wce", "wechatexporter.exe"):
        candidate = scripts_dir / name
        if candidate.is_file():
            return [str(candidate.resolve())]
    return [str(Path(sys.executable).resolve()), "-m", "wechat_exporter"]


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=path.stem + "-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            newline="\n",
            dir=path.parent,
            prefix=path.stem + "-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _clean_account_wxid(value: str) -> str:
    match = re.fullmatch(r"(wxid_.+?)_[0-9a-fA-F]{4,8}", value)
    return match.group(1) if match else value


def _candidate_accounts(
    config: LocalConfig,
    *,
    account_id: str | None = None,
) -> list[AccountLocation]:
    found: dict[str, AccountLocation] = {}

    def add(location: AccountLocation) -> None:
        key = str(location.db_dir.resolve()).lower()
        found.setdefault(key, location)

    last_wxid = str(config.get("last_account_wxid", "")).strip()
    last_db = str(config.get("last_db_path", "")).strip()
    if last_wxid and last_db:
        try:
            acc = account_from_path(Path(last_db), "本机缓存")
            if acc.wxid == last_wxid:
                add(acc)
        except (OSError, ValueError):
            pass

    if os.name == "nt":
        try:
            for discovered in discover_accounts(include_process_memory=False):
                add(discovered)
        except (OSError, ValueError):
            pass

    accounts = list(found.values())
    if account_id:
        expected = account_id.strip()
        expected_clean = _clean_account_wxid(expected)
        accounts = [
            acc
            for acc in accounts
            if acc.wxid == expected or _clean_account_wxid(acc.wxid) == expected_clean
        ]
    return accounts


def _load_validated_account_keys(
    account: AccountLocation,
) -> tuple[AccountDatabaseCache, DatabaseKeys] | None:
    targets = collect_required_databases(account.db_dir)
    if not targets:
        return None
    core_targets = [
        target
        for target in targets
        if target.relative_path.lower() in {"contact\\contact.db", "session\\session.db"}
        or bool(_MESSAGE_SHARD_RE.fullmatch(target.relative_path))
    ]
    if not {t.relative_path.lower() for t in core_targets} >= {
        "contact\\contact.db",
        "session\\session.db",
    }:
        return None
    cache = AccountDatabaseCache(account)
    all_keys = cache.load_keys(targets)
    if all_keys is not None:
        return cache, all_keys
    core_keys = cache.load_keys(core_targets)
    if core_keys is not None:
        return cache, core_keys
    return None


def _resolve_cached_account(
    config: LocalConfig,
    *,
    account_id: str | None = None,
) -> tuple[AccountLocation, AccountDatabaseCache, DatabaseKeys]:
    candidates = _candidate_accounts(config, account_id=account_id)
    for account in candidates:
        loaded = _load_validated_account_keys(account)
        if loaded is not None:
            cache, keys = loaded
            return account, cache, keys
    if account_id:
        # Distinguish mismatch (another account has valid cache) from missing cache.
        other_candidates = _candidate_accounts(config, account_id=None)
        for account in other_candidates:
            if _load_validated_account_keys(account) is not None:
                raise FastQueryError(
                    "ACCOUNT_MISMATCH",
                    f"本机可用缓存账号与预期账号 {account_id} 不一致。",
                    exit_code=4,
                )
    raise KeyNotReadyError(
        "本机尚无已验证的微信账号密钥缓存。请先登录微信并运行 connect --allow-restart 完成一次密钥授权。"
    )


def _channel_manifest_payload(status: dict[str, object]) -> dict[str, object]:
    command_entry = list(status["command_entry"])
    wrapper_path = app_data_dir() / "bin" / "wce.cmd"
    payload: dict[str, object] = {
        "channel_version": CHANNEL_SCHEMA_VERSION,
        "software_version": __version__,
        "locked_policy": (
            "Agent 必须只通过本通道的 wce 命令或 MCP tools 获取本机微信数据；"
            "严禁截图/视觉识别、模拟键鼠点击或直接扫描微信目录/解密数据库。"
            "在 PowerShell 中优先调用 wce / wce.cmd（避免直接调 GUI .exe --cli 未接管道导致无回显）。"
        ),
        "command_entry": command_entry,
        "mcp_entry": [*command_entry, "mcp"],
        "ready": bool(status["ready"]),
        "auth_state": str(status["auth_state"]),
        "account": status["account"],
        "fast_commands": [
            "status",
            "chats",
            "pull",
            "find",
            "digest",
            "extract",
            "get",
            "mcp",
        ],
    }
    if wrapper_path.is_file():
        payload["wrapper_command"] = str(wrapper_path.resolve())
    return payload


def _sync_channel_manifest_safe(status: dict[str, object]) -> None:
    try:
        _atomic_write_json(channel_manifest_path(), _channel_manifest_payload(status))
    except OSError:
        pass


def inspect_fast_status(
    config: LocalConfig | None = None,
    *,
    account_id: str | None = None,
    write_manifest: bool = True,
) -> dict[str, object]:
    """Return readiness status in milliseconds without decrypting message shards."""
    cfg = config if config is not None else LocalConfig()
    wechat_running = False
    if os.name == "nt":
        try:
            wechat_running = bool(list_wechat_processes())
        except OSError:
            wechat_running = False

    ready = False
    auth_state = "key_not_ready"
    account_info: dict[str, str] | None = None
    data_health: dict[str, object] | None = None
    cached_shards = 0
    next_action = "connect --allow-restart"

    try:
        account, _cache, keys = _resolve_cached_account(cfg, account_id=account_id)
        ready = True
        auth_state = "ready"
        account_info = {"id": account.wxid, "wxid": _clean_account_wxid(account.wxid)}
        cached_shards = sum(
            1 for path in keys.paths() if _MESSAGE_SHARD_RE.fullmatch(path)
        )
        try:
            from .diagnostics import assess_account_data_health

            data_health = assess_account_data_health(account).to_dict()
        except Exception:
            data_health = None
        next_action = "none"
    except FastQueryError as error:
        if error.code == "ACCOUNT_MISMATCH":
            auth_state = "account_mismatch"
            next_action = "login_expected_account"
    except KeyNotReadyError:
        auth_state = "key_not_ready"
        next_action = "connect --allow-restart"

    command_entry = resolve_locked_cli_command()
    status: dict[str, object] = {
        "ready": ready,
        "auth_state": auth_state,
        "account": account_info,
        "wechat_running": wechat_running,
        "cached_shards": cached_shards,
        "command_entry": command_entry,
        "channel_manifest": str(channel_manifest_path()),
        "next_action": next_action,
    }
    if data_health is not None:
        status["data_health"] = data_health
    if write_manifest:
        _sync_channel_manifest_safe(status)
    return status


def sync_channel_manifest(config: LocalConfig | None = None) -> dict[str, object]:
    """Refresh agent-channel.json after a GUI or CLI connection succeeds."""
    return inspect_fast_status(config=config, write_manifest=True)


@dataclass(frozen=True, slots=True)
class _Cursor:
    timestamp: int
    sort_seq: int
    stable_id: str


def _parse_cursor(value: str | None) -> _Cursor | None:
    if value is None:
        return None
    parts = value.strip().split(":", 2)
    if len(parts) != 3 or not parts[2]:
        raise FastQueryError(
            "INVALID_CURSOR",
            "游标格式无效，请使用上次返回的 next_cursor。",
        )
    try:
        return _Cursor(int(parts[0]), int(parts[1]), parts[2])
    except ValueError:
        raise FastQueryError(
            "INVALID_CURSOR",
            "游标格式无效，请使用上次返回的 next_cursor。",
        ) from None


def _format_cursor(message: Message) -> str:
    return f"{message.timestamp}:{message.sort_seq}:{message.stable_id}"


def _is_system_message(message: Message) -> bool:
    if message.message_type not in _SYSTEM_TYPES:
        return False
    details = extract_message_details(message.message_type, message.raw_content) or {}
    return details.get("kind") != "transfer_reminder"


def _compact_details(message: Message) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    details = extract_message_details(message.message_type, message.raw_content)
    if not details:
        return None, None
    msg_kind = understandable_message_type(message)
    if msg_kind == "quote" and details.get("reply_text") is not None:
        quote_obj: dict[str, object] = {}
        if details.get("quoted_sender"):
            quote_obj["from"] = str(details["quoted_sender"])
        if details.get("quoted_text") is not None:
            quote_obj["text"] = normalize_wechat_faces(str(details["quoted_text"])).text
        return quote_obj or None, None
    compact = {
        key: value
        for key, value in details.items()
        if key != "visible_text" and value not in (None, "", {})
    }
    return None, compact or None


class FastQuerySession:
    """Lightweight read-only query session backed by selective DPAPI cache sync."""

    def __init__(
        self,
        account: AccountLocation,
        cache: AccountDatabaseCache,
        all_keys: DatabaseKeys,
        workspace: PersistentDecryptedWorkspace,
    ) -> None:
        self.account = account
        self.cache = cache
        self.all_keys = all_keys
        self.workspace = workspace
        self.self_wxid = _clean_account_wxid(account.wxid)
        self._profile_store = None
        self._contacts_signature: dict[str, list[int] | None] | None = None
        self._closed = False

    @classmethod
    def open(
        cls,
        config: LocalConfig | None = None,
        *,
        account_id: str | None = None,
    ) -> FastQuerySession:
        cfg = config if config is not None else LocalConfig()
        account, cache, keys = _resolve_cached_account(cfg, account_id=account_id)
        workspace = cache.workspace(keys)
        return cls(account, cache, keys, workspace)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.workspace.close()

    def __enter__(self) -> FastQuerySession:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def account_info(self) -> dict[str, str]:
        return {"id": self.account.wxid, "wxid": self.self_wxid}

    def _ensure_contacts(self) -> None:
        from .profiles import load_contact_profiles

        contact_rel = "contact\\contact.db"
        contact_source = self.account.db_dir / "contact" / "contact.db"
        current_sig: dict[str, list[int] | None] | None = None
        if contact_source.is_file():
            try:
                current_sig = database_source_signature(contact_source)
            except OSError:
                current_sig = None
        if (
            self._profile_store is not None
            and current_sig is not None
            and current_sig == self._contacts_signature
        ):
            return
        self.workspace.prepare_fast([contact_rel])
        store = load_contact_profiles(self.account, self.workspace)
        self._profile_store = store
        self._contacts_signature = current_sig
        if self.self_wxid not in store.profiles:
            prefix_matches = [
                value for value in store.profiles if self.account.wxid.startswith(value)
            ]
            if prefix_matches:
                self.self_wxid = max(prefix_matches, key=len)

    def _archive_view(self):
        from .archive import WeChatArchive

        self._ensure_contacts()
        archive = WeChatArchive(self.account, self.workspace)
        archive.self_wxid = self.self_wxid
        store = self._profile_store
        assert store is not None
        archive.profile_store = store
        archive.profiles = dict(store.profiles)
        archive.personal_contacts = set(store.personal_usernames)
        archive.contacts = {
            username: profile.display_name
            for username, profile in store.profiles.items()
        }
        return archive

    def _load_conversations(self, *, include_self: bool = False) -> tuple[object, list[Conversation]]:
        archive = self._archive_view()
        self.workspace.prepare_fast(["session\\session.db"])
        items = archive.conversations()
        if include_self:
            items.append(archive.self_conversation())
        return archive, items

    def list_chats(
        self,
        *,
        query: str | None = None,
        chat_type: str = "all",
        since_ts: int = 0,
        limit: int = 50,
        include_self: bool = False,
        with_preview: bool = False,
    ) -> dict[str, object]:
        if chat_type not in {"all", "group", "contact"}:
            raise FastQueryError("INVALID_ARGUMENT", "type 必须是 all、group 或 contact。")
        if limit < 1 or limit > 2000:
            raise FastQueryError("INVALID_ARGUMENT", "limit 必须在 1 到 2000 之间。")
        archive, conversations = self._load_conversations(include_self=include_self)
        q = query.casefold().strip() if query else ""
        filtered: list[Conversation] = []
        for item in conversations:
            if chat_type != "all" and not item.is_self:
                if item.is_group != (chat_type == "group"):
                    continue
            if since_ts > 0 and not item.is_self and item.last_timestamp < since_ts:
                continue
            if q:
                profile = archive.profile_for(item.username)
                haystack = (
                    item.display_name,
                    item.username,
                    profile.remark,
                    profile.nickname,
                    profile.alias,
                )
                if not any(q in field.casefold() for field in haystack if field):
                    continue
            filtered.append(item)
        total = len(filtered)
        chats_out: list[dict[str, object]] = []
        for item in filtered[:limit]:
            entry: dict[str, object] = {
                "id": item.username,
                "name": item.display_name,
                "type": "self" if item.is_self else "group" if item.is_group else "contact",
                "last_ts": item.last_timestamp,
                "last_time": (
                    datetime.fromtimestamp(item.last_timestamp).isoformat(timespec="seconds")
                    if item.last_timestamp > 0
                    else None
                ),
            }
            if with_preview:
                entry["preview"] = normalize_wechat_faces(item.summary).text
            chats_out.append(entry)
        return {
            "account": self.account_info(),
            "total": total,
            "chats": chats_out,
        }

    def resolve_chat(
        self,
        *,
        chat_id: str | None = None,
        query: str | None = None,
        allow_self: bool = False,
    ) -> Conversation:
        if bool(chat_id) == bool(query):
            raise FastQueryError(
                "INVALID_SELECTOR",
                "请二选一提供 chat_id（精确会话 ID）或 query（名称/ID 匹配）。",
            )
        _archive, conversations = self._load_conversations(include_self=allow_self)
        pool = [item for item in conversations if allow_self or not item.is_self]
        if chat_id:
            target_id = chat_id.strip()
            for item in pool:
                if item.username == target_id:
                    return item
            raise FastQueryError(
                "CONVERSATION_NOT_FOUND",
                f"未找到会话 ID：{target_id}",
            )
        assert query is not None
        q = query.strip().casefold()
        if not q:
            raise FastQueryError("EMPTY_SELECTOR", "会话查询关键词不能为空。")
        exact = [
            item
            for item in pool
            if item.display_name.casefold() == q or item.username.casefold() == q
        ]
        if len(exact) == 1:
            return exact[0]
        matches = exact or [
            item
            for item in pool
            if q in item.display_name.casefold() or q in item.username.casefold()
        ]
        if not matches:
            raise FastQueryError("NO_CONVERSATIONS", f"未找到匹配“{query}”的会话。")
        if len(matches) > 1:
            candidates = [
                {
                    "id": item.username,
                    "name": item.display_name,
                    "type": "self" if item.is_self else "group" if item.is_group else "contact",
                }
                for item in matches[:10]
            ]
            raise FastQueryError(
                "AMBIGUOUS_CHAT",
                f"匹配到 {len(matches)} 个会话，请改用精确的 chat_id。",
                extra={"candidates": candidates},
            )
        return matches[0]

    def _iter_chat_messages_sql(
        self,
        archive,
        conversation: Conversation,
        *,
        since_ts: int = 0,
        until_ts: int = 0,
        descending: bool = False,
    ) -> Iterator[Message]:
        from .archive import _column_names, _connect_readonly, _load_name2id, _message_table

        shards = self.workspace.shards_for_conversation(conversation.username)
        if not shards:
            return
        self.workspace.prepare_fast(shards)

        def shard_iter(source_db: str, db_path: Path) -> Iterator[Message]:
            connection = _connect_readonly(db_path)
            try:
                table = _message_table(connection, conversation.username)
                if not table:
                    return
                columns = _column_names(connection, table)
                desired = (
                    "local_id",
                    "local_type",
                    "create_time",
                    "sort_seq",
                    "real_sender_id",
                    "message_content",
                    "compress_content",
                    "packed_info_data",
                    "is_send",
                    "computed_is_send",
                    "server_id",
                )
                selected = [name for name in desired if name in columns]
                where: list[str] = []
                params: list[int] = []
                if since_ts > 0 and "create_time" in columns:
                    norm_ts = (
                        "CASE WHEN create_time >= 100000000000 "
                        "THEN CAST(create_time / 1000 AS INTEGER) ELSE create_time END"
                    )
                    where.append(f"({norm_ts}) >= ?")
                    params.append(since_ts)
                if until_ts > 0 and "create_time" in columns:
                    norm_ts = (
                        "CASE WHEN create_time >= 100000000000 "
                        "THEN CAST(create_time / 1000 AS INTEGER) ELSE create_time END"
                    )
                    where.append(f"({norm_ts}) <= ?")
                    params.append(until_ts)
                sql = f'SELECT {", ".join(selected)} FROM "{table}"'
                if where:
                    sql += " WHERE " + " AND ".join(where)
                order_cols = [
                    name for name in ("create_time", "sort_seq", "local_id") if name in columns
                ]
                if order_cols:
                    direction = "DESC" if descending else "ASC"
                    sql += " ORDER BY " + ", ".join(f"{col} {direction}" for col in order_cols)
                name_map = _load_name2id(connection)
                for row in connection.execute(sql, params):
                    yield archive._row_to_message(source_db, row, conversation, name_map)
            finally:
                connection.close()

        iterators: list[Iterator[Message]] = []
        for source_db in shards:
            db_path = self.workspace.decrypted_path(source_db)
            if db_path.is_file():
                iterators.append(shard_iter(source_db, db_path))

        heap: list[tuple[int, int, int, Message, Iterator[Message]]] = []
        seq = 0
        for iterator in iterators:
            try:
                msg = next(iterator)
            except StopIteration:
                continue
            key_ts = -msg.timestamp if descending else msg.timestamp
            key_seq = -msg.sort_seq if descending else msg.sort_seq
            heapq.heappush(heap, (key_ts, key_seq, seq, msg, iterator))
            seq += 1

        seen_timestamp: int | None = None
        seen: set[tuple[int, int, int, str, str, str]] = set()
        while heap:
            _, _, _, msg, iterator = heapq.heappop(heap)
            if msg.timestamp != seen_timestamp:
                seen.clear()
                seen_timestamp = msg.timestamp
            fingerprint = (
                msg.timestamp,
                msg.sort_seq,
                msg.message_type,
                msg.sender_id,
                msg.content,
                msg.media.md5 if msg.media else "",
            )
            if fingerprint not in seen:
                seen.add(fingerprint)
                yield msg
            try:
                nxt = next(iterator)
            except StopIteration:
                continue
            nxt_ts = -nxt.timestamp if descending else nxt.timestamp
            nxt_seq = -nxt.sort_seq if descending else nxt.sort_seq
            heapq.heappush(heap, (nxt_ts, nxt_seq, seq, nxt, iterator))
            seq += 1

    def _compact_message(
        self,
        message: Message,
        conversation: Conversation,
        senders_out: dict[str, str],
    ) -> dict[str, object]:
        sender_key = (
            "me"
            if message.is_outgoing is True or message.sender_id == self.self_wxid
            else message.sender_id
        )
        senders_out.setdefault(
            sender_key,
            "我" if sender_key == "me" else message.sender_name,
        )
        msg_type = understandable_message_type(message)
        normalized_text = normalize_wechat_faces(message.content).text
        if message.message_type == 34:
            if message.content.startswith(WECHAT_VOICE_TEXT_PREFIX):
                normalized_text = normalized_text[len(WECHAT_VOICE_TEXT_PREFIX) :].strip()
            else:
                normalized_text = "[语音]"

        record: dict[str, object] = {
            "id": message.stable_id,
            "ts": message.timestamp,
            "time": message.datetime.isoformat(timespec="seconds"),
            "from": sender_key,
            "type": msg_type,
            "text": normalized_text,
        }
        if message.attachment is not None:
            att = message.attachment
            file_meta: dict[str, object] = {"name": att.filename}
            if att.extension:
                file_meta["ext"] = att.extension
            if att.size is not None:
                file_meta["size"] = att.size
            record["file"] = file_meta
        elif message.media is not None:
            med = message.media
            media_meta = {
                key: value
                for key, value in (
                    ("kind", med.kind),
                    ("md5", med.md5),
                    ("size", med.size),
                    ("duration", med.duration_seconds),
                )
                if value not in (None, "", 0)
            }
            if media_meta:
                record["media"] = media_meta
        quote_obj, details_obj = _compact_details(message)
        if quote_obj is not None:
            record["quote"] = quote_obj
            if msg_type == "quote":
                raw_details = extract_message_details(message.message_type, message.raw_content) or {}
                if raw_details.get("reply_text") is not None:
                    record["text"] = normalize_wechat_faces(str(raw_details["reply_text"])).text
        elif details_obj is not None:
            record["details"] = details_obj
        return record

    def pull_messages(
        self,
        *,
        chat_id: str | None = None,
        query: str | None = None,
        since_ts: int = 0,
        until_ts: int = 0,
        cursor: str | None = None,
        limit: int = 100,
        order: str = "tail",
        types: Iterable[str] | None = None,
        sender: str | None = None,
        include_system: bool = False,
    ) -> dict[str, object]:
        if limit < 1 or limit > 1000:
            raise FastQueryError("INVALID_ARGUMENT", "limit 必须在 1 到 1000 之间。")
        if order not in {"tail", "asc"}:
            raise FastQueryError("INVALID_ARGUMENT", "order 必须是 tail 或 asc。")
        parsed_cursor = _parse_cursor(cursor)
        conversation = self.resolve_chat(chat_id=chat_id, query=query)
        archive = self._archive_view()

        type_filter = {t.strip().lower() for t in (types or ()) if t and t.strip()}
        sender_filter = sender.strip().casefold() if sender and sender.strip() else ""

        effective_since = max(since_ts, parsed_cursor.timestamp) if parsed_cursor else since_ts
        descending = parsed_cursor is None and order == "tail"

        collected: list[Message] = []
        has_more = False
        for message in self._iter_chat_messages_sql(
            archive,
            conversation,
            since_ts=effective_since,
            until_ts=until_ts,
            descending=descending,
        ):
            if parsed_cursor is not None:
                if (message.timestamp, message.sort_seq, message.stable_id) <= (
                    parsed_cursor.timestamp,
                    parsed_cursor.sort_seq,
                    parsed_cursor.stable_id,
                ):
                    continue
            if not include_system and _is_system_message(message):
                continue
            if type_filter and understandable_message_type(message).lower() not in type_filter:
                continue
            if sender_filter:
                sender_match = (
                    sender_filter in message.sender_id.casefold()
                    or sender_filter in message.sender_name.casefold()
                    or (sender_filter == "me" and message.is_outgoing is True)
                )
                if not sender_match:
                    continue
            if len(collected) >= limit:
                has_more = True
                break
            collected.append(message)

        if descending:
            collected.reverse()

        senders: dict[str, str] = {}
        messages_out = [
            self._compact_message(msg, conversation, senders) for msg in collected
        ]
        next_cursor = _format_cursor(collected[-1]) if collected else cursor
        return {
            "account": self.account_info(),
            "chat": {
                "id": conversation.username,
                "name": conversation.display_name,
                "type": "group" if conversation.is_group else "contact",
            },
            "senders": senders,
            "count": len(messages_out),
            "has_more": has_more,
            "next_cursor": next_cursor,
            "messages": messages_out,
        }

    def find_messages(
        self,
        *,
        keyword: str,
        chat_id: str | None = None,
        chat_type: str = "all",
        since_ts: int = 0,
        until_ts: int = 0,
        types: Iterable[str] | None = None,
        context: int = 0,
        limit: int = 30,
        max_chats: int = 50,
    ) -> dict[str, object]:
        if not keyword or not keyword.strip():
            raise FastQueryError("INVALID_ARGUMENT", "搜索关键词不能为空。")
        if chat_type not in {"all", "group", "contact"}:
            raise FastQueryError("INVALID_ARGUMENT", "type 必须是 all、group 或 contact。")
        if not 0 <= context <= 10:
            raise FastQueryError("INVALID_ARGUMENT", "context 必须在 0 到 10 之间。")
        if not 1 <= limit <= 500:
            raise FastQueryError("INVALID_ARGUMENT", "limit 必须在 1 到 500 之间。")
        if not 1 <= max_chats <= 500:
            raise FastQueryError("INVALID_ARGUMENT", "max_chats 必须在 1 到 500 之间。")

        terms = [part for part in keyword.casefold().split() if part]
        type_filter = {t.strip().lower() for t in (types or ()) if t and t.strip()}
        if chat_id:
            targets = [self.resolve_chat(chat_id=chat_id)]
            archive = self._archive_view()
        else:
            archive, all_chats = self._load_conversations(include_self=False)
            targets = [
                item
                for item in all_chats
                if not item.is_self
                and (chat_type == "all" or item.is_group == (chat_type == "group"))
                and (since_ts <= 0 or item.last_timestamp >= since_ts)
            ][:max_chats]

        hits: list[dict[str, object]] = []
        senders: dict[str, str] = {}
        truncated = False

        def matches(message: Message) -> bool:
            if type_filter and understandable_message_type(message).lower() not in type_filter:
                return False
            parts = [message.content, message.sender_name]
            if message.attachment is not None:
                parts.append(message.attachment.filename)
            details = extract_message_details(message.message_type, message.raw_content)
            if details:
                for key in ("title", "description", "url", "name", "address", "quoted_text", "reply_text"):
                    value = details.get(key)
                    if isinstance(value, str) and value:
                        parts.append(value)
            blob = "\n".join(parts).casefold()
            return all(term in blob for term in terms)

        for conversation in targets:
            if len(hits) >= limit:
                truncated = True
                break
            stream = self._iter_chat_messages_sql(
                archive,
                conversation,
                since_ts=since_ts,
                until_ts=until_ts,
                descending=True,
            )
            if context == 0:
                for message in stream:
                    if not matches(message):
                        continue
                    hits.append(
                        {
                            "chat_id": conversation.username,
                            "chat_name": conversation.display_name,
                            "message": self._compact_message(message, conversation, senders),
                        }
                    )
                    if len(hits) >= limit:
                        truncated = True
                        break
            else:
                # Descending stream: newer messages arrived before the hit, older come after.
                newer_buffer: deque[Message] = deque(maxlen=context)
                pending: list[tuple[dict[str, object], list[Message], int]] = []
                for message in stream:
                    for _entry, older_list, remaining in pending:
                        if remaining > 0:
                            older_list.append(message)
                    pending = [
                        (entry, older_list, remaining - 1)
                        for entry, older_list, remaining in pending
                        if remaining - 1 > 0
                    ]
                    if len(hits) < limit and matches(message):
                        hit_entry: dict[str, object] = {
                            "chat_id": conversation.username,
                            "chat_name": conversation.display_name,
                            "message": self._compact_message(message, conversation, senders),
                            "context_after": [
                                self._compact_message(item, conversation, senders)
                                for item in reversed(newer_buffer)
                            ],
                        }
                        older_list: list[Message] = []
                        hit_entry["_older_raw"] = older_list
                        hits.append(hit_entry)
                        pending.append((hit_entry, older_list, context))
                    newer_buffer.appendleft(message)
                    if len(hits) >= limit and not pending:
                        truncated = True
                        break
                for hit_entry in hits:
                    raw_older = hit_entry.pop("_older_raw", None)
                    if raw_older is not None:
                        hit_entry["context_before"] = [
                            self._compact_message(item, conversation, senders)
                            for item in reversed(raw_older)
                        ]

        return {
            "account": self.account_info(),
            "keyword": keyword,
            "chats_scanned": len(targets),
            "count": len(hits),
            "truncated": truncated,
            "senders": senders,
            "hits": hits,
        }

    def chat_digest(
        self,
        *,
        chat_id: str | None = None,
        query: str | None = None,
        since_ts: int = 0,
        until_ts: int = 0,
        top_senders_limit: int = 15,
        items_limit: int = 50,
    ) -> dict[str, object]:
        conversation = self.resolve_chat(chat_id=chat_id, query=query)
        archive = self._archive_view()
        message_count = 0
        first_ts = 0
        last_ts = 0
        type_counts: Counter[str] = Counter()
        sender_counts: Counter[str] = Counter()
        sender_names: dict[str, str] = {}
        files: list[dict[str, object]] = []
        links: list[dict[str, object]] = []

        for message in self._iter_chat_messages_sql(
            archive,
            conversation,
            since_ts=since_ts,
            until_ts=until_ts,
            descending=False,
        ):
            message_count += 1
            if not first_ts:
                first_ts = message.timestamp
            last_ts = message.timestamp
            msg_type = understandable_message_type(message)
            type_counts[msg_type] += 1
            sender_key = (
                "me"
                if message.is_outgoing is True or message.sender_id == self.self_wxid
                else message.sender_id
            )
            sender_counts[sender_key] += 1
            sender_names.setdefault(
                sender_key, "我" if sender_key == "me" else message.sender_name
            )
            if message.attachment is not None and len(files) < items_limit:
                att = message.attachment
                files.append(
                    {
                        "id": message.stable_id,
                        "time": message.datetime.isoformat(timespec="seconds"),
                        "from": sender_names[sender_key],
                        "name": att.filename,
                        "ext": att.extension,
                        "size": att.size,
                    }
                )
            elif msg_type in {"link", "mini_program"} and len(links) < items_limit:
                details = extract_message_details(message.message_type, message.raw_content) or {}
                title = str(details.get("title") or message.content or "").strip()
                url = str(details.get("url") or "").strip()
                if title or url:
                    entry: dict[str, object] = {
                        "id": message.stable_id,
                        "time": message.datetime.isoformat(timespec="seconds"),
                        "title": title,
                    }
                    if url:
                        entry["url"] = url
                    links.append(entry)

        top_senders = [
            {"id": sid, "name": sender_names.get(sid, sid), "count": count}
            for sid, count in sender_counts.most_common(top_senders_limit)
        ]
        return {
            "account": self.account_info(),
            "chat": {
                "id": conversation.username,
                "name": conversation.display_name,
                "type": "group" if conversation.is_group else "contact",
            },
            "message_count": message_count,
            "first_time": (
                datetime.fromtimestamp(first_ts).isoformat(timespec="seconds")
                if first_ts
                else None
            ),
            "last_time": (
                datetime.fromtimestamp(last_ts).isoformat(timespec="seconds")
                if last_ts
                else None
            ),
            "type_counts": dict(type_counts.most_common()),
            "top_senders": top_senders,
            "files": files,
            "links": links,
        }

    def _lookup_message_by_id(
        self,
        archive,
        conversation: Conversation,
        message_id: str,
    ) -> Message | None:
        from .archive import _column_names, _connect_readonly, _load_name2id, _message_table

        target = message_id.strip()
        if target.startswith("local:"):
            rest = target[len("local:") :]
            split_idx = rest.rfind(":")
            if split_idx <= 0:
                return None
            source_db = rest[:split_idx].replace("/", "\\").lstrip("\\")
            try:
                local_id = int(rest[split_idx + 1 :])
            except ValueError:
                return None
            if source_db not in self.all_keys:
                return None
            self.workspace.prepare_fast([source_db])
            candidate_shards = [(source_db, "local_id", local_id)]
        elif target.startswith("server:"):
            try:
                server_id = int(target[len("server:") :])
            except ValueError:
                return None
            shards = self.workspace.shards_for_conversation(conversation.username)
            if not shards:
                return None
            self.workspace.prepare_fast(shards)
            candidate_shards = [(shard, "server_id", server_id) for shard in shards]
        else:
            return None

        desired = (
            "local_id",
            "local_type",
            "create_time",
            "sort_seq",
            "real_sender_id",
            "message_content",
            "compress_content",
            "packed_info_data",
            "is_send",
            "computed_is_send",
            "server_id",
        )
        for source_db, column, value in candidate_shards:
            db_path = self.workspace.decrypted_path(source_db)
            if not db_path.is_file():
                continue
            connection = _connect_readonly(db_path)
            try:
                table = _message_table(connection, conversation.username)
                if not table:
                    continue
                columns = _column_names(connection, table)
                if column not in columns:
                    continue
                selected = [name for name in desired if name in columns]
                sql = f'SELECT {", ".join(selected)} FROM "{table}" WHERE "{column}" = ? LIMIT 1'
                row = connection.execute(sql, (value,)).fetchone()
                if row is not None:
                    name_map = _load_name2id(connection)
                    return archive._row_to_message(source_db, row, conversation, name_map)
            finally:
                connection.close()
        return None

    def extract_items(
        self,
        *,
        chat_id: str,
        message_ids: list[str],
        output_dir: Path,
        allow_network_media: bool = False,
        max_file_mb: int = 500,
    ) -> dict[str, object]:
        if not message_ids:
            raise FastQueryError("INVALID_ARGUMENT", "至少需要提供一个 message_id。")
        if max_file_mb < 1:
            raise FastQueryError("INVALID_ARGUMENT", "max_file_mb 必须大于 0。")
        conversation = self.resolve_chat(chat_id=chat_id)
        archive = self._archive_view()
        out_dir = Path(output_dir).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        max_bytes = max_file_mb * 1024 * 1024

        # Lazy heavy imports so text-only queries stay light and fast.
        from .attachments import AttachmentResolver
        from .exporters import safe_filename
        from .jsonl_package import ChatVideoLocator
        from .media import MediaResolver

        attachment_resolver: AttachmentResolver | None = None
        media_resolver: MediaResolver | None = None
        video_locator: ChatVideoLocator | None = None

        def _unique_dest(filename: str) -> Path:
            candidate = out_dir / filename
            if not candidate.exists():
                return candidate
            stem = candidate.stem
            suffix = candidate.suffix
            counter = 2
            while True:
                alt = out_dir / f"{stem} ({counter}){suffix}"
                if not alt.exists():
                    return alt
                counter += 1

        def _write_bytes_atomic(data: bytes, destination: Path) -> str:
            temporary: Path | None = None
            digest = hashlib.sha256(data).hexdigest()
            try:
                with tempfile.NamedTemporaryFile(
                    dir=destination.parent,
                    prefix=".extract-",
                    suffix=".tmp",
                    delete=False,
                ) as stream:
                    temporary = Path(stream.name)
                    stream.write(data)
                    stream.flush()
                os.replace(temporary, destination)
            finally:
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        pass
            return digest

        def _copy_file_atomic(source: Path, destination: Path) -> tuple[int, str]:
            temporary: Path | None = None
            hasher = hashlib.sha256()
            size = 0
            try:
                with source.open("rb") as src, tempfile.NamedTemporaryFile(
                    dir=destination.parent,
                    prefix=".extract-",
                    suffix=".tmp",
                    delete=False,
                ) as dst:
                    temporary = Path(dst.name)
                    for block in iter(lambda: src.read(1024 * 1024), b""):
                        dst.write(block)
                        hasher.update(block)
                        size += len(block)
                    dst.flush()
                os.replace(temporary, destination)
            finally:
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        pass
            return size, hasher.hexdigest()

        items_out: list[dict[str, object]] = []
        for message_id in dict.fromkeys(message_ids):
            message = self._lookup_message_by_id(archive, conversation, message_id)
            if message is None:
                items_out.append({"message_id": message_id, "status": "message_not_found"})
                continue

            if message.attachment is not None:
                if attachment_resolver is None:
                    attachment_resolver = AttachmentResolver(
                        self.account, (conversation,), lazy_index=True
                    )
                source = attachment_resolver.resolve(message)
                if source is None:
                    items_out.append(
                        {
                            "message_id": message_id,
                            "kind": "file",
                            "filename": message.attachment.filename,
                            "status": "missing_locally",
                        }
                    )
                    continue
                actual_size = source.stat().st_size
                if actual_size > max_bytes:
                    items_out.append(
                        {
                            "message_id": message_id,
                            "kind": "file",
                            "filename": message.attachment.filename,
                            "size": actual_size,
                            "status": "too_large",
                        }
                    )
                    continue
                clean_name = safe_filename(message.attachment.filename, fallback="attachment")
                destination = _unique_dest(clean_name)
                written_size, digest = _copy_file_atomic(source, destination)
                items_out.append(
                    {
                        "message_id": message_id,
                        "kind": "file",
                        "status": "ok",
                        "path": str(destination),
                        "size": written_size,
                        "sha256": digest,
                    }
                )
                continue

            if message.media is not None and message.media.kind == "video":
                if video_locator is None:
                    video_locator = ChatVideoLocator(self.account)
                source = video_locator.find(message)
                if source is None:
                    items_out.append(
                        {"message_id": message_id, "kind": "video", "status": "missing_locally"}
                    )
                    continue
                actual_size = source.stat().st_size
                if actual_size > max_bytes:
                    items_out.append(
                        {
                            "message_id": message_id,
                            "kind": "video",
                            "size": actual_size,
                            "status": "too_large",
                        }
                    )
                    continue
                suffix = source.suffix or ".mp4"
                base = safe_filename(
                    message.media.filename or message.stable_id.replace(":", "_"),
                    fallback="video",
                )
                if not base.lower().endswith(suffix.lower()):
                    base += suffix
                destination = _unique_dest(base)
                written_size, digest = _copy_file_atomic(source, destination)
                items_out.append(
                    {
                        "message_id": message_id,
                        "kind": "video",
                        "status": "ok",
                        "path": str(destination),
                        "size": written_size,
                        "sha256": digest,
                    }
                )
                continue

            if message.media is not None and message.media.kind in {"image", "emoticon"}:
                if media_resolver is None:
                    media_resolver = MediaResolver(
                        self.account,
                        self.self_wxid,
                        allow_network=allow_network_media,
                        cache_message_results=False,
                        image_key_cache=self.cache,
                    )
                image = media_resolver.resolve(message)
                if image is None:
                    items_out.append(
                        {
                            "message_id": message_id,
                            "kind": message.media.kind,
                            "status": "missing_locally",
                        }
                    )
                    continue
                if len(image.data) > max_bytes:
                    items_out.append(
                        {
                            "message_id": message_id,
                            "kind": message.media.kind,
                            "size": len(image.data),
                            "status": "too_large",
                        }
                    )
                    continue
                ext = _IMAGE_EXT_MAP.get(image.image_format.upper(), "bin")
                stem = safe_filename(
                    f"{message.media.kind}_{message.stable_id.replace(':', '_')}",
                    fallback="media",
                )
                destination = _unique_dest(f"{stem}.{ext}")
                digest = _write_bytes_atomic(image.data, destination)
                items_out.append(
                    {
                        "message_id": message_id,
                        "kind": message.media.kind,
                        "status": "ok",
                        "path": str(destination),
                        "size": len(image.data),
                        "sha256": digest,
                        "is_thumbnail": bool(image.is_thumbnail),
                        "source": image.source,
                    }
                )
                continue

            items_out.append({"message_id": message_id, "status": "not_media_message"})

        return {
            "account": self.account_info(),
            "chat": {
                "id": conversation.username,
                "name": conversation.display_name,
            },
            "output_dir": str(out_dir),
            "items": items_out,
        }

    def fast_export(
        self,
        *,
        chat_id: str | None = None,
        query: str | None = None,
        fmt: str = "json",
        since_ts: int = 0,
        until_ts: int = 0,
        output_dir: Path | None = None,
        include_videos: bool = False,
        include_files: bool = False,
        max_file_mb: int = 100,
        allow_network_media: bool = False,
        pdf_images: bool = False,
    ) -> dict[str, object]:
        """Unified high-speed relay export without GUI mutex blocking."""
        normalized = str(fmt or "json").strip().lower()
        if normalized not in FAST_EXPORT_FORMATS:
            raise FastQueryError(
                "INVALID_FORMAT",
                f"不支持的格式：{fmt}；可选：{', '.join(FAST_EXPORT_FORMATS)}。",
            )
        if since_ts > 0 and until_ts > 0 and since_ts > until_ts:
            raise FastQueryError("INVALID_DATE_RANGE", "开始日期不能晚于结束日期。")
        if max_file_mb < 1:
            raise FastQueryError("INVALID_ARGUMENT", "max_file_mb 必须 >= 1。")

        started_at = time.perf_counter()
        from .txt_exporter import safe_filename

        conversation = self.resolve_chat(chat_id=chat_id, query=query)
        archive = self._archive_view()

        if output_dir is None:
            target_dir = agent_exports_root()
            target_dir.mkdir(parents=True, exist_ok=True)
            _prune_auto_exports(target_dir, keep=20)
        else:
            target_dir = Path(output_dir).expanduser().resolve()
            target_dir.mkdir(parents=True, exist_ok=True)

        range_tag = _export_range_tag(since_ts, until_ts)
        safe_name = safe_filename(conversation.display_name, fallback="chat")[:80]
        base_result: dict[str, object] = {
            "account": self.account_info(),
            "chat": {
                "id": conversation.username,
                "name": conversation.display_name,
                "type": "group" if conversation.is_group else "contact",
            },
            "format": normalized,
            "range": {
                "since_timestamp": since_ts or None,
                "until_timestamp": until_ts or None,
            },
        }

        def iter_messages(normalize_voice: bool = True) -> Iterator[Message]:
            for message in self._iter_chat_messages_sql(
                archive,
                conversation,
                since_ts=since_ts,
                until_ts=until_ts,
                descending=False,
            ):
                if normalize_voice and message.message_type == 34:
                    if not message.content.startswith(WECHAT_VOICE_TEXT_PREFIX):
                        message = Message(
                            local_id=message.local_id,
                            timestamp=message.timestamp,
                            message_type=message.message_type,
                            sender_id=message.sender_id,
                            sender_name=message.sender_name,
                            is_outgoing=message.is_outgoing,
                            content="[语音]（微信尚未生成转文字）",
                            sort_seq=message.sort_seq,
                            source_db=message.source_db,
                            server_id=message.server_id,
                            conversation_id=message.conversation_id,
                            media=message.media,
                            attachment=message.attachment,
                            raw_content=message.raw_content,
                        )
                yield message

        if normalized == "json":
            from .json_exporter import JsonTextTranscriptWriter

            out_path = _unique_export_path(target_dir, f"{safe_name}_{range_tag}", ".json")
            with JsonTextTranscriptWriter(
                out_path,
                conversation,
                start_timestamp=since_ts,
                end_timestamp=until_ts,
            ) as writer:
                for message in iter_messages(normalize_voice=True):
                    writer.write(message)
            base_result.update(
                output_dir=str(target_dir),
                files=[str(out_path)],
                message_count=writer.count,
                duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
            )
            return base_result

        if normalized == "txt":
            from .txt_exporter import TxtTranscriptWriter

            out_path = _unique_export_path(target_dir, f"{safe_name}_{range_tag}", ".txt")
            with TxtTranscriptWriter(
                out_path,
                conversation,
                start_timestamp=since_ts,
                end_timestamp=until_ts,
            ) as writer:
                for message in iter_messages(normalize_voice=True):
                    writer.write(message)
            base_result.update(
                output_dir=str(target_dir),
                files=[str(out_path)],
                message_count=writer.count,
                duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
            )
            return base_result

        if normalized == "html":
            from .attachments import AttachmentResolver
            from .chat_html_archive import ChatArchiveMedia, export_chat_html_archive
            from .jsonl_package import ChatVideoLocator
            from .media import MediaResolver
            from .models import HtmlExportOptions

            self.workspace.prepare_fast(["head_image\\head_image.db"])
            html_options = HtmlExportOptions(
                include_videos=include_videos,
                include_file_binaries=include_files,
                allow_network_completion=allow_network_media,
            )
            image_resolver = MediaResolver(
                self.account,
                self.self_wxid,
                allow_network=allow_network_media,
                cache_message_results=False,
                image_key_cache=self.cache,
            )
            video_locator = ChatVideoLocator(self.account) if include_videos else None
            attachment_resolver = (
                AttachmentResolver(self.account, (conversation,), lazy_index=True)
                if include_files
                else None
            )

            def resolve_media(message: Message) -> object | None:
                reference = message.media
                if reference is not None and reference.kind == "video":
                    if video_locator is None:
                        return None
                    path = video_locator.find(message)
                    if path is None:
                        return None
                    return ChatArchiveMedia(
                        kind="video",
                        path=path,
                        extension=path.suffix.lstrip("."),
                        filename=path.name,
                    )
                return image_resolver.resolve(message)

            def resolve_attachment(message: Message) -> object | None:
                if attachment_resolver is None:
                    return None
                path = attachment_resolver.resolve(message)
                if path is None:
                    return None
                reference = message.attachment
                return ChatArchiveMedia(
                    kind="file",
                    path=path,
                    extension=(
                        (reference.extension or path.suffix.lstrip("."))
                        if reference is not None
                        else path.suffix.lstrip(".")
                    ),
                    filename=(reference.filename if reference is not None else path.name),
                )

            final_dir = _unique_export_dir(target_dir, f"{safe_name}_聊天记录_HTML_{range_tag}")
            with tempfile.TemporaryDirectory(prefix=".fast-html-", dir=target_dir) as tmp_str:
                tmp_dir = Path(tmp_str)
                html_result = export_chat_html_archive(
                    root=tmp_dir,
                    conversation=conversation,
                    messages=iter_messages(normalize_voice=True),
                    options=html_options,
                    profiles=getattr(archive, "profile_store", None),
                    avatar_resolver=getattr(archive, "avatar_resolver", None),
                    media_resolver=resolve_media,
                    attachment_resolver=resolve_attachment,
                )
                rel_entry = html_result.entrypoint.relative_to(html_result.root)
                os.replace(tmp_dir, final_dir)
                # Recreate an empty dir so TemporaryDirectory cleanup never complains.
                tmp_dir.mkdir(exist_ok=True)
            entrypoint = final_dir / rel_entry
            base_result.update(
                output_dir=str(final_dir),
                files=[str(entrypoint)],
                message_count=html_result.message_count,
                missing_media_count=html_result.missing_media_count,
                duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
            )
            return base_result

        if normalized == "full":
            from collections import Counter as _Counter

            from .jsonl_exporter import SCHEMA_VERSION
            from .jsonl_package import (
                ChatVideoLocator,
                _export_message_media,
                package_message_record,
            )
            from .media import MediaResolver
            from .models import JsonlPackageRequest

            full_dir = _unique_export_dir(target_dir, f"{safe_name}_完整资料_{range_tag}")
            for rel in ("media/images", "media/stickers", "media/videos", "media/cards"):
                (full_dir / rel).mkdir(parents=True, exist_ok=True)

            pkg_req = JsonlPackageRequest(
                conversations=(conversation,),
                output_dir=full_dir,
                include_videos=include_videos,
                max_video_size_bytes=max_file_mb * 1024**2,
                allow_network_media=allow_network_media,
                start_timestamp=since_ts,
                end_timestamp=until_ts,
            )
            resolver = MediaResolver(
                self.account,
                self.self_wxid,
                allow_network=allow_network_media,
                cache_message_results=False,
                image_key_cache=self.cache,
            )
            locator = ChatVideoLocator(self.account)
            status_counts: _Counter[str] = _Counter()
            messages_path = full_dir / "messages.jsonl"
            message_count = 0
            with messages_path.open("w", encoding="utf-8", newline="\n") as stream:
                for idx, message in enumerate(iter_messages(normalize_voice=False), start=1):
                    record = package_message_record(message, conversation)
                    media_items = _export_message_media(
                        root=full_dir,
                        index=idx,
                        message=message,
                        record=record,
                        resolver=resolver,
                        locator=locator,
                        request=pkg_req,
                    )
                    record["media"] = media_items
                    stream.write(
                        json.dumps(
                            record,
                            ensure_ascii=False,
                            separators=(",", ":"),
                            allow_nan=False,
                        )
                        + "\n"
                    )
                    message_count = idx
                    for item in media_items:
                        status_counts[str(item["status"])] += 1

            manifest = {
                "format": "wechat-jsonl-media-directory",
                "format_version": 1,
                "jsonl_schema_version": SCHEMA_VERSION,
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "conversation": base_result["chat"],
                "range": base_result["range"],
                "counts": {
                    "messages": message_count,
                    "media_status": dict(sorted(status_counts.items())),
                },
                "entrypoints": {
                    "messages": "messages.jsonl",
                    "media_dir": "media",
                },
            }
            manifest_path = full_dir / "manifest.json"
            _atomic_write_json(manifest_path, manifest)
            base_result.update(
                output_dir=str(full_dir),
                media_dir=str(full_dir / "media"),
                files=[str(messages_path), str(manifest_path)],
                message_count=message_count,
                media_status=dict(sorted(status_counts.items())),
                duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
            )
            return base_result

        if normalized == "package":
            from .jsonl_package import ChatVideoLocator, export_conversation_jsonl_package
            from .media import MediaResolver
            from .models import JsonlPackageRequest

            pkg_req = JsonlPackageRequest(
                conversations=(conversation,),
                output_dir=target_dir,
                include_videos=include_videos,
                max_video_size_bytes=max_file_mb * 1024**2,
                allow_network_media=allow_network_media,
                start_timestamp=since_ts,
                end_timestamp=until_ts,
            )
            resolver = MediaResolver(
                self.account,
                self.self_wxid,
                allow_network=allow_network_media,
                cache_message_results=False,
                image_key_cache=self.cache,
            )
            pkg = export_conversation_jsonl_package(
                account=self.account,
                self_wxid=self.self_wxid,
                conversation=conversation,
                messages=iter_messages(normalize_voice=False),
                output_dir=target_dir,
                request=pkg_req,
                image_resolver=resolver,
                video_locator=ChatVideoLocator(self.account),
            )
            base_result.update(
                output_dir=str(target_dir),
                files=[str(pkg.path)],
                message_count=pkg.message_count,
                media_status=pkg.status_counts,
                duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
            )
            return base_result

        # normalized == "pdf"
        from .exporters import PdfTranscriptWriter
        from .media import MediaResolver

        out_path = _unique_export_path(target_dir, f"{safe_name}_{range_tag}", ".pdf")
        media_resolver = (
            MediaResolver(
                self.account,
                self.self_wxid,
                allow_network=allow_network_media,
                cache_message_results=False,
                image_key_cache=self.cache,
            )
            if pdf_images
            else None
        )
        with PdfTranscriptWriter(
            out_path,
            conversation,
            start_timestamp=since_ts,
            end_timestamp=until_ts,
        ) as writer:
            for message in iter_messages(normalize_voice=True):
                image = media_resolver.resolve(message) if media_resolver is not None else None
                writer.write(message, image=image)
        base_result.update(
            output_dir=str(target_dir),
            files=[str(out_path)],
            message_count=writer.count,
            duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
        )
        return base_result


FAST_EXPORT_FORMATS = ("json", "full", "html", "txt", "package", "pdf")


def agent_exports_root() -> Path:
    return app_data_dir() / "agent-exports"


def _is_symlink_or_junction(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _prune_auto_exports(base_dir: Path, keep: int = 20) -> None:
    if keep <= 0 or not base_dir.is_dir() or _is_symlink_or_junction(base_dir):
        return
    try:
        resolved_base = base_dir.resolve()
        items = [child for child in resolved_base.iterdir() if not _is_symlink_or_junction(child)]
        items.sort(key=lambda item: item.stat().st_mtime, reverse=True)
        for stale in items[keep:]:
            if stale.resolve().parent != resolved_base:
                continue
            if stale.is_dir():
                shutil.rmtree(stale, ignore_errors=True)
            else:
                stale.unlink(missing_ok=True)
    except OSError:
        pass


def _export_range_tag(since_ts: int, until_ts: int) -> str:
    if not since_ts and not until_ts:
        return "全部时间"
    start = datetime.fromtimestamp(since_ts).strftime("%Y%m%d") if since_ts > 0 else "最早"
    end = datetime.fromtimestamp(until_ts).strftime("%Y%m%d") if until_ts > 0 else "最新"
    return f"{start}-{end}"


def _unique_export_path(directory: Path, stem: str, suffix: str) -> Path:
    candidate = directory / f"{stem}{suffix}"
    index = 2
    while candidate.exists():
        candidate = directory / f"{stem} ({index}){suffix}"
        index += 1
    return candidate


def _unique_export_dir(directory: Path, name: str) -> Path:
    candidate = directory / name
    index = 2
    while candidate.exists():
        candidate = directory / f"{name} ({index})"
        index += 1
    return candidate


def _cmd_wrapper_content(command_entry: list[str]) -> str:
    quoted = " ".join(f'"{part}"' for part in command_entry)
    return f"@echo off\r\nchcp 65001 >nul\r\n{quoted} %*\r\n"


def _skill_markdown(command_entry: list[str], manifest_path: Path) -> str:
    cmd_text = " ".join(command_entry)
    return (
        "---\n"
        "name: wechat-local-data\n"
        "description: 本机微信高速只读数据通道（wce CLI / stdio MCP）。回答群聊/私聊内容、跨月找文件、或按需导出 HTML/TXT/JSON/完整解包目录/ZIP/PDF 时必须第一时间直接调用。\n"
        "---\n\n"
        "# 本机微信高速数据通道（极速 SOP）\n\n"
        "## 1. 调用入口（免探索）\n"
        "- 优先直接用 `wce`（已在 PATH，亚秒级返回）。\n"
        f"- 备选入口：`{cmd_text}`（若在 PowerShell 直接调用 `.exe --cli`，务必接 `| Out-String` 或改用 `wce.cmd`，防止 GUI 子系统吞 stdout）。\n"
        f"- 通道锚点：`{manifest_path}`\n"
        "- **以下已给出全部常用参数，直接照抄执行，不要先跑 `--help`。**\n\n"
        "## 2. 三大场景极速路由（一步到位）\n\n"
        "### 场景 A：总结 / 问“发生了什么” / 查聊天内容（默认零落盘直读）\n"
        "- 直接拉取纯数据并回答，**不要顺手导出 HTML / TXT / ZIP**：\n"
        "  `wce pull --query \"<群名或人名>\" --days 30 --limit 300 --include-system`\n"
        "- 也可指定日期范围：`--since YYYY-MM-DD --until YYYY-MM-DD`；默认 `--order tail` 取最新并正序返回，需要从头读取用 `--order asc`。\n"
        "- 大群消息极多时先看统计与文件/链接清单：\n"
        "  `wce digest --query \"<名称>\" --days 30`\n"
        "- 需要单文件完整文本 JSON 时：\n"
        "  `wce get --query \"<名称>\" --days 30 --format json`\n\n"
        "### 场景 B：跨月模糊找文件 / 看关键截图 / 图文深度分析\n"
        "- **漏斗找文件（两步法）**：\n"
        "  1. 先查文件消息或关键词语境（注意 `pull` 用 `--type`，可重复）：\n"
        "     `wce pull --query \"<名称>\" --days 180 --type file --limit 200`\n"
        "     或跨会话检索（`find` 用 `--q` 传关键词）：\n"
        "     `wce find --q \"<关键词>\" --days 180 --context 3 --limit 30`\n"
        "  2. 拿到 `chat.id` 和 `messages[].id` 后直接提取原件到目标目录：\n"
        "     `wce extract --chat \"<chat_id>\" --msg \"<message_id>\" --out \"<目标目录>\"`\n"
        "- **语音消息（默认忽略）**：\n"
        "  - 仅使用微信本身已生成的 `[微信语音转文字]` 文本；对于未转写的 `[语音]` 消息直接忽略，**不要尝试提取音频、运行语音识别或安装任何语音模型**。\n"
        "- **图文全量分析（含图片/表情等媒体）**：\n"
        "  `wce get --query \"<名称>\" --days 30 --format full`\n"
        "  （直接输出已解包目录：JSONL + 本机媒体文件夹，无需解压 ZIP）\n\n"
        "### 场景 C：用户明确要求导出存档或转发文件\n"
        "- **只导用户指定的那一种格式**（不传 `--out` 时写入默认缓存目录并返回绝对路径）：\n"
        "  `wce get --query \"<名称>\" --days <N> --format <html|txt|pdf|package> [--out \"<目录>\"]`\n"
        "- 可选媒体开关：`--include-videos`、`--include-files`、`--pdf-images`。\n\n"
        "## 3. 硬性红线\n"
        "- **不要截图**、不要操作微信窗口 UI、不要扫描 `xwechat_files` 或自写解密脚本。\n"
        "- **不要连环试探**：已知会话名和时间直接带 `--query` 一步调用；仅在报错命中多个同名会话时才跑一次 `wce chats --query \"<名称>\"` 消歧，禁止每次串行跑 `status` → `chats` → `digest` → `get`。\n"
        "- **严禁过度质检与二次魔改**：`wce get` 返回 `\"success\": true` 即为最终交付物，直接汇报路径与摘要；**严禁**打开浏览器截图验收 HTML、翻看/修改 `viewer.js`、写临时脚本清洗输出或私自重新打包 ZIP。\n"
        "- **严禁现场装语音大模型**：**严禁**现场新建 venv、`pip install faster-whisper` 或联网下载任何语音识别模型。\n\n"
        "## 4. MCP 接入\n"
        f"`{cmd_text} mcp`（`stdio` 模式，零额外依赖）。\n"
    )


def _discover_agent_skill_dirs() -> list[Path]:
    """Return skill target dirs for Agent homes that already exist under Path.home()."""
    home = Path.home()
    candidates = (
        home / ".agents",
        home / ".claude",
        home / ".codex",
        home / ".cursor",
        home / ".gemini" / "config",
        home / ".dsh",
    )
    return [base / "skills" / "wechat-local-data" for base in candidates if base.is_dir()]


def _register_windows_entrypoints(bin_dir: Path) -> dict[str, object]:
    if os.name != "nt":
        return {"registered": False, "reason": "non_windows"}
    import winreg

    bin_str = str(bin_dir.resolve())
    target_cmd = str((bin_dir / "wce.cmd").resolve())
    app_paths_updated = False
    path_updated = False
    try:
        with winreg.CreateKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\App Paths\wce.exe",
        ) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, target_cmd)
            winreg.SetValueEx(key, "Path", 0, winreg.REG_SZ, bin_str)
            app_paths_updated = True
    except OSError:
        app_paths_updated = False

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            "Environment",
            0,
            winreg.KEY_READ | winreg.KEY_SET_VALUE,
        ) as env_key:
            try:
                current_path, reg_type = winreg.QueryValueEx(env_key, "Path")
            except FileNotFoundError:
                current_path, reg_type = "", winreg.REG_EXPAND_SZ
            entries = [part for part in str(current_path).split(";") if part]
            normalized = {os.path.normcase(os.path.normpath(part)) for part in entries}
            if os.path.normcase(os.path.normpath(bin_str)) not in normalized:
                entries.append(bin_str)
                winreg.SetValueEx(env_key, "Path", 0, reg_type, ";".join(entries))
                path_updated = True
    except OSError:
        path_updated = False

    return {
        "registered": app_paths_updated or path_updated,
        "app_paths_updated": app_paths_updated,
        "path_updated": path_updated,
    }


def setup_agent_channel(
    *,
    config: LocalConfig | None = None,
    target_dir: Path | None = None,
    skill_dirs: Iterable[Path] = (),
    register_windows_path: bool = True,
    auto_discover_skills: bool = True,
) -> dict[str, object]:
    """Create the locked channel anchor, wrapper commands, MCP config, and SKILL.md."""
    status = inspect_fast_status(config=config, write_manifest=True)
    command_entry = list(status["command_entry"])
    base_dir = app_data_dir()
    bin_dir = base_dir / "bin"
    integrations_dir = (
        Path(target_dir).expanduser().resolve()
        if target_dir is not None
        else (base_dir / "agent-integrations")
    )
    integrations_dir.mkdir(parents=True, exist_ok=True)

    wrapper_content = _cmd_wrapper_content(command_entry)
    wce_cmd = bin_dir / "wce.cmd"
    wechatexporter_cmd = bin_dir / "wechatexporter.cmd"
    _atomic_write_text(wce_cmd, wrapper_content, encoding="utf-8")
    _atomic_write_text(wechatexporter_cmd, wrapper_content, encoding="utf-8")

    manifest_path = channel_manifest_path()
    skill_text = _skill_markdown(command_entry, manifest_path)
    skill_path = integrations_dir / "SKILL.md"
    _atomic_write_text(skill_path, skill_text, encoding="utf-8")

    mcp_config = {
        "mcpServers": {
            "wechatexporter": {
                "command": command_entry[0],
                "args": [*command_entry[1:], "mcp"],
            }
        }
    }
    mcp_config_path = integrations_dir / "mcp-config.json"
    _atomic_write_json(mcp_config_path, mcp_config)

    auto_discovered_dirs = _discover_agent_skill_dirs() if auto_discover_skills else []
    auto_discovered_set = {path.expanduser().resolve() for path in auto_discovered_dirs}
    seen_dirs: set[Path] = set()
    copied_skills: list[str] = []
    auto_discovered_skills: list[str] = []
    for raw_dir in (*skill_dirs, *auto_discovered_dirs):
        dest_dir = Path(raw_dir).expanduser().resolve()
        if dest_dir in seen_dirs:
            continue
        seen_dirs.add(dest_dir)
        dest_file = dest_dir / "SKILL.md"
        _atomic_write_text(dest_file, skill_text, encoding="utf-8")
        copied_skills.append(str(dest_file))
        if dest_dir in auto_discovered_set:
            auto_discovered_skills.append(str(dest_file))

    registry_result = (
        _register_windows_entrypoints(bin_dir)
        if register_windows_path
        else {"registered": False, "skipped": True}
    )

    return {
        "status": "ok",
        "ready": status["ready"],
        "auth_state": status["auth_state"],
        "channel_manifest": str(manifest_path),
        "bin_dir": str(bin_dir),
        "wrappers": [str(wce_cmd), str(wechatexporter_cmd)],
        "skill_file": str(skill_path),
        "copied_skills": copied_skills,
        "auto_discovered_skills": auto_discovered_skills,
        "mcp_config": str(mcp_config_path),
        "registry": registry_result,
    }
