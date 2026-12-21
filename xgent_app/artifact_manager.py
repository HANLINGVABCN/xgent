"""Upload, export, and generated-media artifact persistence mixin."""
from __future__ import annotations

import hashlib
import mimetypes
import os
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


class ArtifactManagerMixin:
    """管理上传附件、导出产物与生成媒体文件的落盘路径与文本解码。"""

    _ns: Dict[str, Any] = {}
    ROOT_DIR: str = ""
    UPLOAD_DIR: str = ""
    GENERATED_MEDIA_DIR: str = ""
    MAX_INLINE_TEXT_BYTES = 120 * 1024
    MAX_INLINE_TEXT_CHARS = 12000

    @staticmethod
    def _safe_name(name: str, fallback: str = "artifact") -> str:
        cleaned = os.path.basename(name or fallback).strip()
        if not cleaned:
            cleaned = fallback

        stem, ext = os.path.splitext(cleaned)
        safe_stem = ''.join(ch if ch.isalnum() or ch in ('-', '_') else '_' for ch in stem).strip('._')
        safe_ext = ''.join(ch if ch.isalnum() or ch in ('.',) else '' for ch in ext)[:16]

        if not safe_stem:
            safe_stem = fallback
        if not safe_ext and ext:
            safe_ext = ".bin"

        return f"{safe_stem[:48]}{safe_ext[:16]}"

    @classmethod
    def _build_relative_path(cls, category_root: str, original_name: str, fallback_prefix: str) -> Tuple[str, str]:
        now = datetime.now()
        dated_dir = os.path.join(category_root, now.strftime("%Y-%m-%d"))
        safe_name = cls._safe_name(original_name, fallback=fallback_prefix)
        stem, ext = os.path.splitext(safe_name)
        unique_name = f"{now.strftime('%H%M%S')}_{uuid.uuid4().hex[:8]}_{stem}{ext or '.txt'}"
        abs_dir = os.path.join(cls.ROOT_DIR, dated_dir)
        os.makedirs(abs_dir, exist_ok=True)
        abs_path = os.path.join(abs_dir, unique_name)
        display_path = cls._ns['to_display_path'](abs_path)
        return abs_path, display_path

    @classmethod
    def save_binary_upload(cls, original_name: str, content: bytes) -> Dict[str, Any]:
        abs_path, rel_path = cls._build_relative_path('uploads', original_name, 'upload')
        with open(abs_path, 'wb') as f:
            f.write(content)

        mime_type, _ = mimetypes.guess_type(original_name or "")
        return {
            'abs_path': abs_path,
            'rel_path': rel_path,
            'mime_type': mime_type or 'application/octet-stream',
            'size': len(content),
        }

    @classmethod
    def adopt_upload(
        cls,
        original_name: str,
        source_path: str,
        caption: str = '',
        *,
        source_message_id: Any = None,
        order: int = 0,
        backup: bool = True,
        path_only: bool = False,
    ):
        from xgent_app.attachment_versions import AttachmentVersions
        from xgent_app.file_ingress import fingerprint, inspect_file

        abs_path, rel_path = cls._build_relative_path('uploads', original_name, 'upload')
        reference = None
        try:
            shutil.copyfile(source_path, abs_path)
            size, digest = fingerprint(abs_path)
            info = inspect_file(abs_path, original_name)
            root = Path(cls.UPLOAD_DIR).resolve()
            relative = Path(abs_path).resolve().relative_to(root).as_posix()
            reference = {
                'version': 1,
                'id': hashlib.sha256(relative.encode()).hexdigest(),
                'path': relative,
                'name': original_name,
                'size': size,
                'sha256': digest,
                'caption': caption,
                'context_prefix': '',
                'order': order,
                'managed_ingress': True,
                **info,
            }
            if path_only:
                reference['path_only'] = True
            if source_message_id is not None:
                reference['source_message_id'] = source_message_id
            if backup:
                reference['versions'] = AttachmentVersions(root, reference).observe_file(original=True)
            return {
                'attachment': reference,
                'saved_file': {'abs_path': abs_path, 'rel_path': rel_path},
                'index_text': cls.build_index_message('文件', original_name, rel_path, caption),
                'caption': caption,
                'is_document': info['kind'] != 'image',
            }
        except BaseException:
            if reference is not None:
                from xgent_app.file_ingress import cleanup_payloads
                cleanup_payloads([{'attachment': reference}], cls.UPLOAD_DIR)
            else:
                Path(abs_path).unlink(missing_ok=True)
            raise

    @classmethod
    def attachment_reference(
        cls,
        saved: Dict[str, Any],
        name: str,
        content: bytes,
        caption: str = "",
        context_prefix: str = "",
        order: int = 0,
        mime_type: Optional[str] = None,
        *,
        expected_image: bool = False,
        expected_binary: bool = False,
        source_message_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        return cls._ns['create_attachment_reference'](
            saved,
            cls.UPLOAD_DIR,
            name,
            content,
            caption,
            context_prefix,
            order,
            mime_type,
            expected_image=expected_image,
            expected_binary=expected_binary,
            source_message_id=source_message_id,
        )

    @classmethod
    def save_export(cls, original_name: str, content: bytes) -> Dict[str, Any]:
        """导出产物（/export 的记忆 zip 等）落盘。"""
        abs_path, rel_path = cls._build_relative_path('exports', original_name, 'export')
        with open(abs_path, 'wb') as f:
            f.write(content)

        mime_type, _ = mimetypes.guess_type(original_name or "")
        return {
            'abs_path': abs_path,
            'rel_path': rel_path,
            'mime_type': mime_type or 'application/octet-stream',
            'size': len(content),
        }

    @classmethod
    def save_generated_media(cls, original_name: str, content: bytes, mime_type: str) -> Dict[str, Any]:
        abs_path, rel_path = cls._build_relative_path('generated_media', original_name, 'generated_media')
        with open(abs_path, 'wb') as f:
            f.write(content)

        return {
            'abs_path': abs_path,
            'rel_path': rel_path,
            'mime_type': mime_type or 'application/octet-stream',
            'size': len(content),
        }

    @classmethod
    def get_generated_media_root(cls) -> str:
        os.makedirs(cls.GENERATED_MEDIA_DIR, exist_ok=True)
        return cls.GENERATED_MEDIA_DIR

    @classmethod
    def try_decode_text(cls, content: bytes) -> Optional[str]:
        if len(content) > cls.MAX_INLINE_TEXT_BYTES:
            return None

        for encoding in ('utf-8', 'gbk'):
            try:
                return content.decode(encoding)
            except UnicodeDecodeError:
                continue
        return None

    @classmethod
    def clip_inline_text(cls, text: str) -> Tuple[str, bool]:
        if len(text) <= cls.MAX_INLINE_TEXT_CHARS:
            return text, False
        return text[:cls.MAX_INLINE_TEXT_CHARS], True

    @staticmethod
    def shorten_text(text: str, limit: int = 120) -> str:
        compact = ' '.join((text or '').split())
        if len(compact) <= limit:
            return compact
        return compact[:limit].rstrip() + "..."

    @staticmethod
    def build_saved_notice(kind: str, rel_path: str, extra: str = "") -> str:
        base = f"{kind}已保存到 {rel_path}"
        if extra:
            base += f"。{extra}"
        return base

    @staticmethod
    def build_index_message(kind: str, name: str, rel_path: str, note: str = "") -> str:
        message = f"[{kind}] {name}，已保存到 {rel_path}"
        if note:
            message += f"。说明：{note}"
        return message
