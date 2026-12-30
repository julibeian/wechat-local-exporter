"""Decoupled community state, copied-package routing, offline FAQ, and zero-PII GitHub links."""
from __future__ import annotations

import platform
import re
from dataclasses import dataclass
from urllib.parse import urlencode

from . import PROJECT_URL, __version__
from .config import LocalConfig


_MAX_URL_LENGTH = 2000

_WIN_USER_PATH_RE = re.compile(r"(?i)[a-z]:[\\/]+Users[\\/]+[^\\/\s\"'<>|]+(?:[\\/][^\s\"'<>|]*)?")
_DRIVE_USER_PATH_RE = re.compile(r"(?i)[a-z]:[\\/]+[^\s\"'<>|]*")
_POSIX_HOME_RE = re.compile(r"/(?:home|Users)/[A-Za-z0-9_.-]+(?:/[^\s\"'<>|]*)?")
_UNC_PATH_RE = re.compile(r"\\\\[A-Za-z0-9_.-]+\\[^\s\"'<>|]+")
_WXID_RE = re.compile(r"(?i)\bwxid_[A-Za-z0-9_-]{6,}")
_CHATROOM_RE = re.compile(r"(?i)\b[A-Za-z0-9_.-]+@chatroom\b")
_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|sk-[A-Za-z0-9_-]{16,})\b")
_LONG_HEX_RE = re.compile(r"(?i)\b[0-9a-f]{32,}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_CONTROL_WS_RE = re.compile(r"[\x00-\x1f\x7f]+")


@dataclass(frozen=True, slots=True)
class StarBadgeState:
    starred_locally: bool
    star_count: int | None
    label: str
    repo_url: str
    share_url: str
    share_text: str


class CommunityState:
    """Local state machine for Star badge display and single-shot post-export prompt."""

    def __init__(self, config: LocalConfig, *, repo_url: str = PROJECT_URL):
        self.config = config
        self.repo_url = repo_url.rstrip("/")

    def star_badge(self) -> StarBadgeState:
        starred = bool(self.config.get("star_clicked", 0))
        stars_raw = self.config.get("repo_stars")
        star_count = stars_raw if type(stars_raw) is int and stars_raw >= 0 else None
        glyph = "★" if starred else "☆"
        label = f"{glyph} Star · {star_count}" if star_count is not None else f"{glyph} Star"
        share_text = (
            f"推荐一个纯本地离线的微信聊天记录导出工具（支持 HTML 图文阅读、AI 资料包和朋友圈归档）："
            f"{self.repo_url}"
        )
        return StarBadgeState(
            starred_locally=starred,
            star_count=star_count,
            label=label,
            repo_url=self.repo_url,
            share_url=self.repo_url,
            share_text=share_text,
        )

    def should_prompt_star(self) -> bool:
        completed = self.config.get("completed_export_count", 0)
        starred = bool(self.config.get("star_clicked", 0))
        dismissed = bool(self.config.get("star_prompt_dismissed", 0))
        return type(completed) is int and completed >= 1 and not starred and not dismissed

    def record_export_completed(self, file_count: int = 1) -> bool:
        if file_count <= 0:
            return False
        current = self.config.get("completed_export_count", 0)
        next_count = (current if type(current) is int and current >= 0 else 0) + 1
        self.config.set(completed_export_count=next_count)
        return self.should_prompt_star()

    def mark_star_clicked(self) -> str:
        self.config.set(star_clicked=1)
        return self.repo_url

    def dismiss_star_prompt(self) -> None:
        self.config.set(star_prompt_dismissed=1)


@dataclass(frozen=True, slots=True)
class DistributionRouting:
    install_kind: str
    canonical_repo_url: str
    releases_url: str
    in_app_update_supported: bool
    network_blocked: bool
    user_guidance: str


def resolve_distribution_routing(
    config: LocalConfig,
    *,
    check_result=None,
    install_kind: str | None = None,
) -> DistributionRouting:
    """Confirm canonical GitHub update routing even for offline-copied portable packages."""
    if install_kind is None:
        from .updater import installation_kind

        resolved_kind = installation_kind()
    else:
        resolved_kind = install_kind
    error_kind = ""
    if check_result is not None:
        error_kind = str(getattr(check_result, "error_kind", "") or "")
    else:
        status = str(config.get("update_status", "unavailable") or "")
        if status == "unavailable":
            error_kind = str(config.get("last_update_error_kind", "") or "")
    network_blocked = error_kind in {"network", "rate_limit"}
    supported = resolved_kind in {"installer", "portable"}
    releases_url = f"{PROJECT_URL}/releases"
    if resolved_kind == "source":
        guidance = f"当前为源码运行模式，不会自动替换 Python；请前往官方仓库查看更新：{releases_url}"
    elif network_blocked:
        guidance = (
            "当前网络无法直连 GitHub；无论本程序是从 GitHub 下载还是他人拷贝，"
            f"在可访问网络后都会自动检查并原地更新，也可直接访问：{releases_url}"
        )
    elif resolved_kind == "portable":
        guidance = (
            "已识别为绿色便携版（含网盘/U 盘/群传拷贝包），更新路由固定指向官方仓库，"
            f"检测到新版本时可原地无缝升级：{releases_url}"
        )
    else:
        guidance = (
            "已识别为安装版，更新路由固定指向官方仓库并执行 SHA-256 校验，"
            f"也可手动下载：{releases_url}"
        )
    return DistributionRouting(
        install_kind=resolved_kind,
        canonical_repo_url=PROJECT_URL,
        releases_url=releases_url,
        in_app_update_supported=supported,
        network_blocked=network_blocked,
        user_guidance=guidance,
    )


@dataclass(frozen=True, slots=True)
class FaqEntry:
    faq_id: str
    title: str
    answer: str
    keywords: tuple[str, ...] = ()


BUILTIN_FAQS: tuple[FaqEntry, ...] = (
    FaqEntry(
        faq_id="partial_deleted_data",
        title="本地清理过缓存或删除过部分聊天数据，还能正常导出吗？",
        answer=(
            "可以。只要核心 session.db 与 contact.db 还在，现有文字记录都会正常导出；"
            "已清理或未下载的图片、视频、文件不会导致导出中断，而会在结果索引与 HTML 中如实标注占位。"
        ),
        keywords=("删除", "清理", "缓存", "缺失", "占位", "图片", "视频", "文件"),
    ),
    FaqEntry(
        faq_id="key_capture_and_av",
        title="为什么连接时需要读取本机密钥？杀毒软件拦截怎么办？",
        answer=(
            "新版微信在本地对 SQLite 数据库与媒体做了加密。本工具仅在您本机内存里临时取得解密密钥，"
            "绝不上传任何密钥或聊天内容。若安全软件误报，请核对官方 Release 的 SHA-256 后再放行。"
        ),
        keywords=("密钥", "杀软", "杀毒", "拦截", "安全", "隐私", "SHA-256"),
    ),
    FaqEntry(
        faq_id="voice_transcription",
        title="导出的语音消息怎么保留文字内容？",
        answer=(
            "本工具不上传音频也不运行本地语音识别。请先在微信内右键或长按语音选择“转文字”，"
            "等待文字完整显示后再连接导出，工具会自动保留微信生成的转写文本。"
        ),
        keywords=("语音", "转文字", "音频", "转写"),
    ),
    FaqEntry(
        faq_id="copied_package_update",
        title="压缩包是别人拷贝给我的，还能收到更新提醒吗？",
        answer=(
            "可以。官方仓库地址与校验逻辑内置在程序中，绿色便携版也会自动连回 GitHub 检查更新并原地升级。"
            "若当前网络无法直连 GitHub，可在网络恢复后重试或直接复制官方仓库地址在浏览器打开。"
        ),
        keywords=("拷贝", "网盘", "U盘", "便携版", "更新", "GitHub", "超时", "网络"),
    ),
    FaqEntry(
        faq_id="agent_fastpath",
        title="如何让 AI / Agent 直接高速调用本工具？",
        answer=(
            "运行 agent-setup 可生成本地通道描述与 MCP 配置，支持通过零落盘的 "
            "status / chats / pull / find / digest / extract / get 与 stdio MCP 直接检索，无需操作界面。"
        ),
        keywords=("agent", "AI", "MCP", "CLI", "wce", "自动化", "检索"),
    ),
)


def search_faqs(query: str = "") -> tuple[FaqEntry, ...]:
    """Filter built-in offline FAQs by keyword (case-insensitive substring match)."""
    needle = query.strip().casefold()
    if not needle:
        return BUILTIN_FAQS
    tokens = needle.split()
    matches = []
    for entry in BUILTIN_FAQS:
        haystack = " ".join((entry.title, entry.answer, " ".join(entry.keywords))).casefold()
        if all(token in haystack for token in tokens):
            matches.append(entry)
    return tuple(matches)


def sanitize_diagnostic_text(text: str, *, max_length: int = 240) -> str:
    """Redact local paths, account IDs, tokens, hex secrets, emails, and IPs."""
    cleaned = _CONTROL_WS_RE.sub(" ", str(text or "")).strip()
    if not cleaned:
        return ""
    cleaned = _TOKEN_RE.sub("<TOKEN>", cleaned)
    cleaned = _WIN_USER_PATH_RE.sub("<USER_PATH>", cleaned)
    cleaned = _UNC_PATH_RE.sub("<UNC_PATH>", cleaned)
    cleaned = _POSIX_HOME_RE.sub("<USER_PATH>", cleaned)
    cleaned = _DRIVE_USER_PATH_RE.sub("<LOCAL_PATH>", cleaned)
    cleaned = _WXID_RE.sub("<WXID>", cleaned)
    cleaned = _CHATROOM_RE.sub("<CHATROOM>", cleaned)
    cleaned = _EMAIL_RE.sub("<EMAIL>", cleaned)
    cleaned = _IPV4_RE.sub("<IP>", cleaned)
    cleaned = _LONG_HEX_RE.sub("<HEX_REDACTED>", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    if max_length > 0 and len(cleaned) > max_length:
        return cleaned[: max(0, max_length - 1)].rstrip() + "…"
    return cleaned


@dataclass(frozen=True, slots=True)
class DiagnosticSnapshot:
    app_version: str
    install_kind: str
    os_summary: str
    arch: str
    wechat_version: str
    update_status: str
    data_completeness: str
    error_summary: str = ""

    def to_markdown(self) -> str:
        lines = [
            "### 环境信息（已自动脱敏）",
            "",
            "| 项目 | 值 |",
            "| --- | --- |",
            f"| 软件版本 | v{self.app_version} |",
            f"| 运行形态 | {self.install_kind} |",
            f"| 操作系统 | {self.os_summary} ({self.arch}) |",
            f"| 微信版本 | {self.wechat_version or '未知'} |",
            f"| 更新状态 | {self.update_status or 'unknown'} |",
            f"| 本地数据完整度 | {self.data_completeness or 'unknown'} |",
        ]
        if self.error_summary:
            lines.extend(["", "### 脱敏错误摘要", "", f"`{self.error_summary}`"])
        return "\n".join(lines)


def collect_diagnostic_snapshot(
    *,
    install_kind: str = "",
    wechat_version: str = "",
    update_status: str = "",
    data_completeness: str = "",
    error_summary: str = "",
) -> DiagnosticSnapshot:
    if not install_kind:
        from .updater import installation_kind

        install_kind = installation_kind()
    os_summary = sanitize_diagnostic_text(f"{platform.system()} {platform.release()}", max_length=64)
    arch = sanitize_diagnostic_text(platform.machine() or "unknown", max_length=32)
    return DiagnosticSnapshot(
        app_version=__version__,
        install_kind=sanitize_diagnostic_text(install_kind, max_length=32),
        os_summary=os_summary,
        arch=arch,
        wechat_version=sanitize_diagnostic_text(wechat_version, max_length=64),
        update_status=sanitize_diagnostic_text(update_status, max_length=32),
        data_completeness=sanitize_diagnostic_text(data_completeness, max_length=48),
        error_summary=sanitize_diagnostic_text(error_summary, max_length=240),
    )


def _bound_url(url: str) -> str:
    if len(url) <= _MAX_URL_LENGTH:
        return url
    return url[:_MAX_URL_LENGTH]


def build_repo_url() -> str:
    return PROJECT_URL


def build_resolved_issues_url(keyword: str = "") -> str:
    safe_keyword = sanitize_diagnostic_text(keyword, max_length=80)
    query = f"is:issue {safe_keyword}".strip()
    return _bound_url(f"{PROJECT_URL}/issues?{urlencode({'q': query})}")


def build_feedback_board_url() -> str:
    return f"{PROJECT_URL}/issues?{urlencode({'q': 'is:issue sort:updated-desc'})}"


def build_bug_report_url(
    snapshot: DiagnosticSnapshot,
    *,
    title: str = "",
    details: str = "",
) -> str:
    safe_title = sanitize_diagnostic_text(title, max_length=80)
    safe_details = sanitize_diagnostic_text(details, max_length=400)
    body_parts = [snapshot.to_markdown()]
    if safe_details:
        body_parts.extend(["", "### 问题描述", "", safe_details])
    body = "\n".join(body_parts)
    params = {"body": body}
    if safe_title:
        params["title"] = safe_title
    url = f"{PROJECT_URL}/issues/new?{urlencode(params)}"
    if len(url) <= _MAX_URL_LENGTH:
        return url
    # Trim user details first so the environment block remains intact.
    fallback_body = snapshot.to_markdown()
    params = {"body": fallback_body}
    if safe_title:
        params["title"] = safe_title
    url = f"{PROJECT_URL}/issues/new?{urlencode(params)}"
    if len(url) <= _MAX_URL_LENGTH:
        return url
    return f"{PROJECT_URL}/issues/new"
