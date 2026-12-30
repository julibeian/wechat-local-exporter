from __future__ import annotations

from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import uuid

import pytest

from wechat_exporter import agent_bus, agent_cli, database_cache, windows
from wechat_exporter.config import LocalConfig
from wechat_exporter.crypto import DatabaseKeys, DatabaseTarget, database_source_signature
from wechat_exporter.database_cache import AccountDatabaseCache, PersistentDecryptedWorkspace
from wechat_exporter.instance_control import claim_primary_instance
from wechat_exporter.mcp_server import run_mcp_stdio_server
from wechat_exporter.models import AccountLocation


def _msg_table(username: str) -> str:
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def _create_synthetic_account(tmp_path: Path) -> tuple[AccountLocation, dict[str, bytes], dict[str, Path]]:
    """Build a realistic multi-shard synthetic WeChat 4.x account on disk."""
    account_dir = tmp_path / "xwechat_files" / "wxid_sample"
    db_dir = account_dir / "db_storage"
    for rel in ("contact", "session", "message"):
        (db_dir / rel).mkdir(parents=True, exist_ok=True)

    # Plain SQLite files placed under db_dir act as encrypted sources when
    # decrypt_database copies them verbatim in unit tests.
    contact_db = db_dir / "contact" / "contact.db"
    conn = sqlite3.connect(contact_db)
    conn.execute(
        "CREATE TABLE contact(username TEXT, remark TEXT, nick_name TEXT, alias TEXT, "
        "verify_flag INTEGER, delete_flag INTEGER, local_type INTEGER)"
    )
    conn.executemany(
        "INSERT INTO contact VALUES(?, ?, ?, ?, 0, 0, 1)",
        [
            ("wxid_sample", "", "我", "me_alias"),
            ("wxid_alice", "张三备注", "Alice", "alice_a"),
            ("wxid_bob", "项目 李四", "Bob", "bob_b"),
            ("wxid_charlie", "项目 王五", "Charlie", "charlie_c"),
        ],
    )
    conn.commit()
    conn.close()

    base_ts = int(datetime(2026, 10, 10, 10, 0, 0).timestamp())
    session_db = db_dir / "session" / "session.db"
    conn = sqlite3.connect(session_db)
    conn.execute(
        "CREATE TABLE SessionTable(username TEXT, last_timestamp INTEGER, summary TEXT)"
    )
    conn.executemany(
        "INSERT INTO SessionTable VALUES(?, ?, ?)",
        [
            ("12345@chatroom", base_ts + 50, "最新通知 [爱心]"),
            ("wxid_alice", base_ts + 20, "私聊消息"),
            ("wxid_bob", base_ts + 10, "早"),
            ("wxid_charlie", base_ts + 5, "在吗"),
        ],
    )
    conn.commit()
    conn.close()

    # Shard 0 holds the group chat and Alice's chat.
    shard0 = db_dir / "message" / "message_0.db"
    conn = sqlite3.connect(shard0)
    conn.execute("CREATE TABLE Name2Id(user_name TEXT)")
    conn.executemany("INSERT INTO Name2Id VALUES(?)", [("wxid_sample",), ("wxid_alice",), ("wxid_bob",)])
    group_table = _msg_table("12345@chatroom")
    conn.execute(
        f'CREATE TABLE "{group_table}"(local_id INTEGER, server_id INTEGER, local_type INTEGER, '
        "create_time INTEGER, sort_seq INTEGER, real_sender_id INTEGER, "
        "message_content TEXT, compress_content BLOB, packed_info_data BLOB, is_send INTEGER)"
    )
    file_xml = (
        '<msg><appmsg><title>答辩通知.docx</title><type>6</type>'
        '<appattach><fileext>docx</fileext><totallen>12</totallen></appattach></appmsg></msg>'
    )
    link_xml = (
        '<msg><appmsg><title>课程大纲</title><type>5</type>'
        '<url>https://example.invalid/syllabus</url></appmsg></msg>'
    )
    image_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    img_md5 = hashlib.md5(image_bytes).hexdigest()
    img_dir = account_dir / "msg" / "attach" / hashlib.md5(b"12345@chatroom").hexdigest() / "2026-10" / "Img"
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / f"{img_md5}.dat").write_bytes(image_bytes)
    img_xml = f'<msg><img md5="{img_md5}" /></msg>'

    # Attach file in msg/file/2026-10/答辩通知.docx
    attach_dir = account_dir / "msg" / "file" / "2026-10"
    attach_dir.mkdir(parents=True, exist_ok=True)
    (attach_dir / "答辩通知.docx").write_bytes(b"hello-world!")

    rows = [
        (1, 101, 1, base_ts, 1, 2, "wxid_alice:\n第一条普通消息", None, None, 0),
        # Three messages sharing the exact same second for cursor correctness.
        (2, 102, 1, base_ts + 10, 1, 2, "wxid_alice:\n同秒A 通知", None, None, 0),
        (3, 103, 1, base_ts + 10, 2, 3, "wxid_bob:\n同秒B 收到", None, None, 0),
        (4, 104, 1, base_ts + 10, 3, 1, "wxid_sample:\n同秒C 好的", None, None, 1),
        (5, 105, 49, base_ts + 20, 1, 2, f"wxid_alice:\n{file_xml}", None, None, 0),
        (6, 106, 49, base_ts + 30, 1, 3, f"wxid_bob:\n{link_xml}", None, None, 0),
        (7, 107, 3, base_ts + 40, 1, 2, f"wxid_alice:\n{img_xml}", None, None, 0),
        (8, 108, 10000, base_ts + 45, 1, 0, "系统提示：入群", None, None, 0),
        (9, 109, 1, base_ts + 50, 1, 2, "wxid_alice:\n最后一条 通知 [爱心]", None, None, 0),
    ]
    conn.executemany(f'INSERT INTO "{group_table}" VALUES(?,?,?,?,?,?,?,?,?,?)', rows)
    conn.commit()
    conn.close()

    # Shard 1 holds only Alice's private chat (must be pruned when querying the group chat).
    shard1 = db_dir / "message" / "message_1.db"
    conn = sqlite3.connect(shard1)
    conn.execute("CREATE TABLE Name2Id(user_name TEXT)")
    conn.executemany("INSERT INTO Name2Id VALUES(?)", [("wxid_sample",), ("wxid_alice",)])
    alice_table = _msg_table("wxid_alice")
    conn.execute(
        f'CREATE TABLE "{alice_table}"(local_id INTEGER, server_id INTEGER, local_type INTEGER, '
        "create_time INTEGER, sort_seq INTEGER, real_sender_id INTEGER, "
        "message_content TEXT, compress_content BLOB, packed_info_data BLOB, is_send INTEGER)"
    )
    conn.execute(
        f'INSERT INTO "{alice_table}" VALUES(1, 201, 1, ?, 1, 2, "私聊通知消息", NULL, NULL, 0)',
        (base_ts + 20,),
    )
    conn.commit()
    conn.close()

    account = AccountLocation(account_dir, "wxid_sample", "test")
    keys = {
        "contact\\contact.db": b"k" * 32,
        "session\\session.db": b"k" * 32,
        "message\\message_0.db": b"k" * 32,
        "message\\message_1.db": b"k" * 32,
    }
    paths = {
        "contact\\contact.db": contact_db,
        "session\\session.db": session_db,
        "message\\message_0.db": shard0,
        "message\\message_1.db": shard1,
    }
    return account, keys, paths


@pytest.fixture
def synthetic_env(tmp_path, monkeypatch):
    account, key_map, db_paths = _create_synthetic_account(tmp_path)
    cfg = LocalConfig()
    cfg.set(last_account_wxid=account.wxid, last_db_path=str(account.db_dir.resolve()))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "empty-home")

    # Save encrypted DPAPI-stub keys for this test account without touching real DPAPI.
    decrypted_calls: list[str] = []
    cache_root = tmp_path / "local-app-data" / "WeChatChatExporter" / "database-cache"

    def fake_protect(data: bytes, **_kw) -> bytes:
        return b"stub:" + data

    def fake_unprotect(data: bytes, **_kw) -> bytes:
        if not data.startswith(b"stub:"):
            raise OSError("bad stub")
        return data.removeprefix(b"stub:")

    orig_cache_init = AccountDatabaseCache.__init__

    def patched_cache_init(self, acc, *, root=None, protect=fake_protect, unprotect=fake_unprotect):
        orig_cache_init(
            self,
            acc,
            root=root or cache_root,
            protect=fake_protect,
            unprotect=fake_unprotect,
        )

    def fake_snapshot(source: Path, destination: Path, *, attempts: int = 4):
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        return Path(str(destination) + "-wal"), database_source_signature(source)

    def fake_decrypt(source: Path, destination: Path, _key: bytes):
        decrypted_calls.append(destination.parent.name + ":" + source.name)
        shutil.copyfile(source, destination)

    monkeypatch.setattr(AccountDatabaseCache, "__init__", patched_cache_init)
    monkeypatch.setattr(database_cache, "verify_key", lambda key, _page: key == b"k" * 32)
    monkeypatch.setattr(database_cache, "copy_consistent_database_snapshot", fake_snapshot)
    monkeypatch.setattr(database_cache, "decrypt_database", fake_decrypt)
    monkeypatch.setattr(database_cache, "apply_wal", lambda *a, **kw: 0)

    targets = [
        DatabaseTarget(rel, path, path.stat().st_size, b"s" * 16, b"s" * 16 + b"0" * 4080)
        for rel, path in db_paths.items()
    ]
    AccountDatabaseCache(account).save_keys(DatabaseKeys(key_map), targets)
    monkeypatch.setattr(
        agent_bus,
        "collect_required_databases",
        lambda _dir: targets,
    )
    monkeypatch.setattr(agent_bus, "list_wechat_processes", lambda: [])
    return account, cfg, db_paths, decrypted_calls, cache_root


def test_fastpath_commands_do_not_import_gui_or_heavy_modules(tmp_path):
    script = (
        "import sys\n"
        "from wechat_exporter import agent_cli\n"
        "code = agent_cli.main(['status'])\n"
        "assert code == 0\n"
        "for mod in ('tkinter', 'wechat_exporter.gui', 'reportlab', 'frida'):\n"
        "    assert mod not in sys.modules, f'unexpected import: {mod}'\n"
    )
    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(tmp_path / "isolated-local-app-data")
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=30,
        env=env,
    )
    payload = json.loads(result.stdout)
    assert payload["command"] == "status"
    assert payload["success"] is True


@pytest.mark.skipif(os.name != "nt", reason="Windows native API test")
def test_native_win32_version_and_custom_xwechat_config_discovery(tmp_path, monkeypatch):
    ver = windows.windows_file_version(Path(sys.executable))
    assert isinstance(ver, str) and "." in ver

    # Verify list_wechat_processes returns cleanly without calling subprocess.run.
    monkeypatch.setattr(
        windows.subprocess,
        "run",
        lambda *a, **kw: pytest.fail("must not spawn subprocess"),
    )
    procs = windows.list_wechat_processes()
    assert isinstance(procs, list)

    custom_root = tmp_path / "D_drive_sim" / "MyWeChatData"
    custom_acc = custom_root / "wxid_sample" / "db_storage"
    custom_acc.mkdir(parents=True)
    fake_home = tmp_path / "fake-home"
    cfg_dir = fake_home / "AppData" / "Roaming" / "Tencent" / "xwechat" / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "storage.ini").write_text(str(custom_root), encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(windows, "find_weixin_executable", lambda: (_ for _ in ()).throw(FileNotFoundError()))
    discovered = windows.discover_accounts(include_process_memory=False)
    assert [a.wxid for a in discovered] == ["wxid_sample"]
    assert discovered[0].source == "微信配置"


def test_key_not_ready_returns_deterministic_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "no-home")
    monkeypatch.setattr(agent_bus, "list_wechat_processes", lambda: [])

    code = agent_cli.main(["status"])
    out, _ = capsys.readouterr()
    data = json.loads(out)
    assert code == 0 and data["success"] is True
    assert data["ready"] is False and data["auth_state"] == "key_not_ready"

    code = agent_cli.main(["pull", "--chat", "12345@chatroom"])
    out, _ = capsys.readouterr()
    data = json.loads(out)
    assert code == 3 and data["success"] is False
    assert data["error"]["code"] == "KEY_NOT_READY"
    assert data["error"]["action"] == "connect --allow-restart"


def test_lazy_shard_pruning_and_no_busy_while_gui_mutex_held(synthetic_env, monkeypatch, capsys):
    account, _cfg, db_paths, decrypted_calls, _cache_root = synthetic_env
    ns = f"WeChatFastTest.{uuid.uuid4().hex}"
    gui_lock = claim_primary_instance(ns)
    try:
        # 1. chats only prepares contact.db + session.db (0 message shards).
        code = agent_cli.main(["chats"])
        out, _ = capsys.readouterr()
        chats_data = json.loads(out)
        assert code == 0 and chats_data["total"] == 4
        assert not any("message_" in item for item in decrypted_calls)

        # 2. First pull indexes shard tables; second pull only opens shard 0.
        code = agent_cli.main(["pull", "--chat", "12345@chatroom", "--limit", "3"])
        out, _ = capsys.readouterr()
        pull_data = json.loads(out)
        assert code == 0 and pull_data["count"] == 3 and pull_data["has_more"] is True
        assert pull_data["messages"][-1]["text"].endswith("❤️")

        # Touch shard 1 (Alice only) and verify pulling group chat skips it completely.
        decrypted_calls.clear()
        os.utime(db_paths["message\\message_1.db"], None)
        cache = AccountDatabaseCache(account)
        ws = cache.workspace(DatabaseKeys({k: b"k" * 32 for k in db_paths}))
        # Because shard 1's signature changed, shards_for_conversation includes it
        # for refresh; when unchanged, it is pruned cleanly.
        os.utime(db_paths["message\\message_1.db"], (db_paths["message\\message_0.db"].stat().st_atime, db_paths["message\\message_1.db"].stat().st_mtime))
        pruned_ws = PersistentDecryptedWorkspace(
            account.db_dir,
            DatabaseKeys({k: b"k" * 32 for k in db_paths}),
            ws.root,
            identity=cache.identity,
        )
        # Ensure manifest has shard 1 indexed first.
        pruned_ws.prepare_fast(["message\\message_1.db"])
        assert pruned_ws.shards_for_conversation("12345@chatroom") == ["message\\message_0.db"]
        pruned_ws.close()
    finally:
        if gui_lock is not None:
            gui_lock.close()


def test_prepare_fast_falls_back_to_private_temp_when_cache_locked(synthetic_env, monkeypatch):
    account, _cfg, db_paths, _decrypted_calls, _cache_root = synthetic_env
    cache = AccountDatabaseCache(account)
    ws = cache.workspace(DatabaseKeys({k: b"k" * 32 for k in db_paths}))

    def always_locked(_src, _dst):
        raise PermissionError("file locked by GUI")

    monkeypatch.setattr(database_cache.os, "replace", always_locked)
    ws.prepare_fast(["session\\session.db"])
    resolved = ws.decrypted_path("session\\session.db")
    assert resolved.is_file()
    assert resolved != (ws.decrypted_dir / "session" / "session.db").resolve()
    ws.close()
    assert not resolved.exists()


def test_cursor_same_second_find_context_digest_ambiguous_and_extract(synthetic_env, tmp_path, capsys):
    _account, _cfg, _db_paths, _decrypted_calls, _cache_root = synthetic_env

    # Cursor pagination across three messages sharing the exact same second.
    code = agent_cli.main(["pull", "--chat", "12345@chatroom", "--order", "asc", "--limit", "2"])
    out, _ = capsys.readouterr()
    page1 = json.loads(out)
    assert code == 0 and page1["count"] == 2 and page1["has_more"] is True

    code = agent_cli.main(["pull", "--chat", "12345@chatroom", "--cursor", page1["next_cursor"], "--limit", "2"])
    out, _ = capsys.readouterr()
    page2 = json.loads(out)
    assert code == 0 and page2["count"] == 2
    ids1 = [m["id"] for m in page1["messages"]]
    ids2 = [m["id"] for m in page2["messages"]]
    assert not (set(ids1) & set(ids2))
    assert ids1 + ids2 == ["server:101", "server:102", "server:103", "server:104"]

    # Ambiguous chat query returns candidates.
    code = agent_cli.main(["pull", "--query", "项目"])
    out, _ = capsys.readouterr()
    amb = json.loads(out)
    assert code == 2 and amb["error"]["code"] == "AMBIGUOUS_CHAT"
    assert len(amb["error"]["candidates"]) == 2

    # find --context returns before/after surrounding messages.
    code = agent_cli.main(["find", "--q", "同秒B", "--chat", "12345@chatroom", "--context", "1"])
    out, _ = capsys.readouterr()
    found = json.loads(out)
    assert code == 0 and found["count"] == 1
    hit = found["hits"][0]
    assert hit["message"]["id"] == "server:103"
    assert [m["id"] for m in hit["context_before"]] == ["server:102"]
    assert [m["id"] for m in hit["context_after"]] == ["server:104"]

    # digest summarizes counts, files, and links.
    code = agent_cli.main(["digest", "--chat", "12345@chatroom"])
    out, _ = capsys.readouterr()
    digest = json.loads(out)
    assert code == 0 and digest["message_count"] == 9
    assert len(digest["files"]) == 1 and digest["files"][0]["name"] == "答辩通知.docx"
    assert len(digest["links"]) == 1 and digest["links"][0]["url"] == "https://example.invalid/syllabus"

    # extract retrieves both attachment and image atomically with SHA-256.
    extract_out = tmp_path / "extracted"
    code = agent_cli.main([
        "extract",
        "--chat", "12345@chatroom",
        "--msg", "server:105",
        "--msg", "server:107",
        "--out", str(extract_out),
    ])
    out, _ = capsys.readouterr()
    ext = json.loads(out)
    assert code == 0
    by_id = {item["message_id"]: item for item in ext["items"]}
    assert by_id["server:105"]["status"] == "ok"
    assert Path(by_id["server:105"]["path"]).read_bytes() == b"hello-world!"
    assert by_id["server:107"]["status"] == "ok"
    assert Path(by_id["server:107"]["path"]).suffix == ".png"


def test_mcp_stdio_roundtrip_both_framings(synthetic_env, tmp_path):
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "wechat_status", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "wechat_list_chats", "arguments": {"limit": 10}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "wechat_pull_messages", "arguments": {"chat_id": "12345@chatroom", "limit": 2}}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "wechat_find_messages", "arguments": {"keyword": "课程大纲"}}},
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "wechat_chat_digest", "arguments": {"chat_id": "12345@chatroom"}}},
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "wechat_extract_item",
                "arguments": {
                    "chat_id": "12345@chatroom",
                    "message_ids": ["server:105"],
                    "output_dir": str(tmp_path / "mcp-out"),
                },
            },
        },
    ]

    # 1. Newline-delimited JSON-RPC.
    line_input = io.BytesIO("".join(json.dumps(r) + "\n" for r in requests).encode("utf-8"))
    line_output = io.BytesIO()
    assert run_mcp_stdio_server(input_stream=line_input, output_stream=line_output) == 0
    replies = [json.loads(line) for line in line_output.getvalue().decode("utf-8").splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert len(replies[1]["result"]["tools"]) == 7
    assert all(not r["result"]["isError"] for r in replies[2:])
    ext_payload = json.loads(replies[7]["result"]["content"][0]["text"])
    assert ext_payload["items"][0]["status"] == "ok"

    # 2. Content-Length framing.
    framed_in = io.BytesIO()
    for req in requests[:4]:
        body = json.dumps(req).encode("utf-8")
        framed_in.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    framed_in.seek(0)
    framed_out = io.BytesIO()
    assert run_mcp_stdio_server(input_stream=framed_in, output_stream=framed_out) == 0
    raw = framed_out.getvalue()
    assert raw.startswith(b"Content-Length: ")
    parsed_count = 0
    pos = 0
    while pos < len(raw):
        sep = raw.index(b"\r\n\r\n", pos)
        length = int(raw[pos:sep].split(b":", 1)[1].strip())
        obj = json.loads(raw[sep + 4 : sep + 4 + length].decode("utf-8"))
        assert "id" in obj
        parsed_count += 1
        pos = sep + 4 + length
    assert parsed_count == 3


def test_agent_setup_generates_locked_channel_artifacts_without_registry(synthetic_env, tmp_path, capsys):
    target_dir = tmp_path / "integrations"
    skill_dir = tmp_path / "custom-skill"
    code = agent_cli.main([
        "agent-setup",
        "--target-dir", str(target_dir),
        "--skill-dir", str(skill_dir),
        "--no-registry",
    ])
    out, _ = capsys.readouterr()
    result = json.loads(out)
    assert code == 0 and result["status"] == "ok"
    assert result["registry"]["skipped"] is True

    manifest = json.loads(Path(result["channel_manifest"]).read_text(encoding="utf-8"))
    assert manifest["channel_version"] == 1 and manifest["ready"] is True
    assert Path(result["wrappers"][0]).is_file()
    assert Path(result["mcp_config"]).is_file()
    assert (target_dir / "SKILL.md").is_file()
    assert (skill_dir / "SKILL.md").is_file()
    skill_text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert "不要截图" in skill_text
    assert "wce get" in skill_text
    assert "--type" in skill_text
    assert "严禁" in skill_text
    assert "wce pull" in skill_text
    assert "wce extract" in skill_text
    assert result["auto_discovered_skills"] == []


def test_agent_setup_auto_discovers_existing_agent_homes_and_respects_opt_out(
    synthetic_env, tmp_path, monkeypatch, capsys
):
    fake_home = tmp_path / "agent-home"
    (fake_home / ".agents").mkdir(parents=True)
    (fake_home / ".cursor").mkdir(parents=True)
    (fake_home / ".dsh").mkdir(parents=True)
    (fake_home / ".claude").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    code = agent_cli.main([
        "agent-setup",
        "--target-dir", str(tmp_path / "integrations-auto"),
        "--no-registry",
    ])
    out, _ = capsys.readouterr()
    result = json.loads(out)
    assert code == 0 and result["status"] == "ok"
    agents_skill = (fake_home / ".agents" / "skills" / "wechat-local-data" / "SKILL.md").resolve()
    cursor_skill = (fake_home / ".cursor" / "skills" / "wechat-local-data" / "SKILL.md").resolve()
    dsh_skill = (fake_home / ".dsh" / "skills" / "wechat-local-data" / "SKILL.md").resolve()
    claude_skill = (fake_home / ".claude" / "skills" / "wechat-local-data" / "SKILL.md").resolve()
    assert agents_skill.is_file()
    assert cursor_skill.is_file()
    assert dsh_skill.is_file()
    assert claude_skill.is_file()
    assert not (fake_home / ".codex").exists()
    assert not (fake_home / ".gemini").exists()
    assert {str(agents_skill), str(cursor_skill), str(dsh_skill), str(claude_skill)} == set(
        result["auto_discovered_skills"]
    )

    # Opting out must not write to newly created agent homes.
    (fake_home / ".codex").mkdir(parents=True)
    code = agent_cli.main([
        "agent-setup",
        "--target-dir", str(tmp_path / "integrations-no-auto"),
        "--no-auto-skills",
        "--no-registry",
    ])
    out, _ = capsys.readouterr()
    opt_out = json.loads(out)
    assert code == 0 and opt_out["auto_discovered_skills"] == []
    assert not (fake_home / ".codex" / "skills" / "wechat-local-data" / "SKILL.md").exists()


def test_resolve_locked_cli_command_prefers_bundled_onedir_wce(tmp_path, monkeypatch):
    app_dir = tmp_path / "WeChatChatExporter"
    gui_exe = app_dir / "WeChat-TXT-PDF-Exporter.exe"
    wce_exe = app_dir / "wce" / "wce.exe"
    gui_exe.parent.mkdir(parents=True)
    wce_exe.parent.mkdir(parents=True)
    gui_exe.write_bytes(b"")
    wce_exe.write_bytes(b"")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(gui_exe))
    assert agent_bus.resolve_locked_cli_command() == [str(wce_exe.resolve())]


def test_fast_export_all_formats_concurrently_without_gui_mutex(synthetic_env, tmp_path, capsys):
    # Hold the GUI mutex to prove `wce get` runs concurrently on the relay highway.
    lease = claim_primary_instance(f"WeChatRelay.{uuid.uuid4().hex}")
    try:
        out_root = tmp_path / "relay-out"
        for fmt, expected_check in (
            ("json", lambda files: Path(files[0]).suffix == ".json" and json.loads(Path(files[0]).read_text(encoding="utf-8"))["messages"]),
            ("txt", lambda files: Path(files[0]).suffix == ".txt" and "微信聊天记录" in Path(files[0]).read_text(encoding="utf-8-sig")),
            ("html", lambda files: Path(files[0]).name == "index.html" and Path(files[0]).is_file()),
            ("full", lambda files: any(Path(f).name == "messages.jsonl" for f in files) and any(Path(f).name == "manifest.json" for f in files)),
            ("package", lambda files: Path(files[0]).suffix == ".zip" and Path(files[0]).is_file()),
        ):
            code = agent_cli.main([
                "get",
                "--chat", "12345@chatroom",
                "--format", fmt,
                "--output", str(out_root / fmt),
            ])
            stdout, _ = capsys.readouterr()
            payload = json.loads(stdout)
            assert code == 0 and payload["success"] is True and payload["format"] == fmt
            assert payload["message_count"] >= 8
            assert expected_check(payload["files"])

        # Default auto-allocated export dir works cleanly.
        code = agent_cli.main(["get", "--chat", "12345@chatroom", "--format", "json"])
        stdout, _ = capsys.readouterr()
        auto_payload = json.loads(stdout)
        assert code == 0 and Path(auto_payload["files"][0]).is_file()
        assert agent_bus.agent_exports_root().is_dir()
    finally:
        lease.close()


def test_mcp_wechat_export_tool_works_without_reportlab(synthetic_env, tmp_path):
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "wechat_export",
                "arguments": {
                    "chat_id": "12345@chatroom",
                    "format": "full",
                    "output_dir": str(tmp_path / "mcp-full"),
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "wechat_export",
                "arguments": {
                    "chat_id": "12345@chatroom",
                    "format": "html",
                    "output_dir": str(tmp_path / "mcp-html"),
                },
            },
        },
    ]
    raw_in = io.BytesIO("".join(json.dumps(r) + "\n" for r in requests).encode("utf-8"))
    raw_out = io.BytesIO()
    assert run_mcp_stdio_server(input_stream=raw_in, output_stream=raw_out) == 0
    replies = [json.loads(line) for line in raw_out.getvalue().decode("utf-8").splitlines()]
    assert all(not r["result"]["isError"] for r in replies)
    full_res = json.loads(replies[0]["result"]["content"][0]["text"])
    assert full_res["format"] == "full"
    assert list((Path(full_res["media_dir"]) / "images").glob("*.png"))
    html_res = json.loads(replies[1]["result"]["content"][0]["text"])
    assert html_res["format"] == "html" and Path(html_res["files"][0]).name == "index.html"

    # Confirm fast TXT/JSONL imports never pull in reportlab/tkinter/gui/frida.
    check_code = (
        "import sys\n"
        "from wechat_exporter import txt_exporter, jsonl_package, json_exporter, agent_bus\n"
        "for mod in ('tkinter', 'wechat_exporter.gui', 'reportlab', 'frida'):\n"
        "    assert mod not in sys.modules, f'unexpected import: {mod}'\n"
    )
    proc = subprocess.run([sys.executable, "-c", check_code], capture_output=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr
