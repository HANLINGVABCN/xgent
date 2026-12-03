# MCP（Model Context Protocol）客户端

XGent 作为 MCP Client 连接外部 MCP 服务器，将其提供的 **Tools（工具）** 接入 Agent 执行链路，支持 **Tool call** 与 **正则围栏** 双模式，三端（Web、Telegram、CLI）共用同一套配置与管理能力。

> [!IMPORTANT]
> 本地 `stdio` MCP 服务器以 XGent 运行账号的真实系统权限启动，不提供执行沙箱。请仅接入你信任的 MCP 服务器，并妥善保护环境变量与 HTTP 请求头中的密钥。

## 传输协议

底层基于项目已有的 `httpx`、`asyncio` 与 `jsonschema` 自实现标准 MCP JSON-RPC 2.0 协议，不引入额外第三方包：

| 传输方式 | 配置字段 | 说明 |
| --- | --- | --- |
| `stdio` | `command`、`args`、`cwd`、`env` | 直接通过参数数组启动本地子进程（不经过 Shell 拼接），换行分隔 JSON-RPC 2.0 |
| `streamable_http` | `url`、`headers` | 新版 MCP Streamable HTTP（POST，兼容 JSON 响应与 SSE 流式响应，自动维护 `Mcp-Session-Id` 与 `MCP-Protocol-Version`） |
| `sse` | `url`、`headers` | 兼容旧版 MCP HTTP+SSE（`GET` 订阅 `endpoint` 与 `message` 事件，`POST` 发送消息） |

## 配置与安全

- 非敏感服务器配置保存在 SQLite `config` 表的 `mcp_servers` 键（随实例备份中的「应用设置」分组备份）。
- 环境变量（`env`）与 HTTP 请求头（`headers`）保存在 `mcp_server_secret` 键（随「凭据与密钥」分组独立备份）；普通读取接口与默认导出只返回键名或脱敏占位符，不回显明文。
- 所有已配置的非空密钥值会登记到运行期脱敏列表，避免日志或报错泄露。
- 兼容标准 `mcpServers` JSON 导入导出（Claude Desktop / Cursor / Antigravity 格式），支持合并导入（保留未提及服务器及脱敏项对应原密钥）与覆盖导入。

## 双模式执行与隔离

- **Tool call 模式**：回合开始时按当前启用的 MCP 服务器发现并锁定工具快照，以 `mcp__<服务器>__<工具>`（自动归一化并保证不超过 64 字符且无冲突）加入本次 API `tools` 列表，兼容 OpenAI、OpenAI 兼容接口、Claude、Gemini 与 Vertex；支持单服务器及单工具独立启停。
- **正则围栏模式**：在系统提示词中动态注入已启用 MCP 工具清单与调用格式，使用 `mcp-x:服务器名/工具名` 围栏块提交 JSON 参数对象。
- **故障隔离与停止**：未配置或未启用 MCP 服务器时不产生额外连接与提示词开销；单个不可达服务器只记录错误，不阻塞内置工具或其他正常服务器。运行中可随时通过停止按钮 / `Ctrl+C` 取消正在执行的 MCP 调用。
- **多模态结果**：支持 MCP 返回的文本、结构化内容、资源链接及原生图片（多模态模型可直接查看）。

## 管理入口

- **Web**：进入 **设置 → 模型与技能 → MCP 服务器**，支持可视化新增/编辑、测试连接并预览工具、刷新工具、按工具独立开关及 JSON 导入导出。
- **Telegram / CLI**：发送 `/mcp` 打开交互菜单（也可在「更多设置」进入），并支持快捷子命令：
  - `/mcp list`：查看所有 MCP 服务器与工具摘要
  - `/mcp refresh [名称]`：刷新全部或指定服务器并重新拉取工具
  - `/mcp enable <名称>` / `/mcp disable <名称>`：启用或停用服务器
  - `/mcp remove <名称>`：删除服务器及其密钥
  - `/mcp import [merge|replace]`：通过粘贴 JSON 或上传 `.json` 文件导入
  - `/mcp export`：导出脱敏版 `mcpServers` JSON
