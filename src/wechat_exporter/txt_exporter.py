"""Lightweight, stdlib-only TXT transcript writer and safe filename helper."""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import TextIO

from .faces import normalize_wechat_faces
from .models import Conversation, Message


def safe_filename(value: str, fallback: str = "微信聊天") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned[:100] or fallback).strip()


def _range_text(start_timestamp: int, end_timestamp: int) -> str:
    start = datetime.fromtimestamp(start_timestamp).strftime("%Y-%m-%d") if start_timestamp else "最早"
    end = datetime.fromtimestamp(end_timestamp).strftime("%Y-%m-%d") if end_timestamp else "最新"
    return f"{start} 至 {end}"


class TxtTranscriptWriter:
    def __init__(
        self,
        path: Path,
        conversation: Conversation,
        *,
        start_timestamp: int = 0,
        end_timestamp: int = 0,
        output_stream: TextIO | None = None,
    ):
        self.path = path
        if output_stream is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._stream = output_stream if output_stream is not None else path.open("w", encoding="utf-8-sig", newline="\n")
        self.count = 0
        self._stream.write("微信聊天记录（本机只读导出）\n")
        self._stream.write(f"会话：{conversation.display_name}\n")
        self._stream.write(f"会话标识：{conversation.username}\n")
        self._stream.write(f"时间范围：{_range_text(start_timestamp, end_timestamp)}\n")
        self._stream.write(f"导出时间：{datetime.now():%Y-%m-%d %H:%M:%S}\n")
        self._stream.write(
            "说明：优先导出微信已生成的语音转文字；其他非文本消息以方括号占位；"
            "本工具不会上传聊天内容。\n"
        )
        self._stream.write("=" * 64 + "\n\n")

    def write(self, message: Message) -> None:
        timestamp = message.datetime.strftime("%Y-%m-%d %H:%M:%S")
        text = normalize_wechat_faces(message.content).text or "[空消息]"
        lines = text.splitlines() or [""]
        self._stream.write(f"[{timestamp}] {message.sender_name}: {lines[0]}\n")
        for line in lines[1:]:
            self._stream.write(f"    {line}\n")
        self.count += 1

    def close(self) -> None:
        if self._stream.closed:
            return
        self._stream.write("\n" + "=" * 64 + "\n")
        self._stream.write(f"共导出 {self.count} 条消息。\n")
        self._stream.close()

    def __enter__(self) -> TxtTranscriptWriter:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
