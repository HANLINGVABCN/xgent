"""Safe file-backed editing of standard ``<slug>/SKILL.md`` skill packages.

Logical paths strictly follow ``<slug>/SKILL.md`` (public) or
``private/<slug>/SKILL.md`` (private). All UI mutations require a content
revision and cooperate through a cross-process lock independent of turns.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import os
import re
import shutil
import stat
import uuid
from pathlib import Path, PurePosixPath

from xgent_app.conversations import ExecutionFileLock
from xgent_app.skill_standard import STANDARD_SKILL_FILENAME, parse_skill_frontmatter

MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
_document_owner = contextvars.ContextVar('knowledge_document_owner', default=None)
_SLUG_RE = re.compile(r'^[A-Za-z0-9_\u4e00-\u9fff][A-Za-z0-9_.\-\u4e00-\u9fff]{0,63}$')
_RESERVED_NAMES = {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}


class DocumentError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@contextlib.asynccontextmanager
async def document_operation(database_path):
    key = str(Path(database_path).resolve())
    owner = (key, asyncio.current_task())
    if _document_owner.get() == owner:
        yield
        return
    lock = ExecutionFileLock(key + '.documents')
    deadline = asyncio.get_running_loop().time() + 10
    while not lock.acquire():
        if asyncio.get_running_loop().time() >= deadline:
            raise DocumentError('其他操作正在修改文档，请稍后重试。', 409)
        await asyncio.sleep(.03)
    token = _document_owner.set(owner)
    try:
        yield
    finally:
        _document_owner.reset(token)
        lock.release()


def _encoded(content):
    if not isinstance(content, str):
        raise DocumentError('文档内容必须是文本。')
    try:
        raw = content.encode('utf-8')
    except UnicodeEncodeError:
        raise DocumentError('文档包含无效的 Unicode 字符。') from None
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise DocumentError('文档不能超过 2 MiB；请使用文件工具处理更大的文件。', 413)
    return raw


def _revision(raw):
    return hashlib.sha256(raw).hexdigest()


def _decode(raw):
    for encoding in ('utf-8', 'gbk'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            pass
    raise DocumentError('文件不是有效的 UTF-8 或 GBK 文本文档。')


def _validate_slug(value: str) -> str:
    slug = str(value or '').strip()
    if not slug or slug in {'.', '..'} or not _SLUG_RE.fullmatch(slug):
        raise DocumentError('技能目录名只能包含字母、数字、中文、点、下划线或连字符，且长度不超过 64。')
    if slug.split('.')[0].rstrip(' .').upper() in _RESERVED_NAMES or slug.endswith(('.', ' ')):
        raise DocumentError('此技能名称为系统保留名称或格式无效。')
    return slug


class KnowledgeDocuments:
    def __init__(self, namespace):
        self.ns = namespace

    def _root_for(self, logical: str):
        if logical.startswith('private/'):
            return Path(self.ns['SKILL_PRIVATE_DIR']).resolve(), logical[len('private/'):]
        return Path(self.ns['SKILL_PUBLIC_DIR']).resolve(), logical

    @staticmethod
    def _inside(root: Path, candidate: Path) -> Path:
        root = root.resolve()
        if not candidate.is_absolute() or not candidate.resolve().is_relative_to(root) or candidate == root:
            raise DocumentError('文件路径越界，操作已拒绝。')
        current = candidate
        while current != root:
            if current.is_symlink():
                raise DocumentError('不允许通过符号链接读写文档。')
            current = current.parent
        return candidate

    def resolve(self, kind: str, logical: str, *, writable: bool = False):
        if kind != 'skills':
            raise DocumentError('仅支持标准 SKILL.md 技能包文档；长期记忆请通过结构化记忆接口管理。')
        if not isinstance(logical, str) or not logical or chr(92) in logical:
            raise DocumentError('无效的技能路径。')
        parts = PurePosixPath(logical).parts
        if str(PurePosixPath(logical)) != logical:
            raise DocumentError('请使用规范的技能相对路径。')
        if logical.startswith('/') or any(part in ('.', '..') or part.startswith('.') or ':' in part for part in parts):
            raise DocumentError('无效的技能路径。')
        root, relative = self._root_for(logical)
        rel_parts = PurePosixPath(relative).parts
        if len(rel_parts) != 2 or rel_parts[1] != STANDARD_SKILL_FILENAME:
            raise DocumentError('仅支持标准 <目录>/SKILL.md 技能包路径。')
        candidate = self._inside(root, root / relative)
        if not candidate.is_file():
            raise DocumentError('技能文件已不存在，请刷新列表。', 404)
        return root, candidate

    def read(self, kind: str, logical: str, *, full: bool = True):
        _, file = self.resolve(kind, logical)
        info = file.stat()
        if info.st_size > MAX_DOCUMENT_BYTES:
            raise DocumentError('文件超过 2 MiB，请使用文件工具管理。', 413)
        try:
            with file.open('rb') as stream:
                raw = stream.read(MAX_DOCUMENT_BYTES + 1)
        except FileNotFoundError:
            raise DocumentError('技能文件已不存在，请刷新列表。', 404) from None
        if len(raw) > MAX_DOCUMENT_BYTES:
            raise DocumentError('文件超过 2 MiB，请使用文件工具管理。', 413)
        content = _decode(raw)
        meta, fm_body = parse_skill_frontmatter(content)
        slug = file.parent.name
        display_name = str(meta.get('name') or slug).strip()
        summary = str(meta.get('description') or '').strip()
        if not summary and fm_body:
            summary = next(
                (ln.strip() for ln in fm_body.splitlines() if ln.strip() and not ln.strip().startswith('#')),
                '',
            )
        result = {
            'path': logical,
            'slug': slug,
            'filename': slug,
            'name': display_name,
            'revision': _revision(raw),
            'updated_at': info.st_mtime,
            'size': len(raw),
            'format': 'standard',
            'source': 'private' if logical.startswith('private/') else 'public',
            'summary': ' '.join(summary.split())[:240],
            'preview': ' '.join(fm_body.split())[:240],
        }
        if full:
            result.update(content=content, summary=summary, body=fm_body)
        return result

    def list(self, kind: str):
        if kind != 'skills':
            raise DocumentError('仅支持列出标准 SKILL.md 技能包。')
        names = self.ns['list_skill_files']()
        items = []
        for logical in sorted(set(names), key=str.casefold):
            try:
                items.append(self.read('skills', logical, full=False))
            except DocumentError as exc:
                if exc.status == 413:
                    slug = PurePosixPath(logical).parent.name
                    items.append({
                        'path': logical,
                        'slug': slug,
                        'filename': slug,
                        'name': slug,
                        'format': 'standard',
                        'source': 'private' if logical.startswith('private/') else 'public',
                        'summary': str(exc),
                        'preview': '',
                        'readonly': True,
                        'revision': None,
                    })
        return items

    def create(self, kind: str = 'skills', *, slug: str = ''):
        if kind != 'skills':
            raise DocumentError('仅支持创建标准 SKILL.md 技能包。')
        root = Path(self.ns['SKILL_PRIVATE_DIR']).resolve()
        root.mkdir(parents=True, exist_ok=True)
        if str(slug or '').strip():
            target_slug = _validate_slug(slug)
            skill_dir = self._inside(root, root / target_slug)
            if skill_dir.exists():
                raise DocumentError(f'技能目录「{target_slug}」已存在，未覆盖。', 409)
        else:
            target_slug = ''
            for number in range(1, 10001):
                candidate_slug = 'new-skill' if number == 1 else f'new-skill-{number}'
                skill_dir = self._inside(root, root / candidate_slug)
                if not skill_dir.exists():
                    target_slug = candidate_slug
                    break
            if not target_slug:
                raise DocumentError('默认技能目录数量过多，请先指定自定义目录名。', 409)

        skill_dir = self._inside(root, root / target_slug)
        skill_md = self._inside(root, skill_dir / STANDARD_SKILL_FILENAME)
        skill_dir.mkdir(parents=True, exist_ok=False)
        (skill_dir / 'scripts').mkdir(exist_ok=True)
        template = (
            "---\n"
            f"name: {json.dumps(target_slug, ensure_ascii=False)}\n"
            'description: "在此填写简短触发条件与用途说明"\n'
            f"triggers: [{json.dumps(target_slug, ensure_ascii=False)}]\n"
            'version: "1.0.0"\n'
            "---\n\n"
            f"# {target_slug}\n\n"
            "在此编写详细操作步骤；配套脚本放在同目录 `scripts/` 下。\n"
        )
        fd = os.open(skill_md, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, template.encode('utf-8'))
        finally:
            os.close(fd)
        return self.read('skills', f'private/{target_slug}/{STANDARD_SKILL_FILENAME}')

    def create_standard_skill(self, slug: str):
        return self.create('skills', slug=slug)

    def _checked(self, kind: str, logical: str, revision: str):
        root, file = self.resolve(kind, logical, writable=True)
        with file.open('rb') as stream:
            raw = stream.read(MAX_DOCUMENT_BYTES + 1)
        if len(raw) > MAX_DOCUMENT_BYTES:
            raise DocumentError('文件超过 2 MiB，请使用文件工具管理。', 413)
        if not isinstance(revision, str) or revision != _revision(raw):
            raise DocumentError('文件已被其他操作修改，请先重新读取；你的输入尚未覆盖服务器文件。', 409)
        return root, file

    def write(self, kind: str, logical: str, revision: str, content: str):
        raw = _encoded(content)
        root, file = self._checked(kind, logical, revision)
        temporary = self._inside(root, file.with_name('.xgent-edit-' + uuid.uuid4().hex + '.tmp'))
        try:
            with temporary.open('xb') as stream:
                os.chmod(temporary, stat.S_IMODE(file.stat().st_mode))
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            self._checked(kind, logical, revision)
            self._inside(root, file)
            os.replace(temporary, file)
        finally:
            if temporary.exists():
                self._inside(root, temporary).unlink()
        return self.read(kind, logical)

    def rename_target(self, kind: str, logical: str, revision: str, name: str):
        root, old_md = self._checked(kind, logical, revision)
        new_slug = _validate_slug(name)
        old_dir = old_md.parent
        target_dir = self._inside(root, root / new_slug)
        prefix = 'private/' if logical.startswith('private/') else ''
        new_logical = f'{prefix}{new_slug}/{STANDARD_SKILL_FILENAME}'
        if target_dir.exists() and not target_dir.samefile(old_dir):
            raise DocumentError(f'同名技能目录「{new_slug}」已存在，未覆盖任何文件。', 409)
        return root, old_dir, target_dir, new_logical

    def rename(self, kind: str, logical: str, revision: str, name: str):
        root, old_dir, target_dir, new_logical = self.rename_target(kind, logical, revision, name)
        if old_dir.name != target_dir.name:
            temporary = self._inside(root, root / ('.xgent-rename-' + uuid.uuid4().hex + '.tmp'))
            os.rename(old_dir, temporary)
            try:
                if target_dir.exists():
                    raise DocumentError('目标技能目录刚被创建，未覆盖任何文件。', 409)
                os.rename(temporary, target_dir)
            except BaseException:
                if not old_dir.exists():
                    os.rename(temporary, self._inside(root, old_dir))
                raise
        return self.read(kind, new_logical)

    def stage_delete(self, kind: str, logical: str, revision: str):
        root, file = self._checked(kind, logical, revision)
        skill_dir = file.parent
        temporary = self._inside(root, root / ('.xgent-delete-' + uuid.uuid4().hex + '.tmp'))
        os.rename(skill_dir, temporary)
        return root, skill_dir, temporary

    def finish_delete(self, ticket, *, rollback: bool = False):
        root, original_dir, temporary_dir = ticket
        self._inside(root, original_dir)
        self._inside(root, temporary_dir)
        if rollback:
            if original_dir.exists():
                raise DocumentError('原路径已出现新目录，不能覆盖；请人工恢复临时目录。', 409)
            os.rename(temporary_dir, original_dir)
        else:
            shutil.rmtree(temporary_dir)


async def bump_knowledge_revision(conn):
    cursor = await conn.execute("SELECT value FROM config WHERE key='knowledge_revision'")
    row = await cursor.fetchone()
    revision = int(json.loads(row['value'])) + 1 if row else 1
    await conn.execute(
        "INSERT INTO config(key,value) VALUES('knowledge_revision',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (json.dumps(revision),),
    )
    return revision


async def update_skill_references(db, old, new=None, *, keep_old=False):
    values = {}
    async with db._transaction() as conn:
        for key in ('disabled_skills', 'hidden_skills'):
            cursor = await conn.execute('SELECT value FROM config WHERE key=?', (key,))
            row = await cursor.fetchone()
            raw = json.loads(row['value']) if row else []
            items = {item for item in raw if isinstance(item, str)} if isinstance(raw, list) else set()
            if new is not None:
                items.discard(new)
                if old in items:
                    items.add(new)
            if not keep_old:
                items.discard(old)
            values[key] = sorted(items)
            await conn.execute(
                'INSERT INTO config(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (key, json.dumps(values[key])),
            )
        await bump_knowledge_revision(conn)
    for key, value in values.items():
        db._config_cache[key] = value
    return values


async def read_knowledge_state(db):
    async with db._write_lock:
        conn = await db._get_conn()
        cursor = await conn.execute(
            "SELECT key,value FROM config WHERE key IN ('knowledge_revision','disabled_skills','hidden_skills')"
        )
        rows = {row['key']: json.loads(row['value']) for row in await cursor.fetchall()}
        await cursor.close()
    return {
        'revision': int(rows.get('knowledge_revision') or 0),
        **{key: rows.get(key, []) if isinstance(rows.get(key, []), list) else [] for key in ('disabled_skills', 'hidden_skills')},
    }
