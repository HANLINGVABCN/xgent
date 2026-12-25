```!
长期记忆：Tool call 模式下优先使用原生 `memory_upsert`（按稳定 `key` 自动合并覆盖冲突，支持 `scope`/`tags`/`pinned`/`ttl_seconds`）、`memory_search`、`memory_delete` 与跨会话检索 `recall_history`；仅热核心记忆会按预算注入提示词以保护 Prompt Cache，其余记忆按需检索。围栏模式或需兼容纯文本档案时，在用户明确要求“记住”且 Agent 已开启时，先核对已有用户记忆避免重复，再用当前模式的文件创建工具在当前运行目录的 memory/ 下新建唯一的 memory_<描述>.txt（使用真实路径并按接口填参）。Agent 关闭时不得发出写文件或记忆写入协议，可提示用户通过“记忆”菜单保存。压缩请求不额外注入该目录内容。
```
