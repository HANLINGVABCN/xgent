---
name: "memory"
description: "长期记忆（SQLite WAL + FTS5）：统一使用原生 memory_upsert（按稳定 key 自动合并更新，支持 scope/tags/pinned/importance/ttl_seconds）、memory_search、memory_delete 与跨会话检索 recall_history。Agent 关闭时不得写入记忆，可提示用户通过 Web「记忆」页或 Telegram「记忆」菜单保存。压缩请求不额外注入记忆。"
triggers: ["memory", "记忆", "memory_upsert", "memory_search", "recall_history"]
version: "2.0.0"
---

# 长期记忆（SQLite + FTS5）

XGent 的长期记忆统一存储在 `memory/.xgent_memories.db`（SQLite WAL + FTS5 全文索引），不再使用平铺 `.txt` 文件：

1. **写入/更新 (`memory_upsert`)**：用户要求记住偏好、规则、人设或环境信息时，指定稳定的 `key`（如 `vps_servers`、`persona_neko`），重复写入会自动更新对应条目而非产生冗余副本；支持 `scope`（`global`/`project`/`ephemeral`）、`tags`、`pinned`、`importance`（1–5）与可选 `ttl_seconds`。
2. **检索 (`memory_search`)**：按关键词、标签或作用域进行 FTS5 + 词法 + 重要度/时效混合检索。
3. **删除 (`memory_delete`)**：按 ID 或 `key` 删除过时记忆。
4. **跨会话回溯 (`recall_history`)**：只读检索历史对话原文（`global_messages_fts`），查找往期讨论与命令记录。
5. **权限与范围**：Agent 关闭时不得调用写入工具，请提示用户在 Web 设置「记忆」页或 Telegram「记忆」菜单管理；上下文压缩请求不额外注入用户记忆。
