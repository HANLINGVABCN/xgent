# XGent 现代化能力参考（记忆、标准技能、上下文压缩与自治安全）

本文档说明 XGent 升级后的核心架构能力、新增原生工具与可选配置项，所有新特性均对旧版数据、旧版 `.md` 技能与 `memory/*.txt` 记忆完全向下兼容。

## 1. 结构化长期记忆与跨会话情景召回

- **实现模块**：`xgent_app/memory_store.py`
- **存储方式**：SQLite + FTS5 trigram 索引（`<memory_dir>/.xgent_memories.db`），自动双向同步历史 `memory/*.txt` 文件。
- **冲突消解**：通过 `memory_upsert` 写入时，按 `scope + key` 精确覆盖更新或对无独立键的高相似度条目自动合并，杜绝同类偏好重复堆叠。
- **热记忆预算与 Prompt Cache 保护**：系统提示词仅将置顶/高重要度记忆在预算内（配置项 `memory_hot_budget_chars`，默认 `2400` 字符）注入至提示词尾部，静态系统规则前置，避免改记忆打穿 Claude / OpenAI / Gemini 提示词缓存。
- **新增原生工具**：
  - `memory_search`：按关键词、作用域（`global`/`project`/`ephemeral`）和标签检索记忆。
  - `memory_upsert`：新增/合并更新结构化记忆，支持 `key`、`tags`、`pinned`、`importance` 与 `ttl_seconds`。
  - `memory_delete`：按 ID 或 `key` 删除记忆。
  - `recall_history`：只读检索 `xgent_memory.db` 跨会话历史片段（优先 FTS5，回退 `LIKE`）。

## 2. 开放 Agent Skills 标准（`SKILL.md`）

- **实现模块**：`xgent_app/skill_standard.py`
- **双格式共存**：同时支持行业标准目录包 `<skill-public|skill-private>/<slug>/SKILL.md`（YAML Frontmatter 含 `name`/`description`/`allowed-tools`/`triggers`/`version`，同目录可附 `scripts/`、`references/`）与原有根级 `.md` + `` ```! `` 简介块格式。
- **新增原生工具**：`load_skill(name)` 一次加载完整技能说明、声明工具与附带脚本/参考文件绝对路径。

## 3. 精准中英文 Token 估算、两阶段自动压缩与多厂商缓存

- **精准估算**（`xgent_app/context_limits.py`）：`estimate_text_tokens` 区分中/日/韩字符与 ASCII，解决旧版直接按 UTF-8 字节数把中文高估 2–3 倍的问题。
- **两阶段自动压缩**（`xgent_app/auto_compact.py`）：
  - Stage 1（Micro-compact）：开启配置项 `auto_micro_compact: true` 且上下文接近模型窗口阈值（默认 72%）时，零额外模型调用折叠早期超大工具输出，同时保留近期轮次与完整输出文件路径。
  - Stage 2（Auto-compress 评估）：超过 85% 时返回 `auto_compress` 计划供调用方自动触发摘要压缩。
- **多厂商提示词缓存**（`xgent_app/prompt_cache.py`、`xgent_app/models_gemini.py`）：
  - Claude 自动按静态前缀 / 动态记忆块分段设断点；
  - 新增 OpenAI `apply_openai_prompt_cache`（`prompt_cache_key` + 不支持时自动剥离重试）；
  - Gemini `systemInstruction.parts` 自动按静态/动态拆段。

## 4. 结构化工具参数、只读真并发与 MCP 延迟加载

- **结构化参数**（`xgent_app/tool_calls.py`）：`read_file` 新增可选 `start_line`/`end_line`；`search_files` 支持结构化 `pattern`/`path`/`glob`/`is_regex`/`ignore_case`/`context_lines`/`max_results`；`search_web` 支持 `max_results`/`depth`/`sites`/`include_raw`，全部兼容旧单字段写法。
- **只读工具并发**（`xgent_app/parallel_tools.py`）：`memory_search`、`recall_history`、`load_skill`、`browse_web`、`mcp_search_tools`、`check_subagent` 均纳入只读并发波次，写操作自动串行隔离。
- **MCP 延迟加载**（`xgent_app/mcp_deferred.py`）：当已接入 MCP 工具总数超过阈值（默认 24）时自动切换为按需检索模式，通过 `mcp_search_tools` 检索并激活目标工具，再由 `mcp_call_tool` 执行，大幅节省每轮 Schema Token。

## 5. 权限模式、生命周期 Hooks、OS 沙箱、多模型路由、原生子代理与无头浏览器

- **权限模式与 Hooks**（`xgent_app/agent_hooks.py`）：
  - 配置项 `agent_permission_mode` 支持 `full_auto`（默认）、`approve_writes`、`read_only`；
  - 支持在数据目录放置 `hooks.json`（或通过环境变量 `XGENT_HOOKS_FILE` 指定），配置 `PreToolUse` / `PostToolUse` / `Stop` 确定性钩子脚本（退出码 2 或 JSON `{"decision":"deny","reason":"..."}` 拦截执行）。
- **Linux `bubblewrap` 轻量沙箱**（`xgent_app/sandbox.py`）：配置项 `sandbox_mode` 支持 `off`（默认）、`bwrap`（根文件系统只读 + 工作区可写 + PID 隔离）、`bwrap_no_net`（额外隔离网络），可配合 `sandbox_strict: true` 在未安装 `bwrap` 时拒绝裸执行。
- **多模型角色路由与自动 Fallback**（`xgent_app/model_router.py`）：支持按角色（`chat`/`fast`/`compression`/`title`/`subagent`/`media`）配置 `model_routes` 及 `model_fallbacks` 备选链，遇 429/5xx/超时瞬时故障自动切备选节点并指数退避冷却。
- **原生子代理工具**：`spawn_subagent` 与 `check_subagent` 直接对接持久化子对话与任务队列。
- **无头浏览器工具**（`xgent_app/agent_browser.py`）：`browse_web` 基于隔离 Playwright/Chromium 支持 JS 渲染页面抓取、点击、填写与截图，默认严格拦截内网/回环/云元数据 IP（防 SSRF）。
