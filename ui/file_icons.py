# -*- coding: utf-8 -*-
"""Zero-COM crisp vector file-type icons and human-readable type labels.

Avoids Windows Shell per-file COM probing (`QFileIconProvider.icon(QFileInfo)`)
inside Chromium/QtWebEngine processes while keeping distinct, HiDPI-sharp icons
for folders, Office docs, SQL/code, data formats, archives, logs, and images.
"""

from __future__ import annotations

import os
from functools import lru_cache

from PyQt6.QtCore import QByteArray, Qt
from PyQt6.QtGui import QIcon, QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer

# (category_key, badge_text, accent_hex, tint_bg_hex, zh_label, en_label)
_CATEGORY_SPECS: dict[str, tuple[str, str, str, str, str]] = {
    'word': ('W', '#2B579A', '#EAF1FB', 'Word 文档', 'Word Document'),
    'excel': ('X', '#217346', '#E8F5EE', 'Excel 表格', 'Excel Workbook'),
    'csv': ('CSV', '#217346', '#E8F5EE', 'CSV 表格', 'CSV File'),
    'ppt': ('P', '#D24726', '#FCEEE9', 'PPT 演示文稿', 'PowerPoint'),
    'pdf': ('PDF', '#DC2626', '#FDECEC', 'PDF 文档', 'PDF Document'),
    'sql': ('SQL', '#6C58D9', '#EFEBFD', 'SQL 脚本', 'SQL Script'),
    'json': ('{}', '#B45309', '#FEF3C7', 'JSON 文件', 'JSON File'),
    'xml': ('<>', '#0891B2', '#E0F7FA', 'XML 文件', 'XML File'),
    'html': ('<>', '#EA580C', '#FFF1E6', '网页文件', 'HTML Document'),
    'yaml': ('YML', '#0F766E', '#E6F7F5', '配置文件', 'Config File'),
    'code': ('</>', '#3B5CCC', '#EBF0FD', '代码文件', 'Source File'),
    'script': ('>_', '#4F46E5', '#EEF2FF', '脚本文件', 'Script File'),
    'markdown': ('MD', '#475569', '#F1F5F9', 'Markdown 文档', 'Markdown'),
    'text': ('TXT', '#64748B', '#F1F5F9', '文本文档', 'Text Document'),
    'log': ('LOG', '#92400E', '#FEF3C7', '日志文件', 'Log File'),
    'image': ('IMG', '#0284C7', '#E0F2FE', '图片文件', 'Image'),
    'archive': ('ZIP', '#B45309', '#FEF3C7', '压缩包', 'Archive'),
    'cert': ('KEY', '#0D9488', '#CCFBF1', '证书/密钥', 'Certificate / Key'),
    'binary': ('BIN', '#6B7280', '#F3F4F6', '可执行文件', 'Application'),
    'file': ('', '#64748B', '#F4F3FA', '文件', 'File'),
}

_EXT_TO_CATEGORY: dict[str, str] = {
    # Office
    '.doc': 'word', '.docx': 'word', '.docm': 'word', '.rtf': 'word', '.wps': 'word', '.odt': 'word',
    '.xls': 'excel', '.xlsx': 'excel', '.xlsm': 'excel', '.xlsb': 'excel', '.et': 'excel', '.ods': 'excel',
    '.csv': 'csv', '.tsv': 'csv',
    '.ppt': 'ppt', '.pptx': 'ppt', '.pptm': 'ppt', '.dps': 'ppt', '.odp': 'ppt',
    '.pdf': 'pdf',
    # Database & structured data
    '.sql': 'sql', '.ddl': 'sql', '.dml': 'sql', '.pks': 'sql', '.pkb': 'sql', '.prc': 'sql', '.fnc': 'sql',
    '.json': 'json', '.json5': 'json', '.jsonl': 'json', '.har': 'json',
    '.xml': 'xml', '.xsd': 'xml', '.xsl': 'xml', '.xslt': 'xml', '.wsdl': 'xml', '.pom': 'xml',
    '.html': 'html', '.htm': 'html', '.xhtml': 'html',
    '.yml': 'yaml', '.yaml': 'yaml', '.toml': 'yaml', '.ini': 'yaml', '.cfg': 'yaml',
    '.conf': 'yaml', '.properties': 'yaml', '.env': 'yaml',
    # Code & scripts
    '.py': 'code', '.pyw': 'code', '.js': 'code', '.mjs': 'code', '.cjs': 'code',
    '.ts': 'code', '.tsx': 'code', '.jsx': 'code', '.vue': 'code', '.svelte': 'code',
    '.java': 'code', '.kt': 'code', '.scala': 'code', '.groovy': 'code',
    '.go': 'code', '.rs': 'code', '.c': 'code', '.h': 'code', '.cpp': 'code', '.hpp': 'code', '.cs': 'code',
    '.css': 'code', '.scss': 'code', '.less': 'code', '.qss': 'code',
    '.sh': 'script', '.bash': 'script', '.zsh': 'script', '.bat': 'script', '.cmd': 'script', '.ps1': 'script',
    # Docs & logs
    '.md': 'markdown', '.markdown': 'markdown',
    '.txt': 'text',
    '.log': 'log', '.out': 'log', '.err': 'log', '.trace': 'log',
    # Media
    '.png': 'image', '.jpg': 'image', '.jpeg': 'image', '.gif': 'image',
    '.bmp': 'image', '.webp': 'image', '.ico': 'image', '.svg': 'image', '.tif': 'image', '.tiff': 'image',
    # Archives
    '.zip': 'archive', '.rar': 'archive', '.7z': 'archive', '.tar': 'archive',
    '.gz': 'archive', '.tgz': 'archive', '.bz2': 'archive', '.xz': 'archive',
    '.jar': 'archive', '.war': 'archive', '.ear': 'archive',
    # Security
    '.pem': 'cert', '.crt': 'cert', '.cer': 'cert', '.key': 'cert', '.pfx': 'cert', '.p12': 'cert', '.jks': 'cert',
    # Binaries
    '.exe': 'binary', '.msi': 'binary', '.dll': 'binary', '.so': 'binary', '.whl': 'binary',
}


def _folder_svg() -> str:
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<path d="M2.5 6.5A2 2 0 0 1 4.5 4.5H9.2L11 6.5H19.5A2 2 0 0 1 21.5 8.5V17.8A2 2 0 0 1 19.5 19.8H4.5A2 2 0 0 1 2.5 17.8Z" '
        'fill="#F6C453" stroke="#D1941E" stroke-width="1.2" stroke-linejoin="round"/>'
        '<path d="M2.5 9.2H21.5V17.8A2 2 0 0 1 19.5 19.8H4.5A2 2 0 0 1 2.5 17.8Z" '
        'fill="#FBD36B" stroke="#D1941E" stroke-width="1.2" stroke-linejoin="round"/>'
        '</svg>'
    )


def _document_svg(badge: str, accent: str, tint_bg: str) -> str:
    if not badge:
        # Generic clean folded document sheet
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            '<path d="M5 2.5H14.2L19 7.3V20.5A1.5 1.5 0 0 1 17.5 22H5.5A1.5 1.5 0 0 1 4 20.5V4A1.5 1.5 0 0 1 5.5 2.5Z" '
            f'fill="#FFFFFF" stroke="#B7B1CC" stroke-width="1.25" stroke-linejoin="round"/>'
            '<path d="M14 2.5V7.5H19" fill="#EFEBF8" stroke="#B7B1CC" stroke-width="1.2" stroke-linejoin="round"/>'
            '<line x1="7.5" y1="11.5" x2="15.5" y2="11.5" stroke="#9B94B4" stroke-width="1.4" stroke-linecap="round"/>'
            '<line x1="7.5" y1="14.8" x2="15.5" y2="14.8" stroke="#B7B1CC" stroke-width="1.4" stroke-linecap="round"/>'
            '<line x1="7.5" y1="18.1" x2="12.5" y2="18.1" stroke="#B7B1CC" stroke-width="1.4" stroke-linecap="round"/>'
            '</svg>'
        )

    safe_badge = (
        badge.replace('&', '&amp;')
        .replace('<', '&lt;')
        .replace('>', '&gt;')
    )
    if len(badge) == 1:
        font_size = '9.2'
        text_y = '17.8'
    elif len(badge) == 2:
        font_size = '7.4'
        text_y = '17.3'
    else:
        font_size = '5.8'
        text_y = '16.9'

    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
        '<path d="M5.5 2.2H14.3L19.2 7.1V20.3A1.5 1.5 0 0 1 17.7 21.8H5.5A1.5 1.5 0 0 1 4 20.3V3.7A1.5 1.5 0 0 1 5.5 2.2Z" '
        f'fill="#FFFFFF" stroke="{accent}" stroke-opacity="0.55" stroke-width="1.2" stroke-linejoin="round"/>'
        f'<path d="M14.1 2.2V7.2H19.2" fill="{tint_bg}" stroke="{accent}" stroke-opacity="0.55" stroke-width="1.15" stroke-linejoin="round"/>'
        f'<rect x="2.2" y="10.2" width="18.4" height="9.6" rx="2.3" fill="{accent}"/>'
        f'<text x="11.4" y="{text_y}" text-anchor="middle" fill="#FFFFFF" '
        f'font-family="Segoe UI, Microsoft YaHei UI, Arial, sans-serif" font-size="{font_size}" font-weight="700">{safe_badge}</text>'
        '</svg>'
    )


@lru_cache(maxsize=64)
def _icon_for_category(category: str) -> QIcon:
    svg = _folder_svg() if category == 'folder' else _document_svg(*_CATEGORY_SPECS.get(category, _CATEGORY_SPECS['file'])[:3])
    renderer = QSvgRenderer(QByteArray(svg.encode('utf-8')))
    icon = QIcon()
    if not renderer.isValid():
        return icon
    for base_size in (16, 20, 24):
        for scale in (1, 2):
            px = base_size * scale
            pix = QPixmap(px, px)
            pix.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pix)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            renderer.render(painter)
            painter.end()
            if scale > 1:
                pix.setDevicePixelRatio(float(scale))
            icon.addPixmap(pix)
    return icon


def file_category(name_or_path: str = '', *, is_dir: bool = False) -> str:
    if is_dir:
        return 'folder'
    ext = os.path.splitext(str(name_or_path or '').strip())[1].lower()
    return _EXT_TO_CATEGORY.get(ext, 'file')


def file_type_icon(name_or_path: str = '', *, is_dir: bool = False) -> QIcon:
    """Return a cached vector QIcon for a folder or file name/path without Shell COM calls."""
    return _icon_for_category(file_category(name_or_path, is_dir=is_dir))


def file_type_label(name_or_path: str = '', *, is_dir: bool = False, zh: bool = True) -> str:
    """Return a clean localized file type description without slow MIME/Shell lookups."""
    if is_dir:
        return '文件夹' if zh else 'Folder'
    raw = str(name_or_path or '').strip()
    ext = os.path.splitext(raw)[1].lower()
    cat = _EXT_TO_CATEGORY.get(ext)
    if cat and cat in _CATEGORY_SPECS:
        return _CATEGORY_SPECS[cat][3 if zh else 4]
    if ext and len(ext) <= 10:
        tag = ext[1:].upper()
        return f'{tag} 文件' if zh else f'{tag} File'
    return '文件' if zh else 'File'
