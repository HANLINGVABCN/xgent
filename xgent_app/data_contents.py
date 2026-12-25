"""Selectable state categories shared by export, scheduling and restore previews."""
from __future__ import annotations

CATEGORIES = (
    {"id": "ai_providers", "label": "AI 提供商与模型（含 API Key）", "paths": (), "part": True, "sensitive": True,
     "description": "提供商地址、API 密钥、模型列表、默认模型及推理参数；跨机可安全完整导入。"},
    {"id": "integration_keys", "label": "工具与扩展密钥", "paths": (), "part": True, "sensitive": True,
     "description": "搜索 API Key（如 Tavily）、GitHub 更新 Token、MCP 凭据等扩展密钥；不含 Bot Token 与网页登录密码。"},
    {"id": "conversation_history", "label": "对话历史与上下文记忆", "paths": (), "part": True,
     "description": "对话、分组、消息、上下文摘要及分支记录。"},
    {"id": "memory", "label": "长期记忆库", "paths": ("memory",),
     "description": "长期记忆目录 memory/ 中的 SQLite + FTS5 结构化记忆库。"},
    {"id": "conversation_state", "label": "对话对象与独立工作区", "paths": ("xgent_storage/conversation_objects", "xgent_storage/conversation_workspaces"),
     "description": "会话独立工作区与对话对象文件。"},
    {"id": "prompts", "label": "提示词与命令黑名单", "paths": ("prompts",), "part": True,
     "description": "prompts/ 目录文件、系统提示词附加项与未授权回复文案。"},
    {"id": "private_skills", "label": "私有技能", "paths": ("skill-private",),
     "description": "skill-private/ 下的自定义私有技能与脚本。"},
    {"id": "mcp_and_agent", "label": "MCP 与 Agent / 外观偏好", "paths": (), "part": True,
     "description": "MCP 服务列表、Agent 运行参数、技能开关、流式与界面外观偏好；不含 Web 端口与登录配置。"},
    {"id": "tasks", "label": "定时任务与执行记录", "paths": (), "part": True,
     "description": "定时触发任务、执行历史及会话任务记录。"},
    {"id": "usage_statistics", "label": "Token 用量统计", "paths": (), "part": True,
     "description": "历史 Token 消耗统计与重置记录。"},
    {"id": "settings", "label": "备份规则与路径映射", "paths": ("backup-schedule.json", "path-map.json"),
     "description": "定时备份计划与迁移路径映射文件。"},
    {"id": "workspace", "label": "工作区文件", "paths": ("workspace",),
     "description": "全局工作区 workspace/ 目录下的文件。"},
    {"id": "uploads", "label": "上传附件", "paths": ("xgent_storage/uploads",),
     "description": "用户上传的图片与文件附件。"},
    {"id": "generated_media", "label": "生成的媒体", "paths": ("xgent_storage/generated_media",),
     "description": "AI 生成的图片、音频、视频等媒体文件。"},
    {"id": "exports", "label": "历史导出文件", "paths": ("xgent_storage/exports",),
     "description": "历史导出产生的归档文件。"},
    {"id": "attachment_versions", "label": "附件历史版本", "paths": ("xgent_storage/attachment_versions",),
     "description": "附件修改产生的历史版本文件。"},
    {"id": "command_outputs", "label": "命令完整输出", "paths": ("xgent_storage/command_outputs",),
     "description": "终端命令的完整输出存档，可能占用较多空间，默认不选。"},
    {"id": "bot_connection", "label": "Bot 连接与网络环境", "paths": (), "part": True, "sensitive": True,
     "description": "BOT_TOKEN、授权用户 ID、IP 出站/代理模式与本地 Bot API 等本机接入配置。"},
    {"id": "web_access", "label": "Web 端口、登录密码与访问控制", "paths": (), "part": True, "sensitive": True,
     "description": "Web 监听端口、开关、公网地址、登录密码、会话密钥、2FA 与 IP 访问规则。"},
    {"id": "security_logs", "label": "访问记录与通道死信", "paths": (), "part": True, "sensitive": True,
     "description": "未授权访问记录、客户端历史、安全事件与通道死信。"},
    {"id": "runtime_state", "label": "运行队列与登录会话", "paths": (), "part": True,
     "advanced": True, "sensitive": True,
     "description": "待发送队列、CLI 同步队列与当前 Web 登录会话；恢复会清掉当前登录态并可能重发旧消息，默认不选。"},
    {"id": "env", "label": "完整环境文件 .env（高级）", "paths": (".env",), "sensitive": True,
     "advanced": True,
     "conflicts": ("ai_providers", "integration_keys", "mcp_and_agent", "bot_connection", "web_access",
                   "secrets", "ai_config", "app_settings"),
     "description": "整份替换 .env；与独立环境配置选项互斥。"},
    {"id": "database", "label": "完整数据库（高级）", "paths": ("xgent_memory.db",), "sensitive": True,
     "advanced": True,
     "conflicts": ("ai_providers", "integration_keys", "mcp_and_agent", "bot_connection", "web_access",
                   "conversation_history", "prompts", "tasks", "usage_statistics", "security_logs", "runtime_state",
                   "secrets", "ai_config", "app_settings"),
     "description": "整库替换，包含所有配置、密钥、对话、任务和统计；与独立数据库分类互斥。"},
)
CATEGORY_MAP = {item["id"]: item for item in CATEGORIES}

# Legacy v2/v1 categories retained ONLY for verifying and transparently upgrading old archives.
LEGACY_PART_CATEGORIES = ("secrets", "ai_config", "app_settings")
LEGACY_CATEGORY_EXPANSION = {
    "secrets": ("ai_providers", "integration_keys", "bot_connection", "web_access"),
    "ai_config": ("ai_providers",),
    "app_settings": ("mcp_and_agent", "bot_connection", "web_access"),
}
ARCHIVE_CATEGORY_MAP = {
    **CATEGORY_MAP,
    "server_assets": {"id": "server_assets", "label": "服务器资产配置", "paths": ("server_assets",), "sensitive": True},
    "secrets": {"id": "secrets", "label": "密钥与登录凭据（旧版分类）", "paths": (), "part": True, "sensitive": True},
    "ai_config": {"id": "ai_config", "label": "AI 与模型配置（旧版分类）", "paths": (), "part": True},
    "app_settings": {"id": "app_settings", "label": "应用与环境配置（旧版分类）", "paths": (), "part": True},
}

# Keep old CLI/full-archive semantics stable. Web defaults use independent parts.
DEFAULT_CATEGORIES = ("env", "database", "memory", "private_skills", "workspace",
                      "conversation_state", "uploads", "generated_media", "exports",
                      "attachment_versions", "settings")
RECOMMENDED_CATEGORIES = tuple(item["id"] for item in CATEGORIES
                               if not item.get("advanced") and item["id"] != "command_outputs")
PART_CATEGORIES = tuple(item["id"] for item in CATEGORIES if item.get("part"))
ENV_PART_CATEGORIES = ("ai_providers", "integration_keys", "mcp_and_agent", "bot_connection", "web_access")
WEB_IMPORT_DISABLED_CATEGORIES = ("bot_connection", "web_access", "runtime_state")
WEB_IMPORT_DISABLED_REASONS = {
    "bot_connection": "会覆盖本机 BOT_TOKEN、授权用户 ID 与网络代理模式，可能导致 Bot 冲突或出站异常；仅限服务器终端导入。",
    "web_access": "会覆盖 Web 监听端口、开关、登录密码、2FA 与 IP 规则，可能导致当前网页失联；仅限服务器终端导入。",
    "runtime_state": "会覆盖当前 Web 登录会话与待发送队列，导致当前网页掉线并可能重发旧消息；仅限服务器终端导入。",
}
PREVIEW_FILES = 200

# 7 disjoint top-level groups covering all 21 selectable categories.
# Both export and import expose groups AND individual sub-category toggles.
BACKUP_GROUPS = (
    {"id": "ai", "label": "AI 提供商与扩展密钥", "categories": ("ai_providers", "integration_keys"),
     "description": "AI 提供商地址、模型列表、API Key 及搜索/GitHub/MCP 扩展密钥；跨机可安全完整导入。"},
    {"id": "conversations", "label": "对话与记忆", "categories": ("conversation_history", "memory", "conversation_state"),
     "description": "对话消息、上下文记忆、分支、记忆文件和对话独立工作区。"},
    {"id": "capabilities", "label": "提示词、技能与偏好", "categories": ("prompts", "private_skills", "mcp_and_agent"),
     "description": "提示词、命令黑名单、私有技能、MCP 服务列表及 Agent / 外观偏好。"},
    {"id": "records", "label": "任务、用量与备份规则", "categories": ("tasks", "usage_statistics", "settings"),
     "description": "定时任务、执行记录、Token 统计及备份规则与路径映射。"},
    {"id": "files", "label": "工作区与附件",
     "categories": ("workspace", "uploads", "generated_media", "exports", "attachment_versions", "command_outputs"),
     "description": "工作区、上传附件、生成媒体、历史导出、附件版本及命令完整输出（命令输出默认不选）。"},
    {"id": "instance_access", "label": "本机部署与接入凭据", "categories": ("bot_connection", "web_access"),
     "description": "绑定当前服务器的 Bot 连接、代理模式、Web 端口与登录鉴权；支持备份导出，网页导入锁定不可选。"},
    {"id": "runtime_audit", "label": "安全日志与运行状态", "categories": ("security_logs", "runtime_state"),
     "description": "安全访问记录、通道死信及运行队列/登录会话（运行状态默认不选且仅限终端导入）。"},
)


def expand_legacy_categories(categories):
    """Expand retired v2 part IDs into their new v3 equivalents, preserving order."""
    expanded = []
    seen = set()
    for item in categories:
        targets = LEGACY_CATEGORY_EXPANSION.get(item, (item,))
        for key in targets:
            if key not in seen:
                seen.add(key)
                expanded.append(key)
    return expanded


def selected_groups(categories):
    selected = set(expand_legacy_categories(categories))
    for key in ("env", "database"):
        if key in selected:
            selected.update(
                item for item in CATEGORY_MAP[key]["conflicts"]
                if item in CATEGORY_MAP and item != "runtime_state"
            )
    return [group["id"] for group in BACKUP_GROUPS if selected.intersection(group["categories"])]


def group_catalog_specs():
    """Static backup group metadata (zero disk/DB I/O) for instant initial UI paint."""
    return [
        {
            **spec,
            "categories": list(spec["categories"]),
            "sensitive": any(CATEGORY_MAP[k].get("sensitive") for k in spec["categories"]),
            "web_import_disabled": all(k in WEB_IMPORT_DISABLED_CATEGORIES for k in spec["categories"]),
            "paths": list(dict.fromkeys(p for k in spec["categories"] for p in CATEGORY_MAP[k].get("paths", ()))),
        }
        for spec in BACKUP_GROUPS
    ]


def category_catalog_specs():
    """Static selectable category metadata (zero disk/DB I/O) for instant initial UI paint."""
    return [
        {
            "id": item["id"],
            "label": item["label"],
            "description": item.get("description", ""),
            "sensitive": bool(item.get("sensitive")),
            "advanced": bool(item.get("advanced")),
            "part": bool(item.get("part")),
            "paths": list(item.get("paths", ())),
            "web_import_disabled": item["id"] in WEB_IMPORT_DISABLED_CATEGORIES,
            "web_import_disabled_reason": WEB_IMPORT_DISABLED_REASONS.get(item["id"], ""),
        }
        for item in CATEGORIES
        if item["id"] not in ("env", "database")
    ]


def category_label_map():
    return {item["id"]: item["label"] for item in CATEGORIES}


def grouped_inventory(rows, selected=(), *, importing=False):
    by_id = {row["id"]: row for row in rows}
    expanded_selected = set(expand_legacy_categories(selected))
    for key in ("env", "database"):
        if key in expanded_selected:
            expanded_selected.update(
                item for item in CATEGORY_MAP[key]["conflicts"]
                if item in CATEGORY_MAP and item != "runtime_state"
            )
    choices = set(selected_groups(selected))
    result = []
    for spec in BACKUP_GROUPS:
        members = [by_id[key] for key in spec["categories"] if key in by_id
                   and (not importing or by_id[key].get("available", True))]
        if importing and not members:
            continue
        selected_members = [row for row in members if row["id"] in expanded_selected]
        files = [file for row in members for file in row.get("files", ())]
        group = {
            **spec,
            "categories": [row["id"] for row in members],
            "selected_categories": [row["id"] for row in selected_members],
            "selected": spec["id"] in choices,
            "all_selected": bool(members) and len(selected_members) == len(members),
            "partial": 0 < len(selected_members) < len(members),
            "sensitive": any(row.get("sensitive") for row in members),
            "web_import_disabled": bool(members) and all(row["id"] in WEB_IMPORT_DISABLED_CATEGORIES for row in members),
            "files": files[:PREVIEW_FILES],
            "files_truncated": len(files) > PREVIEW_FILES or any(row.get("files_truncated") for row in members),
            "size_is_estimate": any(row.get("size_is_estimate") for row in members),
            "selected_size": sum(row.get("size", 0) for row in selected_members),
            "selected_file_count": sum(row.get("file_count", 0) for row in selected_members),
        }
        for key in ("size", "file_count", "current_size", "current_file_count"):
            group[key] = sum(row.get(key, 0) for row in members)
        for key in ("item_count", "current_item_count"):
            if any(key in row for row in members):
                group[key] = sum(row.get(key, 0) for row in members)
        for key in ("paths", "replace_paths", "entry_names"):
            group[key] = list(dict.fromkeys(value for row in members for value in row.get(key, ())))
        result.append(group)
    return result


def normalize_categories(value=None, outputs=False, *, for_restore=False):
    if value is None:
        return list(DEFAULT_CATEGORIES) + (["command_outputs"] if outputs else [])
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("请至少选择一种需要压缩的数据类型")
    registry = ARCHIVE_CATEGORY_MAP if for_restore else CATEGORY_MAP
    if any(not isinstance(item, str) or item not in registry for item in value):
        raise ValueError("包含未知的数据类型")
    if len(value) != len(set(value)):
        raise ValueError("数据类型不能重复")
    return [key for key in registry if key in value]


def category_for(name):
    if name.startswith("backup_parts/") and name.endswith(".jsonl"):
        category = name[len("backup_parts/"):-len(".jsonl")]
        if category in PART_CATEGORIES or category in LEGACY_PART_CATEGORIES:
            return category
    for item in ARCHIVE_CATEGORY_MAP.values():
        if any(name == prefix or name.startswith(prefix + "/") for prefix in item["paths"]):
            return item["id"]
    raise ValueError("不支持的数据路径：" + name)


def inventory(entries, selected):
    rows = {item["id"]: {**item, "selected": item["id"] in selected,
            "size": 0, "file_count": 0, "files": []} for item in CATEGORIES}
    for name, source in entries:
        row = rows[category_for(name)]
        size = source.stat().st_size
        row["size"] += size
        row["file_count"] += 1
        if len(row["files"]) < PREVIEW_FILES:
            row["files"].append({"name": name, "size": size})
    for row in rows.values():
        row["files_truncated"] = row["file_count"] > len(row["files"])
    return list(rows.values())


def manifest_categories(manifest):
    if manifest.get("version") == 2:
        return normalize_categories(manifest.get("categories"), for_restore=True)
    selected = normalize_categories(outputs=manifest.get("include_command_outputs", False))
    if manifest.get("include_prompts") is True:
        selected.append("prompts")
    if manifest.get("include_environment") is False and "env" in selected:
        selected.remove("env")
    if any(name == "server_assets" or name.startswith("server_assets/") for name in manifest.get("files", ())):
        selected.append("server_assets")
    return selected


def replacement_paths(categories):
    names = [name for category in categories for name in ARCHIVE_CATEGORY_MAP[category]["paths"]]
    if "database" in categories:
        names += ["bot_memory.db"]
        names += [name + suffix for name in ("xgent_memory.db", "bot_memory.db")
                  for suffix in ("-wal", "-shm", "-journal")]
    return names


def validate_independent_selection(categories, *, for_restore=False):
    selected = normalize_categories(categories, for_restore=for_restore)
    for key in selected:
        conflicts = set(ARCHIVE_CATEGORY_MAP[key].get("conflicts", ())) & set(selected)
        if conflicts:
            raise ValueError(CATEGORY_MAP[key]["label"] + "不能与独立分类同时选择，请选择整份恢复或独立分类。")
    return selected
