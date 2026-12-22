"""One saved HTML/SVG page: Web renders it; Telegram receives folded source."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import html
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl,urlencode,urlsplit,urlunsplit

MAX_SOURCE_BYTES=256*1024


def scan_pages(text,*,generating=False):
    """Top-level Markdown fences are output data, never executable protocols."""
    lines=str(text).splitlines(keepends=True);parts=[];prose=[];index=0;page_index=0
    while index<len(lines):
        opening=re.fullmatch(r'(`{3,16}|~{3,16})([^\r\n]*)\r?\n?',lines[index])
        if not opening:prose.append(lines[index]);index+=1;continue
        fence,info=opening.groups();name=info.strip().split(' ',1)[0]
        end=index+1
        while end<len(lines) and not re.fullmatch(re.escape(fence[0])+'{'+str(len(fence))+r',}\s*',lines[end].rstrip('\r\n')):end+=1
        if name not in {'xgent-html','xgent-svg'}:
            prose.extend(lines[index:min(end+1,len(lines))]);index=end+1;continue
        if prose:parts.append({'kind':'text','text':''.join(prose)});prose=[]
        title=info.strip()[len(name):].strip()[:100] or '渲染页面'
        if end==len(lines):
            if generating:
                source=''.join(lines[index+1:])
                stripped=source.strip()
                parts.append({'kind':'pending','title':title,'index':page_index,'raw':''.join(lines[index:]),
                              'source':source if page_index<4 and len(source.encode('utf-8'))<=MAX_SOURCE_BYTES else '',
                              'source_chars':len(stripped) if stripped else len(source),
                              'format':name.removeprefix('xgent-')})
            else:parts.append({'kind':'text','text':''.join(lines[index:])})
            break
        source=''.join(lines[index+1:end])
        if not source.strip() or len(source.encode('utf-8'))>MAX_SOURCE_BYTES or page_index>=4:
            parts.append({'kind':'text','text':''.join(lines[index:end+1])})
        else:
            parts.append({'kind':'page','source':source,'source_chars':len(source.strip()),'format':name.removeprefix('xgent-'),
                          'title':title,'index':page_index,'raw':''.join(lines[index:end+1]),
                          'width':800,'height':600});page_index+=1
        index=end+1
    if prose:parts.append({'kind':'text','text':''.join(prose)})
    return parts


def detect_mermaid_title(code: str) -> str:
    text = str(code or '').strip()
    title_match = re.search(r'(?m)^\s*title\s+(.+?)\s*$', text)
    first_line = ''
    for raw_line in text.splitlines():
        s = raw_line.strip()
        if s and not s.startswith('%%'):
            first_line = s
            break
    low = first_line.lower()
    kind = 'Mermaid 图表'
    if low.startswith(('flowchart', 'graph')):
        kind = '流程图'
    elif low.startswith('sequencediagram'):
        kind = '时序图'
    elif low.startswith('statediagram'):
        kind = '状态图'
    elif low.startswith('gantt'):
        kind = '甘特图'
    elif low.startswith('classdiagram'):
        kind = '类图'
    elif low.startswith('erdiagram'):
        kind = 'ER 关系图'
    elif low.startswith('pie'):
        kind = '饼图'
    elif low.startswith('mindmap'):
        kind = '思维导图'
    elif low.startswith('timeline'):
        kind = '时间线'
    elif low.startswith('journey'):
        kind = '用户旅程图'
    elif low.startswith('gitgraph'):
        kind = 'Git 分支图'
    if title_match:
        custom = title_match.group(1).strip()[:60]
        if custom:
            return f'{kind} · {custom}' if kind != 'Mermaid 图表' else custom
    return kind


def scan_mermaid_diagrams(text: str, *, limit: int = 4) -> list[dict]:
    """Extract top-level closed ```mermaid fenced blocks (never inside xgent-html/svg)."""
    lines = str(text or '').splitlines(keepends=True)
    diagrams: list[dict] = []
    idx = 0
    while idx < len(lines) and len(diagrams) < limit:
        opening = re.fullmatch(r'(`{3,16}|~{3,16})([^\r\n]*)\r?\n?', lines[idx])
        if not opening:
            idx += 1
            continue
        fence, info = opening.groups()
        lang = info.strip().split(' ', 1)[0].lower() if info.strip() else ''
        end = idx + 1
        while end < len(lines) and not re.fullmatch(re.escape(fence[0]) + '{' + str(len(fence)) + r',}\s*', lines[end].rstrip('\r\n')):
            end += 1
        if end < len(lines) and lang == 'mermaid':
            code = ''.join(lines[idx + 1:end]).strip()
            if code and len(code.encode('utf-8')) <= MAX_SOURCE_BYTES:
                diagrams.append({
                    'index': len(diagrams),
                    'title': detect_mermaid_title(code),
                    'code': code,
                    'source_chars': len(code),
                })
        idx = end + 1
    return diagrams


def scan_mermaid_parts(text: str, *, generating: bool = False) -> list[dict]:
    """Split text into prose and top-level Mermaid fenced blocks (``` or ~~~, 3..16 chars)."""
    lines = str(text or '').splitlines(keepends=True)
    parts: list[dict] = []
    prose: list[str] = []
    idx = 0
    while idx < len(lines):
        opening = re.fullmatch(r'[ \t]{0,3}(`{3,16}|~{3,16})([^\r\n]*)\r?\n?', lines[idx])
        if not opening:
            prose.append(lines[idx])
            idx += 1
            continue
        fence, info = opening.groups()
        lang = info.strip().split(' ', 1)[0].lower() if info.strip() else ''
        end = idx + 1
        close_re = re.compile(r'[ \t]{0,3}' + re.escape(fence[0]) + '{' + str(len(fence)) + r',}[ \t]*')
        while end < len(lines) and not close_re.fullmatch(lines[end].rstrip('\r\n')):
            end += 1
        is_unclosed = (end == len(lines))
        is_partial_mermaid = (
            generating and is_unclosed and idx == len(lines) - 1
            and bool(lang) and 'mermaid'.startswith(lang) and lang != 'mermaid'
            and not lines[idx].endswith(('\n', '\r'))
        )
        if lang != 'mermaid' and not is_partial_mermaid:
            prose.extend(lines[idx:min(end + 1, len(lines))])
            idx = end + 1
            continue
        if prose:
            parts.append({'kind': 'text', 'text': ''.join(prose)})
            prose = []
        code = ''.join(lines[idx + 1:end])
        if is_partial_mermaid or (generating and is_unclosed):
            parts.append({'kind': 'mermaid_pending', 'code': code})
        elif code.strip():
            parts.append({'kind': 'mermaid', 'code': code})
        else:
            parts.append({'kind': 'text', 'text': ''.join(lines[idx:min(end + 1, len(lines))])})
        idx = end + 1
    if prose:
        parts.append({'kind': 'text', 'text': ''.join(prose)})
    return parts


def telegram_mermaid_plain_summary(code: str, *, pending: bool = False) -> str:
    raw = str(code or '').strip()
    title = detect_mermaid_title(raw)
    line_count = raw.count('\n') + 1 if raw else 0
    if pending:
        suffix = f' · {line_count} 行 · 生成中…' if line_count else ' · 生成中…'
        return f'📊 {title} · Mermaid 图表{suffix}'
    return f'📊 {title} · Mermaid 图表 · {line_count} 行'


def collapse_mermaid_plain(text: str, *, generating: bool = False) -> str:
    parts = scan_mermaid_parts(text, generating=generating)
    if not any(part['kind'] != 'text' for part in parts):
        return str(text or '')
    out = []
    for part in parts:
        if part['kind'] == 'mermaid_pending':
            out.append(telegram_mermaid_plain_summary(part['code'], pending=True))
        elif part['kind'] == 'mermaid':
            out.append(telegram_mermaid_plain_summary(part['code'], pending=False))
        elif part['text'].strip():
            out.append(part['text'].strip('\n'))
    return '\n'.join(out)


def telegram_mermaid_block(code: str, *, pending: bool = False) -> str:
    raw = str(code or '').strip()
    title = html.escape(detect_mermaid_title(raw))
    line_count = raw.count('\n') + 1 if raw else 0
    if pending:
        suffix = f' · {line_count} 行 · 生成中…' if line_count else ' · 生成中…'
        return f'<blockquote>📊 <b>{title}</b> · Mermaid 图表{suffix}</blockquote>'
    escaped = html.escape(raw[:3000])
    suffix = '\n…（源码已截断）' if len(raw) > 3000 else ''
    return f'<blockquote expandable>📊 <b>{title}</b> · Mermaid 图表 · {line_count} 行\n<code>{escaped}{suffix}</code></blockquote>'


def mask_page_source(text):
    # Even oversized blocks and page examples are data, never Agent protocols.
    lines=str(text).splitlines(keepends=True);output=[];index=0
    while index<len(lines):
        opening=re.fullmatch(r'(`{3,16}|~{3,16})[ \t]*xgent-(?:html|svg)(?:[ \t][^\r\n]*)?\r?\n?',lines[index])
        if not opening:output.append(lines[index]);index+=1;continue
        fence=opening.group(1);end=index+1
        while end<len(lines) and not re.fullmatch(re.escape(fence[0])+'{'+str(len(fence))+r',}\s*',lines[end].rstrip('\r\n')):end+=1
        output.extend('\n' if line.endswith('\n') else '' for line in lines[index:min(end+1,len(lines))]);index=end+1
    return ''.join(output)


def save_reply_pages(text,save_source):
    pages=[]
    for part in scan_pages(text):
        if part['kind']!='page':continue
        raw=part['source'].encode('utf-8');saved=save_source('reply-page.'+part['format'],raw,
                  'image/svg+xml' if part['format']=='svg' else 'text/html')
        pages.append({'version':2,**{key:part[key] for key in ('index','format','title','width','height')},
                      'source_path':saved['abs_path'],'sha256':hashlib.sha256(raw).hexdigest()})
    return pages


def display_parts(text,*,generating=False):
    return [{'kind':'html','text':'<span class="file-write-result">'+html.escape(part['title'])+(' · 生成中…' if part['kind']=='pending' else '')+'</span>',
             'visual_index':part['index'],'visual_title':part['title'],'visual_pending':part['kind']=='pending',
             'visual_source':part['source'],'visual_format':part['format']} if part['kind']!='text'
            else {'kind':'markdown','text':part['text']} for part in scan_pages(text,generating=generating)]


class VisualPageError(ValueError):
    pass


def validate_visual(data):
    if not isinstance(data,dict) or set(data)-{'version','format','source','source_chars','width','height','title','kind','index','raw'}:
        raise VisualPageError('页面参数应为 format、source、width、height、title。')
    kind=data.get('format','html')
    if kind not in {'svg','html'}:raise VisualPageError('页面格式只支持 svg 或 html。')
    source=data.get('source')
    if not isinstance(source,str) or not source.strip() or len(source.encode('utf-8'))>MAX_SOURCE_BYTES:
        raise VisualPageError('请提供不超过 256 KiB 的完整 SVG／HTML 源码。')
    width,height=data.get('width',800),data.get('height',600)
    if any(type(value) is not int or not 64<=value<=1600 for value in (width,height)):
        raise VisualPageError('页面初始宽高必须为 64–1600 的整数。')
    title=data.get('title','渲染页面')
    if not isinstance(title,str) or len(title)>100 or '\n' in title or '\r' in title:
        raise VisualPageError('页面标题应为不超过 100 字的单行文字。')
    return {'format':kind,'source':source,'width':width,'height':height,'title':title.strip() or '渲染页面'}


def telegram_source(data):
    """Telegram folding doesn't exempt characters from the message limit."""
    data=validate_visual(data)
    source=data['source'];budget=2800
    shortened=len(source.encode('utf-16-le'))//2>budget
    if shortened:
        # Cut on Unicode scalar boundaries and identify the excerpt explicitly.
        used=0;parts=[]
        for char in source:
            size=len(char.encode('utf-16-le'))//2
            if used+size>budget:break
            used+=size;parts.append(char)
        source=''.join(parts)
    label='源码节选 · 完整源码见附件' if shortened else '源码'
    text='<b>'+html.escape(data['title'])+'</b>\n'+label+'\n<blockquote expandable><code>'+html.escape(source)+'</code></blockquote>'
    return text,shortened


def has_telegram_webapp(settings=None,ns=None):
    if settings is None or ns is None:
        from .web_history import _section_ns
        ns=ns or _section_ns()
        if not ns:return False
        settings=settings or ns.get('UserDataManager')
    if not settings or not ns:return False
    normalize=ns.get('normalize_bool')
    if normalize is None:
        def normalize(value,default=False):
            if isinstance(value,bool):return value
            if value is None:return default
            return str(value).strip().lower() in {'1','true','yes','on'}
    if not normalize(settings.get('web_enabled',False),False):return False
    if not normalize(settings.get('_web_has_password',False),False):return False
    return webapp_url(settings.get('web_public_url',''),'probe',1) is not None


def _source_char_count(data):
    raw_count=(data or {}).get('source_chars')
    if isinstance(raw_count,int) and raw_count>=0:return raw_count
    source=str((data or {}).get('source') or '')
    stripped=source.strip()
    return len(stripped) if stripped else len(source)


def telegram_page_plain_summary(data,*,pending=False):
    fmt=str((data or {}).get('format') or 'html').lower()
    title=str((data or {}).get('title') or '渲染页面').strip() or '渲染页面'
    icon='🎨' if fmt=='svg' else '🧩'
    kind_label='SVG 矢量图' if fmt=='svg' else 'HTML 交互页面'
    count=_source_char_count(data)
    suffix=f' · {count:,} 字符'+(' · 生成中…' if pending else '')
    return f'{icon} {title} · {kind_label}{suffix}'


def telegram_page_summary(data,*,pending=False):
    fmt=str((data or {}).get('format') or 'html').lower()
    title=html.escape(str((data or {}).get('title') or '渲染页面').strip() or '渲染页面')
    icon='🎨' if fmt=='svg' else '🧩'
    kind_label='SVG 矢量图' if fmt=='svg' else 'HTML 交互页面'
    count=_source_char_count(data)
    suffix=f' · {count:,} 字符'+(' · 生成中…' if pending else '')
    return f'<blockquote>{icon} <b>{title}</b> · {kind_label}{suffix}</blockquote>'


def telegram_page_block(data,*,compact=True):
    if compact:
        validate_visual(data)
        return telegram_page_summary(data)
    return telegram_source(data)[0]


def webapp_url(public_url,cid,record_id,index=0,*,kind=None):
    parsed=urlsplit(str(public_url or ''))
    if parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password:return None
    base_path=(parsed.path or '').rstrip('/')
    target_path=f'{base_path}/visual'
    params=dict(parse_qsl(parsed.query,keep_blank_values=True))
    params.update({'conversation':str(cid),'record':str(record_id),'index':str(int(index))})
    if str(kind or '').strip().lower()=='mermaid':
        params['kind']='mermaid'
    return urlunsplit((parsed.scheme,parsed.netloc,target_path,urlencode(params),''))


@dataclass
class VisualSourceDownload:
    path:Path|None
    filename:str
    mime_type:str
    content:bytes|None=None


async def read_visual(db,cid,record_id,storage_root,*,download=False,index=0,kind=None):
    if not isinstance(cid,str) or not cid or not str(record_id).isascii() or not str(record_id).isdigit() or not 0<int(record_id)<2**63:raise VisualPageError('页面目标无效。')
    row=await db.get_display_message(int(record_id))
    if not row or row.get('withdrawn') or row.get('session_id')!=cid:raise VisualPageError('页面已不存在或已撤回。')
    if not str(index).isascii() or not str(index).isdigit():raise VisualPageError('页面序号无效。')
    if str(kind or '').strip().lower()=='mermaid':
        diagrams=scan_mermaid_diagrams(row.get('content') or '')
        diag=next((item for item in diagrams if item.get('index')==int(index)),None)
        if not isinstance(diag,dict) or not str(diag.get('code') or '').strip():
            raise VisualPageError('这条消息没有对应的 Mermaid 图表。')
        code=str(diag['code'])
        if download:
            return VisualSourceDownload(None,'diagram.mmd','text/plain; charset=utf-8',content=code.encode('utf-8'))
        return {'version':2,'format':'mermaid','source':code,'title':str(diag.get('title') or 'Mermaid 图表'),'width':800,'height':600}
    metadata=row.get('metadata') or {}
    metadata=json.loads(metadata) if isinstance(metadata,str) else metadata
    pages=metadata.get('rendered_pages')
    visual=next((page for page in pages if page.get('index')==int(index)),None) if isinstance(pages,list) else metadata.get('visual_render')
    if not isinstance(visual,dict) or visual.get('version')!=2:raise VisualPageError('这条消息没有渲染页面。')
    root=(Path(storage_root)/'generated_media').resolve()
    path=Path(visual.get('source_path','')).resolve()
    if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size>MAX_SOURCE_BYTES:
        raise VisualPageError('页面源码暂不可用。')
    raw=path.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=visual.get('sha256'):raise VisualPageError('页面源码发生变化，请重新生成。')
    spec=validate_visual({key:value for key,value in {**visual,'source':raw.decode('utf-8')}.items()
                          if key in {'format','source','title','width','height'}})
    if download:return VisualSourceDownload(path,'render.'+spec['format'],'image/svg+xml' if spec['format']=='svg' else 'text/html')
    return {'version':2,**spec}


def _merge_markup(existing_markup,extra_rows):
    from telegram import InlineKeyboardMarkup
    rows=[];seen=set()
    for source_rows in (getattr(existing_markup,'inline_keyboard',()) or (),extra_rows):
        for row in source_rows:
            kept=[]
            for btn in row:
                sig=(getattr(btn,'text',None),getattr(btn,'callback_data',None),
                     getattr(btn,'url',None),getattr(getattr(btn,'web_app',None),'url',None))
                if sig not in seen:
                    seen.add(sig);kept.append(btn)
            if kept:rows.append(kept)
    return InlineKeyboardMarkup(rows) if rows else None


async def deliver_reply_pages(ns,context,row,facts):
    """Only client delivery; no tool result, Agent operation or model continuation."""
    from contextlib import ExitStack
    from .presentation import message_presentation,metadata_dict
    from .visual_preview import render_visual_preview, render_mermaid_preview, build_mermaid_viewer_html, _vendor_mermaid_js
    from telegram import InlineKeyboardButton,InlineKeyboardMarkup,InputMediaPhoto,WebAppInfo
    pages=metadata_dict(row.get('metadata')).get('rendered_pages') or []
    diagrams=scan_mermaid_diagrams(row.get('content') or '')
    if (not pages and not diagrams) or facts.get('pages_delivered'):return
    facts['pages_delivered']=True;db=await ns['BotMemoryDB'].get_instance()
    fallback_controls=[];cid=row['session_id'];settings=ns['UserDataManager'];ids=[];chat_id=row.get('chat_id') or ns['BotConfig'].AUTHORIZED_USER_ID
    webapp_ready=has_telegram_webapp(settings=settings,ns=ns)
    public=settings.get('web_public_url','')
    is_cli_bot=bool(getattr(context.bot,'_is_xgent_cli_bot',False))
    preview_entries=[];source_docs=[]
    with message_presentation({'kind':'ai_reply','purpose':'chat','audience':['telegram','cli'],'model_context':False}):
        for page in pages:
            spec=await read_visual(db,cid,row['id'],ns['ArtifactManager'].ROOT_DIR,index=page['index'])
            title=str(page.get('title') or spec.get('title') or '渲染页面')
            fmt=str(page.get('format') or spec.get('format') or 'html').lower()
            char_count=_source_char_count(spec)
            p_url=None
            page_button=None
            if webapp_ready:
                p_url=webapp_url(public,cid,row['id'],index=page['index'])
                if p_url:
                    prefix='🎨 打开高清预览' if fmt=='svg' else '🎮 打开交互预览'
                    short_title=title[:24]+('…' if len(title)>24 else '')
                    label=f'{prefix} · {short_title}' if short_title else prefix
                    page_button=InlineKeyboardButton(label,web_app=WebAppInfo(url=p_url))
            preview_bytes=await render_visual_preview(spec)
            if preview_bytes:
                saved_preview=ns['ArtifactManager'].save_generated_media(
                    f'visual-preview-{page["index"]}.png',preview_bytes,'image/png')
                fmt_label='SVG 预览' if fmt=='svg' else 'HTML 预览'
                base_caption=f'<b>{html.escape(title)}</b> · {fmt_label} · {char_count:,} 字符'
                plain_caption=html.escape(f'{title} · {fmt_label} · {char_count:,} 字符')
                preview_entries.append({
                    'path':saved_preview['abs_path'],
                    'mime_type':'image/png',
                    'caption':base_caption,
                    'caption_html':plain_caption,
                    'parse_mode':'HTML',
                    'button':page_button,
                    'kind':fmt,
                    'title':title,
                    'source_path':page.get('source_path'),
                    'web_url':p_url,
                })
            elif page_button is not None:
                fallback_controls.append([page_button])

            # 无论是否绑定公开地址，均保持与未绑定一致发送完整源码文件；绑定后额外附带 WebApp 按钮。
            source_docs.append({
                'source_path':page['source_path'],
                'filename':'page.'+fmt,
                'caption':f'完整源码：{title}（{char_count:,} 字符）',
                'title':title,
                'fmt':fmt,
                'web_url':p_url,
            })

        mermaid_js=_vendor_mermaid_js()
        for diag in diagrams:
            d_title=str(diag.get('title') or 'Mermaid 图表')
            d_code=str(diag.get('code') or '')
            d_chars=int(diag.get('source_chars') or len(d_code))
            d_url=None
            diag_button=None
            if webapp_ready:
                d_url=webapp_url(public,cid,row['id'],index=diag['index'],kind='mermaid')
                if d_url:
                    short_title=d_title[:24]+('…' if len(d_title)>24 else '')
                    d_label=f'📊 打开交互图表 · {short_title}' if short_title else '📊 打开交互图表'
                    diag_button=InlineKeyboardButton(d_label,web_app=WebAppInfo(url=d_url))
            preview_bytes=await render_mermaid_preview(d_code,title=d_title)
            viewer_path=None
            if mermaid_js is not None:
                try:
                    viewer_html=build_mermaid_viewer_html(d_code,title=d_title,mermaid_script_uri=mermaid_js.as_uri())
                    saved_viewer=ns['ArtifactManager'].save_generated_media(
                        f'mermaid-view-{diag["index"]}.html',viewer_html.encode('utf-8'),'text/html')
                    viewer_path=saved_viewer['abs_path']
                except Exception:
                    viewer_path=None
            if preview_bytes:
                saved_preview=ns['ArtifactManager'].save_generated_media(
                    f'mermaid-preview-{diag["index"]}.png',preview_bytes,'image/png')
                base_caption=f'<b>{html.escape(d_title)}</b> · Mermaid 图表 · {d_chars:,} 字符'
                plain_caption=html.escape(f'{d_title} · Mermaid 图表 · {d_chars:,} 字符')
                preview_entries.append({
                    'path':saved_preview['abs_path'],
                    'mime_type':'image/png',
                    'caption':base_caption,
                    'caption_html':plain_caption,
                    'parse_mode':'HTML',
                    'button':diag_button,
                    'kind':'mermaid',
                    'title':d_title,
                    'viewer_path':viewer_path,
                    'source_text':d_code,
                    'web_url':d_url,
                })
            else:
                if diag_button is not None:
                    fallback_controls.append([diag_button])
                if is_cli_bot and viewer_path:
                    try:
                        from .cli_bridge import record_cli_visual
                        record_cli_visual(title=d_title,kind='mermaid',source_path=viewer_path,preview_path=None,source_text=d_code,web_url=d_url)
                    except Exception:
                        pass

        # 同轮正文产出 2 张及以上预览图时合并成一组拼图/相册发送；1 张时保持单图直接挂按钮。
        if len(preview_entries)>=2 and not is_cli_bot:
            group_buttons=[[entry['button']] for entry in preview_entries if entry.get('button') is not None]
            group_markup=InlineKeyboardMarkup(group_buttons) if group_buttons else None
            group_items=[{
                'path':entry['path'],
                'mime_type':'image/png',
                'caption':entry['caption'],
                'caption_html':entry['caption_html'],
                'parse_mode':'HTML',
            } for entry in preview_entries]
            if hasattr(context.bot,'send_visual_preview_group'):
                sent=await context.bot.send_visual_preview_group(
                    chat_id=chat_id,
                    items=group_items,
                    reply_markup=group_markup,
                    fallback_record_id=row['id'],
                )
                if sent:ids.append(sent.message_id)
            elif hasattr(context.bot,'send_media_group'):
                with ExitStack() as stack:
                    media=[InputMediaPhoto(stack.enter_context(open(entry['path'],'rb')),
                                           caption=entry['caption'],parse_mode='HTML') for entry in preview_entries]
                    sent_group=await context.bot.send_media_group(chat_id=chat_id,media=media)
                for msg_item in (sent_group or ()):
                    mid_item=getattr(msg_item,'message_id',None)
                    if mid_item:ids.append(mid_item)
                if group_buttons:
                    fallback_controls.extend(group_buttons)
            else:
                for entry in preview_entries:
                    btn=entry.get('button')
                    markup=InlineKeyboardMarkup([[btn]]) if btn is not None else None
                    cap=entry['caption']+('\n<i>点击下方按钮打开独立交互视图</i>' if markup is not None else '')
                    with open(entry['path'],'rb') as preview_file:
                        sent=await context.bot.send_photo(
                            chat_id=chat_id,photo=preview_file,caption=cap,
                            parse_mode='HTML',reply_markup=markup)
                    if sent:ids.append(sent.message_id)
        else:
            for entry in preview_entries:
                btn=entry.get('button')
                markup=InlineKeyboardMarkup([[btn]]) if btn is not None else None
                cap=entry['caption']+('\n<i>点击下方按钮打开独立交互视图</i>' if markup is not None else '')
                with open(entry['path'],'rb') as preview_file:
                    sent=await context.bot.send_photo(
                        chat_id=chat_id,photo=preview_file,caption=cap,
                        parse_mode='HTML',reply_markup=markup)
                if sent:ids.append(sent.message_id)
                if is_cli_bot and entry.get('kind')=='mermaid':
                    try:
                        from .cli_bridge import record_cli_visual
                        record_cli_visual(title=entry['title'],kind='mermaid',source_path=entry.get('viewer_path'),
                                          preview_path=entry['path'],source_text=entry.get('source_text'),web_url=entry.get('web_url'))
                    except Exception:
                        pass

        for doc in source_docs:
            with open(doc['source_path'],'rb') as source:
                sent=await context.bot.send_document(
                    chat_id=chat_id,document=source,filename=doc['filename'],
                    caption=doc['caption'])
            if sent:ids.append(sent.message_id)

        if is_cli_bot:
            try:
                from .cli_bridge import record_cli_visual
                for doc in source_docs:
                    record_cli_visual(title=doc['title'],kind=doc['fmt'],source_path=doc['source_path'],
                                      preview_path=None,web_url=doc.get('web_url'))
            except Exception:
                pass

        if fallback_controls:
            msg_ids=facts.get('message_ids') or []
            mid=msg_ids[-1] if msg_ids else None
            if mid:
                cached_msg=getattr(context.bot,'messages',{}).get(mid)
                existing=cached_msg.get('reply_markup') if isinstance(cached_msg,dict) else getattr(cached_msg,'reply_markup',None)
                merged=_merge_markup(existing,fallback_controls)
                if merged:
                    await context.bot.edit_message_reply_markup(chat_id=chat_id,message_id=mid,reply_markup=merged)
    if ids:
        from .telegram_records import bind_record
        await bind_record(db,row,ids)
