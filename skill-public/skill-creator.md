```!
Skill 制作指南：新建私有技能首选开放标准目录包 `skill-private/<名称>/SKILL.md`（顶部 YAML frontmatter 写 `name` / `description` / `triggers`，配套脚本放 `skill-private/<名称>/scripts/`），同时兼容旧版 `skill-private/<名称>.md` + `skill-private/script/<名称>/` 与 ` ```! ` 简介块。`skill-private/` 被 git 忽略、更新永不被覆盖；`skill-public/` 随仓库分发。每个 skill 可在 TG `/skills` 或 Web 设置页单独启用/禁用，Tool call 模式通过 `load_skill` 或 `/skill <名称>` 按需加载完整正文。
```

# Skill 制作规范与指南

## 1. 首选格式：标准技能包（`<名称>/SKILL.md`）
- **目录结构**：
  - 私有技能主文档：`skill-private/<技能名称>/SKILL.md`（不进仓库、更新不覆盖）
  - 配套脚本：`skill-private/<技能名称>/scripts/`
  - 参考资料：`skill-private/<技能名称>/references/`
- **YAML Frontmatter**：在 `SKILL.md` 文件最开头用 `---` 声明 `name`、`description`（一句话核心功能与触发条件，进入日常技能索引）、可选 `triggers` 与 `version`；详细步骤、示例与排障手册写在下方 Markdown 正文中。
- **渐进式加载**：未读取的正文不会自动占用日常上下文 Token。Tool call 模式下优先使用 `load_skill`（或用户显式输入 `/skill <名称>`）按需拉取完整正文和脚本清单；开启工具结果留存时，实际回传内容会进入之后的用户提问，直至离开文本历史窗口、被压缩或清空。

## 2. 兼容格式（旧版 ` ```! ` 根级文档）
- 系统同样兼容旧版根级 `.md`、`.markdown`、`.txt` 文件（配套脚本位于 `script/<技能名称>/`），扫描文件中全部有效且闭合的 ` ```! ` 简介块并合并内容，不限于第一个；嵌套在其他代码围栏中的示例不作为简介。
- **按需启停**：每个 skill 默认启用。普通关闭只保留名字和绝对路径，可按需读取简介块和正文；开启“彻底隐藏”才从技能 Prompt 中移除该条目。隐藏不删除文件，也不改变文件访问权限。

## 3. 编写法则
- **简洁索引 + 按需正文**：`description`（或简介块）一句话说清核心功能、触发时机与常用入口；长篇手册与命令范例放正文。
- **路径保持可移植**：文档示例优先写相对项目根目录的路径（如 `skill-private/<名称>/scripts/run.sh`），不要写死某台机器的用户名目录。实际使用 read-x、file-x、edit-x、sendfile-x 或 grep-x 的路径参数时，须结合系统给出的当前运行目录转换成真实绝对路径；run-x 使用相对脚本路径前先切到真实项目根目录。

## 4. 目录规范
- 技能索引自动枚举以下两类结构：
  1. 标准目录包：`skill-public/<技能名称>/SKILL.md` 与 `skill-private/<技能名称>/SKILL.md`（配套脚本在同级 `scripts/` 目录）
  2. 旧版根级文件：`skill-public/<技能名称>.md` 与 `skill-private/<技能名称>.md`（配套脚本在 `script/<技能名称>/` 目录；`script/` 目录本身不是独立技能）
