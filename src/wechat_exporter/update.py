"""Optional update transport/policy. No chat data or credentials enter this module."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import PROJECT_URL, __version__
from .config import LocalConfig, app_data_dir
from .delta_update import apply_delta, file_sha256
from .errors import UserFacingError


CHECK_INTERVAL = 24 * 60 * 60
MAX_METADATA = 2 * 1024 * 1024
MAX_DOWNLOAD = 2 * 1024**3
_VERSION = re.compile(r"v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)\Z")
_SHA256 = re.compile(r"[a-fA-F0-9]{64}\Z")
_TARGET_SHA256 = re.compile(
    r"<!--\s*wechat-exporter-target-sha256:([a-fA-F0-9]{64})\s*-->",
    flags=re.ASCII,
)
_HOSTS = {"api.github.com", "github.com", "release-assets.githubusercontent.com",
          "objects.githubusercontent.com"}
_RELEASES_API_URL = (
    "https://api.github.com/repos/julibeian/wechat-local-exporter/releases?per_page=30"
)
_REPO_API_URL = (
    "https://api.github.com/repos/julibeian/wechat-local-exporter"
)
_TRUSTED_PROJECT_URLS = (
    PROJECT_URL,
    "https://github.com/julibeian/wechat-txt-pdf-exporter",
)


def version_tuple(value: str) -> tuple[int, int, int]:
    match = _VERSION.fullmatch(value)
    if match is None:
        raise ValueError("版本号格式无效")
    return tuple(int(v) for v in match.groups())


def normalize_version(value: str) -> str:
    return ".".join(map(str, version_tuple(value)))


def _https_url(url: str) -> str:
    parsed = urlparse(url)
    if (parsed.scheme != "https" or parsed.hostname not in _HOSTS or parsed.username
            or parsed.password or parsed.port not in (None, 443)):
        raise UserFacingError("更新源地址未通过安全检查。")
    return url


class _SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _https_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url: str, *, timeout: float = 8):
    request = Request(_https_url(url), headers={
        "User-Agent": f"WeChatChatExporter/{__version__}",
        "Accept": "application/vnd.github+json" if "api.github.com/" in url else "application/octet-stream",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    return build_opener(_SafeRedirect()).open(request, timeout=timeout)


def _read_bounded(url: str, opener, limit: int = MAX_METADATA) -> bytes:
    with opener(url, timeout=8) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("更新信息过大")
    return data


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int
    sha256: str = ""


@dataclass(frozen=True)
class Release:
    version: str
    published_at: str
    notes: str
    assets: tuple[Asset, ...] = ()
    target_sha256: str = ""

    def asset(self, kind: str) -> Asset | None:
        if kind not in {"installer", "portable", "checksum", "update"}:
            raise ValueError("未知更新类型")
        if kind == "checksum":
            names = [f"SHA256SUMS-v{self.version}.txt"]
        elif kind == "update":
            names = [f"WeChat-Local-Exporter-Update-v{self.version}.exe"]
        else:
            suffix = f"{'Installer-' if kind == 'installer' else ''}v{self.version}.exe"
            names = [f"WeChat-Local-Exporter-{suffix}", f"WeChat-TXT-PDF-Exporter-{suffix}"]
        # Prefer the current public name, with a fallback for historical releases.
        # Duplicate entries for the preferred name must fail closed.
        for name in names:
            matches = [a for a in self.assets if a.name == name]
            if matches:
                return matches[0] if len(matches) == 1 else None
        return None

    def delta_asset(self, source_version: str, source_sha256: str) -> Asset | None:
        name = f"WeChat-Local-Exporter-Delta-v{source_version}-to-v{self.version}-{source_sha256[:12]}.zip"
        matches = [asset for asset in self.assets if asset.name == name]
        return matches[0] if len(matches) == 1 else None


class UpdateSource(Protocol):
    def releases(self) -> tuple[Release, ...]: ...
    def download(self, release: Release, kind: str, *, progress=None,
                 cancelled: threading.Event | None = None) -> "DownloadedUpdate": ...


@dataclass(frozen=True, slots=True)
class RepoMetadata:
    stars: int
    html_url: str = PROJECT_URL
    issues_url: str = f"{PROJECT_URL}/issues"
    releases_url: str = f"{PROJECT_URL}/releases"


def _classify_update_error(error: BaseException) -> str:
    if isinstance(error, HTTPError):
        return "rate_limit" if error.code in (403, 429) else "http"
    if isinstance(error, (TimeoutError, URLError, OSError)):
        return "network"
    if isinstance(error, (ValueError, UserFacingError)):
        return "validation"
    return "unknown"


@dataclass(frozen=True)
class DownloadedUpdate:
    path: Path
    sha256: str
    target_sha256: str
    version: str
    kind: str


class GitHubSource:
    def __init__(self, *, opener=open_url, download_root: Path | None = None,
                 current_executable: Path | None = None, current_version: str = __version__):
        self.opener = opener
        self.download_root = download_root if download_root is not None else app_data_dir() / "updates"
        self.current_executable = current_executable
        self.current_version = current_version

    def releases(self) -> tuple[Release, ...]:
        raw = json.loads(_read_bounded(_RELEASES_API_URL, self.opener))
        if not isinstance(raw, list):
            raise ValueError("更新服务未返回版本列表")
        result = []
        for entry in raw:
            if not isinstance(entry, dict):
                raise ValueError("版本信息格式无效")
            if entry.get("draft") or entry.get("prerelease"):
                continue
            tag = entry.get("tag_name", "")
            if not isinstance(tag, str) or not _VERSION.fullmatch(tag):
                continue
            version = normalize_version(tag)
            notes, published = entry.get("body") or "", entry.get("published_at") or ""
            if not isinstance(notes, str) or not isinstance(published, str):
                raise ValueError("版本说明格式无效")
            target_hashes = _TARGET_SHA256.findall(notes)
            if len(target_hashes) > 1 or (
                "wechat-exporter-target-sha256" in notes and len(target_hashes) != 1
            ):
                raise ValueError("更新后的程序摘要格式无效")
            target_sha256 = target_hashes[0].lower() if target_hashes else ""
            assets = []
            for a in entry.get("assets", []):
                if not isinstance(a, dict):
                    raise ValueError("更新文件信息无效")
                name = a.get("name")
                download_url = a.get("browser_download_url")
                size = a.get("size")
                digest = a.get("digest")
                state = a.get("state")
                if (not isinstance(name, str) or not isinstance(download_url, str)
                        or type(size) is not int):
                    raise ValueError("更新文件信息无效")
                if state != "uploaded":
                    continue
                if digest is None:
                    sha256 = ""
                elif (
                    isinstance(digest, str)
                    and digest.startswith("sha256:")
                    and _SHA256.fullmatch(digest[7:])
                ):
                    sha256 = digest[7:].lower()
                else:
                    raise ValueError("更新文件摘要格式无效")
                # Only release files in this repository; remote names never become arbitrary paths.
                trusted_download_urls = {
                    f"{project_url}/releases/download/{tag}/{name}"
                    for project_url in _TRUSTED_PROJECT_URLS
                }
                if (download_url not in trusted_download_urls
                        or Path(name).name != name or "/" in name or "\\" in name
                        or not 0 < size <= MAX_DOWNLOAD):
                    continue
                _https_url(download_url)
                assets.append(Asset(name, download_url, size, sha256))
            result.append(
                Release(
                    version,
                    published[:10],
                    notes[:100_000],
                    tuple(assets),
                    target_sha256,
                )
            )
        if not result:
            raise ValueError("未取得正式版本信息")
        return tuple(sorted(result, key=lambda r: version_tuple(r.version), reverse=True))

    def repo_metadata(self) -> RepoMetadata:
        raw = json.loads(_read_bounded(_REPO_API_URL, self.opener, 256 * 1024))
        if not isinstance(raw, dict):
            raise ValueError("仓库信息格式无效")
        stars = raw.get("stargazers_count")
        if type(stars) is not int or stars < 0:
            raise ValueError("仓库星标计数无效")
        html_url = raw.get("html_url")
        if isinstance(html_url, str) and html_url.rstrip("/") in _TRUSTED_PROJECT_URLS:
            resolved_url = html_url.rstrip("/")
        else:
            resolved_url = PROJECT_URL
        return RepoMetadata(
            stars=stars,
            html_url=resolved_url,
            issues_url=f"{resolved_url}/issues",
            releases_url=f"{resolved_url}/releases",
        )

    def download(self, release: Release, kind: str, *, progress=None,
                 cancelled: threading.Event | None = None) -> DownloadedUpdate:
        if kind in {"installer", "portable"}:
            current = self.current_executable
            if current is None and getattr(sys, "frozen", False):
                current = Path(sys.executable)
            if current is not None and current.is_file() and release.target_sha256:
                delta = release.delta_asset(self.current_version, file_sha256(current))
                if delta is not None and delta.sha256:
                    downloaded = None
                    try:
                        downloaded = self._download_payload(delta, "delta", release.target_sha256,
                                                            version=release.version, progress=progress, cancelled=cancelled)
                        target = downloaded.path.parent / "updated.exe"
                        apply_delta(current, downloaded.path, target, target_sha256=release.target_sha256,
                                    source_version=self.current_version, target_version=release.version,
                                    cancelled=cancelled)
                        return DownloadedUpdate(target, release.target_sha256, release.target_sha256,
                                                release.version, "executable")
                    except Exception:
                        if downloaded is not None:
                            self._discard_download(downloaded.path.parent)
                        if cancelled is not None and cancelled.is_set():
                            raise UserFacingError("已取消下载，当前版本不受影响。") from None
                full = release.asset("update")
                if full is not None and full.sha256 == release.target_sha256:
                    return self._download_payload(full, "executable", release.target_sha256,
                                                  version=release.version, progress=progress, cancelled=cancelled)
        asset = release.asset(kind)
        if asset is None:
            raise UserFacingError("该版本缺少可用的更新文件。")
        try:
            expected = asset.sha256
            target_asset = release.asset("portable")
            target_expected = (
                release.target_sha256
                if kind == "installer"
                else expected if kind == "portable" else ""
            )
            if kind == "installer" and not target_expected and target_asset is not None:
                target_expected = target_asset.sha256
            if not expected:
                checksum = release.asset("checksum")
                if checksum is None:
                    raise UserFacingError("该版本缺少 SHA256 校验信息，暂不能安全更新。")
                manifest = _read_bounded(
                    checksum.url, self.opener, 64 * 1024
                ).decode("utf-8-sig")
                expected = checksum_for(manifest, asset.name)
                if kind == "portable":
                    target_expected = expected
                elif target_asset is not None and not target_expected:
                    target_expected = checksum_for(manifest, target_asset.name)
            if kind == "installer" and not target_expected:
                raise UserFacingError(
                    "该版本缺少安装后程序的 SHA256 校验信息，暂不能安全更新。"
                )
            if kind == "update":
                if not release.target_sha256 or expected != release.target_sha256:
                    raise UserFacingError("完整更新文件的校验信息不匹配。")
                target_expected = release.target_sha256
                kind = "executable"
            return self._download_payload(asset, kind, target_expected, progress=progress,
                                          version=release.version, cancelled=cancelled, expected=expected)
        except Exception as error:
            if isinstance(error, UserFacingError):
                raise
            raise UserFacingError("更新下载未完成，请检查网络或可用磁盘空间后重试。当前版本不受影响。") from None

    def _download_payload(self, asset: Asset, kind: str, target_expected: str, *, version: str, progress=None,
                          cancelled=None, expected: str | None = None) -> DownloadedUpdate:
        directory = None
        expected = asset.sha256 if expected is None else expected
        if not _SHA256.fullmatch(expected):
            raise UserFacingError("该版本缺少有效 SHA256 校验信息，暂不能安全更新。")
        try:
            self.download_root.mkdir(parents=True, exist_ok=True)
            directory = Path(tempfile.mkdtemp(prefix="update-", dir=self.download_root))
            partial = directory / (asset.name + ".part")
            destination = directory / asset.name
            digest = hashlib.sha256()
            received = 0
            deadline = time.monotonic() + 15 * 60
            with self.opener(asset.url, timeout=20) as response, partial.open("xb") as stream:
                while True:
                    if cancelled is not None and cancelled.is_set():
                        raise UserFacingError("已取消下载，当前版本不受影响。")
                    if time.monotonic() > deadline:
                        raise TimeoutError()
                    block = response.read(1024 * 1024)
                    if not block:
                        break
                    received += len(block)
                    if received > min(asset.size, MAX_DOWNLOAD):
                        raise ValueError("更新文件大小异常")
                    stream.write(block)
                    digest.update(block)
                    if progress:
                        progress(received, asset.size)
            if received != asset.size or not hmac.compare_digest(digest.hexdigest(), expected):
                raise UserFacingError("SHA256 校验失败，已丢弃下载文件。当前版本不受影响。")
            partial.replace(destination)
            return DownloadedUpdate(
                destination,
                expected,
                target_expected,
                version,
                kind,
            )
        except Exception as error:
            if directory is not None:
                self._discard_download(directory)
            if isinstance(error, UserFacingError):
                raise
            raise UserFacingError("更新下载未完成，请检查网络或可用磁盘空间后重试。当前版本不受影响。") from None

    def _discard_download(self, directory: Path) -> None:
        if directory.resolve().parent == self.download_root.resolve() and directory.name.startswith("update-"):
            shutil.rmtree(directory, ignore_errors=True)


def checksum_for(manifest: str, filename: str) -> str:
    matches = []
    for line in manifest.splitlines():
        parts = line.strip().split(maxsplit=1)
        if len(parts) == 2 and parts[1].lstrip("*") == filename:
            if not _SHA256.fullmatch(parts[0]):
                raise UserFacingError("更新 SHA256 清单格式无效。")
            matches.append(parts[0].lower())
    if len(matches) != 1:
        raise UserFacingError("更新 SHA256 清单缺失或重复，已停止更新。")
    return matches[0]


@dataclass(frozen=True)
class CheckResult:
    status: str  # latest / available / unavailable
    latest_version: str = ""
    releases: tuple[Release, ...] = ()
    error_kind: str = ""

    @property
    def text(self) -> str:
        if self.status == "available":
            return f"可更新至 v{self.latest_version}"
        if self.status == "latest":
            return "✓ 已是最新版本"
        return "暂时无法检查更新"

    @property
    def routing_hint(self) -> str:
        if self.status == "unavailable" and self.error_kind in {"network", "rate_limit"}:
            return (
                f"当前网络暂时无法直连 GitHub；无论安装包来自下载还是拷贝，"
                f"都可在可访问网络后自动检查更新，或访问官方仓库：{PROJECT_URL}"
            )
        return ""


class UpdateManager:
    def __init__(self, config: LocalConfig, sources: tuple[UpdateSource, ...] | None = None,
                 *, current_version: str = __version__, now=time.time):
        self.config, self.current_version, self.now = config, current_version, now
        self.sources = sources if sources is not None else (GitHubSource(),)
        self.result = self.cached_result()
        self.source: UpdateSource | None = None
        self._lock = threading.Lock()

    def cached_result(self) -> CheckResult:
        latest = self.config.get("latest_version", "")
        status = self.config.get("update_status", "unavailable")
        error_kind = self.config.get("last_update_error_kind", "") if status == "unavailable" else ""
        try:
            status = ("available" if version_tuple(latest) > version_tuple(self.current_version) else "latest") if status != "unavailable" else status
        except ValueError:
            return CheckResult("unavailable", error_kind=error_kind)
        return CheckResult(status, latest, error_kind=error_kind)

    def cached_repo_metadata(self) -> RepoMetadata | None:
        stars = self.config.get("repo_stars")
        if type(stars) is int and stars >= 0:
            return RepoMetadata(stars=stars)
        return None

    def refresh_repo_metadata(self, *, automatic: bool = True) -> RepoMetadata | None:
        with self._lock:
            now = self.now()
            last = self.config.get("last_repo_meta_check", 0)
            if automatic and last and now - last < CHECK_INTERVAL:
                return self.cached_repo_metadata()
            self.config.set(last_repo_meta_check=float(now))
            for source in self.sources:
                fetcher = getattr(source, "repo_metadata", None)
                if not callable(fetcher):
                    continue
                try:
                    meta = fetcher()
                    self.config.set(repo_stars=meta.stars)
                    return meta
                except Exception:
                    continue
            return self.cached_repo_metadata()

    def check(self, *, automatic: bool = True) -> CheckResult:
        with self._lock:
            now = self.now()
            last = self.config.get("last_update_check", 0)
            if automatic and last and now - last < CHECK_INTERVAL:
                return self.result
            # Record attempts, including timeouts; do not retry every startup offline.
            if automatic:
                if not self.config.reserve_auto_check(now, CHECK_INTERVAL):
                    self.result = self.cached_result()
                    return self.result
            else:
                self.config.set(last_update_check=float(now))
            last_error_kind = ""
            for source in self.sources:
                try:
                    releases = source.releases()
                    latest = max(releases, key=lambda r: version_tuple(r.version)).version
                    status = "available" if version_tuple(latest) > version_tuple(self.current_version) else "latest"
                    self.source = source
                    self.result = CheckResult(status, latest, releases, error_kind="")
                    self.config.set(
                        latest_version=latest,
                        update_status=status,
                        last_update_error_kind="",
                    )
                    return self.result
                except Exception as error:
                    last_error_kind = _classify_update_error(error)
                    continue
            self.config.set(update_status="unavailable", last_update_error_kind=last_error_kind)
            self.result = CheckResult("unavailable", releases=self.result.releases, error_kind=last_error_kind)
            return self.result

    def should_show_banner(self) -> bool:
        return (self.result.status == "available" and
                self.config.get("dismissed_version", "") != self.result.latest_version)

    def dismiss(self) -> None:
        if self.result.status == "available":
            self.config.set(dismissed_version=self.result.latest_version)
