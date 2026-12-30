"""Local data completeness and cross-machine health assessment (zero GUI, zero PII)."""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .models import AccountLocation


_MIN_DB_BYTES = 4096
_MESSAGE_SHARD_NAME_RE = re.compile(r"message_[0-9]+\.db\Z", re.IGNORECASE)
_WORKSPACE_SHARD_RE = re.compile(r"message\\message_[0-9]+\.db\Z", re.IGNORECASE)
_MS_TIMESTAMP_THRESHOLD = 10**11


@dataclass(frozen=True, slots=True)
class LocalDataHealth:
    completeness_level: str
    has_session_db: bool
    has_contact_db: bool
    has_hardlink_db: bool
    has_head_image_db: bool
    has_sns_db: bool
    message_shard_count: int
    total_db_bytes: int
    has_image_attach_dir: bool
    has_video_dir: bool
    has_file_storage_dir: bool
    has_emoticon_dir: bool
    message_table_count: int = 0
    estimated_message_rows: int = 0
    earliest_timestamp: int = 0
    latest_timestamp: int = 0
    findings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Return a path-free, PII-free dictionary safe for CLI/Agent JSON output."""
        return {
            "completeness_level": self.completeness_level,
            "has_session_db": self.has_session_db,
            "has_contact_db": self.has_contact_db,
            "has_hardlink_db": self.has_hardlink_db,
            "has_head_image_db": self.has_head_image_db,
            "has_sns_db": self.has_sns_db,
            "message_shard_count": self.message_shard_count,
            "total_db_bytes": self.total_db_bytes,
            "has_image_attach_dir": self.has_image_attach_dir,
            "has_video_dir": self.has_video_dir,
            "has_file_storage_dir": self.has_file_storage_dir,
            "has_emoticon_dir": self.has_emoticon_dir,
            "message_table_count": self.message_table_count,
            "estimated_message_rows": self.estimated_message_rows,
            "earliest_timestamp": self.earliest_timestamp,
            "latest_timestamp": self.latest_timestamp,
            "findings": list(self.findings),
        }


def _valid_db_size(path: Path) -> int:
    try:
        if not path.is_file():
            return 0
        size = path.stat().st_size
        return size if size >= _MIN_DB_BYTES else 0
    except OSError:
        return 0


def _dir_has_entries(path: Path) -> bool:
    try:
        return path.is_dir() and any(path.iterdir())
    except OSError:
        return False


def _find_hardlink_db(db_dir: Path) -> Path | None:
    candidates = [
        db_dir / "hardlink" / "hardlink.db",
        db_dir / "message" / "hardlink.db",
    ]
    for candidate in candidates:
        if _valid_db_size(candidate):
            return candidate
    hardlink_dir = db_dir / "hardlink"
    try:
        if hardlink_dir.is_dir():
            for child in sorted(hardlink_dir.glob("*.db")):
                if _valid_db_size(child):
                    return child
    except OSError:
        pass
    return None


def _normalize_ts(value: object) -> int:
    try:
        ts = int(value)
    except (TypeError, ValueError):
        return 0
    if ts <= 0:
        return 0
    if ts >= _MS_TIMESTAMP_THRESHOLD:
        ts //= 1000
    return ts


def _inspect_workspace_shards(workspace) -> tuple[int, int, int, int]:
    """Read table counts, row totals, and timestamp span from decrypted shards."""
    table_count = 0
    total_rows = 0
    earliest = 0
    latest = 0
    try:
        key_paths = list(workspace.keys.paths())
    except (AttributeError, TypeError):
        return 0, 0, 0, 0
    for relative in key_paths:
        if not _WORKSPACE_SHARD_RE.fullmatch(relative):
            continue
        try:
            db_path = Path(workspace.decrypted_path(relative))
        except (OSError, KeyError, ValueError):
            continue
        if not db_path.is_file():
            continue
        uri = f"file:{db_path.as_posix()}?mode=ro&immutable=1"
        connection = None
        try:
            connection = sqlite3.connect(uri, uri=True)
            rows = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND lower(name) LIKE 'msg_%'"
            ).fetchall()
            for row in rows:
                name = str(row[0]) if row and row[0] else ""
                if not name:
                    continue
                table_count += 1
                quoted = name.replace('"', '""')
                try:
                    columns = {
                        str(col[1]).lower()
                        for col in connection.execute(f'PRAGMA table_info("{quoted}")').fetchall()
                        if len(col) > 1
                    }
                    if "create_time" in columns:
                        stat = connection.execute(
                            f'SELECT COUNT(*), MIN(create_time), MAX(create_time) FROM "{quoted}"'
                        ).fetchone()
                        if stat:
                            total_rows += int(stat[0] or 0)
                            lo = _normalize_ts(stat[1])
                            hi = _normalize_ts(stat[2])
                            if lo and (not earliest or lo < earliest):
                                earliest = lo
                            if hi and hi > latest:
                                latest = hi
                    else:
                        stat = connection.execute(f'SELECT COUNT(*) FROM "{quoted}"').fetchone()
                        if stat:
                            total_rows += int(stat[0] or 0)
                except sqlite3.Error:
                    continue
        except (OSError, sqlite3.Error):
            continue
        finally:
            if connection is not None:
                connection.close()
    return table_count, total_rows, earliest, latest


def assess_account_data_health(account: AccountLocation, workspace=None) -> LocalDataHealth:
    """Assess local database and media availability without reading message text."""
    db_dir = account.db_dir
    account_dir = account.account_dir

    session_size = _valid_db_size(db_dir / "session" / "session.db")
    contact_size = _valid_db_size(db_dir / "contact" / "contact.db")
    hardlink_path = _find_hardlink_db(db_dir)
    hardlink_size = _valid_db_size(hardlink_path) if hardlink_path is not None else 0
    head_image_size = _valid_db_size(db_dir / "head_image" / "head_image.db")
    sns_size = _valid_db_size(db_dir / "sns" / "sns.db")

    message_dir = db_dir / "message"
    shard_sizes: list[int] = []
    try:
        if message_dir.is_dir():
            for path in sorted(message_dir.iterdir()):
                if _MESSAGE_SHARD_NAME_RE.fullmatch(path.name):
                    size = _valid_db_size(path)
                    if size:
                        shard_sizes.append(size)
    except OSError:
        pass

    has_session_db = session_size > 0
    has_contact_db = contact_size > 0
    has_hardlink_db = hardlink_size > 0
    has_head_image_db = head_image_size > 0
    has_sns_db = sns_size > 0
    message_shard_count = len(shard_sizes)
    total_db_bytes = (
        session_size + contact_size + hardlink_size + head_image_size + sns_size + sum(shard_sizes)
    )

    has_image_attach_dir = _dir_has_entries(account_dir / "msg" / "attach")
    has_video_dir = _dir_has_entries(account_dir / "msg" / "video")
    has_file_storage_dir = _dir_has_entries(account_dir / "msg" / "file")
    has_emoticon_dir = _dir_has_entries(account_dir / "business" / "emoticon")

    message_table_count = 0
    estimated_message_rows = 0
    earliest_timestamp = 0
    latest_timestamp = 0
    if workspace is not None:
        (
            message_table_count,
            estimated_message_rows,
            earliest_timestamp,
            latest_timestamp,
        ) = _inspect_workspace_shards(workspace)

    media_present_count = sum(
        (has_image_attach_dir, has_video_dir, has_file_storage_dir, has_emoticon_dir)
    )

    findings: list[str] = []
    if not has_session_db or not has_contact_db:
        completeness_level = "missing_core_db"
        if not has_session_db:
            findings.append("缺少 session.db 核心会话索引，暂无法完整列出聊天。")
        if not has_contact_db:
            findings.append("缺少 contact.db 联系人数据库，暂无法读取备注与联系人信息。")
    elif message_shard_count == 0 or (workspace is not None and estimated_message_rows == 0):
        completeness_level = "fresh_login_minimal"
        findings.append(
            "本机几乎没有历史聊天分片（常见于新电脑首次登录），"
            "仅能导出登录之后同步到本机的消息。"
        )
    elif media_present_count == 0 or (not has_image_attach_dir and not has_file_storage_dir):
        completeness_level = "text_complete_media_partial"
        findings.append(
            "文字聊天数据库存在，但本机图片/文件缓存目录缺失或为空；"
            "导出时文字会正常保留，缺失的媒体会如实标记占位而不会中断。"
        )
    else:
        completeness_level = "full_local"
        findings.append("核心聊天数据库与本机媒体缓存目录均存在，可直接离线导出本机已有记录。")

    if has_session_db and has_contact_db and not has_head_image_db:
        findings.append("未发现 head_image.db 头像库，导出时会使用默认占位头像。")
    if has_session_db and has_contact_db and not has_hardlink_db:
        findings.append("未发现 hardlink.db 附件映射库，部分文档原件可能无法自动关联。")
    if has_session_db and has_contact_db and not has_sns_db:
        findings.append("未发现 sns.db 朋友圈数据库，暂无法归档朋友圈内容。")
    if completeness_level == "full_local" and not (has_video_dir and has_file_storage_dir and has_emoticon_dir):
        missing_media = []
        if not has_video_dir:
            missing_media.append("视频")
        if not has_file_storage_dir:
            missing_media.append("文件")
        if not has_emoticon_dir:
            missing_media.append("表情")
        findings.append(
            f"本机未发现 {'/'.join(missing_media)} 缓存目录，对应未缓存内容会在导出中如实占位。"
        )

    return LocalDataHealth(
        completeness_level=completeness_level,
        has_session_db=has_session_db,
        has_contact_db=has_contact_db,
        has_hardlink_db=has_hardlink_db,
        has_head_image_db=has_head_image_db,
        has_sns_db=has_sns_db,
        message_shard_count=message_shard_count,
        total_db_bytes=total_db_bytes,
        has_image_attach_dir=has_image_attach_dir,
        has_video_dir=has_video_dir,
        has_file_storage_dir=has_file_storage_dir,
        has_emoticon_dir=has_emoticon_dir,
        message_table_count=message_table_count,
        estimated_message_rows=estimated_message_rows,
        earliest_timestamp=earliest_timestamp,
        latest_timestamp=latest_timestamp,
        findings=tuple(findings),
    )
