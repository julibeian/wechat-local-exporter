# `wce` 命令行与 MCP：供 Agent 和脚本调用

从 `v1.7.0` 起，不再单独发布 CLI 压缩包。`wce` 命令行与 `stdio` MCP 服务已直接内置于**唯一的一键安装包**中（安装目录 `{app}\wce\wce.exe`），使用相同的微信连接、账号校验、数据库缓存和导出引擎。支持 Windows 10/11 x64、微信 4.x，无需安装 Python。

安装或软件内更新时，安装程序会自动静默运行 `wce.exe agent-setup`，在当前用户目录下生成：
- 入口脚本：`%LOCALAPPDATA%\WeChatChatExporter\bin\wce.cmd` 与 `wechatexporter.cmd`（并写入当前用户 `PATH` 与 `App Paths`）
- 通道锚点：`%LOCALAPPDATA%\WeChatChatExporter\agent-channel.json`
- 技能与 MCP 配置：`%LOCALAPPDATA%\WeChatChatExporter\agent-integrations\SKILL.md` 和 `mcp-config.json`（同时自动同步到本机已存在的 Agent 技能目录）

第一次连接仍需本人完成微信登录；已有经过验证的同电脑、同 Windows 用户、同微信账号缓存时，可以直接检索或批量导出。

## 高速只读通道（零落盘、无托盘冲突）

针对 Antigravity、DSH、Codex、Claude Code、Cursor 等 Agent，`wce` 提供零 GPU、零视觉、零常驻后台的高速只读数据通道。查询命令**不抢占 GUI/托盘互斥锁**，仅按需同步命中的 SQLite 分片（若 GUI 正占用目标缓存文件，则自动切到独立临时只读快照）。

```powershell
wce status
wce chats --query "示例群" --limit 20
wce pull --query "示例群" --days 30 --limit 100
wce pull --chat "12345@chatroom" --cursor "<上次的 next_cursor>"
wce find --q "通知" --days 180 --context 2 --limit 20
wce digest --query "示例群" --days 30
wce extract --chat "12345@chatroom" --msg "server:123456" --out ".\tmp-file"
wce get --query "示例群" --days 30 --format json
```

| 命令 | 说明 |
| --- | --- |
| `status` | 毫秒级检测 DPAPI 密钥缓存是否就绪，并同步 `agent-channel.json` |
| `chats` | 秒级列出稳定 `chat_id`，仅同步 `contact.db` 与 `session.db` |
| `pull` | 零落盘返回紧凑消息流（`senders` 字典去重、省略空字段、带 `next_cursor` 增量游标） |
| `find` | 流式多词 AND 关键词搜索，支持 `--context` 前后上下文 |
| `digest` | 单次扫描返回消息数、类型分布、活跃发言人、文件与链接清单 |
| `extract` | 按 `message_id` 定点提取/解密单个附件、图片或视频，不打包整个会话 |
| `get` | 高速中转导出单个会话，支持 `json` / `full`（解包目录）/ `html` / `txt` / `package` / `pdf` |
| `mcp` | 零依赖 `stdio` MCP Server（自动兼容换行 JSON-RPC 与 `Content-Length` 帧格式），暴露上述 7 个只读工具 |

> 语音消息仅保留微信自身已生成的 `[微信语音转文字]` 文本；未转写语音默认显示占位并忽略，不运行语音识别或上传音频。

当本机尚无已验证密钥缓存时，`status` 返回退出码 `0` 且 `ready: false`（`auth_state: "key_not_ready"`），查询命令返回退出码 `3` 且 `error.code` 为 `KEY_NOT_READY`。

## 完整批量导出命令

除高速只读命令外，`wce` 同时保留完整导出引擎命令：`connect`、`conversations`、`export`、`package`、`files`、`moments`、`batch`、`diagnose`、`accounts`、`version`、`schema`。

```powershell
wce connect --allow-restart
wce conversations --query "示例项目组" --quiet
wce export --conversation "12345@chatroom" --format html --output ".\archives"
wce package --all --type group --include-videos --max-file-mb 100 --output ".\ai-data"
wce files --query "项目组" --category pdf --category word --output ".\files"
wce moments --self --output ".\moments"
wce batch --job ".\example-job.json" --dry-run --quiet
```

- `--conversation` 只接受精确 ID，可重复；`--query` 按名称或 ID 包含匹配；`--all` 需显式给出。三个选择方式互斥。
- `--since` / `--until` 接受 `YYYY-MM-DD` 或 ISO 8601 时间（结束日期包含整天）。
- `--account` 是预期账号校验；不匹配时停止并返回退出码 `4`。
- 聊天 HTML 与 AI 资料包默认只处理本机资源；显式加 `--allow-network-media` 后才尝试补全缺失资源。
- 除帮助和 `--version` 外，stdout 只输出一个 UTF-8 JSON 对象，`schema_version` 固定为 `1`。进度输出到 stderr，`--quiet` 关闭进度。

| 退出码 | 含义 |
| --- | --- |
| 0 | 命令成功；导出警告仍需读取 |
| 1 | 操作失败 / 所有已尝试的会话失败 |
| 2 | 参数、日期、任务文件或会话选择无效 |
| 3 | 需要微信登录 / 首次连接 |
| 4 | 账号不匹配 |
| 5 | 另一个 CLI 或图形版正在运行 |
| 6 | 一部分会话成功，一部分失败 |
| 130 | Ctrl+C 取消 |

## 开发与离线验证

```powershell
.\.venv\Scripts\python.exe -m wechat_exporter.agent_cli --help
.\.venv\Scripts\python.exe -m wechat_exporter.agent_cli self-test --output ".\tmp\cli-self-test"
.\scripts\build.ps1
```

完整构建流程会运行测试、离线自检、更新冒烟测试，构建主程序与内置 `WeChat-Local-Exporter-CLI-Dir` 目录包（`wce.exe`），校验后打包为单一一键安装包。
