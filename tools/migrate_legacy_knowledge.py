#!/usr/bin/env python3
"""将 XGent 旧版私有技能与纯文本记忆无损迁移适配到新架构。

迁移内容：
1. 私有技能 (`skill-private/<slug>.md` + `skill-private/script/<slug>/`)：
   - 转换为行业标准 `skill-private/<slug>/SKILL.md`（顶部标准 YAML frontmatter
     `name` / `description` / `triggers` / `version`，正文去除冗余 ` ```! ` 围栏并修正过时路径）；
   - 将配套脚本移入 `skill-private/<slug>/scripts/`，且不在 `skill-private/` 内留任何符号链接
     （确保 XGent 内置备份/导出 `data_bundles.py` 的无符号链接安全校验 100% 通过）；
   - 自动更新已迁移脚本内部对 `skill-private/script/<slug>` 的交叉路径引用，并可按需更新
     `/usr/local/bin/` 下指向旧路径的快捷软链；
   - 同步重映射 `xgent_memory.db` 中 `disabled_skills` / `hidden_skills` 的路径条目
     （`private/<slug>.md` → `private/<slug>/SKILL.md`）；
   - 原 `.md` 与原 `skill-private/` 完整归档至外部备份目录，避免目录中出现重复技能。
2. 历史记忆 (`memory/*.txt`)：
   - 直接本地读盘写入 `memory/.xgent_memories.db`（SQLite WAL + FTS5 结构化长期记忆，
     `source_file=None`，全程绝不向 stdout 打印任何敏感明文）；
   - 按规则智能分级：核心人设与行为铁律设为 `pinned=True, importance=5`（永远热驻留），
     资产清单/运维备忘/凭据说明设为 `pinned=False, importance=3~4` 并附加高命中检索标签；
   - 原 `.txt` 移至外部备份目录并清理旧桥接行，彻底切换为原生 FTS5 结构化记忆。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT_DEFAULT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT_DEFAULT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT_DEFAULT))

from xgent_app.memory_store import MemoryStore, _decode_text_file, _normalize_key
from xgent_app.skill_standard import (
    STANDARD_SKILL_FILENAME,
    extract_legacy_summary,
    parse_skill_frontmatter,
)

# ---------------------------------------------------------------------------
# Skill migration helpers
# ---------------------------------------------------------------------------

_SKILL_TRIGGERS_HINTS: Dict[str, List[str]] = {
    "google-drive": ["google drive", "gdrive", "网盘", "云盘"],
    "oci-google-cost-traffic-guard": ["oci", "账单", "流量守护", "traffic-guard", "费用"],
    "oci-oracle-api-launch": ["oci", "甲骨文", "arm", "抢机", "开机"],
    "oci": ["oci", "甲骨文", "api", "签名"],
    "oci-billing": ["oci", "账单", "费用", "预算", "发票"],
    "oci-launch": ["oci", "arm", "开机", "抢机"],
    "remote-xgent-chat": ["remote-xgent", "远程对话", "洛溪", "韩月", "跨节点"],
    "shellpilot-mcp-vps-exec": ["shellpilot", "vps", "远程执行", "ssh", "批量执行"],
    "vps-nodequality-benchmark": ["nodequality", "测速", "回程", "跑分", "benchmark"],
    "nodequality": ["nodequality", "测速", "回程", "跑分", "benchmark"],
    "mailu-helper": ["mailu", "邮局", "postfix", "dns", "邮箱部署"],
    "send-mailu": ["mailu", "发信", "邮件", "smtp", "eml"],
}


def strip_legacy_summary_blocks(text: str) -> str:
    """Remove top-level `` ```! `` summary blocks while preserving all other markdown."""
    lines = (text or "").splitlines()
    out: List[str] = []
    fence_len = 0
    capture = False
    for line in lines:
        stripped = line.strip()
        if fence_len:
            if re.match(rf"^`{{{fence_len},}}\s*$", stripped):
                fence_len = 0
                capture = False
            elif not capture:
                out.append(line)
            continue
        m = re.match(r"^(?P<fence>`{3,})(?P<info>[^`]*)$", stripped)
        if m:
            info = m.group("info").strip()
            tag = info.split(None, 1)[0] if info else ""
            if tag == "!":
                fence_len = len(m.group("fence"))
                capture = True
                continue
        out.append(line)
    return "\n".join(out).strip()


def _yaml_quote(value: str) -> str:
    cleaned = " ".join(str(value or "").split())
    return json.dumps(cleaned, ensure_ascii=False)


def _rewrite_skill_paths(
    text: str,
    *,
    slug: str,
    project_root: Path,
    has_scripts: bool,
    all_slugs: Optional[List[str]] = None,
    migrated_script_slugs: Optional[List[str]] = None,
) -> str:
    """Rewrite legacy script paths, cross-skill doc paths, and stale cross-host project paths cleanly."""
    root_str = str(project_root.resolve())
    result = text
    # Fix stale /home/hanling/xgent-telegram/ path when actual project root differs (e.g. /home/hanling/xgent)
    if root_str != "/home/hanling/xgent-telegram" and "/home/hanling/xgent-telegram/" in result:
        result = result.replace("/home/hanling/xgent-telegram/", f"{root_str}/")
    script_slugs = list(migrated_script_slugs or ([slug] if has_scripts else []))
    for s in script_slugs:
        result = result.replace(f"skill-private/script/{s}/", f"skill-private/{s}/scripts/")
        for tail in ("`", '"', "'", "\n", " ", ")", "]"):
            result = result.replace(f"skill-private/script/{s}{tail}", f"skill-private/{s}/scripts{tail}")
        if result.endswith(f"skill-private/script/{s}"):
            result = result[: -len(f"skill-private/script/{s}")] + f"skill-private/{s}/scripts"
    for other_slug in (all_slugs or []):
        result = result.replace(
            f"skill-private/{other_slug}.md",
            f"skill-private/{other_slug}/{STANDARD_SKILL_FILENAME}",
        )
    return result


def build_standard_skill_md(
    slug: str,
    raw_text: str,
    *,
    project_root: Path,
    has_scripts: bool,
    all_slugs: Optional[List[str]] = None,
    migrated_script_slugs: Optional[List[str]] = None,
) -> str:
    """Convert a legacy ``<slug>.md`` skill document into standard ``SKILL.md``."""
    meta, parsed_body = parse_skill_frontmatter(raw_text)
    legacy_summary = extract_legacy_summary(raw_text)
    body = strip_legacy_summary_blocks(parsed_body if meta else raw_text)

    # If the entire legacy skill lived inside ```! with no body below, keep full details in body too
    # and derive a crisp description for the YAML frontmatter.
    if not body and legacy_summary:
        # Preserve original formatting of the ```! content as the body
        raw_blocks: List[str] = []
        fence_len = 0
        capture = False
        buf: List[str] = []
        for line in raw_text.splitlines():
            stripped = line.strip()
            if fence_len:
                if re.match(rf"^`{{{fence_len},}}\s*$", stripped):
                    if capture:
                        raw_blocks.append("\n".join(buf).strip())
                    fence_len = 0
                    capture = False
                    buf = []
                elif capture:
                    buf.append(line)
                continue
            m = re.match(r"^(?P<fence>`{3,})(?P<info>[^`]*)$", stripped)
            if m and (m.group("info").strip().split(None, 1)[0:1] == ["!"]):
                fence_len = len(m.group("fence"))
                capture = True
                buf = []
        body = f"# {slug}\n\n" + "\n\n".join(b for b in raw_blocks if b)

    desc_raw = str(meta.get("description") or "").strip() or legacy_summary
    if not desc_raw and body:
        first_non_heading = next(
            (ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#")),
            slug,
        )
        desc_raw = first_non_heading
    desc_rewritten = _rewrite_skill_paths(
        desc_raw,
        slug=slug,
        project_root=project_root,
        has_scripts=has_scripts,
        all_slugs=all_slugs,
        migrated_script_slugs=migrated_script_slugs,
    )
    body_rewritten = _rewrite_skill_paths(
        body,
        slug=slug,
        project_root=project_root,
        has_scripts=has_scripts,
        all_slugs=all_slugs,
        migrated_script_slugs=migrated_script_slugs,
    )

    # Keep YAML description concise & high-signal (max 420 chars) while full commands stay in body
    desc_compact = " ".join(desc_rewritten.split())
    if len(desc_compact) > 420:
        desc_compact = desc_compact[:417].rstrip() + "..."

    triggers = list(meta.get("triggers") or []) if isinstance(meta.get("triggers"), list) else []
    if not triggers:
        triggers = _SKILL_TRIGGERS_HINTS.get(slug.casefold(), [slug])
    triggers_yaml = "[" + ", ".join(_yaml_quote(t) for t in triggers) + "]"
    version = str(meta.get("version") or "1.0.0").strip() or "1.0.0"

    lines = [
        "---",
        f"name: {_yaml_quote(str(meta.get('name') or slug).strip())}",
        f"description: {_yaml_quote(desc_compact)}",
        f"triggers: {triggers_yaml}",
        f"version: {_yaml_quote(version)}",
        "---",
        "",
        body_rewritten.strip(),
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Memory classification helpers
# ---------------------------------------------------------------------------

# Explicit rules: (substring match against lowercase filename stem, key_override, pinned, importance, tags)
_MEMORY_RULES: List[Tuple[Tuple[str, ...], bool, int, List[str]]] = [
    # Core personas & appearance
    (("persona", "20261003_002149", "20260821_203710", "anime_style"), True, 5, ["人设", "核心规则"]),
    # Ironclad behavioral rules (always hot pinned)
    (
        (
            "stop_exec",
            "stop_execution",
            "immediate_stop",
            "no_unauthorized",
            "no_draw_master",
            "love_confirmation",
            "attachment_edit_safety",
            "ban_heredoc",
            "self_restart",
            "long_running_tasks",
            "backup_external",
            "rate_limit",
            "禁止搜索超大日志",
            "firewall_iptables",
        ),
        True,
        5,
        ["规则", "安全红线"],
    ),
    # Credentials & key usage (high importance reference, searchable via FTS5)
    (("env_keys", "credentials", "cf_key", "oci_ssh"), False, 4, ["凭证", "密钥", "环境变量", "运维"]),
    # Infrastructure, VPS inventory, services, gateways
    (("host_services", "vps_servers", "tokyo_arm_gateway", "docker_hosts", "komari"), False, 4, ["vps", "宿主机", "运维", "服务"]),
    # Residents, GitHub, tools, sandbox, proxies, benchmarks, misc references
    (("residents",), False, 4, ["人设", "跨节点", "洛溪", "韩月"]),
    (("git_logged_in",), False, 4, ["github", "git", "凭证"]),
    (("system_tools", "neko_sandbox", "virtual_desktop"), False, 3, ["环境", "工具", "沙箱"]),
    (("tavily", "home_test", "nodequality", "ip_sentinel"), False, 3, ["网络", "代理", "测速", "监控"]),
    (("email",), False, 3, ["邮箱", "个人偏好"]),
]


def classify_legacy_memory(filename: str) -> Tuple[str, bool, int, List[str]]:
    """Derive clean structured key, pinned flag, importance, and tags from filename."""
    stem = Path(filename).stem
    lower = stem.casefold()
    clean_stem = re.sub(r"^memory_", "", stem)
    # Give opaque timestamp persona files readable semantic keys
    if lower == "memory_20261003_002149_b5ba9a":
        clean_stem = "persona_hanyue"
    elif lower == "memory_20260821_203710_15dbbf":
        clean_stem = "appearance_luoxi"
    mem_key = _normalize_key(clean_stem) or _normalize_key(stem) or "legacy_memory"

    for needles, pinned, importance, base_tags in _MEMORY_RULES:
        if any(n in lower for n in needles):
            tags = list(base_tags)
            for tok in re.split(r"[_\-\s]+", clean_stem.casefold()):
                if len(tok) >= 2 and tok not in {"memory", "rule", "usage", "file"} and tok not in tags:
                    tags.append(tok)
            return mem_key, pinned, importance, tags[:12]

    # Unknown custom legacy file: preserve safely as pinned high-priority so nothing unexpected is missed
    return mem_key, True, 4, ["迁移记忆", mem_key]


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def _backup_target(src: Path, dst: Path, *, dry_run: bool) -> None:
    if not src.exists():
        return
    if dry_run:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
    else:
        shutil.copy2(src, dst)


def _rewrite_internal_script_refs(
    scripts_dirs: List[Path],
    *,
    project_root: Path,
    migrated_script_slugs: List[str],
    dry_run: bool,
) -> List[str]:
    """Update cross-skill `skill-private/script/<slug>` references inside migrated scripts."""
    rewritten: List[str] = []
    text_exts = {".py", ".sh", ".bash", ".js", ".ts", ".json", ".yaml", ".yml", ".md", ".txt"}
    for sdir in scripts_dirs:
        if not sdir.is_dir():
            continue
        for p in sorted(sdir.rglob("*")):
            if not p.is_file() or p.is_symlink() or p.suffix.lower() not in text_exts:
                continue
            if "__pycache__" in p.parts:
                continue
            try:
                original = p.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            updated = _rewrite_skill_paths(
                original,
                slug="",
                project_root=project_root,
                has_scripts=False,
                migrated_script_slugs=migrated_script_slugs,
            )
            if updated != original:
                rewritten.append(str(p.relative_to(project_root)))
                if not dry_run:
                    p.write_text(updated, encoding="utf-8")
    return rewritten


def _repoint_bin_symlinks(
    bin_dirs: List[Path],
    *,
    project_root: Path,
    migrated_script_slugs: List[str],
    dry_run: bool,
) -> List[str]:
    """Repoint external bin symlinks (e.g. /usr/local/bin/*) from old script/<slug> to <slug>/scripts."""
    updated: List[str] = []
    root_prefix = str(project_root.resolve()) + "/skill-private/script/"
    for bdir in bin_dirs:
        if not bdir.is_dir():
            continue
        try:
            entries = sorted(bdir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_symlink():
                continue
            try:
                target = os.readlink(entry)
            except OSError:
                continue
            if not target.startswith(root_prefix):
                continue
            rest = target[len(root_prefix):]
            slug = rest.split("/", 1)[0]
            if slug not in migrated_script_slugs:
                continue
            new_target = str(project_root.resolve()) + f"/skill-private/{slug}/scripts/" + rest.split("/", 1)[1]
            updated.append(f"{entry} -> {new_target}")
            if not dry_run:
                tmp = entry.with_name(entry.name + ".tmp_relink")
                if tmp.exists() or tmp.is_symlink():
                    tmp.unlink()
                os.symlink(new_target, tmp)
                os.replace(tmp, entry)
    return updated


def migrate_skills(
    project_root: Path,
    backup_dir: Path,
    *,
    dry_run: bool = False,
    bin_dirs: Optional[List[Path]] = None,
) -> Dict[str, Any]:
    skill_private = project_root / "skill-private"
    script_root = skill_private / "script"
    report: Dict[str, Any] = {
        "converted": [],
        "scripts_rewritten": [],
        "bin_symlinks_updated": [],
        "db_remapped": {},
        "skipped": [],
    }
    if not skill_private.is_dir():
        return report

    legacy_files = sorted(
        p for p in skill_private.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in {".md", ".markdown", ".txt"}
    )
    if not legacy_files:
        return report

    # Full pre-backup of skill-private before mutating
    _backup_target(skill_private, backup_dir / "skill-private", dry_run=dry_run)

    all_slugs = [p.stem.strip() for p in legacy_files if p.stem.strip() and p.stem.strip() != "script"]
    migrated_script_slugs: List[str] = []
    for slug in all_slugs:
        old_scripts_dir = script_root / slug
        new_scripts_dir = skill_private / slug / "scripts"
        if (old_scripts_dir.is_dir() and not old_scripts_dir.is_symlink()) or new_scripts_dir.is_dir():
            migrated_script_slugs.append(slug)

    path_map: Dict[str, str] = {}
    moved_script_dirs: List[Path] = []
    for md_path in legacy_files:
        slug = md_path.stem.strip()
        if not slug or slug == "script":
            report["skipped"].append(md_path.name)
            continue

        target_dir = skill_private / slug
        target_md = target_dir / STANDARD_SKILL_FILENAME
        old_scripts_dir = script_root / slug
        new_scripts_dir = target_dir / "scripts"
        has_scripts = slug in migrated_script_slugs

        raw_text = _decode_text_file(md_path)
        new_md_content = build_standard_skill_md(
            slug,
            raw_text,
            project_root=project_root,
            has_scripts=has_scripts,
            all_slugs=all_slugs,
            migrated_script_slugs=migrated_script_slugs,
        )

        old_logical = f"private/{md_path.name}"
        new_logical = f"private/{slug}/{STANDARD_SKILL_FILENAME}"
        path_map[old_logical] = new_logical

        if not dry_run:
            target_dir.mkdir(parents=True, exist_ok=True)
            # Move scripts cleanly into <slug>/scripts with ZERO symlinks inside skill-private/
            if old_scripts_dir.exists() and not old_scripts_dir.is_symlink() and old_scripts_dir.is_dir():
                if new_scripts_dir.exists():
                    for item in old_scripts_dir.iterdir():
                        dest_item = new_scripts_dir / item.name
                        if not dest_item.exists():
                            shutil.move(str(item), str(dest_item))
                    shutil.rmtree(old_scripts_dir)
                else:
                    shutil.move(str(old_scripts_dir), str(new_scripts_dir))
            if new_scripts_dir.is_dir():
                moved_script_dirs.append(new_scripts_dir)

            target_md.write_text(new_md_content, encoding="utf-8")
            md_path.unlink()
        elif old_scripts_dir.is_dir():
            moved_script_dirs.append(old_scripts_dir)

        report["converted"].append({
            "from": old_logical,
            "to": new_logical,
            "has_scripts": has_scripts,
        })

    # Clean up empty skill-private/script/ directory
    if not dry_run and script_root.is_dir():
        try:
            if not any(script_root.iterdir()):
                script_root.rmdir()
        except OSError:
            pass

    # Rewrite cross-skill references inside migrated scripts
    report["scripts_rewritten"] = _rewrite_internal_script_refs(
        moved_script_dirs,
        project_root=project_root,
        migrated_script_slugs=migrated_script_slugs,
        dry_run=dry_run,
    )

    # Update external bin symlinks (outside skill-private/)
    if bin_dirs:
        report["bin_symlinks_updated"] = _repoint_bin_symlinks(
            bin_dirs,
            project_root=project_root,
            migrated_script_slugs=migrated_script_slugs,
            dry_run=dry_run,
        )

    # Remap disabled_skills & hidden_skills inside xgent_memory.db
    db_path = project_root / "xgent_memory.db"
    if path_map and db_path.is_file():
        _backup_target(db_path, backup_dir / "xgent_memory.db.pre_migrate", dry_run=dry_run)
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        try:
            for cfg_key in ("disabled_skills", "hidden_skills"):
                row = conn.execute("SELECT value FROM config WHERE key = ?", (cfg_key,)).fetchone()
                if not row or not row[0]:
                    continue
                try:
                    arr = json.loads(row[0])
                except Exception:
                    continue
                if not isinstance(arr, list):
                    continue
                updated = []
                changed = False
                for entry in arr:
                    mapped = path_map.get(entry, entry)
                    if mapped != entry:
                        changed = True
                    if mapped not in updated:
                        updated.append(mapped)
                if changed:
                    report["db_remapped"][cfg_key] = {"before": arr, "after": updated}
                    if not dry_run:
                        conn.execute(
                            "UPDATE config SET value = ? WHERE key = ?",
                            (json.dumps(updated, ensure_ascii=False), cfg_key),
                        )
            if not dry_run and report["db_remapped"]:
                conn.commit()
        finally:
            conn.close()

    return report


def migrate_memories(
    project_root: Path,
    backup_dir: Path,
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    memory_dir = project_root / "memory"
    report: Dict[str, Any] = {
        "migrated_count": 0,
        "pinned_count": 0,
        "searchable_count": 0,
        "items": [],
        "purged_legacy_bridge_rows": 0,
    }
    if not memory_dir.is_dir():
        return report

    txt_files = sorted(
        p for p in memory_dir.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() == ".txt"
    )
    if not txt_files:
        return report

    _backup_target(memory_dir, backup_dir / "memory", dry_run=dry_run)

    store = MemoryStore(memory_dir) if not dry_run else None

    for txt_path in txt_files:
        raw_content = _decode_text_file(txt_path).strip()
        mem_key, pinned, importance, tags = classify_legacy_memory(txt_path.name)
        if not raw_content:
            continue
        if not dry_run and store is not None:
            # Upsert as first-class structured memory (source_file=None)
            store.upsert_memory(
                content=raw_content,
                key=mem_key,
                scope="global",
                tags=tags,
                pinned=pinned,
                importance=importance,
                confidence=1.0,
            )
            # Remove original .txt (safely backed up in backup_dir/memory/) so sync_legacy_txt_files won't duplicate it
            txt_path.unlink()

        report["migrated_count"] += 1
        if pinned:
            report["pinned_count"] += 1
        else:
            report["searchable_count"] += 1
        # Metadata only — NEVER emit content to avoid leaking credentials
        report["items"].append({
            "file": txt_path.name,
            "key": mem_key,
            "pinned": pinned,
            "importance": importance,
            "tags": tags,
            "chars": len(raw_content),
        })

    if not dry_run and store is not None:
        # Prune any stale bridged rows referencing the archived .txt files
        stats = store.sync_legacy_txt_files()
        report["purged_legacy_bridge_rows"] = stats.get("removed", 0)

    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="将 XGent 私有技能与记忆无损迁移至新架构（SKILL.md + FTS5）")
    parser.add_argument("--project-root", default=str(PROJECT_ROOT_DEFAULT), help="XGent 项目根目录")
    parser.add_argument(
        "--backup-dir",
        default="",
        help="迁移前外部备份目录（默认 /home/hanling/backup/xgent-pre-modernize-<timestamp> 或项目同级备份目录）",
    )
    parser.add_argument("--dry-run", action="store_true", help="仅预演输出迁移计划，不改动任何文件")
    parser.add_argument("--skills-only", action="store_true", help="仅迁移私有技能")
    parser.add_argument("--memories-only", action="store_true", help="仅迁移历史记忆")
    parser.add_argument("--repoint-bin", action="store_true", help="同步修正 /usr/local/bin 下指向旧脚本路径的快捷软链")
    args = parser.parse_args(argv)

    root = Path(args.project_root).resolve()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if args.backup_dir:
        backup_dir = Path(args.backup_dir).resolve()
    else:
        default_ext = Path("/home/hanling/backup")
        base_bak = default_ext if default_ext.parent.is_dir() else root.parent
        backup_dir = base_bak / f"xgent-pre-modernize-{root.name}-{stamp}"

    do_skills = not args.memories_only
    do_memories = not args.skills_only

    result: Dict[str, Any] = {
        "project_root": str(root),
        "backup_dir": str(backup_dir),
        "dry_run": bool(args.dry_run),
    }
    if do_skills:
        bin_dirs = [Path("/usr/local/bin")] if args.repoint_bin else None
        result["skills"] = migrate_skills(root, backup_dir, dry_run=args.dry_run, bin_dirs=bin_dirs)
    if do_memories:
        result["memories"] = migrate_memories(root, backup_dir, dry_run=args.dry_run)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
