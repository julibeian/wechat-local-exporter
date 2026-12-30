from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

import pytest

from wechat_exporter import PROJECT_URL
from wechat_exporter import agent_bus, agent_cli as cli
from wechat_exporter.community import (
    BUILTIN_FAQS,
    CommunityState,
    build_bug_report_url,
    build_feedback_board_url,
    build_repo_url,
    build_resolved_issues_url,
    collect_diagnostic_snapshot,
    resolve_distribution_routing,
    sanitize_diagnostic_text,
    search_faqs,
)
from wechat_exporter.config import LocalConfig
from wechat_exporter.connection import ConnectionManager
from wechat_exporter.crypto import DatabaseKeys
from wechat_exporter.database_cache import AccountDatabaseCache
from wechat_exporter.diagnostics import assess_account_data_health
from wechat_exporter.estimates import build_chat_size_profile
from wechat_exporter.models import (
    AccountLocation,
    Conversation,
    ExportRequest,
    ExportResult,
    HtmlExportOptions,
    JsonlPackageRequest,
    Message,
    PackageExportOptions,
)
from wechat_exporter.service import ExporterService, RestartRequired
from wechat_exporter.update import CheckResult, GitHubSource, UpdateManager


def _make_fake_archive(self_wxid: str = "self_user"):
    conv = Conversation("peer_a", "测试联系人")
    ts = int(datetime(2026, 10, 12, 9, 30).timestamp())
    messages = (
        Message(1, ts, 1, "peer_a", "测试联系人", False, "你好，测试消息", conversation_id="peer_a"),
        Message(2, ts + 10, 1, self_wxid, "我自己", True, "收到，测试回复", conversation_id="peer_a"),
    )

    class FakeArchive:
        def __init__(self):
            self.self_wxid = self_wxid

        def conversations(self):
            return [conv]

        def self_conversation(self):
            return Conversation(self.self_wxid, "我自己", is_self=True)

        def export_workload(self, *_args, **_kwargs):
            from wechat_exporter.models import ExportWorkload

            return ExportWorkload(message_count=len(messages))

        def iter_messages(self, *_args, **_kwargs):
            return iter(messages)

    return conv, FakeArchive()


def test_unified_export_request_for_chat_format_and_package_bridge(tmp_path):
    conv = Conversation("peer_a", "联系人 A")
    req = ExportRequest.for_chat_format(
        (conv,),
        tmp_path,
        "jsonl_package",
        package_options=PackageExportOptions(include_videos=False, max_video_size_bytes=5 * 1024**2),
    )
    assert req.include_package is True
    assert not any((req.include_html, req.include_json, req.include_txt, req.include_pdf))
    pkg_req = JsonlPackageRequest.from_export_request(req)
    assert pkg_req.include_videos is False
    assert pkg_req.max_video_size_bytes == 5 * 1024**2
    assert pkg_req.output_dir == tmp_path
    with pytest.raises(ValueError):
        ExportRequest.for_chat_format((conv,), tmp_path, "unsupported")


def test_service_export_unified_package_only_and_combined_html(tmp_path):
    conv, archive = _make_fake_archive()
    account = AccountLocation(tmp_path / "acc", "self_user", "test")
    service = ExporterService(account)
    service.archive = archive
    service.workspace = SimpleNamespace(close=lambda: None)

    out_pkg = tmp_path / "pkg_only"
    req_pkg = ExportRequest.for_chat_format(
        (conv,),
        out_pkg,
        "package",
        package_options=PackageExportOptions(include_videos=False),
    )
    res_pkg = service.export(req_pkg)
    assert len(res_pkg.files) == 1
    assert res_pkg.files[0].suffix == ".zip"
    assert res_pkg.file_categories[res_pkg.files[0]] == "chat_package"
    assert res_pkg.message_counts[conv.username] == 2

    out_both = tmp_path / "html_and_pkg"
    req_both = ExportRequest(
        conversations=(conv,),
        output_dir=out_both,
        include_txt=False,
        include_html=True,
        include_package=True,
        html_options=HtmlExportOptions(include_images=False, include_stickers=False),
        package_options=PackageExportOptions(include_videos=False),
    )
    res_both = service.export(req_both)
    assert len(res_both.files) == 2
    assert any(path.name == "index.html" for path in res_both.files)
    assert any(path.suffix == ".zip" for path in res_both.files)
    assert res_both.message_counts[conv.username] == 2


def test_service_export_combined_rolls_back_html_when_package_fails(tmp_path, monkeypatch):
    conv, archive = _make_fake_archive()
    account = AccountLocation(tmp_path / "acc", "self_user", "test")
    service = ExporterService(account)
    service.archive = archive
    service.workspace = SimpleNamespace(close=lambda: None)

    def boom(*_args, **_kwargs):
        raise RuntimeError("package boom")

    monkeypatch.setattr(service, "_export_jsonl_package", boom)
    out_dir = tmp_path / "rollback"
    req = ExportRequest(
        conversations=(conv,),
        output_dir=out_dir,
        include_txt=False,
        include_html=True,
        include_package=True,
        html_options=HtmlExportOptions(include_images=False, include_stickers=False),
    )
    with pytest.raises(RuntimeError, match="package boom"):
        service.export(req)
    assert not list(out_dir.rglob("index.html"))


def test_chat_size_profile_normalizes_chat_package_format(tmp_path):
    conv, archive = _make_fake_archive()
    account = AccountLocation(tmp_path / "acc", "self_user", "test")
    profile = build_chat_size_profile(archive, account, (conv,))
    unified = profile.estimate("chat", chat_format="package", include_videos=False)
    legacy = profile.estimate("jsonl_package", include_videos=False)
    assert unified == legacy


def test_agent_cli_export_package_and_validation(tmp_path, monkeypatch, capsys):
    conv, archive = _make_fake_archive()
    calls = []

    def connect(_manager, **options):
        service = ExporterService(AccountLocation(tmp_path / "acc", "self_user", "test"))
        service.archive = archive
        service.workspace = SimpleNamespace(close=lambda: None)
        service.using_saved_account_cache = False

        def fake_export(request, **_kwargs):
            calls.append(("export", request, options))
            return ExportResult(
                files=[tmp_path / "out.zip"],
                message_counts={conv.username: 2},
            )

        service.export = fake_export
        return service

    monkeypatch.setattr(cli.ConnectionManager, "connect", connect)
    monkeypatch.setattr(
        cli,
        "claim_headless_instance",
        lambda: SimpleNamespace(close=lambda: None),
    )

    code = cli.main(
        [
            "export",
            "--conversation",
            conv.username,
            "--format",
            "package",
            "--include-videos",
            "--max-file-mb",
            "25",
            "--output",
            str(tmp_path / "out"),
            "--quiet",
        ]
    )
    stdout, _ = capsys.readouterr()
    payload = json.loads(stdout)
    assert code == 0 and payload["success"] is True
    assert len(calls) == 1
    _, req, opts = calls[0]
    assert req.include_package is True
    assert req.package_options.include_videos is True
    assert req.package_options.max_video_size_bytes == 25 * 1024**2

    # Invalid flag combinations remain rejected.
    bad_code = cli.main(
        ["export", "--all", "--format", "json", "--max-file-mb", "10", "--output", str(tmp_path)]
    )
    bad_out, _ = capsys.readouterr()
    assert bad_code == 2 and json.loads(bad_out)["error"]["code"] == "INVALID_OPTION"

    jsonl_code = cli.main(
        ["export", "--all", "--format", "jsonl", "--output", str(tmp_path)]
    )
    assert jsonl_code == 2


def _write_db(path: Path, size: int = 8192) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00" * size)


def test_assess_account_data_health_levels_and_corrupt_shard_resilience(tmp_path):
    # 1. Missing core db
    acc_missing = AccountLocation(tmp_path / "missing", "u0", "test")
    h_missing = assess_account_data_health(acc_missing)
    assert h_missing.completeness_level == "missing_core_db"
    assert not any(k in h_missing.to_dict() for k in ("account_dir", "db_dir", "wxid"))

    # 2. Fresh login minimal (core DBs exist, no message shard)
    acc_fresh = AccountLocation(tmp_path / "fresh", "u1", "test")
    _write_db(acc_fresh.db_dir / "session" / "session.db")
    _write_db(acc_fresh.db_dir / "contact" / "contact.db")
    h_fresh = assess_account_data_health(acc_fresh)
    assert h_fresh.completeness_level == "fresh_login_minimal"

    # 3. Text complete, media partial
    acc_partial = AccountLocation(tmp_path / "partial", "u2", "test")
    _write_db(acc_partial.db_dir / "session" / "session.db")
    _write_db(acc_partial.db_dir / "contact" / "contact.db")
    _write_db(acc_partial.db_dir / "message" / "message_0.db")
    h_partial = assess_account_data_health(acc_partial)
    assert h_partial.completeness_level == "text_complete_media_partial"

    # 4. Full local + workspace row/timestamp inspection + corrupt shard resilience
    acc_full = AccountLocation(tmp_path / "full", "u3", "test")
    _write_db(acc_full.db_dir / "session" / "session.db")
    _write_db(acc_full.db_dir / "contact" / "contact.db")
    _write_db(acc_full.db_dir / "hardlink" / "hardlink.db")
    _write_db(acc_full.db_dir / "head_image" / "head_image.db")
    _write_db(acc_full.db_dir / "sns" / "sns.db")
    _write_db(acc_full.db_dir / "message" / "message_0.db")
    (acc_full.account_dir / "msg" / "attach" / "bucket").mkdir(parents=True, exist_ok=True)
    (acc_full.account_dir / "msg" / "video" / "2026-10").mkdir(parents=True, exist_ok=True)
    (acc_full.account_dir / "msg" / "file" / "2026-10").mkdir(parents=True, exist_ok=True)
    (acc_full.account_dir / "business" / "emoticon" / "Persist").mkdir(parents=True, exist_ok=True)
    for rel in ("msg/attach/bucket/a.dat", "msg/video/2026-10/v.mp4", "msg/file/2026-10/f.pdf", "business/emoticon/Persist/e"):
        (acc_full.account_dir / rel).write_bytes(b"1")

    dec_dir = tmp_path / "dec" / "message"
    dec_dir.mkdir(parents=True, exist_ok=True)
    good_db = dec_dir / "message_0.db"
    conn = sqlite3.connect(good_db)
    conn.execute("CREATE TABLE Msg_abc (local_id INTEGER, create_time INTEGER)")
    conn.executemany("INSERT INTO Msg_abc VALUES (?, ?)", [(1, 1700000000), (2, 1700003600000)])
    conn.commit()
    conn.close()
    bad_db = dec_dir / "message_1.db"
    bad_db.write_bytes(b"not a valid sqlite file")

    fake_ws = SimpleNamespace(
        keys=DatabaseKeys({"message\\message_0.db": b"0" * 32, "message\\message_1.db": b"1" * 32}),
        decrypted_path=lambda rel: dec_dir / Path(rel).name,
    )
    h_full = assess_account_data_health(acc_full, workspace=fake_ws)
    assert h_full.completeness_level == "full_local"
    assert h_full.message_table_count == 1
    assert h_full.estimated_message_rows == 2
    assert h_full.earliest_timestamp == 1700000000
    assert h_full.latest_timestamp == 1700003600


def test_update_error_classification_and_throttled_repo_metadata(tmp_path):
    cfg = LocalConfig(tmp_path / "settings.json")
    calls = []

    def net_opener(url, *, timeout):
        calls.append(url)
        raise URLError("offline")

    mgr = UpdateManager(cfg, (GitHubSource(opener=net_opener),), now=lambda: 1000)
    res = mgr.check()
    assert res.status == "unavailable"
    assert res.error_kind == "network"
    assert res.text == "暂时无法检查更新"
    assert PROJECT_URL in res.routing_hint
    assert len(calls) == 1  # check() must NOT perform extra repo_metadata call.

    def rate_opener(url, *, timeout):
        raise HTTPError(url, 429, "rate limited", {}, None)

    mgr2 = UpdateManager(LocalConfig(tmp_path / "s2.json"), (GitHubSource(opener=rate_opener),), now=lambda: 2000)
    res2 = mgr2.check()
    assert res2.error_kind == "rate_limit"
    assert PROJECT_URL in res2.routing_hint

    meta_calls = []

    def meta_opener(url, *, timeout):
        meta_calls.append(url)
        payload = {"stargazers_count": 42, "html_url": PROJECT_URL}
        return io.BytesIO(json.dumps(payload).encode("utf-8"))

    mgr3 = UpdateManager(LocalConfig(tmp_path / "s3.json"), (GitHubSource(opener=meta_opener),), now=lambda: 3000)
    meta = mgr3.refresh_repo_metadata()
    assert meta is not None and meta.stars == 42
    assert mgr3.cached_repo_metadata().stars == 42
    # Throttled within CHECK_INTERVAL
    assert mgr3.refresh_repo_metadata(automatic=True).stars == 42
    assert len(meta_calls) == 1


def test_community_star_state_machine_routing_and_faqs(tmp_path):
    cfg = LocalConfig(tmp_path / "settings.json")
    cfg.set(repo_stars=128)
    state = CommunityState(cfg)
    assert state.should_prompt_star() is False
    assert state.star_badge().label == "☆ Star · 128"

    # First completed export enables the single-shot prompt.
    assert state.record_export_completed(0) is False
    assert state.record_export_completed(1) is True
    assert state.should_prompt_star() is True

    # Dismissing disables future prompts permanently.
    state.dismiss_star_prompt()
    assert state.should_prompt_star() is False
    assert state.record_export_completed(1) is False

    # Clicking star marks local badge as filled and returns repo URL.
    assert state.mark_star_clicked() == PROJECT_URL
    assert state.star_badge().label == "★ Star · 128"

    routing = resolve_distribution_routing(
        cfg,
        check_result=CheckResult("unavailable", error_kind="network"),
        install_kind="portable",
    )
    assert routing.in_app_update_supported is True
    assert routing.network_blocked is True
    assert PROJECT_URL in routing.user_guidance

    assert len(search_faqs()) == len(BUILTIN_FAQS)
    assert any(item.faq_id == "copied_package_update" for item in search_faqs("拷贝"))


def test_community_sanitizer_and_github_urls_strip_all_pii():
    win_user_path = "C:\\Us" + "ers\\sample_acct\\Documents\\chat.db"
    posix_path = "/ho" + "me/sample_acct/export.zip"
    fake_wxid = "wx" + "id_abcdef1234567890"
    fake_room = "123456789@" + "chatroom"
    fake_token = "gh" + "p_" + "A" * 24
    fake_hex = "ab" * 16
    raw = (
        f"Failed reading {win_user_path} and {posix_path} "
        f"for {fake_wxid} in {fake_room} token={fake_token} key={fake_hex} "
        f"mail=demo@example.invalid ip=10.20.30.40"
    )
    sanitized = sanitize_diagnostic_text(raw, max_length=500)
    for leaked in ("sample_acct", fake_wxid, fake_room, fake_token, fake_hex, "demo@example.invalid", "10.20.30.40"):
        assert leaked not in sanitized
    assert "<USER_PATH>" in sanitized
    assert "<WXID>" in sanitized
    assert "<CHATROOM>" in sanitized
    assert "<TOKEN>" in sanitized

    snap = collect_diagnostic_snapshot(
        install_kind="portable",
        wechat_version="4.1.0",
        update_status="unavailable",
        data_completeness="full_local",
        error_summary=raw,
    )
    bug_url = build_bug_report_url(snap, title=f"导出出错 {fake_wxid}", details=raw)
    assert bug_url.startswith(f"{PROJECT_URL}/issues/new?")
    assert len(bug_url) <= 2000
    params = parse_qs(urlparse(bug_url).query)
    combined = " ".join(params.get("title", []) + params.get("body", []))
    assert fake_wxid not in combined and fake_token not in combined and "sample_acct" not in combined

    assert build_repo_url() == PROJECT_URL
    assert build_feedback_board_url().startswith(f"{PROJECT_URL}/issues?")
    resolved_url = build_resolved_issues_url(f"卡住 {fake_wxid}")
    assert resolved_url.startswith(f"{PROJECT_URL}/issues?")
    assert fake_wxid not in resolved_url
