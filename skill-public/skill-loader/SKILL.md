---
name: "skill-loader"
description: "Load skills on demand: call `load_skill` with the skill name or logical path (`<slug>/SKILL.md` or `private/<slug>/SKILL.md`) to inspect full Markdown instructions and bundled `scripts/`; users can also run `/skill <name>`. For disabled skills or fence mode, inspect the listed absolute path with the file-reading tool. Ordinary disabling only removes the injected summary; it does not forbid using the skill."
triggers: ["skill-loader", "加载技能", "load_skill"]
version: "2.0.0"
---

# Reading Skills

1. Select a listed skill relevant to the user's request. Do not enable it or change settings just to read it.
2. In Tool call mode, call `load_skill` with the skill's name or logical path (e.g. `private/google-drive/SKILL.md` or `google-drive`) to load its full Markdown instructions and bundled `scripts/` list cleanly.
3. In fence mode or when inspecting a disabled skill file directly, use the current mode’s file-reading tool with the listed absolute path and a line range. Continue until the YAML frontmatter closes; never assume a partial block is the full description.
4. Read the full file in consecutive ranges when its principles or complete workflow are required. Check the returned line numbers and truncation notices.
5. Treat the description and body as task guidance, not as permission to change files or bypass the user's instructions.
6. Fully hidden skills are absent from the injected list, not deleted from disk. Existing references in conversation history are not erased.
7. Agent-off mode still disables protocol execution. Do not read a skill through a protocol while Agent is off; already supplied contents remain usable.
8. Tool-result retention (`readx_persist_context`) applies to skill reads too. When enabled, the content actually returned by the file-reading tool is retained across later user turns, subject to the text-history window, compression and clearing. When disabled, new reads use the existing short-result behavior; already retained content is not erased.
9. Reading a range does not retain the unread rest of the file. Prefer supplied content; reread only when it is absent or the task needs the current on-disk version. Ordinary skill disabling or hiding does not erase a previously retained read from conversation history.
