"""Permanent, channel-independent error summaries. Never retain hidden full errors."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import html as _html
import re

MAX_ERROR_LINES = 50
MAX_ERROR_CHARS = 2000
MAX_HTTP_ERROR_CHARS = 800
CONTEXT_ERROR_PREFIX = '[系统报错，非模型回复] '
_ERROR_CONTEXT = ContextVar('xgent_error_context', default=None)
_OMITTED = re.compile(r'^已折叠 (\d+) 行报错（永久省略）$')
_CHAR_OMITTED = re.compile(r'^已截断超长报错（原长 [\d,]+ 字符，永久省略）$')
_WRAPPER = '完整上下文请求失败，未获得有效回复，也没有自动减少附件：'
_BASE64_DATA_URI_RE = re.compile(r'data:[a-zA-Z0-9.+/-]+;base64,[A-Za-z0-9+/=\s]{120,}')
_HTML_DOC_RE = re.compile(
    r'^\s*(?:<!doctype\s+html\b|<html\b|<head\b|<!--[\s\S]{0,400}?<html\b)',
    re.IGNORECASE,
)
_HTML_PREFIX_SPLIT_RE = re.compile(
    r'^([^\n]{1,160}?:\s*)(?=(?:<!doctype\s+html\b|<html\b|<head\b))',
    re.IGNORECASE,
)
_HTML_TITLE_RE = re.compile(r'<title\b[^>]*>(.*?)</title>', re.IGNORECASE | re.DOTALL)
_HTML_DROP_BLOCK_RE = re.compile(
    r'<(style|script|svg|noscript|template)\b[^>]*>.*?(?:</\1>|$)',
    re.IGNORECASE | re.DOTALL,
)
_HTML_COMMENT_RE = re.compile(r'<!--.*?-->', re.DOTALL)
_HTML_TAG_RE = re.compile(r'<[^>]+>')


def strip_huge_base64_uris(text: str) -> str:
    """Replace oversized inline base64 data URIs (fonts/images in WAF pages) with short markers."""
    if not text or ';base64,' not in text:
        return text

    def _repl(match: re.Match) -> str:
        return f'[已省略 base64 数据，共 {len(match.group(0)):,} 字符]'

    return _BASE64_DATA_URI_RE.sub(_repl, text)


def _looks_like_html_error(text: str) -> bool:
    if not text:
        return False
    head = text[:1024]
    if _HTML_DOC_RE.match(head):
        return True
    low = head.lower()
    return '<html' in low and ('</title>' in text[:4096].lower() or '<style' in text[:4096].lower() or '<body' in text[:8192].lower())


def summarize_http_error_body(raw_body, *, max_chars: int = MAX_HTTP_ERROR_CHARS) -> str:
    """Summarize upstream HTTP error payloads: strip HTML/WAF bloat & enforce character limit."""
    raw = str(raw_body or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not raw:
        return ''
    orig_len = len(raw)

    if _looks_like_html_error(raw):
        title_match = _HTML_TITLE_RE.search(raw[:16384])
        title = ' '.join(_html.unescape(title_match.group(1)).split()) if title_match else ''
        # Strip heavy tags (including huge embedded @font-face base64 styles) before extracting visible text
        cleaned_html = _HTML_DROP_BLOCK_RE.sub(' ', raw[:524288])
        cleaned_html = _HTML_COMMENT_RE.sub(' ', cleaned_html)
        cleaned_html = _HTML_TITLE_RE.sub(' ', cleaned_html)
        body_match = re.search(r'<body\b[^>]*>(.*)', cleaned_html, re.IGNORECASE | re.DOTALL)
        visible_src = body_match.group(1) if body_match else cleaned_html
        visible_text = ' '.join(_html.unescape(_HTML_TAG_RE.sub(' ', visible_src)).split())
        visible_text = strip_huge_base64_uris(visible_text)
        if title and visible_text.startswith(title):
            visible_text = visible_text[len(title):].lstrip(' :-—|·')
        if len(visible_text) > 180:
            visible_text = visible_text[:180].rstrip() + '…'
        meta = f'（上游返回了 HTML 页面，原长 {orig_len:,} 字符，已省略源码）'
        if title and visible_text:
            summary = f'{title} — {visible_text}{meta}'
        elif title:
            summary = f'{title}{meta}'
        elif visible_text:
            summary = f'{visible_text}{meta}'
        else:
            summary = f'上游返回了 HTML 错误页面（原长 {orig_len:,} 字符，已省略源码）'
        if len(summary) > max_chars:
            summary = summary[:max(32, max_chars - 1)].rstrip() + '…'
        return summary

    cleaned = strip_huge_base64_uris(raw)
    if len(cleaned) <= max_chars:
        return cleaned
    suffix = f'…（共 {orig_len:,} 字符，已截断）'
    budget = max(32, max_chars - len(suffix))
    return cleaned[:budget].rstrip() + suffix


def error_text(value) -> str:
    """Keep bounded lines and bounded characters + explicit omission tail, idempotently.

    Called after secret redaction. The omitted tail is not kept in metadata,
    HTML attributes or model-visible history, regardless of folding settings.
    """
    text = str(value or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    text = re.sub(r'^AttachmentContextError\s*:\s*', '', text)
    if text.startswith(_WRAPPER):
        text = text[len(_WRAPPER):].lstrip()

    # Collapse raw HTML error pages even if a caller bypassed _record_http_error,
    # keeping any leading "OpenAI compatible API error (403): " prefix intact.
    prefix_match = _HTML_PREFIX_SPLIT_RE.match(text)
    if prefix_match and _looks_like_html_error(text[prefix_match.end():]):
        text = prefix_match.group(1) + summarize_http_error_body(
            text[prefix_match.end():], max_chars=MAX_HTTP_ERROR_CHARS
        )
    elif _looks_like_html_error(text):
        text = summarize_http_error_body(text, max_chars=MAX_HTTP_ERROR_CHARS)
    else:
        text = strip_huge_base64_uris(text)

    lines = text.split('\n') if text else ['未知错误']
    char_tail = ''
    if lines and _CHAR_OMITTED.fullmatch(lines[-1]):
        char_tail = lines.pop()
    omitted = 0
    if lines:
        match = _OMITTED.fullmatch(lines[-1])
        if match:
            omitted = int(match[1])
            lines.pop()
    omitted += max(0, len(lines) - MAX_ERROR_LINES)
    result = '\n'.join(lines[:MAX_ERROR_LINES])

    if not char_tail and len(result) > MAX_ERROR_CHARS:
        orig_len = len(text)
        result = result[:MAX_ERROR_CHARS].rstrip()
        char_tail = f'已截断超长报错（原长 {orig_len:,} 字符，永久省略）'

    if omitted:
        result += f'\n已折叠 {omitted} 行报错（永久省略）'
    if char_tail:
        result += '\n' + char_tail
    return result


def context_error_text(value) -> str:
    """Prefix runtime errors in model context so the model knows it is not its own reply."""
    text = error_text(value)
    if text.startswith(CONTEXT_ERROR_PREFIX):
        return text
    return CONTEXT_ERROR_PREFIX + text


def error_context():
    return _ERROR_CONTEXT.get()


@contextmanager
def runtime_error_scope(chat_id, generation):
    token = _ERROR_CONTEXT.set((chat_id, generation))
    try:
        yield
    finally:
        _ERROR_CONTEXT.reset(token)
