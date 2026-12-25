# XGent Agent 现代化架构说明

本文档记录 XGent 的现代化 Agent 引擎架构与配置说明。所有旧版平铺 `.txt` 记忆与 ` ```! ` 技能围栏逻辑已彻底移除，全面统一为 **SQLite WAL + FTS5 结构化记忆** 与 **开放标准 `<slug>/SKILL.md` 技能包**。

## 1. 核心架构组件

| 模块 | 职责 |
|---|---|
| `xgent_app/memory_store.py` | SQLite WAL + FTS5 全文检索长期记忆引擎（`memory/.xgent_memories.db`），支持 `global`/`project`/`ephemeral` 作用域、置顶、重要度、标签、TTL 过期、冲突合并与跨会话 `recall_history` |
| `xgent_app/skill_standard.py` | 开放标准 `<slug>/SKILL.md`（YAML frontmatter + 同级 `scripts/` + `references/`）发现与渐进式按需加载（`load_skill` 工具与 `/skill <名称>` 命令） |
| `xgent_app/auto_compact.py` | 区分中英文的精准上下文 Token 估算与两阶段自动压缩（零模型开销微压缩 + 接近上限自动摘要压缩） |
| `xgent_app/auto_memory.py` | 可选后台记忆提炼引擎（内置 API Key / Token / 私钥正则过滤，禁止提取敏感凭据） |
| `xgent_app/agent_hooks.py` | 工具风险分级、`full_auto`/`approve_writes`/`read_only` 权限模式与 `PreToolUse`/`PostToolUse`/`Stop` 外部 Hook |
| `xgent_app/sandbox.py` | Linux `bubblewrap` (`bwrap`) 只读根目录隔离执行层 |
| `xgent_app/model_router.py` | 多模型按任务角色分流（`compression`/`subagent`/`fast`）与故障备用链回退 |
| `xgent_app/agent_browser.py` | 基于 Playwright + Chromium 的跨轮状态化浏览器工具（`session_id`、`keep_session`、SSRF 防护） |
| `xgent_app/mcp_deferred.py` | 超阈值自动延迟加载 MCP 工具定义（`mcp_search_tools` + `mcp_call_tool`） |

## 2. Web UI 可控开关（所有自治行为默认关闭）

| 设置页位置 | 配置项 | 配置键 | 默认值 |
|---|---|---|---|
| 设置 → 对话 | 自动微压缩旧工具输出 | `auto_micro_compact` | `False` |
| 设置 → 对话 | 超限自动全量压缩 | `auto_full_compress` | `False` |
| 设置 → 对话 | OpenAI 前缀缓存键 | `openai_prompt_cache` | `False` |
| 设置 → 对话 | 热记忆字符上限裁剪 | `memory_budget_enabled` | `False` |
| 设置 → 对话 | 热记忆注入上限（字符） | `memory_hot_budget_chars` | `2400` |
| 设置 → 对话 | 回合后自动提炼记忆 | `auto_memory_extract` | `False` |
| 模型与供应商 | 故障自动切换备用模型 | `model_auto_fallback_enabled` | `False` |
| 模型与供应商 | 按任务角色分流模型 | `model_role_routing_enabled` | `False` |
| 设置 → Agent | 工具权限分级 | `agent_permission_mode` | `full_auto` |
| 设置 → Agent | Linux bwrap 沙箱 | `sandbox_mode` | `off` |
| 设置 → Agent | 缺少 bwrap 时拒绝裸执行 | `sandbox_strict` | `False` |
| 设置 → Agent | 只读工具并发执行 | `parallel_read_tools` | `True` |
| 设置 → Agent | MCP 延迟加载阈值 | `mcp_deferred_threshold` | `24`（`0` 关闭） |
