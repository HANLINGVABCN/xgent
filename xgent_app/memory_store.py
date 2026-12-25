"""Structured, FTS5-indexed long-term memory & episodic history recall for XGent.

Replaces unbounded flat-file prompt dumping with:
- SQLite + FTS5 trigram structured storage (with automatic LIKE fallback)
- Conflict-resolving ADD / UPDATE / DELETE upserts (by key or high similarity)
- Scoped memories (``global`` / ``project`` / ``ephemeral`` with optional TTL)
- Token-budgeted Hot Core Memory injection to preserve LLM prompt caches
- Transparent bridge to legacy ``memory/*.txt`` files for 100% backward compatibility
- Read-only episodic recall over ``global_messages_fts`` / ``global_messages``
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

VALID_SCOPES = frozenset({"global", "project", "ephemeral"})
DEFAULT_HOT_MEMORY_BUDGET_CHARS = 2400
DEFAULT_SIMILARITY_MERGE_THRESHOLD = 0.85
STORE_FILENAME = ".xgent_memories.db"

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")


def _normalize_key(raw: Optional[str]) -> Optional[str]:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fff.:/-]+", "_", raw.strip()).strip("_")
    return cleaned[:120].casefold() if cleaned else None


def _normalize_tags(tags: Optional[Iterable[str]]) -> List[str]:
    if not tags:
        return []
    seen: set[str] = set()
    result: List[str] = []
    for item in tags:
        if not isinstance(item, str):
            continue
        val = item.strip().casefold()
        if val and val not in seen:
            seen.add(val)
            result.append(val[:48])
    return result[:20]


def _text_tokens(text: str) -> set[str]:
    return {tok.casefold() for tok in _TOKEN_RE.findall(text or "") if tok}


def _jaccard_similarity(a: str, b: str) -> float:
    ta, tb = _text_tokens(a), _text_tokens(b)
    if not ta or not tb:
        return 0.0
    union = len(ta | tb)
    return len(ta & tb) / union if union else 0.0


def _decode_text_file(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


@dataclass
class MemoryItem:
    id: str
    key: Optional[str]
    content: str
    scope: str = "global"
    tags: List[str] = field(default_factory=list)
    pinned: bool = False
    importance: int = 3
    confidence: float = 1.0
    created_at: float = 0.0
    updated_at: float = 0.0
    last_accessed_at: float = 0.0
    access_count: int = 0
    expires_at: Optional[float] = None
    source_file: Optional[str] = None
    score: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "key": self.key,
            "content": self.content,
            "scope": self.scope,
            "tags": list(self.tags),
            "pinned": self.pinned,
            "importance": self.importance,
            "confidence": self.confidence,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_accessed_at": self.last_accessed_at,
            "access_count": self.access_count,
            "expires_at": self.expires_at,
            "source_file": self.source_file,
            "score": round(self.score, 4),
        }


class MemoryStore:
    """Thread-safe, per-call SQLite structured memory store rooted in ``memory_dir``."""

    def __init__(self, memory_dir: str | Path, db_path: Optional[str | Path] = None):
        self.memory_dir = Path(memory_dir)
        self.db_path = Path(db_path) if db_path else (self.memory_dir / STORE_FILENAME)
        self._fts_available: Optional[bool] = None

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        self._ensure_schema(conn)
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                mem_key TEXT,
                content TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT 'global',
                tags_json TEXT NOT NULL DEFAULT '[]',
                pinned INTEGER NOT NULL DEFAULT 0,
                importance INTEGER NOT NULL DEFAULT 3,
                confidence REAL NOT NULL DEFAULT 1.0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                last_accessed_at REAL NOT NULL,
                access_count INTEGER NOT NULL DEFAULT 0,
                expires_at REAL,
                source_file TEXT,
                source_mtime REAL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_scope_key ON memories(scope, mem_key)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_source_file ON memories(source_file)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memories_pinned ON memories(pinned, importance, updated_at)"
        )
        if self._fts_available is None:
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts "
                    "USING fts5(mem_id UNINDEXED, mem_key, tags, content, tokenize='trigram')"
                )
                self._fts_available = True
            except sqlite3.OperationalError:
                self._fts_available = False

    def _sync_fts(
        self,
        conn: sqlite3.Connection,
        mem_id: str,
        mem_key: Optional[str],
        tags: Sequence[str],
        content: str,
    ) -> None:
        if not self._fts_available:
            return
        try:
            conn.execute("DELETE FROM memories_fts WHERE mem_id = ?", (mem_id,))
            conn.execute(
                "INSERT INTO memories_fts(mem_id, mem_key, tags, content) VALUES (?, ?, ?, ?)",
                (mem_id, (mem_key or "").casefold(), " ".join(tags).casefold(), content.casefold()),
            )
        except sqlite3.OperationalError:
            self._fts_available = False

    def _delete_fts(self, conn: sqlite3.Connection, mem_id: str) -> None:
        if not self._fts_available:
            return
        try:
            conn.execute("DELETE FROM memories_fts WHERE mem_id = ?", (mem_id,))
        except sqlite3.OperationalError:
            self._fts_available = False

    def _row_to_item(self, row: sqlite3.Row, score: float = 0.0) -> MemoryItem:
        try:
            tags = json.loads(row["tags_json"] or "[]")
            if not isinstance(tags, list):
                tags = []
        except (TypeError, ValueError):
            tags = []
        return MemoryItem(
            id=row["id"],
            key=row["mem_key"],
            content=row["content"],
            scope=row["scope"],
            tags=[str(t) for t in tags],
            pinned=bool(row["pinned"]),
            importance=int(row["importance"]),
            confidence=float(row["confidence"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            last_accessed_at=float(row["last_accessed_at"]),
            access_count=int(row["access_count"]),
            expires_at=float(row["expires_at"]) if row["expires_at"] is not None else None,
            source_file=row["source_file"],
            score=score,
        )

    def purge_expired(self, *, now: Optional[float] = None) -> int:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM memories WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (ts,),
            ).fetchall()
            for r in rows:
                self._delete_fts(conn, r["id"])
            cur = conn.execute(
                "DELETE FROM memories WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (ts,),
            )
            conn.commit()
            return cur.rowcount or 0

    def sync_legacy_txt_files(self) -> Dict[str, int]:
        """Synchronize legacy ``memory/*.txt`` files into the structured store.

        - New or modified ``.txt`` files are imported/updated as ``pinned=True``
          global memories so existing behavior is 100% preserved.
        - Removed ``.txt`` files have their bridged rows pruned automatically.
        """
        stats = {"imported": 0, "updated": 0, "removed": 0}
        if not self.memory_dir.is_dir():
            return stats
        disk_files: Dict[str, Path] = {}
        for entry in sorted(self.memory_dir.iterdir(), key=lambda p: p.name.casefold()):
            if entry.name.startswith(".") or not entry.is_file() or entry.suffix.lower() != ".txt":
                continue
            disk_files[entry.name] = entry

        now = time.time()
        with self._connect() as conn:
            existing = {
                row["source_file"]: row
                for row in conn.execute(
                    "SELECT * FROM memories WHERE source_file IS NOT NULL"
                ).fetchall()
            }
            # Remove deleted legacy files
            for fname, row in existing.items():
                if fname not in disk_files:
                    self._delete_fts(conn, row["id"])
                    conn.execute("DELETE FROM memories WHERE id = ?", (row["id"],))
                    stats["removed"] += 1

            # Import or refresh existing legacy files
            for fname, path in disk_files.items():
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    continue
                prev = existing.get(fname)
                if prev is not None and prev["source_mtime"] is not None and abs(float(prev["source_mtime"]) - mtime) < 1e-6:
                    continue
                try:
                    text = _decode_text_file(path).strip()
                except OSError:
                    continue
                if not text:
                    if prev is not None:
                        self._delete_fts(conn, prev["id"])
                        conn.execute("DELETE FROM memories WHERE id = ?", (prev["id"],))
                        stats["removed"] += 1
                    continue
                chash = hashlib.sha256(text.encode("utf-8")).hexdigest()
                mem_key = _normalize_key(path.stem)
                if prev is not None:
                    conn.execute(
                        "UPDATE memories SET content=?, content_hash=?, mem_key=?, updated_at=?, source_mtime=? WHERE id=?",
                        (text, chash, mem_key, now, mtime, prev["id"]),
                    )
                    self._sync_fts(conn, prev["id"], mem_key, ["legacy_file"], text)
                    stats["updated"] += 1
                else:
                    mem_id = f"mem_{uuid.uuid4().hex[:12]}"
                    tags = ["legacy_file"]
                    conn.execute(
                        """
                        INSERT INTO memories(
                            id, mem_key, content, content_hash, scope, tags_json,
                            pinned, importance, confidence, created_at, updated_at,
                            last_accessed_at, access_count, expires_at, source_file, source_mtime
                        ) VALUES (?, ?, ?, ?, 'global', ?, 1, 4, 1.0, ?, ?, ?, 0, NULL, ?, ?)
                        """,
                        (mem_id, mem_key, text, chash, json.dumps(tags), mtime or now, now, now, fname, mtime),
                    )
                    self._sync_fts(conn, mem_id, mem_key, tags, text)
                    stats["imported"] += 1
            conn.commit()
        return stats

    def upsert_memory(
        self,
        content: str,
        *,
        key: Optional[str] = None,
        scope: str = "global",
        tags: Optional[Iterable[str]] = None,
        pinned: bool = False,
        importance: int = 3,
        confidence: float = 1.0,
        ttl_seconds: Optional[float] = None,
        merge_threshold: float = DEFAULT_SIMILARITY_MERGE_THRESHOLD,
    ) -> Tuple[str, MemoryItem]:
        """Add or update a structured memory with automatic conflict resolution.

        Returns ``(action, item)`` where ``action`` is ``'added'``, ``'updated'``, or ``'noop'``.
        """
        text = str(content or "").strip()
        if not text:
            raise ValueError("记忆内容不能为空。")
        scope = str(scope or "global").strip().lower()
        if scope not in VALID_SCOPES:
            raise ValueError(f"无效的记忆作用域: {scope}（允许: {', '.join(sorted(VALID_SCOPES))}）")
        imp = max(1, min(5, int(importance)))
        conf = max(0.0, min(1.0, float(confidence)))
        norm_key = _normalize_key(key)
        norm_tags = _normalize_tags(tags)
        chash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        now = time.time()
        expires_at = (now + float(ttl_seconds)) if (ttl_seconds is not None and float(ttl_seconds) > 0) else None

        self.purge_expired(now=now)
        with self._connect() as conn:
            existing: Optional[sqlite3.Row] = None
            # 1. Exact key match in same scope
            if norm_key:
                existing = conn.execute(
                    "SELECT * FROM memories WHERE scope = ? AND mem_key = ? LIMIT 1",
                    (scope, norm_key),
                ).fetchone()
            # 2. Exact content hash match in same scope
            if existing is None:
                existing = conn.execute(
                    "SELECT * FROM memories WHERE scope = ? AND content_hash = ? LIMIT 1",
                    (scope, chash),
                ).fetchone()
            # 3. High-similarity conflict merge in same scope (only when caller or existing row has no distinct explicit key)
            if existing is None and merge_threshold > 0:
                candidates = conn.execute(
                    "SELECT * FROM memories WHERE scope = ? ORDER BY updated_at DESC LIMIT 200",
                    (scope,),
                ).fetchall()
                best_sim = 0.0
                best_row = None
                for row in candidates:
                    if norm_key and row["mem_key"] and row["mem_key"] != norm_key:
                        continue
                    sim = _jaccard_similarity(text, row["content"])
                    if sim >= merge_threshold and sim > best_sim:
                        best_sim = sim
                        best_row = row
                existing = best_row

            if existing is not None:
                old_tags = _normalize_tags(json.loads(existing["tags_json"] or "[]"))
                merged_tags = _normalize_tags([*old_tags, *norm_tags])
                new_key = norm_key or existing["mem_key"]
                new_pinned = 1 if (pinned or bool(existing["pinned"])) else 0
                new_imp = max(imp, int(existing["importance"]))
                if (
                    existing["content_hash"] == chash
                    and merged_tags == old_tags
                    and new_key == existing["mem_key"]
                    and new_pinned == int(existing["pinned"])
                    and new_imp == int(existing["importance"])
                    and expires_at == existing["expires_at"]
                ):
                    row = conn.execute("SELECT * FROM memories WHERE id = ?", (existing["id"],)).fetchone()
                    return "noop", self._row_to_item(row)
                conn.execute(
                    """
                    UPDATE memories
                    SET mem_key=?, content=?, content_hash=?, tags_json=?, pinned=?,
                        importance=?, confidence=?, updated_at=?, last_accessed_at=?, expires_at=?
                    WHERE id=?
                    """,
                    (
                        new_key,
                        text,
                        chash,
                        json.dumps(merged_tags, ensure_ascii=False),
                        new_pinned,
                        new_imp,
                        conf,
                        now,
                        now,
                        expires_at,
                        existing["id"],
                    ),
                )
                self._sync_fts(conn, existing["id"], new_key, merged_tags, text)
                conn.commit()
                row = conn.execute("SELECT * FROM memories WHERE id = ?", (existing["id"],)).fetchone()
                return "updated", self._row_to_item(row)

            mem_id = f"mem_{uuid.uuid4().hex[:12]}"
            conn.execute(
                """
                INSERT INTO memories(
                    id, mem_key, content, content_hash, scope, tags_json,
                    pinned, importance, confidence, created_at, updated_at,
                    last_accessed_at, access_count, expires_at, source_file, source_mtime
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, NULL)
                """,
                (
                    mem_id,
                    norm_key,
                    text,
                    chash,
                    scope,
                    json.dumps(norm_tags, ensure_ascii=False),
                    1 if pinned else 0,
                    imp,
                    conf,
                    now,
                    now,
                    now,
                    expires_at,
                ),
            )
            self._sync_fts(conn, mem_id, norm_key, norm_tags, text)
            conn.commit()
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (mem_id,)).fetchone()
            return "added", self._row_to_item(row)

    def delete_memory(self, identifier: str) -> Optional[MemoryItem]:
        """Delete a memory by ID or normalized key; removes bridged ``.txt`` file if any."""
        ident = str(identifier or "").strip()
        if not ident:
            return None
        norm_key = _normalize_key(ident)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ? OR mem_key = ? LIMIT 1",
                (ident, norm_key or ident),
            ).fetchone()
            if row is None:
                return None
            item = self._row_to_item(row)
            self._delete_fts(conn, row["id"])
            conn.execute("DELETE FROM memories WHERE id = ?", (row["id"],))
            conn.commit()
        if item.source_file:
            target = self.memory_dir / os.path.basename(item.source_file)
            if target.is_file():
                try:
                    target.unlink()
                except OSError:
                    pass
        return item

    def list_memories(
        self,
        *,
        scope: Optional[str] = None,
        pinned_only: bool = False,
        limit: int = 100,
    ) -> List[MemoryItem]:
        self.sync_legacy_txt_files()
        self.purge_expired()
        clauses = ["(expires_at IS NULL OR expires_at > ?)"]
        params: List[Any] = [time.time()]
        if scope:
            clauses.append("scope = ?")
            params.append(scope.strip().lower())
        if pinned_only:
            clauses.append("pinned = 1")
        sql = (
            f"SELECT * FROM memories WHERE {' AND '.join(clauses)} "
            "ORDER BY pinned DESC, importance DESC, updated_at DESC LIMIT ?"
        )
        params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_item(r) for r in rows]

    def search_memories(
        self,
        query: str,
        *,
        scope: Optional[str] = None,
        tags: Optional[Iterable[str]] = None,
        limit: int = 8,
        touch: bool = True,
    ) -> List[MemoryItem]:
        """Hybrid FTS5 + lexical + recency/importance ranked memory search."""
        self.sync_legacy_txt_files()
        now = time.time()
        self.purge_expired(now=now)
        q = str(query or "").strip()
        filter_tags = set(_normalize_tags(tags))
        scope_norm = scope.strip().lower() if scope else None
        top_k = max(1, min(50, int(limit)))

        with self._connect() as conn:
            matched_ids: Dict[str, float] = {}
            if q and self._fts_available and len(q) >= 3:
                phrase = '"' + q.casefold().replace('"', '""') + '"'
                try:
                    fts_rows = conn.execute(
                        "SELECT mem_id, bm25(memories_fts) AS rank FROM memories_fts "
                        "WHERE memories_fts MATCH ? ORDER BY rank LIMIT ?",
                        (phrase, top_k * 5),
                    ).fetchall()
                    for idx, r in enumerate(fts_rows):
                        matched_ids[r["mem_id"]] = 2.0 + (1.0 / (idx + 1))
                except sqlite3.OperationalError:
                    pass

            clauses = ["(expires_at IS NULL OR expires_at > ?)"]
            params: List[Any] = [now]
            if scope_norm:
                clauses.append("scope = ?")
                params.append(scope_norm)
            all_rows = conn.execute(
                f"SELECT * FROM memories WHERE {' AND '.join(clauses)}",
                params,
            ).fetchall()

            q_lower = q.casefold()
            q_tokens = _text_tokens(q)
            scored: List[MemoryItem] = []
            for row in all_rows:
                item = self._row_to_item(row)
                if filter_tags and not filter_tags.issubset(set(item.tags)):
                    continue
                haystack = f"{item.key or ''} {' '.join(item.tags)} {item.content}".casefold()
                lexical = 0.0
                if not q:
                    lexical = 1.0
                else:
                    if item.id in matched_ids:
                        lexical += matched_ids[item.id]
                    if q_lower in haystack:
                        lexical += 2.5
                    if q_tokens:
                        overlap = len(q_tokens & _text_tokens(haystack)) / len(q_tokens)
                        lexical += overlap * 1.8
                    if lexical <= 0.0:
                        continue
                age_days = max(0.0, (now - item.updated_at) / 86400.0)
                recency = math.exp(-age_days / 60.0)
                importance_bonus = item.importance * 0.25
                pinned_bonus = 0.6 if item.pinned else 0.0
                freq_bonus = min(0.5, math.log1p(item.access_count) * 0.15)
                item.score = lexical + recency + importance_bonus + pinned_bonus + freq_bonus
                scored.append(item)

            scored.sort(key=lambda m: (-m.score, -m.updated_at))
            results = scored[:top_k]

            if touch and results:
                for item in results:
                    conn.execute(
                        "UPDATE memories SET last_accessed_at=?, access_count=access_count+1 WHERE id=?",
                        (now, item.id),
                    )
                    item.last_accessed_at = now
                    item.access_count += 1
                conn.commit()
            return results

    def get_memory(self, identifier: str) -> Optional[MemoryItem]:
        ident = str(identifier or "").strip()
        if not ident:
            return None
        norm_key = _normalize_key(ident)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ? OR mem_key = ? LIMIT 1",
                (ident, norm_key or ident),
            ).fetchone()
        return self._row_to_item(row) if row is not None else None

    def update_memory_meta(
        self,
        identifier: str,
        *,
        pinned: Optional[bool] = None,
        importance: Optional[int] = None,
        scope: Optional[str] = None,
        content: Optional[str] = None,
        tags: Optional[Iterable[str]] = None,
    ) -> Optional[MemoryItem]:
        ident = str(identifier or "").strip()
        if not ident:
            return None
        norm_key = _normalize_key(ident)
        now = time.time()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ? OR mem_key = ? LIMIT 1",
                (ident, norm_key or ident),
            ).fetchone()
            if row is None:
                return None
            new_content = row["content"] if content is None else str(content).strip()
            if not new_content:
                raise ValueError("记忆内容不能为空。")
            new_scope = row["scope"] if scope is None else str(scope).strip().lower()
            if new_scope not in VALID_SCOPES:
                raise ValueError(f"无效的记忆作用域: {new_scope}")
            new_pinned = int(row["pinned"]) if pinned is None else (1 if pinned else 0)
            new_imp = int(row["importance"]) if importance is None else max(1, min(5, int(importance)))
            new_tags = (
                _normalize_tags(json.loads(row["tags_json"] or "[]"))
                if tags is None
                else _normalize_tags(tags)
            )
            chash = hashlib.sha256(new_content.encode("utf-8")).hexdigest()
            conn.execute(
                """
                UPDATE memories
                SET content=?, content_hash=?, scope=?, tags_json=?, pinned=?, importance=?, updated_at=?
                WHERE id=?
                """,
                (
                    new_content,
                    chash,
                    new_scope,
                    json.dumps(new_tags, ensure_ascii=False),
                    new_pinned,
                    new_imp,
                    now,
                    row["id"],
                ),
            )
            self._sync_fts(conn, row["id"], row["mem_key"], new_tags, new_content)
            conn.commit()
            updated = conn.execute("SELECT * FROM memories WHERE id = ?", (row["id"],)).fetchone()
        return self._row_to_item(updated)

    def render_hot_memory_prompt(
        self,
        *,
        budget_chars: int = DEFAULT_HOT_MEMORY_BUDGET_CHARS,
        budget_enabled: bool = True,
    ) -> str:
        """Render the user memory section for system prompts.

        When ``budget_enabled`` is ``False``, ALL active memories (including every
        legacy ``memory/*.txt`` file) are injected in full with zero truncation.
        When ``budget_enabled`` is ``True``, pinned and high-importance memories
        are included up to ``budget_chars`` and remaining entries point to ``memory_search``.
        """
        items = self.list_memories(limit=500)
        if not items:
            return ""
        if not budget_enabled:
            blocks = []
            for item in items:
                entry = item.content.strip()
                if not entry:
                    continue
                if item.source_file is None:
                    prefix = f"[{item.scope}" + (f":{item.key}" if item.key else "") + "] "
                    blocks.append(prefix + entry)
                else:
                    blocks.append(entry)
            if not blocks:
                return ""
            return "\n\n【用户记忆】\n" + "\n---\n".join(blocks) + "\n"

        budget = max(200, int(budget_chars))
        selected: List[str] = []
        used = 0
        omitted = 0
        for item in items:
            prefix = f"[{item.scope}"
            if item.key:
                prefix += f":{item.key}"
            prefix += "] "
            entry = item.content.strip()
            block = prefix + entry if item.source_file is None else entry
            projected = used + len(block) + (5 if selected else 0)
            if selected and projected > budget:
                omitted += 1
                continue
            if not selected and len(block) > budget:
                block = block[: max(100, budget - 24)].rstrip() + "…(截断，完整内容请用 memory_search)"
            selected.append(block)
            used += len(block) + (5 if len(selected) > 1 else 0)

        body = "\n---\n".join(selected)
        footer = (
            f"\n（另有 {omitted} 条长期记忆未全量注入以节省上下文；需要历史偏好或细节时请调用 memory_search。）"
            if omitted
            else ""
        )
        return f"\n\n【用户记忆】\n{body}{footer}\n"


def recall_conversation_history(
    db_path: str | Path,
    query: str,
    *,
    limit: int = 8,
    exclude_conversation_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Read-only episodic search across past conversations using FTS5 (or LIKE fallback)."""
    q = str(query or "").strip()
    if not q:
        return []
    path = Path(db_path)
    if not path.is_file():
        return []
    top_k = max(1, min(25, int(limit)))

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        results: List[Dict[str, Any]] = []
        fts_used = False
        if len(q) >= 3:
            phrase = '"' + q.casefold().replace('"', '""') + '"'
            try:
                rows = conn.execute(
                    """
                    SELECT m.id, m.session_id, m.role, m.msg_type, m.content, m.timestamp,
                           s.name AS session_name
                    FROM global_messages_fts f
                    JOIN global_messages m ON m.id = f.rowid
                    LEFT JOIN chat_sessions s ON s.id = m.session_id
                    WHERE global_messages_fts MATCH ?
                      AND COALESCE(m.withdrawn, 0) = 0
                      AND (? IS NULL OR m.session_id != ?)
                    ORDER BY m.id DESC
                    LIMIT ?
                    """,
                    (phrase, exclude_conversation_id, exclude_conversation_id, top_k),
                ).fetchall()
                fts_used = True
            except sqlite3.OperationalError:
                rows = []
        else:
            rows = []

        if not fts_used or not rows:
            like_pat = f"%{q}%"
            try:
                rows = conn.execute(
                    """
                    SELECT m.id, m.session_id, m.role, m.msg_type, m.content, m.timestamp,
                           s.name AS session_name
                    FROM global_messages m
                    LEFT JOIN chat_sessions s ON s.id = m.session_id
                    WHERE COALESCE(m.withdrawn, 0) = 0
                      AND m.msg_type IN ('user_text', 'ai_reply', 'agent_result')
                      AND m.content LIKE ?
                      AND (? IS NULL OR m.session_id != ?)
                    ORDER BY m.id DESC
                    LIMIT ?
                    """,
                    (like_pat, exclude_conversation_id, exclude_conversation_id, top_k),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []

        for r in rows:
            content = str(r["content"] or "").strip()
            snippet = content[:500] + ("…" if len(content) > 500 else "")
            results.append(
                {
                    "message_id": r["id"],
                    "conversation_id": r["session_id"],
                    "conversation_name": r["session_name"] or r["session_id"],
                    "role": r["role"],
                    "msg_type": r["msg_type"],
                    "timestamp": r["timestamp"],
                    "snippet": snippet,
                }
            )
        return results
    finally:
        conn.close()


__all__ = [
    "DEFAULT_HOT_MEMORY_BUDGET_CHARS",
    "MemoryItem",
    "MemoryStore",
    "STORE_FILENAME",
    "VALID_SCOPES",
    "recall_conversation_history",
]
