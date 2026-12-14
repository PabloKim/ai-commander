"""Save a finished task's result as files the user can open or download.

Files go to tools/ai-collab/outputs/<task id>/ in the user's own checkout
(git-ignored, never pushed). result.md is the full answer; result.html is the
same content as a readable page (escaped, no scripts) that can be printed to PDF.
"""
from __future__ import annotations

from datetime import datetime
import html
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from xml.sax.saxutils import escape as xml_escape
import zipfile

import collab

OUT_DIR = 'tools/ai-collab/outputs'
FORMATS = ('docx', 'pdf')        # main file the user picks; md/html are always kept too
DEFAULT_FORMAT = 'docx'


def wanted(task: dict) -> bool:
    return task.get('deliver', True) is not False


def fmt(task: dict) -> str:
    f = str(task.get('deliver_format') or DEFAULT_FORMAT).lower()
    return f if f in FORMATS else DEFAULT_FORMAT


def compose_md(task: dict, answer: dict) -> str:
    lines = [f'# AI커맨더 결과 — {task["id"]}', '',
             f'- 기록 시각: {datetime.now().astimezone().isoformat(timespec="seconds")}',
             f'- 헤드: {answer.get("head") or (task.get("roles") or {}).get("head", "")}', '',
             '## 지시', '', str(task.get('goal', '')).strip(), '']
    brief = [str(b) for b in (answer.get('brief') or []) if str(b).strip()]
    if brief:
        lines += ['## 요약', ''] + [f'{i}. {b}' for i, b in enumerate(brief, 1)] + ['']
    lines += ['## 결과', '', str(answer.get('final', '')).strip(), '']
    return collab.mask_secrets('\n'.join(lines))


def _inline(text: str) -> str:
    t = html.escape(text)
    t = re.sub(r'`([^`]+)`', r'<code>\1</code>', t)
    return re.sub(r'\*\*([^*]+)\*\*', r'<b>\1</b>', t)


def md_to_html(md: str, title: str) -> str:
    """Small, safe Markdown subset: headings, lists, code blocks, tables as text, paragraphs."""
    out, para, lst, code = [], [], None, None

    def flush():
        nonlocal para, lst
        if para:
            out.append('<p>' + '<br>'.join(_inline(x) for x in para) + '</p>')
            para = []
        if lst:
            out.append(f'</{lst}>')
            lst = None

    for line in md.splitlines():
        if code is not None:
            if line.strip().startswith('```'):
                out.append('<pre>' + html.escape('\n'.join(code)) + '</pre>')
                code = None
            else:
                code.append(line)
            continue
        s = line.strip()
        if s.startswith('```'):
            flush()
            code = []
        elif not s:
            flush()
        elif m := re.match(r'^(#{1,4})\s+(.*)', s):
            flush()
            n = len(m.group(1))
            out.append(f'<h{n}>{_inline(m.group(2))}</h{n}>')
        elif m := re.match(r'^(?:[-*]|(\d+)[.)])\s+(.*)', s):
            kind = 'ol' if m.group(1) else 'ul'
            if para:
                out.append('<p>' + '<br>'.join(_inline(x) for x in para) + '</p>')
                para = []
            if lst != kind:
                if lst:
                    out.append(f'</{lst}>')
                out.append(f'<{kind}>')
                lst = kind
            out.append(f'<li>{_inline(m.group(2))}</li>')
        else:
            if lst:
                out.append(f'</{lst}>')
                lst = None
            para.append(line)
    if code is not None:
        out.append('<pre>' + html.escape('\n'.join(code)) + '</pre>')
    flush()
    style = ('body{font-family:"Malgun Gothic","Apple SD Gothic Neo",sans-serif;max-width:860px;margin:32px auto;'
             'padding:0 20px;line-height:1.65;color:#222}h1{font-size:22px;border-bottom:2px solid #333}'
             'h2{font-size:18px;margin-top:28px}pre{background:#f4f4f4;padding:12px;overflow:auto;'
             'white-space:pre-wrap}code{background:#f0f0f0;padding:1px 4px}li{margin:3px 0}')
    return (f'<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
            f'<style>{style}</style></head><body>' + '\n'.join(out) + '</body></html>\n')


_W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
_DOCX_TYPES = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
               '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
               '<Default Extension="xml" ContentType="application/xml"/>'
               '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.'
               'wordprocessingml.document.main+xml"/>'
               '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.'
               'wordprocessingml.styles+xml"/></Types>')
_DOCX_RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
              '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
              '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
              'officeDocument" Target="word/document.xml"/></Relationships>')
_DOC_RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
             '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
             'styles" Target="styles.xml"/></Relationships>')
_FONT = '<w:rFonts w:ascii="Malgun Gothic" w:hAnsi="Malgun Gothic" w:eastAsia="Malgun Gothic"/>'


def _style(sid: str, name: str, size: int, bold: bool = False, mono: bool = False) -> str:
    font = '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:eastAsia="Malgun Gothic"/>' if mono else _FONT
    default = ' w:default="1"' if sid == 'Normal' else ''
    return (f'<w:style w:type="paragraph"{default} w:styleId="{sid}"><w:name w:val="{name}"/>'
            + ('' if sid == 'Normal' else '<w:basedOn w:val="Normal"/>')
            + '<w:pPr><w:spacing w:after="120" w:line="300" w:lineRule="auto"/></w:pPr>'
            f'<w:rPr>{font}{"<w:b/>" if bold else ""}<w:sz w:val="{size}"/></w:rPr></w:style>')


_DOCX_STYLES = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:styles xmlns:w="{_W}">'
                + _style('Normal', 'Normal', 21) + _style('Heading1', 'heading 1', 32, True)
                + _style('Heading2', 'heading 2', 27, True) + _style('Heading3', 'heading 3', 24, True)
                + _style('Heading4', 'heading 4', 22, True) + _style('Code', 'Code', 19, mono=True)
                + '</w:styles>')


def _runs(text: str) -> str:
    out = []
    for part in re.split(r'(\*\*[^*]+\*\*|`[^`]+`)', text):
        if not part:
            continue
        props = ''
        if part.startswith('**') and part.endswith('**') and len(part) > 4:
            part, props = part[2:-2], '<w:b/>'
        elif part.startswith('`') and part.endswith('`') and len(part) > 2:
            part, props = part[1:-1], '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/>'
        out.append(f'<w:r>{"<w:rPr>" + props + "</w:rPr>" if props else ""}'
                   f'<w:t xml:space="preserve">{xml_escape(part)}</w:t></w:r>')
    return ''.join(out)


def _para(text: str, style: str = '', indent: int = 0) -> str:
    ppr = (f'<w:pStyle w:val="{style}"/>' if style else '') + (f'<w:ind w:left="{indent}" w:hanging="280"/>'
                                                              if indent else '')
    return f'<w:p>{"<w:pPr>" + ppr + "</w:pPr>" if ppr else ""}{_runs(text) if style != "Code" else _code(text)}</w:p>'


def _code(text: str) -> str:
    return f'<w:r><w:t xml:space="preserve">{xml_escape(text)}</w:t></w:r>'


def md_to_docx(md: str, target: Path) -> None:
    """Plain Word file (no extra packages): opens in Word and in Google Docs for editing."""
    body, code = [], None
    for line in md.splitlines():
        if code is not None:
            if line.strip().startswith('```'):
                code = None
            else:
                body.append(_para(line, 'Code'))
            continue
        s = line.strip()
        if s.startswith('```'):
            code = []
        elif not s:
            continue
        elif m := re.match(r'^(#{1,4})\s+(.*)', s):
            body.append(_para(m.group(2), f'Heading{len(m.group(1))}'))
        elif m := re.match(r'^[-*]\s+(.*)', s):
            body.append(_para('• ' + m.group(1), indent=400))
        elif m := re.match(r'^(\d+)[.)]\s+(.*)', s):
            body.append(_para(f'{m.group(1)}. {m.group(2)}', indent=400))
        else:
            body.append(_para(line))
    doc = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="{_W}"><w:body>'
           + ''.join(body) + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
           '<w:pgMar w:top="1440" w:right="1300" w:bottom="1440" w:left="1300" w:header="720" w:footer="720" '
           'w:gutter="0"/></w:sectPr></w:body></w:document>')
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml', _DOCX_TYPES)
        z.writestr('_rels/.rels', _DOCX_RELS)
        z.writestr('word/_rels/document.xml.rels', _DOC_RELS)
        z.writestr('word/document.xml', doc)
        z.writestr('word/styles.xml', _DOCX_STYLES)


def browsers() -> list[str]:
    """Chrome or Edge (Edge is on every Windows PC) for printing the HTML to PDF."""
    roots = [os.environ.get(k, '') for k in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA')]
    rel = (r'Google\Chrome\Application\chrome.exe', r'Microsoft\Edge\Application\msedge.exe')
    found = [os.path.join(r, x) for x in rel for r in roots if r and os.path.isfile(os.path.join(r, x))]
    found += [p for p in (shutil.which(n) for n in ('google-chrome', 'chromium', 'chromium-browser',
                                                     'msedge', 'chrome')) if p]
    return found


def html_to_pdf(page: Path, target: Path, timeout: int = 90) -> bool:
    for exe in browsers():
        with tempfile.TemporaryDirectory() as prof:
            try:
                subprocess.run([exe, '--headless=new', '--disable-gpu', '--no-first-run', '--no-sandbox',
                                f'--user-data-dir={prof}', '--no-pdf-header-footer',
                                f'--print-to-pdf={target}', page.resolve().as_uri()],
                               capture_output=True, timeout=timeout, check=False)
            except (OSError, subprocess.TimeoutExpired):
                continue
        if target.is_file() and target.stat().st_size > 0:
            return True
    return False


def save(root: Path, task: dict, answer: dict) -> list[str]:
    """Write the chosen main file (Word or PDF) first, then result.md and result.html.
    Return repo-relative paths ([] if not wanted)."""
    if not wanted(task) or not str(answer.get('final', '')).strip():
        return []
    rel_dir = collab.safe_relative(f'{OUT_DIR}/{task["id"]}')
    folder = (root / rel_dir).resolve()
    if not folder.is_relative_to((root / OUT_DIR).resolve()):
        raise collab.Blocked('Delivery path leaves outputs folder')
    folder.mkdir(parents=True, exist_ok=True)
    md = compose_md(task, answer)
    (folder / 'result.md').write_text(md, encoding='utf-8')
    (folder / 'result.html').write_text(md_to_html(md, task['id']), encoding='utf-8')
    paths = []
    if fmt(task) == 'pdf':
        if html_to_pdf(folder / 'result.html', folder / 'result.pdf'):
            paths.append(f'{rel_dir}/result.pdf')
        else:   # no browser could print: give an editable Word file instead of nothing
            md_to_docx(md, folder / 'result.docx')
            paths.append(f'{rel_dir}/result.docx')
    else:
        md_to_docx(md, folder / 'result.docx')
        paths.append(f'{rel_dir}/result.docx')
    return paths + [f'{rel_dir}/result.md', f'{rel_dir}/result.html']
