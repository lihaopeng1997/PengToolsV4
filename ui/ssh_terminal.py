# -*- coding: utf-8 -*-
"""简易 SSH 终端（开源自研：TerminalEmulator ScreenModel + QPainter 渲染 + PTY 直通）。

视觉原则：终端是独立「控制台岛」——与浅色页面强对比，色相贴主题主色（绿/蓝/棕/薄荷），
避免与侧栏/卡片糊成同色，也不用刺眼的纯霓虹。
"""
from __future__ import annotations

import re
from typing import Optional, Tuple

from PyQt6.QtCore import Qt, QObject, QTimer, pyqtSignal, QRect, QPoint, QEvent
from PyQt6.QtGui import (
    QColor, QFont, QFontInfo, QFontMetrics, QFontMetricsF, QKeyEvent, QMouseEvent,
    QPainter, QPalette, QPen, QBrush, QInputMethodEvent,
)
from PyQt6.QtWidgets import (
    QAbstractScrollArea, QApplication, QCheckBox, QHBoxLayout, QLabel, QLineEdit,
    QMenu, QPushButton, QVBoxLayout, QWidget,
)

from tools.ops_ssh_shell import InteractiveShell
from tools.terminal_emulator import TerminalEmulator, Cell, CellStyle, DEFAULT_STYLE

TERM_PAD_X = 8
TERM_PAD_Y = 5
TERM_FONT_PT_DEFAULT = 10
TERM_FONT_PT_MIN = 8
TERM_FONT_PT_MAX = 24


def pick_terminal_font(point_size: int = TERM_FONT_PT_DEFAULT) -> QFont:
    """选择系统可用的等宽字体；不二次乘 DPI。"""
    from PyQt6.QtGui import QFontDatabase
    size = max(TERM_FONT_PT_MIN, min(TERM_FONT_PT_MAX, int(point_size or TERM_FONT_PT_DEFAULT)))
    from ui.theme_manager import FONT_MONO_FAMILIES
    preferred = FONT_MONO_FAMILIES + ('Cascadia Code', 'Lucida Console')
    families = set(QFontDatabase.families())
    name = next((item for item in preferred if item in families), '')
    font = QFont(name) if name else QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setFixedPitch(True)
    font.setKerning(False)
    font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.0)
    font.setPointSize(size)
    if not QFontInfo(font).fixedPitch():
        font.setStyleHint(QFont.StyleHint.TypeWriter)
        font.setFixedPitch(True)
    return font


def terminal_font_metrics(font: QFont) -> dict:
    """纯诊断 helper：获取等宽字体及单格尺寸信息，不记录用户终端内容。"""
    fm = QFontMetrics(font)
    info = QFontInfo(font)
    adv_0 = int(fm.horizontalAdvance('0'))
    adv_M = int(fm.horizontalAdvance('M'))
    adv_W = int(fm.horizontalAdvance('W'))
    cell_w = max(1, adv_0)
    cell_h = max(1, int(fm.height()) + 1)
    return {
        'family': font.family(),
        'actual_family': info.family(),
        'fixed_pitch': info.fixedPitch(),
        'advance_0': adv_0,
        'advance_M': adv_M,
        'advance_W': adv_W,
        'cell_width': cell_w,
        'cell_height': cell_h,
    }


def terminal_cell_metrics(font: QFont) -> dict:
    """逻辑像素 cell 尺寸；优先使用单个标准 ASCII cell advance ('0')，避免宽字符拉大字距。"""
    fm = QFontMetrics(font)
    cell_width = max(1, int(fm.horizontalAdvance('0')))
    cell_height = max(1, int(fm.height()) + 1)
    ascent = max(1, int(fm.ascent()))
    return {
        'cell_width': cell_width,
        'cell_height': cell_height,
        'ascent': ascent,
        'baseline_offset': ascent,
    }


def resolve_terminal_cell_style(
    style: CellStyle,
    default_fg: str = '#E8EEF4',
    default_bg: str = '#121A22',
) -> dict:
    """计算单个 CellStyle 在当前主题与 ANSI 属性下的实际渲染样式。

    返回字典：
    - foreground / fg: 有效前景色（支持 reverse 互换）
    - background / bg: 有效背景色（支持 reverse 互换）
    - bold: 是否粗体
    - italic: 是否斜体
    - underline: 是否下划线
    - dim: 是否暗淡
    - hidden: 是否隐藏
    - reverse: 是否反色
    """
    raw_fg = style.fg or default_fg
    raw_bg = style.bg or default_bg

    if style.reverse:
        eff_fg = raw_bg
        eff_bg = raw_fg
    else:
        eff_fg = raw_fg
        eff_bg = style.bg or default_bg

    return {
        'foreground': eff_fg,
        'background': eff_bg,
        'fg': eff_fg,
        'bg': eff_bg,
        'bold': style.bold,
        'italic': style.italic,
        'underline': style.underline,
        'dim': style.dim,
        'hidden': style.hidden,
        'reverse': style.reverse,
    }


def build_row_foreground_runs(row: list[Cell], default_fg: str = '') -> list[dict]:
    """将一行 Cell 拆分为连续可打印 ASCII text run 与独立 wide/特殊字符 cell。

    连续 ASCII run 必须满足：
    - cell.width == 1
    - 单字符且属于可打印 ASCII (32 <= ord(ch) <= 126)
    - 相同完整的 CellStyle (fg, bg, bold, dim, italic, underline, reverse, hidden)
    非 ASCII、wide cell (width==2)、trailing cell (width==0)、或样式变化均切分 run。
    """
    runs: list[dict] = []
    current_run: dict | None = None

    for col_idx, cell in enumerate(row):
        if cell.width == 0:
            # wide char 尾部占位 cell，打断当前 run 并跳过
            if current_run is not None:
                runs.append(current_run)
                current_run = None
            continue

        ch = cell.char or ' '
        is_ascii_printable = (cell.width == 1 and len(ch) == 1 and 32 <= ord(ch) <= 126)
        style = cell.style
        fg = style.fg or default_fg

        if is_ascii_printable:
            if current_run is not None:
                # 严格按完整 CellStyle 对比切分 boundary
                if current_run['style'] == style:
                    current_run['text'] += ch
                    current_run['width'] += 1
                    continue
                else:
                    runs.append(current_run)
                    current_run = None

            current_run = {
                'kind': 'ascii_run',
                'col': col_idx,
                'text': ch,
                'style': style,
                'fg': fg,
                'width': 1,
            }
        else:
            if current_run is not None:
                runs.append(current_run)
                current_run = None

            if cell.char and cell.char != ' ':
                runs.append({
                    'kind': 'single',
                    'col': col_idx,
                    'text': cell.char,
                    'style': style,
                    'fg': fg,
                    'width': max(1, cell.width),
                })

    if current_run is not None:
        runs.append(current_run)

    return runs


def terminal_grid_size(
    view_width: int,
    view_height: int,
    cell_width: int,
    cell_height: int,
    *,
    pad_x: int = TERM_PAD_X,
    pad_y: int = TERM_PAD_Y,
) -> tuple[int, int]:
    usable_w = max(0, int(view_width) - 2 * int(pad_x))
    usable_h = max(0, int(view_height) - 2 * int(pad_y))
    cols = max(1, usable_w // max(1, int(cell_width)))
    rows = max(1, usable_h // max(1, int(cell_height)))
    return cols, rows


def font_locked_to_cell(font: QFont, cell_width: int) -> QFont:
    """让 ASCII 字形起点落在列格子上。

    drawText 使用字体自然 advance（粗体、合成粗体、小数像素都会比 '0' 的整数宽度更宽）。
    光标按 col * cell_width 画。两者不一致时，提示符越长，光标离实际字符越远。
    AbsoluteSpacing 加在字符之间，使第 i 个字符从 i * cell_width 起笔。
    """
    locked = QFont(font)
    locked.setKerning(False)
    locked.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.0)
    advance = QFontMetricsF(locked).horizontalAdvance('0')
    extra = float(cell_width) - advance
    if abs(extra) > 0.001:
        locked.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, extra)
    return locked


def live_view_row_shift(screen_rows: int, view_rows: int, cursor_y: int, following: bool) -> int:
    """屏幕行数大于可见行时，跟随光标上移，避免输入光标画在视口下方。"""
    screen_rows = max(0, int(screen_rows))
    view_rows = max(1, int(view_rows))
    if not following or screen_rows <= view_rows:
        return 0
    cursor_y = max(0, min(screen_rows - 1, int(cursor_y)))
    return min(screen_rows - view_rows, max(0, cursor_y - view_rows + 1))


def _theme_term_colors() -> dict:
    """专用 TERM_* token：控制台深底 + 亮字，与页面 APP_BG/SURFACE 分离。"""
    try:
        from ui.theme_manager import ThemeManager
        p = ThemeManager.instance().palette()
    except Exception:
        p = {}
    bg = p.get('TERM_BG') or '#121A22'
    fg = p.get('TERM_FG') or '#E8EEF4'
    muted = p.get('TERM_MUTED') or '#8B9AAB'
    border = p.get('TERM_BORDER') or '#2A3D48'
    primary = p.get('TERM_SYS') or p.get('PRIMARY') or '#7EC8A3'
    sel = p.get('TERM_SEL') or '#1E3D34'
    chrome = p.get('TERM_CHROME') or bg
    find_bg = p.get('TERM_FIND_BG') or chrome
    return {
        'bg': bg,
        'fg': fg,
        'muted': muted,
        'border': border,
        'primary': primary,
        'sel': sel,
        'sys': primary,
        'chrome': chrome,
        'find_bg': find_bg,
        'find': '#5C4A18',
        'find_cur': '#8A6F1E',
    }


class _ShellBridge(QObject):
    data = pyqtSignal(int, object)   # gen, bytes | str
    closed = pyqtSignal(int)         # gen
    error = pyqtSignal(int, str)     # gen, msg


class SshTerminalWidget(QWidget):
    """外壳：查找条 + 终端正文（主题协调，无割裂顶栏）。"""

    response_received = pyqtSignal()
    connection_closed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('ssh-terminal-host')
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._find_bar = QWidget()
        self._find_bar.setObjectName('ssh-find-bar')
        fl = QHBoxLayout(self._find_bar)
        fl.setContentsMargins(8, 6, 8, 6)
        fl.setSpacing(8)
        self._find_edit = QLineEdit()
        self._find_edit.setObjectName('ssh-find-edit')
        self._find_edit.setPlaceholderText('在终端中查找…')
        self._find_edit.returnPressed.connect(lambda: self.find_next(False))
        fl.addWidget(self._find_edit, 1)
        self._find_case = QCheckBox('区分大小写')
        fl.addWidget(self._find_case)
        prev_btn = QPushButton('上一个')
        prev_btn.setObjectName('ssh-find-btn')
        prev_btn.setFixedHeight(28)
        prev_btn.clicked.connect(lambda: self.find_next(True))
        next_btn = QPushButton('下一个')
        next_btn.setObjectName('ssh-find-btn')
        next_btn.setFixedHeight(28)
        next_btn.clicked.connect(lambda: self.find_next(False))
        close_btn = QPushButton('关闭')
        close_btn.setObjectName('ssh-find-btn')
        close_btn.setFixedHeight(28)
        close_btn.clicked.connect(self.hide_find)
        fl.addWidget(prev_btn)
        fl.addWidget(next_btn)
        fl.addWidget(close_btn)
        self._find_status = QLabel('')
        self._find_status.setObjectName('field-hint')
        fl.addWidget(self._find_status)
        self._find_bar.hide()
        root.addWidget(self._find_bar)

        self.view = _SshTerminalView(self)
        root.addWidget(self.view, 1)

    @property
    def shell_alive(self) -> bool:
        return self.view.shell_alive

    def attach_client(self, client, *, cols: int = 120, rows: int = 32) -> None:
        self.view.attach_client(client, cols=cols, rows=rows)

    def detach(self, *, notify: bool = False) -> None:
        self.view.detach(notify=notify)

    def append_system(self, text: str) -> None:
        self.view.append_system(text)

    def send_command_line(self, text: str) -> None:
        self.view.send_command_line(text)

    def clear(self) -> None:
        self.view.clear_and_ready()

    def setFocus(self, reason=None):  # noqa: N802
        if reason is None:
            self.view.setFocus()
        else:
            self.view.setFocus(reason)

    def setPlaceholderText(self, text: str) -> None:
        self.view.setPlaceholderText(text)

    def show_find(self):
        self._find_bar.show()
        self._find_edit.setFocus()
        self._find_edit.selectAll()

    def hide_find(self):
        self._find_bar.hide()
        self.view.clear_find_highlights()
        self.view.setFocus()

    def find_next(self, backward: bool = False):
        q = self._find_edit.text()
        n = self.view.find_in_buffer(q, backward=backward, case_sensitive=self._find_case.isChecked())
        if not q.strip():
            self._find_status.setText('')
        elif n <= 0:
            self._find_status.setText('未找到')
        else:
            self._find_status.setText(f'{n} 处')

    def refresh_theme(self):
        self.view._apply_terminal_palette()

    def send_interrupt(self) -> None:
        self.view.send_interrupt()

    def cursor_line_text(self) -> str:
        return self.view.cursor_line_text()

    def cursor_abs_row(self) -> int:
        return self.view.cursor_abs_row()


class _SshTerminalView(QAbstractScrollArea):
    """基于 TerminalEmulator ScreenModel 的 QPainter 高性能终端渲染视图。"""

    def __init__(self, host: SshTerminalWidget):
        super().__init__(host)
        self._host = host
        self.setObjectName('ssh-terminal')
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, True)

        self._terminal_font = pick_terminal_font(TERM_FONT_PT_DEFAULT)
        self.setFont(self._terminal_font)
        self._metrics = terminal_cell_metrics(self._terminal_font)
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(80)
        self._resize_timer.timeout.connect(self._apply_pty_resize)

        self._emulator = TerminalEmulator(cols=120, rows=32)
        self._shell: Optional[InteractiveShell] = None
        self._connected = False
        self._session_generation = 0
        self._ui_active = True
        self._placeholder = '未连接 — 选择服务器并点击「连接」后，可在此输入命令'
        self._system_status = ''
        self._preedit = ''
        self._colors = _theme_term_colors()

        # Selection state: (abs_row, col)
        self._sel_start: Optional[Tuple[int, int]] = None
        self._sel_end: Optional[Tuple[int, int]] = None
        self._is_mouse_selecting = False

        # Find state
        self._find_query = ''
        self._find_matches: list[tuple[int, int, int]] = []  # (abs_row, col_start, length)
        self._find_index = -1
        self._cell_font_cache: dict = {}

        self._bridge = _ShellBridge(self)
        self._bridge.data.connect(self._on_data)
        self._bridge.closed.connect(self._on_shell_closed)
        self._bridge.error.connect(self._on_shell_error)

        self.verticalScrollBar().valueChanged.connect(self._on_scroll)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)
        self._apply_terminal_palette()

    def _apply_terminal_palette(self):
        c = _theme_term_colors()
        self._colors = c
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.Base, QColor(c['bg']))
        pal.setColor(QPalette.ColorRole.Window, QColor(c['bg']))
        pal.setColor(QPalette.ColorRole.Text, QColor(c['fg']))
        pal.setColor(QPalette.ColorRole.WindowText, QColor(c['fg']))
        pal.setColor(QPalette.ColorRole.Highlight, QColor(c['sel']))
        pal.setColor(QPalette.ColorRole.HighlightedText, QColor(c['fg']))
        pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(c['muted']))
        self.setPalette(pal)

        self.setStyleSheet(
            f"QAbstractScrollArea#ssh-terminal {{"
            f" background-color: {c['bg']};"
            f" color: {c['fg']};"
            f" border: none;"
            f" border-radius: 12px;"
            f"}}"
        )
        host = self._host
        if host is not None:
            host.setStyleSheet(
                f"QWidget#ssh-terminal-host {{"
                f" background-color: {c['bg']};"
                f" border: 1px solid {c['border']};"
                f" border-radius: 14px;"
                f"}}"
                f"QWidget#ssh-find-bar {{"
                f" background-color: {c.get('find_bg') or c['chrome']};"
                f" border-bottom: 1px solid {c['border']};"
                f"}}"
            )
        self.viewport().update()

    @property
    def shell_alive(self) -> bool:
        return bool(self._shell and self._shell.alive and self._connected)

    def setPlaceholderText(self, text: str) -> None:
        self._placeholder = str(text or '')
        self.viewport().update()

    def set_ui_active(self, active: bool) -> None:
        self._ui_active = bool(active)
        if active:
            self._update_scroll_bar()
            self.viewport().update()

    def attach_client(self, client, *, cols: int = 120, rows: int = 32) -> None:
        self.detach()
        self._session_generation += 1
        gen = self._session_generation
        bridge = self._bridge

        def on_data(data):
            bridge.data.emit(gen, data)

        def on_closed():
            bridge.closed.emit(gen)

        def on_error(msg: str):
            bridge.error.emit(gen, str(msg))

        measured_cols, measured_rows = self._viewport_grid()
        if measured_cols >= 20 and measured_rows >= 4:
            cols, rows = measured_cols, measured_rows
        else:
            cols, rows = max(20, int(cols)), max(4, int(rows))
        self._emulator = TerminalEmulator(cols=cols, rows=rows)
        shell = InteractiveShell(
            on_data=on_data, on_closed=on_closed, on_error=on_error,
            width=cols, height=rows,
        )
        shell.attach_client(client, owns_client=False)
        self._shell = shell
        self._connected = True
        self._system_status = '[终端已就绪] 可直接输入命令。Ctrl+C 中断 · 右键复制/粘贴 · Ctrl+F 查找'
        self._update_scroll_bar()
        self.setFocus()
        self._resize_timer.start()
        self.viewport().update()

    def detach(self, *, notify: bool = False) -> None:
        """Tear down the local view of the shell.

        ``notify`` stays False for user-initiated disconnect and for the
        detach that precedes a re-attach: those are not remote drops. Only
        ``_on_shell_closed`` (the real remote close) emits connection_closed.
        """
        self._session_generation += 1
        shell = self._shell
        self._shell = None
        self._connected = False
        if notify:
            self._host.connection_closed.emit()
        if shell is not None:
            try:
                shell.close()
            except Exception:
                pass
        self.viewport().update()

    def append_system(self, text: str) -> None:
        """更新系统提示，绝不修改远端 screen grid、光标或状态机。"""
        self._system_status = str(text or '').strip()
        self.viewport().update()

    def clear_and_ready(self) -> None:
        """清空终端显示：同时清理本地滚动回溯与屏幕缓冲，已连接时再发 Ctrl+L 重绘提示符。"""
        self._system_status = ''
        self._find_matches = []
        self._find_index = -1
        self._sel_start = None
        self._sel_end = None
        try:
            self._emulator.scrollback.clear()
        except Exception:
            pass
        self._emulator.clear_screen()
        self._update_scroll_bar()
        self.verticalScrollBar().setValue(0)
        self.viewport().update()
        if self.shell_alive and self._shell is not None:
            try:
                self._shell.send(b'\x0c')
            except Exception as exc:
                self.append_system(f'[发送失败] {exc}')

    def send_command_line(self, text: str) -> None:
        if not self.shell_alive:
            return
        payload = str(text or '')
        if payload and not payload.endswith('\n') and not payload.endswith('\r'):
            payload = payload + '\r'
        elif payload.endswith('\n') and not payload.endswith('\r'):
            payload = payload[:-1] + '\r'
        try:
            self._shell.send(payload.encode('utf-8'))
        except Exception as exc:
            self.append_system(f'[发送失败] {exc}')

    def resize_pty(self, cols: int, rows: int) -> None:
        self._emulator.resize(cols, rows)
        if self._shell:
            try:
                self._shell.resize(cols, rows)
            except Exception:
                pass
        self._update_scroll_bar()
        self.viewport().update()

    def _on_data(self, gen: int, data: object):
        if gen != self._session_generation:
            return
        was_at_bottom = (self.verticalScrollBar().value() == self.verticalScrollBar().maximum())
        if isinstance(data, bytes):
            self._emulator.feed_bytes(data)
        elif isinstance(data, str):
            self._emulator.feed_text(data)
        if data:
            self._host.response_received.emit()

        self._update_scroll_bar()
        if was_at_bottom:
            self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())
        if self._ui_active:
            self.viewport().update()

    def _on_shell_closed(self, gen: int):
        if gen != self._session_generation:
            return
        self._connected = False
        self._host.connection_closed.emit()
        self.append_system('[会话已断开]')

    def _on_shell_error(self, gen: int, msg: str):
        if gen != self._session_generation:
            return
        self.append_system(f'[终端错误] {msg}')

    def _on_scroll(self, val: int):
        self.viewport().update()

    def _update_scroll_bar(self):
        sb = self.verticalScrollBar()
        total_scrollback = len(self._emulator.scrollback)
        sb.setRange(0, total_scrollback)
        sb.setPageStep(self._emulator.rows)

    def _cell_dimensions(self) -> Tuple[int, int]:
        cached = getattr(self, '_cached_cell_dims', None)
        font_key = (self._terminal_font.family(), self._terminal_font.pointSizeF())
        if cached is not None and getattr(self, '_cached_font_key', None) == font_key:
            return cached
        self._metrics = terminal_cell_metrics(self._terminal_font)
        dims = (int(self._metrics['cell_width']), int(self._metrics['cell_height']))
        self._cached_cell_dims = dims
        self._cached_font_key = font_key
        return dims

    def _qcolor(self, value: str) -> QColor:
        cache = getattr(self, '_color_cache', None)
        if cache is None:
            cache = {}
            self._color_cache = cache
        color = cache.get(value)
        if color is None:
            color = QColor(value)
            cache[value] = color
        return color

    def _viewport_grid(self) -> tuple[int, int]:
        cw, lh = self._cell_dimensions()
        width = int(self.viewport().width())
        height = int(self.viewport().height())
        if width < 40 or height < 40:
            return 0, 0
        return terminal_grid_size(width, height, cw, lh)

    def _view_row_shift(self, lh: int) -> int:
        usable = max(0, self.viewport().height() - 2 * TERM_PAD_Y)
        view_rows = max(1, usable // max(1, int(lh)))
        bar = self.verticalScrollBar()
        following = bar.value() == bar.maximum()
        return live_view_row_shift(
            len(self._emulator.screen.grid),
            view_rows,
            self._emulator.screen.cursor_y,
            following,
        )

    def _font_for_style(self, eff: dict, cell_width: int) -> QFont:
        base = self._terminal_font
        key = (
            base.family(),
            base.pointSize(),
            bool(eff.get('bold')),
            bool(eff.get('italic')),
            bool(eff.get('underline')),
            int(cell_width),
        )
        cached = self._cell_font_cache.get(key)
        if cached is not None:
            return cached
        font = QFont(base)
        font.setBold(bool(eff.get('bold')))
        font.setItalic(bool(eff.get('italic')))
        font.setUnderline(bool(eff.get('underline')))
        locked = font_locked_to_cell(font, cell_width)
        if len(self._cell_font_cache) > 48:
            self._cell_font_cache.clear()
        self._cell_font_cache[key] = locked
        return locked

    def paintEvent(self, event):
        painter = QPainter(self.viewport())
        c = self._colors
        painter.fillRect(self.viewport().rect(), QColor(c['bg']))

        if not self._connected and not self._emulator.scrollback and all(
            cell.is_empty() for row in self._emulator.screen.grid for cell in row
        ):
            painter.setPen(QColor(c['muted']))
            display_text = self._system_status or self._placeholder
            painter.drawText(
                self.viewport().rect().adjusted(12, 12, -12, -12),
                Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft,
                display_text,
            )
            return

        cw, lh = self._cell_dimensions()
        fm = self.fontMetrics()
        pad_x, pad_y = TERM_PAD_X, TERM_PAD_Y
        ascent = int(self._metrics.get('ascent') or fm.ascent())

        sb_max = self.verticalScrollBar().maximum()
        sb_val = self.verticalScrollBar().value()
        scroll_offset = sb_max - sb_val

        visible_rows = self._emulator.get_visible_rows(scroll_offset)
        abs_row_start = len(self._emulator.scrollback) - scroll_offset
        if abs_row_start < 0:
            abs_row_start = 0
        shift = self._view_row_shift(lh) if scroll_offset == 0 else 0
        usable_h = max(0, self.viewport().height() - 2 * pad_y)
        view_rows = max(1, usable_h // max(1, lh))

        # Draw cells
        sel_range = self._get_normalized_selection()
        has_sel = sel_range is not None
        has_find = bool(self._find_matches)
        sel_color = self._qcolor(c['sel'])
        find_color = self._qcolor(c['find'])
        find_cur_color = self._qcolor(c['find_cur'])
        default_fg_color = self._qcolor(c['fg'])
        for r, row in enumerate(visible_rows):
            if scroll_offset == 0 and (r < shift or r >= shift + view_rows):
                continue
            abs_row = abs_row_start + r
            y = pad_y + (r - shift) * lh

            # Pass 1: Background, Selection & Find highlight per cell grid
            for col_idx, cell in enumerate(row):
                if cell.width == 0:
                    continue  # Trailing cell of wide char
                has_bg = bool(cell.style.reverse or cell.style.bg)
                if not has_find and not has_sel and not has_bg:
                    continue
                cell_w = cw * max(1, cell.width)
                cell_rect = QRect(pad_x + col_idx * cw, y, cell_w, lh)

                is_find = self._is_cell_find_highlight(abs_row, col_idx) if has_find else 0
                if is_find:
                    painter.fillRect(cell_rect, find_cur_color if is_find == 2 else find_color)
                elif has_sel and self._is_cell_selected(abs_row, col_idx, sel_range):
                    painter.fillRect(cell_rect, sel_color)
                elif has_bg:
                    eff_style = resolve_terminal_cell_style(cell.style, default_fg=c['fg'], default_bg=c['bg'])
                    bg_color = self._qcolor(eff_style['background'])
                    if bg_color.isValid():
                        painter.fillRect(cell_rect, bg_color)

            # Pass 2: Foreground text runs (ASCII 连续文本合并渲染，Wide/特殊字符保持独立)
            runs = build_row_foreground_runs(row, default_fg=c['fg'])
            for item in runs:
                text = item['text']
                style = item['style']
                eff = resolve_terminal_cell_style(style, default_fg=c['fg'], default_bg=c['bg'])

                # SGR 8 hidden: 明确不绘制 foreground glyph
                if eff['hidden']:
                    continue

                if not text.strip() and not eff['underline']:
                    continue

                run_x = pad_x + item['col'] * cw
                fg_hex = eff['foreground']
                fg_color = self._qcolor(fg_hex) if fg_hex else default_fg_color
                if not fg_color.isValid():
                    fg_color = default_fg_color
                # SGR 2 dim: 降低前景色强度
                if eff['dim']:
                    fg_color = QColor(fg_color)
                    fg_color.setAlpha(150)

                painter.setPen(fg_color)
                painter.save()
                span = max(1, int(item.get('width') or len(text)))
                painter.setClipRect(QRect(run_x, y, span * cw, lh), Qt.ClipOperation.IntersectClip)
                painter.setFont(self._font_for_style(eff, cw))
                painter.drawText(run_x, y + ascent, text)
                painter.restore()

        # Draw Cursor
        if scroll_offset == 0 and self._emulator.cursor_visible:
            cx = self._emulator.screen.cursor_x
            cy = self._emulator.screen.cursor_y
            if shift <= cy < shift + view_rows and 0 <= cx < self._emulator.cols:
                draw_y = pad_y + (cy - shift) * lh
                cursor_w = cw
                cur_cell = None
                if cy < len(self._emulator.screen.grid) and cx < len(self._emulator.screen.grid[cy]):
                    cur_cell = self._emulator.screen.grid[cy][cx]
                    if cur_cell.width > 1:
                        cursor_w = cw * cur_cell.width
                cursor_rect = QRect(pad_x + cx * cw, draw_y, cursor_w, lh)
                if self.hasFocus():
                    painter.setBrush(QBrush(QColor(c['primary'])))
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.drawRect(cursor_rect)
                    # redraw character underneath cursor in inverse color
                    if cur_cell is not None and cur_cell.char and cur_cell.char != ' ' and not cur_cell.style.hidden:
                        eff = resolve_terminal_cell_style(cur_cell.style, default_fg=c['fg'], default_bg=c['bg'])
                        painter.setPen(QColor(c['bg']))
                        painter.save()
                        painter.setClipRect(cursor_rect, Qt.ClipOperation.IntersectClip)
                        painter.setFont(self._font_for_style(eff, cw))
                        painter.drawText(pad_x + cx * cw, draw_y + ascent, cur_cell.char)
                        painter.restore()
                else:
                    painter.setPen(QPen(QColor(c['muted']), 1))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawRect(cursor_rect.adjusted(0, 0, -1, -1))

        # Draw preedit text if IME is active
        if self._preedit and scroll_offset == 0:
            cx = self._emulator.screen.cursor_x
            cy = self._emulator.screen.cursor_y
            pre_x = pad_x + cx * cw
            pre_y = pad_y + (cy - shift) * lh
            pre_w = fm.horizontalAdvance(self._preedit)
            painter.fillRect(QRect(pre_x, pre_y, pre_w, lh), QColor(c['chrome']))
            painter.setPen(QColor(c['primary']))
            painter.drawText(pre_x, pre_y + ascent, self._preedit)
            painter.drawLine(pre_x, pre_y + lh - 1, pre_x + pre_w, pre_y + lh - 1)

        # Draw system status badge overlay
        if self._system_status and self._connected:
            badge_text = self._system_status.replace('\n', ' · ')
            bw = fm.horizontalAdvance(badge_text) + 16
            bh = lh + 6
            bx = self.viewport().width() - bw - 14
            by = 8
            if bx > 0:
                badge_rect = QRect(bx, by, bw, bh)
                painter.setBrush(QBrush(QColor(c['chrome'])))
                painter.setPen(QPen(QColor(c['border']), 1))
                painter.drawRoundedRect(badge_rect, 4, 4)
                painter.setPen(QColor(c['sys']))
                painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, badge_text)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._resize_timer.start()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._resize_timer.start()

    def _apply_pty_resize(self):
        cw, lh = self._cell_dimensions()
        cols, rows = terminal_grid_size(
            self.viewport().width(), self.viewport().height(), cw, lh,
        )
        if cols != self._emulator.cols or rows != self._emulator.rows:
            self.resize_pty(cols, rows)

    def _pos_to_abs_cell(self, pos: QPoint) -> Tuple[int, int]:
        cw, lh = self._cell_dimensions()
        x = max(0, pos.x() - TERM_PAD_X)
        y = max(0, pos.y() - TERM_PAD_Y)
        col = max(0, min(self._emulator.cols - 1, x // cw))
        row_in_view = max(0, y // lh)
        sb_max = self.verticalScrollBar().maximum()
        sb_val = self.verticalScrollBar().value()
        scroll_offset = sb_max - sb_val
        shift = self._view_row_shift(lh) if scroll_offset == 0 else 0
        screen_row = min(self._emulator.rows - 1, row_in_view + shift)
        abs_row_start = len(self._emulator.scrollback) - scroll_offset
        return (max(0, abs_row_start + screen_row), col)

    # --- Mouse Selection ---

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            self._sel_start = self._pos_to_abs_cell(event.pos())
            self._sel_end = self._sel_start
            self._is_mouse_selecting = True
            self.viewport().update()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._is_mouse_selecting:
            self._sel_end = self._pos_to_abs_cell(event.pos())
            self.viewport().update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            self._is_mouse_selecting = False
            if self._sel_start == self._sel_end:
                self._sel_start = None
                self._sel_end = None
            self.viewport().update()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        """双击仅选中光标所在词块，不触发容器重排或格式错乱。"""
        if event.button() == Qt.MouseButton.LeftButton:
            abs_row, col = self._pos_to_abs_cell(event.pos())
            total_sb = len(self._emulator.scrollback)
            row = None
            if 0 <= abs_row < total_sb:
                row = self._emulator.scrollback[abs_row]
            else:
                scr_r = abs_row - total_sb
                if 0 <= scr_r < len(self._emulator.screen.grid):
                    row = self._emulator.screen.grid[scr_r]
            if row and 0 <= col < len(row):
                def _is_word(ch: str) -> bool:
                    return bool(ch) and (ch.isalnum() or ch in '_-./:~@')
                if _is_word(row[col].char):
                    left = col
                    right = col
                    while left > 0 and _is_word(row[left - 1].char):
                        left -= 1
                    while right + 1 < len(row) and _is_word(row[right + 1].char):
                        right += 1
                    self._sel_start = (abs_row, left)
                    self._sel_end = (abs_row, right)
                    self._is_mouse_selecting = False
                    self.viewport().update()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event):
        delta = event.angleDelta().y()
        if delta:
            sb = self.verticalScrollBar()
            steps = max(1, abs(delta) // 40)
            sb.setValue(sb.value() - (steps if delta > 0 else -steps))
            event.accept()
            return
        super().wheelEvent(event)

    def _get_normalized_selection(self) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
        if not self._sel_start or not self._sel_end or self._sel_start == self._sel_end:
            return None
        (r1, c1), (r2, c2) = self._sel_start, self._sel_end
        if (r1, c1) > (r2, c2):
            return ((r2, c2), (r1, c1))
        return ((r1, c1), (r2, c2))

    def _is_cell_selected(self, abs_row: int, col: int, sel_range) -> bool:
        if not sel_range:
            return False
        (start_r, start_c), (end_r, end_c) = sel_range
        if abs_row < start_r or abs_row > end_r:
            return False
        if abs_row == start_r and abs_row == end_r:
            return start_c <= col <= end_c
        if abs_row == start_r:
            return col >= start_c
        if abs_row == end_r:
            return col <= end_c
        return True

    def _is_cell_find_highlight(self, abs_row: int, col: int) -> int:
        """0 = none, 1 = match, 2 = current active match"""
        for i, (m_row, m_col, m_len) in enumerate(self._find_matches):
            if m_row == abs_row and m_col <= col < m_col + m_len:
                return 2 if i == self._find_index else 1
        return 0

    def copy(self):
        sel = self._get_normalized_selection()
        if not sel:
            return
        (r1, c1), (r2, c2) = sel
        from tools.terminal_emulator import Row, row_is_soft_wrapped, rows_to_text

        all_rows = self._emulator.scrollback + self._emulator.screen.grid
        pieces = []
        last = min(len(all_rows), r2 + 1) - 1
        for r in range(r1, last + 1):
            row = all_rows[r]
            sc = c1 if r == r1 else 0
            ec = c2 if r == r2 else len(row) - 1
            piece = Row(row[sc:ec + 1])
            # 自动折行的长行（如一整行 JSON 日志）复制时拼回一行
            piece.soft_wrapped = r < last and row_is_soft_wrapped(row)
            pieces.append(piece)
        text = rows_to_text(pieces)
        if text:
            QApplication.clipboard().setText(text)

    def selectAll(self):  # noqa: N802
        total_rows = len(self._emulator.scrollback) + len(self._emulator.screen.grid)
        self._sel_start = (0, 0)
        all_rows = self._emulator.scrollback + self._emulator.screen.grid
        last_len = len(all_rows[-1]) if all_rows else self._emulator.cols
        self._sel_end = (max(0, total_rows - 1), max(self._emulator.cols, last_len) - 1)
        self.viewport().update()

    def toPlainText(self) -> str:  # noqa: N802
        return self._emulator.get_plain_text()

    # --- Find In Buffer ---

    def clear_find_highlights(self):
        self._find_matches = []
        self._find_index = -1
        self.viewport().update()

    def find_in_buffer(self, query: str, *, backward: bool = False, case_sensitive: bool = False) -> int:
        self._find_query = query
        if not (query or '').strip():
            self.clear_find_highlights()
            return 0

        all_rows = self._emulator.scrollback + self._emulator.screen.grid
        matches = []
        pattern = query if case_sensitive else query.casefold()

        for r, row in enumerate(all_rows):
            line_str = ''.join(c.char for c in row if c.width != 0)
            hay = line_str if case_sensitive else line_str.casefold()
            start = 0
            while True:
                idx = hay.find(pattern, start)
                if idx < 0:
                    break
                matches.append((r, idx, len(query)))
                start = idx + max(1, len(pattern))

        self._find_matches = matches
        if not matches:
            self._find_index = -1
            self.viewport().update()
            return 0

        if self._find_index < 0 or self._find_index >= len(matches):
            self._find_index = len(matches) - 1 if backward else 0
        else:
            self._find_index = (self._find_index - 1) % len(matches) if backward else (self._find_index + 1) % len(matches)

        # Scroll to match
        target_abs_row, _, _ = matches[self._find_index]
        sb_val = min(self.verticalScrollBar().maximum(), target_abs_row)
        self.verticalScrollBar().setValue(sb_val)
        self.viewport().update()
        return len(matches)

    # --- Chinese IME & Keyboard ---

    def inputMethodEvent(self, event: QInputMethodEvent):  # noqa: N802
        commit = event.commitString()
        if commit and self.shell_alive:
            try:
                self._shell.send(commit.encode('utf-8'))
            except Exception as exc:
                self.append_system(f'[发送失败] {exc}')
        self._preedit = event.preeditString()
        self.viewport().update()

    def inputMethodQuery(self, query: Qt.InputMethodQuery):  # noqa: N802
        if query == Qt.InputMethodQuery.ImCursorRectangle:
            cw, lh = self._cell_dimensions()
            cx = self._emulator.screen.cursor_x
            cy = self._emulator.screen.cursor_y
            shift = self._view_row_shift(lh)
            rect = QRect(TERM_PAD_X + cx * cw, TERM_PAD_Y + (cy - shift) * lh, cw, lh)
            origin = self.viewport().mapTo(self, rect.topLeft())
            return QRect(origin, rect.size())
        return super().inputMethodQuery(query)

    def focusNextPrevChild(self, next: bool) -> bool:
        # 严格截获 Tab/Backtab，禁止离开终端视图，确保由终端输入处理
        return False

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            if event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
                self.keyPressEvent(event)
                return True
        return super().event(event)

    def keyPressEvent(self, event: QKeyEvent):
        mods = event.modifiers()
        key = event.key()

        # Find shortcut
        if mods == Qt.KeyboardModifier.ControlModifier and key == Qt.Key.Key_F:
            self._host.show_find()
            event.accept()
            return

        # Copy shortcuts
        if (
            (mods == (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier) and key == Qt.Key.Key_C)
            or (mods == Qt.KeyboardModifier.ControlModifier and key == Qt.Key.Key_Insert)
        ):
            self.copy()
            event.accept()
            return

        # Paste shortcuts
        if (
            (mods == (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier) and key == Qt.Key.Key_V)
            or (mods == Qt.KeyboardModifier.ShiftModifier and key == Qt.Key.Key_Insert)
        ):
            self._paste_to_remote()
            event.accept()
            return

        if not self.shell_alive:
            if mods == Qt.KeyboardModifier.ControlModifier and key == Qt.Key.Key_A:
                self.selectAll()
                event.accept()
                return
            event.ignore()
            return

        data = self._map_key(event)
        if data is None:
            event.ignore()
            return
        try:
            self._shell.send(data)
        except Exception as exc:
            self.append_system(f'[发送失败] {exc}')
        event.accept()

    def _map_key(self, event: QKeyEvent) -> bytes | str | None:
        key = event.key()
        mods = event.modifiers()
        text = event.text()

        # Ctrl+Key combinations
        if mods & Qt.KeyboardModifier.ControlModifier and not (mods & Qt.KeyboardModifier.ShiftModifier):
            if key == Qt.Key.Key_I:
                return b'\t'
            if key == Qt.Key.Key_C:
                return b'\x03'
            if key == Qt.Key.Key_D:
                return b'\x04'
            if key == Qt.Key.Key_Z:
                return b'\x1a'
            if key == Qt.Key.Key_L:
                return b'\x0c'
            if key == Qt.Key.Key_U:
                return b'\x15'
            if key == Qt.Key.Key_W:
                return b'\x17'
            if key == Qt.Key.Key_A:
                return b'\x01'
            if key == Qt.Key.Key_E:
                return b'\x05'
            if key == Qt.Key.Key_K:
                return b'\x0b'
            if text and 'a' <= text.lower() <= 'z':
                return bytes([ord(text.lower()) - ord('a') + 1])

        # Alt+Key combination
        if mods & Qt.KeyboardModifier.AltModifier and text:
            return f'\x1b{text}'.encode('utf-8')

        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            return b'\r'
        if key == Qt.Key.Key_Backspace:
            return b'\x7f'
        if key == Qt.Key.Key_Backtab or (key == Qt.Key.Key_Tab and (mods & Qt.KeyboardModifier.ShiftModifier)):
            return b'\x1b[Z'
        if key == Qt.Key.Key_Tab:
            return b'\t'
        if key == Qt.Key.Key_Escape:
            return b'\x1b'
        if key == Qt.Key.Key_Delete:
            return b'\x1b[3~'
        if key == Qt.Key.Key_Home:
            return b'\x1b[H'
        if key == Qt.Key.Key_End:
            return b'\x1b[F'
        if key == Qt.Key.Key_PageUp:
            return b'\x1b[5~'
        if key == Qt.Key.Key_PageDown:
            return b'\x1b[6~'

        # Arrows (support Application Cursor Mode)
        app_cursor = self._emulator.application_cursor_keys
        if key == Qt.Key.Key_Up:
            return b'\x1bOA' if app_cursor else b'\x1b[A'
        if key == Qt.Key.Key_Down:
            return b'\x1bOB' if app_cursor else b'\x1b[B'
        if key == Qt.Key.Key_Right:
            return b'\x1bOC' if app_cursor else b'\x1b[C'
        if key == Qt.Key.Key_Left:
            return b'\x1bOD' if app_cursor else b'\x1b[D'

        if text and text.isprintable():
            return text.encode('utf-8')
        return None

    def _paste_to_remote(self):
        if not self.shell_alive:
            return
        text = QApplication.clipboard().text() or ''
        if not text:
            return
        # Normalize newlines to CR
        normalized = text.replace('\r\n', '\n').replace('\n', '\r')
        if self._emulator.bracketed_paste_mode:
            payload = f'\x1b[200~{normalized}\x1b[201~'.encode('utf-8')
        else:
            payload = normalized.encode('utf-8')
        try:
            self._shell.send(payload)
        except Exception as exc:
            self.append_system(f'[发送失败] {exc}')

    def _show_menu(self, pos):
        menu = QMenu(self)
        copy_act = menu.addAction('复制')
        copy_act.setEnabled(bool(self._get_normalized_selection()))
        paste_act = menu.addAction('粘贴到远端')
        paste_act.setEnabled(self.shell_alive and bool(QApplication.clipboard().text()))
        menu.addSeparator()
        find_act = menu.addAction('查找…')
        select_act = menu.addAction('全选')
        clear_act = menu.addAction('清屏')
        chosen = menu.exec(self.mapToGlobal(pos))
        if chosen is copy_act:
            self.copy()
        elif chosen is paste_act:
            self._paste_to_remote()
        elif chosen is find_act:
            self._host.show_find()
        elif chosen is select_act:
            self.selectAll()
        elif chosen is clear_act:
            self.clear_and_ready()

    def send_interrupt(self) -> None:
        if not self.shell_alive or self._shell is None:
            return
        try:
            self._shell.send(b'\x03')
        except Exception as exc:
            self.append_system(f'[发送失败] {exc}')

    def cursor_line_text(self) -> str:
        grid = self._emulator.screen.grid
        cy = self._emulator.screen.cursor_y
        if 0 <= cy < len(grid):
            return ''.join(cell.char for cell in grid[cy] if cell.char and cell.width > 0).rstrip()
        return ''

    def cursor_abs_row(self) -> int:
        return len(self._emulator.scrollback) + int(self._emulator.screen.cursor_y)
