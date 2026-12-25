# XGent 现代化能力参考（记忆、标准技能、自动控制开关与自治安全）

本文档说明 XGent 升级后的核心架构能力、新增原生工具、以及 **Web 设置面板中所有可控开关（自动切换、自动压缩、热记忆裁剪、自动提炼记忆、沙箱隔离等全部默认关闭，由用户完全掌控）**。所有新特性对已有 `memory/*.txt` 记忆与 `skill-private/*.md` + `script/<name>/` 私有技能保持 100% 零改动、零丢失兼容。

## 0. 对已有部署实例（原有技能与记忆）的兼容性承诺

- **原有 `memory/*.txt` 记忆**：升级后**原文件不移动、不改名、不删除**；`memory_budget_enabled` **默认关闭（`false`）**，全量注入所有已有记忆文件，哪怕实例中已有几十份总计十几 KB 的核心规则/人设记忆，也不会被擅自裁剪。系统同时在后台建立 SQLite FTS5 索引，供 `memory_search` 检索与 Web 端「共享记忆」页统一展示。
- **原有 `skill-private/*.md` 与 `skill-private/script/<name>/` 私有技能**：升级后**完全原样保留与生效**，继续按 `` ```! `` 简介块注入索引、在 Web/TG/CLI 开关状态、并在 Web 端编辑；同时可随时通过 `load_skill` 或 `/skill <名称>` 一键查阅完整内容与配套脚本路径。标准 `<目录>/SKILL.md` 格式属于纯增量兼容。

## 1. Web 设置面板开关一览（全部“自主行为”均默认关闭）

| 设置位置 | 配置项 | 默认值 | 说明 |
| --- | --- | --- | --- |
| **设置 → 模型与智能 → 对话与重试** | `auto_micro_compact`（自动微压缩旧工具输出） | `false`（关闭） | 接近模型窗口 72% 时零模型开销折叠早期超大工具输出（保留原路径） |
| **设置 → 模型与智能 → 对话与重试** | `auto_full_compress`（超限自动全量压缩） | `false`（关闭） | 接近模型窗口 85% 时自动静默摘要压缩上下文并续接；关闭时绝不自动压缩 |
| **设置 → 模型与智能 → 对话与重试** | `openai_prompt_cache`（OpenAI 前缀缓存键） | `false`（关闭） | 向 OpenAI Chat Completions 附带稳定 `prompt_cache_key`，不支持的代理自动剥离 |
| **设置 → 模型与智能 → 对话与重试** | `memory_budget_enabled`（热记忆字符上限裁剪） | `false`（关闭） | 关闭时全量注入全部已有记忆；开启后按 `memory_hot_budget_chars`（默认 2400）限额注入 |
| **设置 → 模型与智能 → 对话与重试** | `auto_memory_extract`（回合后自动提炼记忆） | `false`（关闭） | 回合完成后后台静默提取长期偏好写入结构化记忆（自动过滤密钥） |
| **设置 → 模型与智能 → 模型提供商** | `model_auto_fallback_enabled`（故障自动切换备用模型） | `false`（关闭） | 仅在主模型尚未吐字即遇 429/5xx/超时时按 `model_fallbacks` 顺序链回退并冷却 |
| **设置 → 模型与智能 → 模型提供商** | `model_role_routing_enabled`（按任务角色分流模型） | `false`（关闭） | 开启后可为 `compression`（压缩）、`subagent`（子代理）、`fast`（轻量辅助）分别指定模型 |
| **设置 → 模型与智能 → Agent 与权限** | `agent_permission_mode`（工具权限分级） | `full_auto` | 可选 `full_auto`（全自动）/ `approve_writes`（写与命令走跨端人工确认 HITL）/ `read_only`（仅只读） |
| **设置 → 模型与智能 → Agent 与权限** | `sandbox_mode`（Linux `bwrap` 沙箱） | `off`（关闭） | 可选 `off` / `bwrap`（根只读+工作区可写+PID 隔离）/ `bwrap_no_net`（额外断网） |
| **设置 → 模型与智能 → Agent 与权限** | `sandbox_strict`（缺少 `bwrap` 时拒绝裸执行） | `false`（关闭） | 开启后在未安装 `bwrap` 的宿主机上直接拒绝回退裸执行 |
| **设置 → 模型与智能 → Agent 与权限** | `parallel_read_tools`（只读工具并发执行） | `true`（开启） | 同轮连续只读工具自动并发，写操作自动串行屏障隔离 |
| **设置 → 模型与智能 → Agent 与权限** | `mcp_deferred_threshold`（MCP 延迟加载阈值） | `24` | MCP 工具超过阈值自动切换按需检索（`mcp_search_tools` + `mcp_call_tool`）；填 `0` 关闭 |

## 2. 新增原生工具与命令

- **长期记忆与情景召回**：`memory_search`、`memory_upsert`（按 `key` 或相似度自动合并冲突）、`memory_delete`、`recall_history`（跨会话只读 FTS5 检索）；Web「共享记忆」页同步提供结构化记忆检索、置顶、新增与删除。
- **标准技能体系**：支持 `<slug>/SKILL.md`（YAML Frontmatter + 同目录 `scripts/`、`references/`），提供原生 `load_skill` 工具、Web 端「新建标准 SKILL.md」按钮与 `/skill <名称>` 斜杠命令。
- **有状态无头浏览器**：`browse_web` 支持单次无状态抓取及持久化会话（传 `keep_session=true` / `session_id` 跨步复用 Cookie 与页面状态，`action="close"` 关闭，闲置自动回收），内置严格 SSRF 内网拦截。
- **原生子代理与生命周期 Hooks**：`spawn_subagent` / `check_subagent` 对接持久化子对话任务队列；支持在数据目录放置 `hooks.json`（或设置 `XGENT_HOOKS_FILE`）配置 `PreToolUse` / `PostToolUse` / `Stop` 确定性钩子。
