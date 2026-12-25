"""Open Agent Skills (``<skill>/SKILL.md``) standard discovery & loader.

All XGent skills use the standard self-contained package layout:
``<root>/<skill-slug>/SKILL.md`` with YAML frontmatter (``name``, ``description``,
``allowed-tools`` / ``allowed_tools``, ``triggers``, ``version``) plus co-located
``scripts/`` and ``references/`` subdirectories.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

STANDARD_SKILL_FILENAME = "SKILL.md"
_FRONTMATTER_RE = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


def _read_text(path: Path) -> str:
    for enc in ("utf-8", "gbk"):
        try:
            return path.read_text(encoding=enc)
        except UnicodeDecodeError:
            continue
        except OSError:
            return ""
    return ""


def parse_skill_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    """Parse YAML frontmatter from a ``SKILL.md`` document.

    Returns ``(metadata_dict, markdown_body)``. Never raises on malformed YAML.
    """
    match = _FRONTMATTER_RE.match(text or "")
    if not match:
        return {}, (text or "").strip()
    raw_yaml = match.group(1)
    body = text[match.end():].strip()
    meta: Dict[str, Any] = {}
    if yaml is not None:
        try:
            parsed = yaml.safe_load(raw_yaml)
            if isinstance(parsed, dict):
                meta = parsed
        except Exception:
            meta = {}
    else:
        for line in raw_yaml.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip().strip('"').strip("'")
    return meta, body


def _as_str_list(val: Any) -> List[str]:
    if isinstance(val, str):
        return [s.strip() for s in re.split(r"[,\s]+", val) if s.strip()]
    if isinstance(val, list):
        return [str(v).strip() for v in val if str(v).strip()]
    return []


def _list_subfiles(directory: Path, limit: int = 30) -> List[str]:
    if not directory.is_dir():
        return []
    found: List[str] = []
    for root, dirs, files in os.walk(directory):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")
        for fn in sorted(files):
            if fn.startswith("."):
                continue
            found.append(str(Path(root) / fn))
            if len(found) >= limit:
                return found
    return found


@dataclass
class SkillDescriptor:
    logical_path: str
    name: str
    description: str
    source: str  # 'public' | 'private'
    format: str  # 'standard'
    abs_path: str
    root_dir: str
    allowed_tools: List[str] = field(default_factory=list)
    triggers: List[str] = field(default_factory=list)
    version: str = ""
    scripts: List[str] = field(default_factory=list)
    references: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "logical_path": self.logical_path,
            "name": self.name,
            "description": self.description,
            "source": self.source,
            "format": self.format,
            "abs_path": self.abs_path,
            "allowed_tools": list(self.allowed_tools),
            "triggers": list(self.triggers),
            "version": self.version,
            "scripts": list(self.scripts),
            "references": list(self.references),
        }


def discover_skills(skill_dirs: Sequence[Tuple[str | Path, str]]) -> List[SkillDescriptor]:
    """Discover standard ``<slug>/SKILL.md`` bundles across skill directories.

    ``skill_dirs`` is a sequence of ``(directory_path, prefix)`` pairs such as
    ``[(skill_public, ''), (skill_private, 'private/')]``.
    """
    descriptors: List[SkillDescriptor] = []
    seen_logical: set[str] = set()

    for raw_dir, prefix in skill_dirs:
        base = Path(raw_dir)
        if not base.is_dir():
            continue
        source = "private" if prefix.startswith("private/") else "public"
        try:
            entries = sorted(base.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue

        for entry in entries:
            if entry.name.startswith(".") or not entry.is_dir():
                continue
            skill_md = entry / STANDARD_SKILL_FILENAME
            if not skill_md.is_file():
                continue
            logical = f"{prefix}{entry.name}/{STANDARD_SKILL_FILENAME}"
            if logical in seen_logical:
                continue
            seen_logical.add(logical)
            raw = _read_text(skill_md)
            meta, body = parse_skill_frontmatter(raw)
            name = str(meta.get("name") or entry.name).strip()
            desc = str(meta.get("description") or "").strip()
            if not desc:
                first_line = next(
                    (ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#")),
                    "",
                )
                desc = first_line[:180] if first_line else "无简介"
            allowed = _as_str_list(meta.get("allowed-tools") or meta.get("allowed_tools"))
            triggers = _as_str_list(meta.get("triggers"))
            version = str(meta.get("version") or "").strip()
            descriptors.append(
                SkillDescriptor(
                    logical_path=logical,
                    name=name,
                    description=" ".join(desc.split()),
                    source=source,
                    format="standard",
                    abs_path=str(skill_md.resolve()),
                    root_dir=str(entry.resolve()),
                    allowed_tools=allowed,
                    triggers=triggers,
                    version=version,
                    scripts=_list_subfiles(entry / "scripts"),
                    references=_list_subfiles(entry / "references"),
                )
            )

    descriptors.sort(key=lambda d: d.logical_path.casefold())
    return descriptors


def load_skill_document(
    query: str,
    skill_dirs: Sequence[Tuple[str | Path, str]],
    *,
    disabled: Iterable[str] = (),
    hidden: Iterable[str] = (),
) -> Dict[str, Any]:
    """Load the full instructions and bundled resources of a skill by name or path."""
    target = str(query or "").strip()
    if not target:
        return {"success": False, "error": "请指定要加载的技能名称或路径。"}
    target_norm = target.lstrip("/").casefold()
    hidden_set = set(hidden)
    disabled_set = set(disabled)

    skills = discover_skills(skill_dirs)
    matched: Optional[SkillDescriptor] = None
    for s in skills:
        candidates = {
            s.logical_path.casefold(),
            s.name.casefold(),
            s.logical_path.removeprefix("private/").casefold(),
            s.logical_path.removesuffix(f"/{STANDARD_SKILL_FILENAME}").casefold(),
            s.logical_path.removeprefix("private/").removesuffix(f"/{STANDARD_SKILL_FILENAME}").casefold(),
        }
        if target_norm in candidates:
            matched = s
            break

    if matched is None or matched.logical_path in hidden_set:
        available = [s.name for s in skills if s.logical_path not in hidden_set]
        return {
            "success": False,
            "error": f"未找到可用技能 '{target}'。当前可用技能: {', '.join(available[:30]) or '(无)'}",
        }

    raw = _read_text(Path(matched.abs_path))
    _, body = parse_skill_frontmatter(raw)
    return {
        "success": True,
        "skill": matched.to_dict(),
        "disabled": matched.logical_path in disabled_set,
        "content": raw,
        "body": body,
    }


__all__ = [
    "STANDARD_SKILL_FILENAME",
    "SkillDescriptor",
    "discover_skills",
    "load_skill_document",
    "parse_skill_frontmatter",
]
