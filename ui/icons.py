# -*- coding: utf-8 -*-
"""统一图标体系：本地 SVG + 显式 tint 染色。"""

from __future__ import annotations

import os
import sys
from functools import lru_cache

from PyQt6.QtCore import QByteArray, QSize, Qt
from PyQt6.QtGui import QColor, QIcon, QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import QLabel

from ui.layout_metrics import ICON_MUTED, PRIMARY_ACTIVE

ICON_FILES = {
    # 品牌资源（优先 brand/，旧 app.ico 仅作兼容回退）
    'app': ('resources', 'brand', 'pengtools-app-v2.ico'),
    # 高对比任务栏/托盘 ICO：浅底深标，不跟随夜间主题变黑
    'app_taskbar_hc': ('resources', 'brand', 'pengtools-taskbar-hc.ico'),
    'app_taskbar_hc_svg': ('resources', 'brand', 'pengtools-taskbar-hc.svg'),
    'app_mark': ('resources', 'brand', 'pengtools-app-mark.svg'),
    'tray_mark': ('resources', 'brand', 'pengtools-tray-mark.svg'),
    'floating_mark': ('resources', 'brand', 'pengtools-floating-mark.svg'),
    'app_legacy_ico': ('resources', 'app.ico'),
    'app_legacy_png': ('resources', 'app-icon.png'),
    'dropdown': ('resources', 'chevron_down.svg'),
    'chevron-up': ('resources', 'icons', 'chevron-up.svg'),
    'chevron-right': ('resources', 'icons', 'chevron-right.svg'),
    'chevron-down-tree': ('resources', 'icons', 'chevron-down-tree.svg'),
    'check': ('resources', 'check_white.svg'),
    'home': ('resources', 'icons', 'home.svg'),
    'requirements': ('resources', 'icons', 'requirements.svg'),
    'code-merge': ('resources', 'icons', 'code-merge.svg'),
    'release': ('resources', 'icons', 'release.svg'),
    'doc-update': ('resources', 'icons', 'doc-update.svg'),
    'document-id': ('resources', 'icons', 'document-id.svg'),
    'vin': ('resources', 'icons', 'vin.svg'),
    'shield-key': ('resources', 'icons', 'shield-key.svg'),
    'operations': ('resources', 'icons', 'operations.svg'),
    'settings': ('resources', 'icons', 'settings.svg'),
    'daily-report': ('resources', 'icons', 'daily-report.svg'),
    'learning': ('resources', 'icons', 'learning.svg'),
    'search': ('resources', 'icons', 'search.svg'),
    'add': ('resources', 'icons', 'add.svg'),
    'delete': ('resources', 'icons', 'delete.svg'),
    'edit': ('resources', 'icons', 'edit.svg'),
    'expand': ('resources', 'icons', 'expand.svg'),
    'collapse': ('resources', 'icons', 'collapse.svg'),
    'folder-open': ('resources', 'icons', 'folder-open.svg'),
    'copy': ('resources', 'icons', 'copy.svg'),
    'lock': ('resources', 'icons', 'lock.svg'),
    'unlock': ('resources', 'icons', 'unlock.svg'),
    'xml': ('resources', 'icons', 'xml.svg'),
    'json': ('resources', 'icons', 'json.svg'),
    'success': ('resources', 'icons', 'success.svg'),
    'warning': ('resources', 'icons', 'warning.svg'),
    'error': ('resources', 'icons', 'error.svg'),
    'info': ('resources', 'icons', 'info.svg'),
    'import': ('resources', 'icons', 'import.svg'),
    'export': ('resources', 'icons', 'export.svg'),
    'refresh': ('resources', 'icons', 'refresh.svg'),
    'more': ('resources', 'icons', 'more.svg'),
    'drag': ('resources', 'icons', 'drag.svg'),
    'calendar': ('resources', 'icons', 'calendar.svg'),
    'filter': ('resources', 'icons', 'filter.svg'),
    'sort': ('resources', 'icons', 'sort.svg'),
    'save': ('resources', 'icons', 'save.svg'),
    'terminal': ('resources', 'icons', 'terminal.svg'),
    'database': ('resources', 'icons', 'database.svg'),
    'chat': ('resources', 'icons', 'chat.svg'),
    'workbench': ('resources', 'icons', 'workbench.svg'),
    'external-open': ('resources', 'icons', 'external-open.svg'),
    'api-debug': ('resources', 'icons', 'api-debug.svg'),
    'eye': ('resources', 'icons', 'eye.svg'),
    'eye-off': ('resources', 'icons', 'eye-off.svg'),
    'close': ('resources', 'icons', 'close.svg'),
}

# brand_pixmap 角色 → ICON_FILES key
BRAND_ROLES = {
    'app': 'app',
    'app_ico': 'app',
    'app_taskbar': 'app_taskbar_hc',
    'app_taskbar_hc': 'app_taskbar_hc',
    'app_mark': 'app_mark',
    'tray': 'tray_mark',
    'floating': 'floating_mark',
}

NOTICE_ICON_ROLES = {
    'info': 'info', 'success': 'success', 'warning': 'warning',
    'error': 'error', 'danger': 'warning', 'flow': 'info',
}

# 导航 stack index → 图标角色
NAV_ICON_BY_INDEX = {
    0: 'home',
    1: 'document-id',
    2: 'release',
    3: 'doc-update',
    4: 'vin',
    5: 'shield-key',
    6: 'operations',
    7: 'settings',
    8: 'learning',
    9: 'daily-report',
    10: 'requirements',
    11: 'json',  # 格式工具
    12: 'api-debug',  # 接口排查
    13: 'search',  # 日志排查
    14: 'database',  # SQL 控制台（父级，nav 14）
    15: 'chat',  # 模型（父级，nav 15）
    16: 'chat',  # 模型聊天（nav 16）
    17: 'workbench',  # Agent 工作台（nav 17）
    18: 'database',  # Oracle
    19: 'database',  # MySQL
    20: 'database',  # OceanBase
    21: 'database',  # 达梦
    22: 'database',  # Redis
    23: 'database',  # MongoDB
    24: 'code-merge',  # AI 代码合并
}


def app_dir() -> str:
    return getattr(sys, '_MEIPASS', os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def resource_path(*parts: str) -> str:
    return os.path.join(app_dir(), *parts)


def icon_file(role: str) -> str:
    parts = ICON_FILES.get(role)
    if not parts:
        return ''
    path = resource_path(*parts)
    return path if os.path.exists(path) else ''


def icon_url(role: str) -> str:
    path = icon_file(role)
    return path.replace('\\', '/') if path else ''


def _theme_icon_cache_dir() -> str:
    """优先落在 LOCALAPPDATA 持久缓存目录，防止 Windows 清理 %TEMP% 导致运行中下拉箭头消失。"""
    import tempfile

    candidates = []
    local_app = str(os.environ.get('LOCALAPPDATA') or '').strip()
    if local_app:
        candidates.append(os.path.join(local_app, 'PengToolsHub', 'cache', 'theme-icons'))
    candidates.append(os.path.join(tempfile.gettempdir(), 'pengtools-theme-icons'))
    for directory in candidates:
        try:
            os.makedirs(directory, exist_ok=True)
            return directory
        except OSError:
            continue
    return tempfile.gettempdir()


def tinted_icon_url(role: str, tint: str) -> str:
    """按主题色写出缓存 SVG，供 QSS 的下拉箭头、树展开箭头等稳定引用。"""
    import re

    src = icon_file(role)
    if not src or not src.lower().endswith('.svg'):
        return icon_url(role)
    safe = re.sub(r'[^A-Za-z0-9]+', '', str(tint or ''))[:12] or 'default'
    cache_dir = _theme_icon_cache_dir()
    dest = os.path.join(cache_dir, f'{role}-{safe}.svg')
    data = _svg_data_with_tint(src, tint)
    try:
        current = b''
        if os.path.isfile(dest):
            with open(dest, 'rb') as reader:
                current = reader.read()
        if current != data:
            with open(dest, 'wb') as stream:
                stream.write(data)
    except OSError:
        return icon_url(role)
    return dest.replace('\\', '/')


def _svg_data_with_tint(path: str, tint: str) -> bytes:
    with open(path, 'r', encoding='utf-8') as stream:
        data = stream.read()
    # 将 currentColor / 默认 stroke 替换为显式色
    data = data.replace('currentColor', tint)
    if 'stroke=' not in data and '<svg' in data:
        data = data.replace('<svg', f'<svg stroke="{tint}"', 1)
    return data.encode('utf-8')


def clear_icon_cache() -> None:
    """主题切换时清空 pixmap 缓存。"""
    icon_pixmap.cache_clear()
    # brand_pixmap 在本模块后部定义；运行时再清
    cache = globals().get('brand_pixmap')
    if cache is not None and hasattr(cache, 'cache_clear'):
        cache.cache_clear()


@lru_cache(maxsize=512)
def icon_pixmap(role: str, size: int = 20, tint: str = ICON_MUTED) -> QPixmap:
    path = icon_file(role)
    if not path:
        return QPixmap()
    if path.lower().endswith('.svg'):
        renderer = QSvgRenderer(QByteArray(_svg_data_with_tint(path, tint)))
        if renderer.isValid():
            pix = QPixmap(size, size)
            pix.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pix)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            renderer.render(painter)
            painter.end()
            return pix
    icon = QIcon(path)
    return icon.pixmap(QSize(size, size))


def qicon(role: str, *, size: int = 20, normal: str | None = None, active: str | None = None) -> QIcon:
    """带 Normal / Active / Selected 状态的 QIcon，默认色在调用时解析当前主题。"""
    try:
        from ui.theme_manager import ThemeManager
        palette = ThemeManager.instance().palette()
        normal = normal or palette.get('ICON_MUTED', ICON_MUTED)
        active = active or palette.get('PRIMARY_ACTIVE', PRIMARY_ACTIVE)
        disabled_tint = palette.get('DISABLED_ICON', palette.get('DISABLED_TEXT', '#A8B1C2'))
    except Exception:
        normal = normal or ICON_MUTED
        active = active or PRIMARY_ACTIVE
        disabled_tint = '#A8B1C2'
    icon = QIcon()
    normal_pix = icon_pixmap(role, size, normal)
    active_pix = icon_pixmap(role, size, active)
    if normal_pix.isNull():
        path = icon_file(role)
        return QIcon(path) if path else QIcon()
    icon.addPixmap(normal_pix, QIcon.Mode.Normal, QIcon.State.Off)
    icon.addPixmap(active_pix, QIcon.Mode.Active, QIcon.State.Off)
    icon.addPixmap(active_pix, QIcon.Mode.Selected, QIcon.State.On)
    icon.addPixmap(active_pix, QIcon.Mode.Normal, QIcon.State.On)
    disabled = icon_pixmap(role, size, disabled_tint)
    if not disabled.isNull():
        icon.addPixmap(disabled, QIcon.Mode.Disabled, QIcon.State.Off)
    return icon


def apply_icon(button, role: str, size: int = 18, *, normal: str | None = None, active: str | None = None) -> None:
    # 默认 tint 跟随当前主题
    try:
        from ui.theme_manager import ThemeManager
        pal = ThemeManager.instance().palette()
        normal = normal or pal.get('ICON_MUTED', ICON_MUTED)
        active = active or pal.get('PRIMARY_ACTIVE', PRIMARY_ACTIVE)
    except Exception:
        normal = normal or ICON_MUTED
        active = active or PRIMARY_ACTIVE
    icon = qicon(role, size=size, normal=normal, active=active)
    if icon.isNull():
        return
    if button.objectName() in ('nav-btn', 'nav-btn-settings', 'nav-sub-item'):
        # Checked navigation uses a solid selection surface, including on hover.
        from ui.theme_manager import ThemeManager
        checked_pix = icon_pixmap(role, size, ThemeManager.instance().token('NAV_ACTIVE_TEXT'))
        if not checked_pix.isNull():
            for mode in (QIcon.Mode.Normal, QIcon.Mode.Active, QIcon.Mode.Selected):
                icon.addPixmap(checked_pix, mode, QIcon.State.On)
    button.setIcon(icon)
    button.setIconSize(QSize(size, size))


def status_icon_tint(kind: str = 'info') -> str:
    """状态徽章上的图标前景色：必须与 badge 背景形成对比。优先 ON_STATUS token。"""
    try:
        from ui.theme_manager import ThemeManager
        pal = ThemeManager.instance().palette()
        on_status = pal.get('ON_STATUS') or pal.get('ON_PRIMARY') or '#EDF2EE'
        # 若 token 仍偏暗，用 TEXT_STRONG
        hexv = on_status.lstrip('#')
        if len(hexv) >= 6:
            r, g, b = int(hexv[0:2], 16), int(hexv[2:4], 16), int(hexv[4:6], 16)
            if (r * 299 + g * 587 + b * 114) / 1000 < 140:
                on_status = pal.get('TEXT_STRONG') or '#EDF2EE'
    except Exception:
        on_status = '#EDF2EE'
    return on_status


def badge_background_token(kind: str = 'info') -> str:
    """徽章背景色 token（用于对比度测试）。"""
    try:
        from ui.theme_manager import ThemeManager
        pal = ThemeManager.instance().palette()
    except Exception:
        pal = {}
    mapping = {
        'info': pal.get('PRIMARY', PRIMARY_ACTIVE),
        'success': pal.get('SUCCESS', '#19875A'),
        'warning': pal.get('WARNING', '#C77818'),
        'error': pal.get('DANGER', '#C14653'),
        'danger': pal.get('DANGER', '#C14653'),
        'flow': pal.get('PRIMARY', PRIMARY_ACTIVE),
    }
    return mapping.get(kind, mapping['info'])


def make_badge_label(kind: str = 'info', size: int = 40, icon_size: int = 22) -> QLabel:
    """状态徽章：背景为状态色，图标使用对比前景（SURFACE/ON_STATUS），不可与背景同色。"""
    role = NOTICE_ICON_ROLES.get(kind, 'info')
    tint = status_icon_tint(kind)
    badge = QLabel()
    obj = kind if kind in ('info', 'success', 'warning', 'error') else 'info'
    if kind == 'danger':
        obj = 'error'
    badge.setObjectName(f'notice-badge-{obj}')
    badge.setFixedSize(size, size)
    badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
    # 记录 tint 便于测试断言
    badge.setProperty('iconTint', tint)
    badge.setProperty('badgeKind', kind)
    pix = icon_pixmap(role, icon_size, tint)
    if not pix.isNull():
        badge.setPixmap(pix)
    return badge


def known_roles() -> tuple[str, ...]:
    return tuple(ICON_FILES.keys())


def brand_file(role: str) -> str:
    """品牌资源路径；role: app / app_mark / tray / floating。"""
    key = BRAND_ROLES.get(role, role)
    path = icon_file(key)
    if path:
        return path
    # 兼容：ICO 回退到旧 resources/app.ico
    if role in ('app', 'app_ico'):
        return icon_file('app_legacy_ico')
    return ''


@lru_cache(maxsize=128)
def brand_pixmap(role: str, size: int = 28, tint: str = PRIMARY_ACTIVE) -> QPixmap:
    """加载品牌 SVG（按 tint 染色）或 ICO/PNG。"""
    path = brand_file(role)
    if not path:
        # 二次回退：floating/tray 失败时用 app ico
        path = brand_file('app')
    if not path:
        return QPixmap()
    if path.lower().endswith('.svg'):
        try:
            renderer = QSvgRenderer(QByteArray(_svg_data_with_tint(path, tint)))
            if renderer.isValid():
                pix = QPixmap(size, size)
                pix.fill(Qt.GlobalColor.transparent)
                painter = QPainter(pix)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                renderer.render(painter)
                painter.end()
                return pix
        except Exception:
            pass
        return QPixmap()
    icon = QIcon(path)
    return icon.pixmap(QSize(size, size))


def brand_window_icon() -> QIcon:
    """窗口 / 任务栏 / Alt+Tab 图标：优先高对比 ICO，不随主题变暗。"""
    hc = brand_file('app_taskbar') or icon_file('app_taskbar_hc')
    if hc:
        return QIcon(hc)
    path = brand_file('app')
    if path:
        return QIcon(path)
    legacy = icon_file('app_legacy_ico')
    return QIcon(legacy) if legacy else QIcon()


def brand_taskbar_icon() -> QIcon:
    """任务栏专用高对比图标（与主题 tint 无关）。"""
    return brand_window_icon()


def brand_tray_icon() -> QIcon:
    """托盘图标：优先高对比 ICO，保证黑/浅任务栏可见；失败再回退主题染色 SVG。"""
    hc = brand_file('app_taskbar') or icon_file('app_taskbar_hc')
    if hc:
        icon = QIcon(hc)
        if not icon.isNull():
            return icon
    # 回退：固定 Prism 安全主色 tint 的 tray SVG，避免夜间主题染成近黑
    prism_tray_tint = '#6C58D9'
    for size in (20, 16, 24, 32):
        pix = brand_pixmap('tray', size=size, tint=prism_tray_tint)
        if not pix.isNull():
            icon = QIcon()
            icon.addPixmap(pix)
            for extra in (16, 20, 24, 32):
                if extra == size:
                    continue
                extra_pix = brand_pixmap('tray', size=extra, tint=prism_tray_tint)
                if not extra_pix.isNull():
                    icon.addPixmap(extra_pix)
            return icon
    return brand_window_icon()
