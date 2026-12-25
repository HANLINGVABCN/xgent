---
name: "skill-creator"
description: "Skill 制作指南：所有技能统一采用开放标准目录包 `<目录>/<名称>/SKILL.md`（顶部 YAML frontmatter 声明 name/description/triggers/version，配套脚本放同级 scripts/，参考资料放 references/）。私有技能建在 skill-private/<名称>/SKILL.md（不进 git、更新永不覆盖）；公有技能位于 skill-public/<名称>/SKILL.md。支持通过 load_skill 或 /skill <名称> 按需加载正文。"
triggers: ["skill-creator", "制作技能", "创建技能", "SKILL.md"]
version: "2.0.0"
---

# Skill 制作规范与指南

## 1. 标准目录结构
- **私有技能主文档**：`skill-private/<技能名称>/SKILL.md`（被 git 忽略，更新永不覆盖）
- **公有技能主文档**：`skill-public/<技能名称>/SKILL.md`（随仓库分发）
- **配套脚本**：`<技能目录>/scripts/`
- **参考资料**：`<技能目录>/references/`

## 2. YAML Frontmatter 规范
在 `SKILL.md` 顶部使用 `---` 声明元数据：

```markdown
---
name: "my-skill"
description: "一句话说明核心功能、触发条件与关键入口命令"
triggers: ["关键词1", "关键词2"]
version: "1.0.0"
---

# 技能标题

详细步骤、命令示例与排查手册写在这里。
```

- **索引与渐进式加载**：系统只将启用技能的 `name`、`description` 和绝对路径写入技能索引；未读取的正文不会自动占用日常上下文 Token。
- **按需加载**：Tool call 模式下调用 `load_skill`（或用户执行 `/skill <名称>`）拉取完整正文与 `scripts/` 清单；开启工具结果留存时，实际回传内容会进入后续提问，直至离开文本历史窗口、被压缩或清空。
- **按需启停**：每个 skill 默认启用。普通关闭只保留名字和绝对路径，可按需读取；开启“彻底隐藏”才从索引中移除。隐藏不删除文件，也不改变文件访问权限。

## 3. 编写法则
- **精炼 `description`**：一句话说清功能、核心命令与触发时机（建议控制在 150 字以内），细节放正文，避免膨胀每轮系统提示词。
- **区分数据根目录与工作目录**：私有技能一律建在 `<XGent 数据根目录>/skill-private/<名称>/SKILL.md`（不要建在用户项目文件夹或 `workspace/` 内）。由于对话默认在项目目录或 `workspace/` 运行，调用配套脚本时务必结合系统提示词给出的 `XGent 数据根目录` 拼接真实绝对路径（如 `python3 <XGent 数据根目录>/skill-private/<名称>/scripts/run.py`），不要假设当前 `pwd` 就是 XGent 根目录。
