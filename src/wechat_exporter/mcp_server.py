"""Zero-dependency stdio MCP server exposing the locked WeChat Agent fast-path."""
from __future__ import annotations

from datetime import date, datetime, time as day_time, timedelta
import json
from pathlib import Path
import sys
from typing import BinaryIO

from . import __version__
from .agent_bus import (
    FastQueryError,
    FastQuerySession,
    KeyNotReadyError,
    inspect_fast_status,
)


SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26")

_TOOLS: tuple[dict[str, object], ...] = (
    {
        "name": "wechat_status",
        "description": (
            "检查本机微信锁死数据通道是否就绪。严禁截图/UI操作或直接扫描微信目录，"
            "请先调用此工具确认密钥缓存状态。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "account": {"type": "string", "description": "可选预期账号 ID"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "wechat_list_chats",
        "description": "秒级列出本机微信会话列表（含稳定 chat_id），不返回正文。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "按备注/昵称/微信号/ID 搜索"},
                "type": {"type": "string", "enum": ["all", "group", "contact"]},
                "days": {"type": "integer", "minimum": 1, "description": "仅看最近 N 天活跃会话"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 50},
                "with_preview": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "wechat_pull_messages",
        "description": "零落盘拉取指定会话的极简消息流，支持增量 cursor 游标和 tail 倒序。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_id": {"type": "string", "description": "精确会话 ID"},
                "query": {"type": "string", "description": "会话名称匹配（与 chat_id 二选一）"},
                "since": {"type": "string", "description": "开始日期 YYYY-MM-DD 或 ISO 8601"},
                "until": {"type": "string", "description": "结束日期 YYYY-MM-DD 或 ISO 8601"},
                "days": {"type": "integer", "minimum": 1, "description": "最近 N 天"},
                "cursor": {"type": "string", "description": "上次返回的 next_cursor"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100},
                "order": {"type": "string", "enum": ["tail", "asc"], "default": "tail"},
                "types": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "消息类型过滤，如 text, image, file, link, voice",
                },
                "sender": {"type": "string", "description": "按发送人 ID/姓名过滤"},
                "include_system": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "wechat_find_messages",
        "description": "流式关键词检索本机聊天记录，可选返回前后上下文。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "关键词（空格分隔为多词 AND）"},
                "chat_id": {"type": "string", "description": "限定单个会话 ID"},
                "type": {"type": "string", "enum": ["all", "group", "contact"]},
                "since": {"type": "string"},
                "until": {"type": "string"},
                "days": {"type": "integer", "minimum": 1},
                "types": {"type": "array", "items": {"type": "string"}},
                "context": {"type": "integer", "minimum": 0, "maximum": 10, "default": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 30},
                "max_chats": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
            },
            "required": ["keyword"],
            "additionalProperties": False,
        },
    },
    {
        "name": "wechat_chat_digest",
        "description": "一次扫描返回会话摘要（消息总数、类型分布、活跃发言人、文件与链接清单）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_id": {"type": "string"},
                "query": {"type": "string"},
                "since": {"type": "string"},
                "until": {"type": "string"},
                "days": {"type": "integer", "minimum": 1},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "wechat_extract_item",
        "description": "按 message_id 精确提取/解密单个附件、图片或视频到指定目录，不打包整个会话。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_id": {"type": "string"},
                "message_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                },
                "output_dir": {"type": "string", "description": "输出目录路径"},
                "allow_network_media": {"type": "boolean", "default": False},
                "max_file_mb": {"type": "integer", "minimum": 1, "default": 500},
            },
            "required": ["chat_id", "message_ids", "output_dir"],
            "additionalProperties": False,
        },
    },
    {
        "name": "wechat_export",
        "description": (
            "高速中转导出单个会话（托盘驻留时也可并发秒出）。"
            "format 可选：json（快速完整文本）、full（完整解包 JSONL+本机媒体目录）、"
            "html（图文离线网页）、txt（纯文本）、package（可转发 ZIP 资料包）、pdf。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "chat_id": {"type": "string", "description": "精确会话 ID"},
                "query": {"type": "string", "description": "会话名称匹配（与 chat_id 二选一）"},
                "format": {
                    "type": "string",
                    "enum": ["json", "full", "html", "txt", "package", "pdf"],
                    "default": "json",
                },
                "days": {"type": "integer", "minimum": 1, "description": "最近 N 天"},
                "since": {"type": "string", "description": "开始日期 YYYY-MM-DD 或 ISO 8601"},
                "until": {"type": "string", "description": "结束日期 YYYY-MM-DD 或 ISO 8601"},
                "output_dir": {"type": "string", "description": "可选输出目录，留空使用默认缓存目录"},
                "include_videos": {"type": "boolean", "default": False},
                "include_files": {"type": "boolean", "default": False},
                "max_file_mb": {"type": "integer", "minimum": 1, "default": 100},
                "allow_network_media": {"type": "boolean", "default": False},
                "pdf_images": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
)


def _parse_time_arg(value: str | None, *, end: bool = False) -> int:
    if not value:
        return 0
    try:
        if len(value) == 10:
            parsed_date = date.fromisoformat(value)
            boundary = datetime.combine(parsed_date + timedelta(days=int(end)), day_time.min)
            return max(0, int(boundary.timestamp()) - int(end))
        return max(0, int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()))
    except (ValueError, TypeError, OverflowError, OSError):
        raise FastQueryError("INVALID_DATE", f"日期无效：{value}") from None


def _resolve_since(args: dict[str, object]) -> int:
    since = args.get("since")
    days = args.get("days")
    if since:
        return _parse_time_arg(str(since))
    if isinstance(days, int) and days > 0:
        cutoff = datetime.now() - timedelta(days=days)
        return max(0, int(cutoff.timestamp()))
    return 0


class McpServer:
    """Stateful MCP JSON-RPC 2.0 handler reusing a single FastQuerySession."""

    def __init__(self, *, account_id: str | None = None) -> None:
        self.account_id = account_id
        self._session: FastQuerySession | None = None

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
            self._session = None

    def _get_session(self) -> FastQuerySession:
        if self._session is None:
            self._session = FastQuerySession.open(account_id=self.account_id)
        return self._session

    def _call_tool(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
        if name == "wechat_status":
            account = arguments.get("account")
            return inspect_fast_status(
                account_id=str(account) if account else self.account_id
            )

        session = self._get_session()
        if name == "wechat_export":
            return session.fast_export(
                chat_id=str(arguments["chat_id"]) if arguments.get("chat_id") else None,
                query=str(arguments["query"]) if arguments.get("query") else None,
                fmt=str(arguments.get("format", "json")),
                since_ts=_resolve_since(arguments),
                until_ts=_parse_time_arg(
                    str(arguments["until"]) if arguments.get("until") else None,
                    end=True,
                ),
                output_dir=Path(str(arguments["output_dir"])) if arguments.get("output_dir") else None,
                include_videos=bool(arguments.get("include_videos", False)),
                include_files=bool(arguments.get("include_files", False)),
                max_file_mb=int(arguments.get("max_file_mb", 100)),
                allow_network_media=bool(arguments.get("allow_network_media", False)),
                pdf_images=bool(arguments.get("pdf_images", False)),
            )

        if name == "wechat_list_chats":
            return session.list_chats(
                query=str(arguments["query"]) if arguments.get("query") else None,
                chat_type=str(arguments.get("type", "all")),
                since_ts=_resolve_since(arguments),
                limit=int(arguments.get("limit", 50)),
                with_preview=bool(arguments.get("with_preview", False)),
            )
        if name == "wechat_pull_messages":
            return session.pull_messages(
                chat_id=str(arguments["chat_id"]) if arguments.get("chat_id") else None,
                query=str(arguments["query"]) if arguments.get("query") else None,
                since_ts=_resolve_since(arguments),
                until_ts=_parse_time_arg(
                    str(arguments["until"]) if arguments.get("until") else None,
                    end=True,
                ),
                cursor=str(arguments["cursor"]) if arguments.get("cursor") else None,
                limit=int(arguments.get("limit", 100)),
                order=str(arguments.get("order", "tail")),
                types=arguments.get("types") if isinstance(arguments.get("types"), list) else None,
                sender=str(arguments["sender"]) if arguments.get("sender") else None,
                include_system=bool(arguments.get("include_system", False)),
            )
        if name == "wechat_find_messages":
            return session.find_messages(
                keyword=str(arguments.get("keyword", "")),
                chat_id=str(arguments["chat_id"]) if arguments.get("chat_id") else None,
                chat_type=str(arguments.get("type", "all")),
                since_ts=_resolve_since(arguments),
                until_ts=_parse_time_arg(
                    str(arguments["until"]) if arguments.get("until") else None,
                    end=True,
                ),
                types=arguments.get("types") if isinstance(arguments.get("types"), list) else None,
                context=int(arguments.get("context", 0)),
                limit=int(arguments.get("limit", 30)),
                max_chats=int(arguments.get("max_chats", 50)),
            )
        if name == "wechat_chat_digest":
            return session.chat_digest(
                chat_id=str(arguments["chat_id"]) if arguments.get("chat_id") else None,
                query=str(arguments["query"]) if arguments.get("query") else None,
                since_ts=_resolve_since(arguments),
                until_ts=_parse_time_arg(
                    str(arguments["until"]) if arguments.get("until") else None,
                    end=True,
                ),
            )
        if name == "wechat_extract_item":
            raw_ids = arguments.get("message_ids")
            if not isinstance(raw_ids, list) or not all(isinstance(v, str) for v in raw_ids):
                raise FastQueryError("INVALID_ARGUMENT", "message_ids 必须是非空字符串数组。")
            return session.extract_items(
                chat_id=str(arguments.get("chat_id", "")),
                message_ids=list(raw_ids),
                output_dir=Path(str(arguments.get("output_dir", ""))),
                allow_network_media=bool(arguments.get("allow_network_media", False)),
                max_file_mb=int(arguments.get("max_file_mb", 500)),
            )
        raise FastQueryError("UNKNOWN_TOOL", f"未知工具：{name}")

    def handle_message(self, request: dict[str, object]) -> dict[str, object] | None:
        method = request.get("method")
        has_id = "id" in request
        req_id = request.get("id")
        params = request.get("params")
        if not isinstance(params, dict):
            params = {}

        # Notifications have no id and expect no reply.
        if not has_id:
            return None

        if method == "initialize":
            client_version = str(params.get("protocolVersion", ""))
            negotiated = (
                client_version
                if client_version in SUPPORTED_PROTOCOL_VERSIONS
                else SUPPORTED_PROTOCOL_VERSIONS[0]
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "wechatexporter", "version": __version__},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": list(_TOOLS)}}
        if method == "tools/call":
            name = str(params.get("name", ""))
            arguments = params.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {"error": {"code": "INVALID_ARGUMENT", "message": "arguments 必须是对象"}},
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                        "isError": True,
                    },
                }
            try:
                result = self._call_tool(name, arguments)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(result, ensure_ascii=False),
                            }
                        ],
                        "isError": False,
                    },
                }
            except KeyNotReadyError as error:
                payload = {
                    "error": {
                        "code": "KEY_NOT_READY",
                        "message": str(error),
                        "action": "connect --allow-restart",
                    }
                }
            except FastQueryError as error:
                payload = {
                    "error": {
                        "code": error.code,
                        "message": str(error),
                        **error.extra,
                    }
                }
            except Exception as error:
                payload = {
                    "error": {
                        "code": "INTERNAL_ERROR",
                        "message": str(error),
                    }
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(payload, ensure_ascii=False),
                        }
                    ],
                    "isError": True,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def _read_framed_message(stream: BinaryIO) -> tuple[dict[str, object] | None, str]:
    """Auto-detect newline-delimited JSON-RPC vs Content-Length header framing."""
    while True:
        first_line = stream.readline()
        if not first_line:
            return None, "line"
        stripped = first_line.strip()
        if not stripped:
            continue
        lower = stripped.lower()
        if lower.startswith(b"content-length:"):
            try:
                content_length = int(stripped.split(b":", 1)[1].strip())
            except ValueError as error:
                raise ValueError("Invalid Content-Length header") from error
            while True:
                header_line = stream.readline()
                if not header_line or header_line in (b"\r\n", b"\n"):
                    break
            body = stream.read(content_length)
            if len(body) != content_length:
                return None, "content-length"
            return json.loads(body.decode("utf-8")), "content-length"
        return json.loads(stripped.decode("utf-8")), "line"


def _write_framed_message(stream: BinaryIO, payload: dict[str, object], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "content-length":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header)
        stream.write(encoded)
    else:
        stream.write(encoded)
        stream.write(b"\n")
    stream.flush()


def run_mcp_stdio_server(
    *,
    input_stream: BinaryIO | None = None,
    output_stream: BinaryIO | None = None,
    account_id: str | None = None,
) -> int:
    """Serve MCP JSON-RPC 2.0 requests over stdio until EOF."""
    in_stream = input_stream if input_stream is not None else sys.stdin.buffer
    out_stream = output_stream if output_stream is not None else sys.stdout.buffer
    server = McpServer(account_id=account_id)
    try:
        while True:
            try:
                message, framing = _read_framed_message(in_stream)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
                err_reply = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {error}"},
                }
                _write_framed_message(out_stream, err_reply, "line")
                continue
            if message is None:
                return 0
            if not isinstance(message, dict):
                continue
            reply = server.handle_message(message)
            if reply is not None:
                _write_framed_message(out_stream, reply, framing)
    except KeyboardInterrupt:
        return 0
    finally:
        server.close()
