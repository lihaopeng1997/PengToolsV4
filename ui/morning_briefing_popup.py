# -*- coding: utf-8 -*-
"""每日早晨项目进度简报：桌面右侧柔和滑入提醒卡 + 完整分析与配置弹窗。

遵循架构边界：本模块位于 ui/，不导入 panels/；业务跳转与设置同步通过回调注入。
"""
from __future__ import annotations

import os
from typing import Any, Callable

from PyQt6.QtCore import (
    QEasingCurve, QEvent, QParallelAnimationGroup, QPoint, QPropertyAnimation,
    QRect, QThread, QTime, Qt, pyqtSignal,
)
from PyQt6.QtGui import QCursor, QGuiApplication
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFrame, QGridLayout,
    QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QScrollArea,
    QSizePolicy, QTimeEdit, QVBoxLayout, QWidget,
)

from tools.morning_briefing import (
    build_morning_project_briefing,
    format_model_label,
    generate_morning_ai_analysis,
    get_cached_ai_analysis,
    list_intranet_briefing_models,
    load_briefing_settings,
    save_briefing_settings,
)
from ui.confirm_dialog import _GlassPrismDialog, show_success
from ui.design_system import apply_button
from ui.dialog_buttons import clamp_dialog_geometry
from ui.field_metrics import size_combo, size_compact_button, size_field_height
from ui.motion import play_dialog_enter

_ACTIVE_BRIEFING_WORKERS: set['_BriefingAiWorker'] = set()


def _is_qt_alive(obj: Any) -> bool:
    if obj is None:
        return False
    try:
        from PyQt6 import sip
        return not sip.isdeleted(obj)
    except Exception:
        return True


class _BriefingAiWorker(QThread):
    result_ready = pyqtSignal(dict)

    def __init__(self, briefing: dict, settings: dict, *, force: bool = False):
        super().__init__(None)
        self.briefing = dict(briefing)
        self.settings = dict(settings)
        self.force = bool(force)

    def run(self) -> None:
        try:
            res = generate_morning_ai_analysis(
                self.briefing,
                settings=self.settings,
                force=self.force,
            )
        except Exception as exc:
            res = {'ok': False, 'skipped': False, 'reason': str(exc)}
        self.result_ready.emit(res)

    def release_later(self) -> None:
        _ACTIVE_BRIEFING_WORKERS.discard(self)
        self.deleteLater()


def _start_ai_worker(
    briefing: dict,
    settings: dict,
    on_done: Callable[[dict], None],
    *,
    force: bool = False,
    on_cache_updated: Callable[[], None] | None = None,
) -> _BriefingAiWorker:
    worker = _BriefingAiWorker(briefing, settings, force=force)
    _ACTIVE_BRIEFING_WORKERS.add(worker)

    def _safe_dispatch(res: dict) -> None:
        if res.get('ok') and res.get('text') and callable(on_cache_updated):
            try:
                on_cache_updated()
            except Exception:
                pass
        try:
            on_done(res)
        except RuntimeError:
            pass

    worker.result_ready.connect(_safe_dispatch)
    worker.finished.connect(worker.release_later)
    worker.start()
    return worker


def _fit_compact_btn(btn: QPushButton, *, primary: bool = False) -> None:
    """按文案真实像素宽度锁定按钮最小宽度，防止紧凑工具条挤压裁切文字。"""
    if primary:
        apply_button(btn, 'primary', compact=True)
    else:
        size_compact_button(btn)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    text_w = btn.fontMetrics().horizontalAdvance(btn.text())
    pad = 36 if primary else 30
    btn.setMinimumWidth(max(76, text_w + pad))
    btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)


def _tone_badge_style(tone: str) -> str:
    if tone == 'danger':
        return 'background: #FCECEF; color: #C45371; border: 1px solid #F4C9CE;'
    if tone == 'warn':
        return 'background: #FAF3E6; color: #A5772A; border: 1px solid #F2D2AE;'
    if tone == 'info':
        return 'background: #EAF2F5; color: #0891B2; border: 1px solid #B7D0D3;'
    return 'background: #EEE9FF; color: #6C58D9; border: 1px solid #D6CCF6;'


def _format_fallback_analysis(briefing: dict, reason_note: str = '') -> str:
    lines = []
    summary = str(briefing.get('local_summary') or '').strip()
    if summary:
        lines.append(f'• {summary}')
    for bullet in (briefing.get('local_bullets') or []):
        text = str(bullet or '').strip()
        if text:
            lines.append(f'• {text}')
    if reason_note:
        lines.append(f'\n（{reason_note}）')
    return '\n'.join(lines).strip() or '暂无待推进项目。'


class _FocusItemCard(QFrame):
    """可点击的需求焦点卡片：使用 QFrame + 垂直布局自适应换行高度，杜绝徽章与标题被裁切。"""

    clicked = pyqtSignal(str)

    def __init__(self, item: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self._req_id = str(item.get('id') or '')
        self.setObjectName('briefing-focus-card')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.setStyleSheet(
            'QFrame#briefing-focus-card {'
            ' background: #F9F8FE; border: 1px solid #E4DFF3; border-radius: 9px;'
            '}'
            'QFrame#briefing-focus-card:hover {'
            ' background: #F1EDFC; border-color: #6C58D9;'
            '}'
        )
        full_title = str(item.get('title') or '未命名需求').strip()
        code = str(item.get('code') or '无编号').strip()
        system = str(item.get('system') or '未选系统').strip()
        status = str(item.get('status') or '').strip()
        rel_date = str(item.get('actual_release_date') or '').strip()
        tp_total = int(item.get('tp_total') or 0)
        tp_done = int(item.get('tp_done') or 0)
        tp_part = f'测试点 {tp_done}/{tp_total}' if tp_total else ''

        tip_lines = [full_title, f'{code} · {system} · {status}']
        if rel_date:
            tip_lines.append(f'计划上线日：{rel_date}')
        if tp_part:
            tip_lines.append(tp_part)
        tip_lines.append('点击直达该需求详情')
        self.setToolTip('\n'.join(tip_lines))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(5)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)

        tag = QLabel(str(item.get('reason_tag') or ''))
        tag.setStyleSheet(
            f"{_tone_badge_style(str(item.get('reason_tone') or 'primary'))}"
            ' border-radius: 5px; padding: 2px 7px; font-size: 11px; font-weight: 700;'
        )
        tag.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        top.addWidget(tag, 0)

        if status:
            st_lbl = QLabel(status)
            st_lbl.setStyleSheet(
                'background: #FFFFFF; color: #524E66; border: 1px solid #DFD9F0;'
                ' border-radius: 5px; padding: 1px 6px; font-size: 10.5px; font-weight: 600;'
            )
            st_lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            top.addWidget(st_lbl, 0)

        top.addStretch(1)
        if tp_part:
            tp_lbl = QLabel(tp_part)
            tp_lbl.setStyleSheet('color: #615D73; font-size: 11px; border: none; background: transparent;')
            tp_lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            top.addWidget(tp_lbl, 0)
        layout.addLayout(top)

        title_lbl = QLabel(full_title)
        title_lbl.setWordWrap(True)
        title_lbl.setStyleSheet(
            'color: #262438; font-size: 12.5px; font-weight: 700; border: none; background: transparent;'
        )
        layout.addWidget(title_lbl)

        meta_parts = [code, system]
        if rel_date:
            meta_parts.append(f'计划 {rel_date}')
        sub_lbl = QLabel(' · '.join(p for p in meta_parts if p))
        sub_lbl.setWordWrap(True)
        sub_lbl.setStyleSheet(
            'color: #615D73; font-size: 11px; border: none; background: transparent;'
        )
        layout.addWidget(sub_lbl)

    def mouseReleaseEvent(self, event):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self._req_id:
            if self.rect().contains(event.position().toPoint()):
                self.clicked.emit(self._req_id)
                event.accept()
                return
        super().mouseReleaseEvent(event)


class MorningBriefingDialog(_GlassPrismDialog):
    """完整早安项目分析与提醒设置窗口。"""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        on_open_requirement: Callable[[str], None] | None = None,
        on_settings_saved: Callable[[dict], None] | None = None,
        on_ai_updated: Callable[[], None] | None = None,
    ):
        super().__init__(parent)
        self._on_open_requirement = on_open_requirement
        self._on_settings_saved = on_settings_saved
        self._on_ai_updated = on_ai_updated
        self._worker: _BriefingAiWorker | None = None
        self._briefing = build_morning_project_briefing()
        self._settings = load_briefing_settings()

        clamp_dialog_geometry(self, 840, 670, min_width=680, min_height=540)
        root = self._init_glass_shell(
            f"早安 · 项目进度与 AI 分析简报（{self._briefing['date']}）",
            margins=(20, 16, 20, 16),
            spacing=12,
        )

        # 顶部态势横幅
        self.headline_frame = QFrame()
        self.headline_frame.setObjectName('briefing-headline-bar')
        self.headline_frame.setStyleSheet(
            'QFrame#briefing-headline-bar {'
            ' background: #F5F2FD; border: 1px solid #DDD5F3;'
            ' border-left: 4px solid #6C58D9; border-radius: 10px;'
            '}'
        )
        hl_row = QHBoxLayout(self.headline_frame)
        hl_row.setContentsMargins(12, 8, 12, 8)
        hl_row.setSpacing(10)
        self.headline_label = QLabel()
        self.headline_label.setWordWrap(True)
        self.headline_label.setStyleSheet('color: #262438; font-size: 13.5px; font-weight: 700; background: transparent;')
        hl_row.addWidget(self.headline_label, 1)
        refresh_data_btn = QPushButton('刷新数据')
        _fit_compact_btn(refresh_data_btn)
        refresh_data_btn.clicked.connect(self._reload_data)
        hl_row.addWidget(refresh_data_btn, 0)
        root.addWidget(self.headline_frame)

        # 4 项核心指标卡
        kpi_grid = QGridLayout()
        kpi_grid.setHorizontalSpacing(10)
        kpi_grid.setVerticalSpacing(8)
        self._kpi_vals: dict[str, QLabel] = {}
        self._kpi_subs: dict[str, QLabel] = {}
        for col, (key, title_txt) in enumerate((
            ('month', '本月上线进度'),
            ('active', '全量在推进'),
            ('testing', '测试 / 待上线'),
            ('risk', '超期与临近预警'),
        )):
            box = QFrame()
            box.setStyleSheet(
                'QFrame { background: #FDFDFF; border: 1px solid #DFD9F0; border-radius: 10px; }'
            )
            bl = QVBoxLayout(box)
            bl.setContentsMargins(12, 8, 12, 8)
            bl.setSpacing(2)
            cap = QLabel(title_txt)
            cap.setStyleSheet('color: #615D73; font-size: 11.5px; border: none; background: transparent;')
            val = QLabel('0')
            val.setStyleSheet('color: #262438; font-size: 18px; font-weight: 800; border: none; background: transparent;')
            sub = QLabel('')
            sub.setStyleSheet('color: #615D73; font-size: 11px; border: none; background: transparent;')
            bl.addWidget(cap)
            bl.addWidget(val)
            bl.addWidget(sub)
            self._kpi_vals[key] = val
            self._kpi_subs[key] = sub
            kpi_grid.addWidget(box, 0, col)
            kpi_grid.setColumnStretch(col, 1)
        root.addLayout(kpi_grid)

        # 中间主内容区：左侧重点待推进清单 + 右侧内网 AI 分析报告
        mid = QHBoxLayout()
        mid.setSpacing(12)

        left_card = QFrame()
        left_card.setStyleSheet(
            'QFrame { background: #FDFDFF; border: 1px solid #DFD9F0; border-radius: 12px; }'
        )
        left_v = QVBoxLayout(left_card)
        left_v.setContentsMargins(12, 10, 12, 10)
        left_v.setSpacing(8)
        self.left_title = QLabel('重点关注与待推进需求（点击直达）')
        self.left_title.setStyleSheet('color: #262438; font-size: 13px; font-weight: 700; border: none; background: transparent;')
        left_v.addWidget(self.left_title)

        self.focus_scroll = QScrollArea()
        self.focus_scroll.setWidgetResizable(True)
        self.focus_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.focus_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.focus_scroll.setStyleSheet('QScrollArea { border: none; background: transparent; }')
        self.focus_host = QWidget()
        self.focus_host.setStyleSheet('background: transparent;')
        self.focus_layout = QVBoxLayout(self.focus_host)
        self.focus_layout.setContentsMargins(0, 0, 6, 0)
        self.focus_layout.setSpacing(8)
        self.focus_scroll.setWidget(self.focus_host)
        left_v.addWidget(self.focus_scroll, 1)
        mid.addWidget(left_card, 5)

        right_card = QFrame()
        right_card.setStyleSheet(
            'QFrame { background: #FDFDFF; border: 1px solid #DFD9F0; border-radius: 12px; }'
        )
        right_v = QVBoxLayout(right_card)
        right_v.setContentsMargins(12, 10, 12, 10)
        right_v.setSpacing(8)
        ai_head = QHBoxLayout()
        ai_head.setSpacing(8)
        ai_title = QLabel('内网 AI 项目研判与建议')
        ai_title.setStyleSheet('color: #262438; font-size: 13px; font-weight: 700; border: none; background: transparent;')
        ai_head.addWidget(ai_title)
        ai_head.addStretch(1)
        self.regen_ai_btn = QPushButton('重新 AI 分析')
        _fit_compact_btn(self.regen_ai_btn)
        self.regen_ai_btn.clicked.connect(lambda: self._trigger_ai_analysis(force=True))
        ai_head.addWidget(self.regen_ai_btn)
        copy_btn = QPushButton('复制简报')
        _fit_compact_btn(copy_btn)
        copy_btn.clicked.connect(self._copy_report)
        ai_head.addWidget(copy_btn)
        right_v.addLayout(ai_head)

        self.ai_meta_label = QLabel('')
        self.ai_meta_label.setStyleSheet('color: #615D73; font-size: 11.5px; border: none; background: transparent;')
        right_v.addWidget(self.ai_meta_label)

        self.ai_view = QPlainTextEdit()
        self.ai_view.setReadOnly(True)
        self.ai_view.setStyleSheet(
            'QPlainTextEdit {'
            ' background: #F8F6FE; color: #262438; border: 1px solid #E2DCF2;'
            ' border-radius: 9px; padding: 10px; font-size: 13px;'
            '}'
        )
        right_v.addWidget(self.ai_view, 1)
        mid.addWidget(right_card, 6)
        root.addLayout(mid, 1)

        # 底部内联提醒设置区（分两行排布，留足间距与控件宽度，杜绝重叠裁切）
        cfg_bar = QFrame()
        cfg_bar.setObjectName('briefing-settings-bar')
        cfg_bar.setStyleSheet(
            'QFrame#briefing-settings-bar {'
            ' background: #F7F5FD; border: 1px solid #DFD9F0; border-radius: 10px;'
            '}'
        )
        cfg_v = QVBoxLayout(cfg_bar)
        cfg_v.setContentsMargins(14, 10, 14, 10)
        cfg_v.setSpacing(8)

        cfg_row1 = QHBoxLayout()
        cfg_row1.setContentsMargins(0, 0, 0, 0)
        cfg_row1.setSpacing(12)

        self.cfg_enabled = QCheckBox('开启每日早晨提醒')
        self.cfg_enabled.setChecked(bool(self._settings.get('enabled', True)))
        cfg_row1.addWidget(self.cfg_enabled)

        time_lbl = QLabel('提醒时间')
        time_lbl.setStyleSheet('color: #615D73; font-size: 12px; border: none; background: transparent;')
        cfg_row1.addWidget(time_lbl)

        self.cfg_time = QTimeEdit()
        self.cfg_time.setObjectName('briefing-cfg-time')
        self.cfg_time.setDisplayFormat('HH:mm')
        size_field_height(self.cfg_time)
        self.cfg_time.setFixedWidth(116)
        self.cfg_time.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        parsed_t = QTime.fromString(str(self._settings.get('time') or '09:00'), 'HH:mm')
        self.cfg_time.setTime(parsed_t if parsed_t.isValid() else QTime(9, 0))
        cfg_row1.addWidget(self.cfg_time)

        self.cfg_weekdays = QCheckBox('仅工作日')
        self.cfg_weekdays.setChecked(bool(self._settings.get('weekdays_only', True)))
        cfg_row1.addWidget(self.cfg_weekdays)
        cfg_row1.addStretch(1)
        cfg_v.addLayout(cfg_row1)

        cfg_row2 = QHBoxLayout()
        cfg_row2.setContentsMargins(0, 0, 0, 0)
        cfg_row2.setSpacing(12)

        self.cfg_ai = QCheckBox('启用内网 AI 分析')
        self.cfg_ai.setChecked(bool(self._settings.get('ai_enabled', True)))
        cfg_row2.addWidget(self.cfg_ai)

        model_lbl = QLabel('分析模型')
        model_lbl.setStyleSheet('color: #615D73; font-size: 12px; border: none; background: transparent;')
        cfg_row2.addWidget(model_lbl)

        self.cfg_model = QComboBox()
        size_combo(self.cfg_model, fill=True)
        self.cfg_model.setMinimumWidth(200)
        self.cfg_model.setMaximumWidth(320)
        self._populate_model_combo()
        cfg_row2.addWidget(self.cfg_model, 1)

        cfg_row2.addStretch(1)

        save_cfg_btn = QPushButton('保存设置')
        _fit_compact_btn(save_cfg_btn, primary=True)
        save_cfg_btn.clicked.connect(self._save_inline_settings)
        cfg_row2.addWidget(save_cfg_btn)

        close_btn = QPushButton('关闭')
        _fit_compact_btn(close_btn)
        close_btn.clicked.connect(self.accept)
        cfg_row2.addWidget(close_btn)
        cfg_v.addLayout(cfg_row2)
        root.addWidget(cfg_bar)

        self._render_briefing()
        self._load_or_run_ai()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        play_dialog_enter(self)

    def _populate_model_combo(self) -> None:
        self.cfg_model.blockSignals(True)
        self.cfg_model.clear()
        self.cfg_model.addItem('自动（当前启用内网模型）', '')
        wanted = str(self._settings.get('model_id') or '')
        for m in list_intranet_briefing_models():
            mid = str(m.get('id') or '')
            label = format_model_label(m.get('name'), m.get('model'))
            self.cfg_model.addItem(label, mid)
        idx = self.cfg_model.findData(wanted)
        self.cfg_model.setCurrentIndex(idx if idx >= 0 else 0)
        self.cfg_model.blockSignals(False)

    def _reload_data(self) -> None:
        self._briefing = build_morning_project_briefing()
        self._render_briefing()
        self._load_or_run_ai()

    def _render_briefing(self) -> None:
        b = self._briefing
        self.headline_label.setText(str(b.get('headline') or ''))
        self._kpi_vals['month'].setText(f"{b['month_done']} / {b['month_total']}")
        self._kpi_subs['month'].setText(f"完成率 {b['month_percent']}% · 待收官 {b['month_open']} 项")

        sc = b.get('stage_counts') or {}
        self._kpi_vals['active'].setText(str(b['active_total']))
        self._kpi_subs['active'].setText(f"开发 {sc.get('develop', 0)} · 分析 {sc.get('analysis', 0)}")

        self._kpi_vals['testing'].setText(str(sc.get('testing', 0) + sc.get('release', 0)))
        self._kpi_subs['testing'].setText(
            f"测试中 {sc.get('testing', 0)} · 待上线 {sc.get('release', 0)} · 卡点 {b['tp_incomplete_count']}"
        )

        self._kpi_vals['risk'].setText(str(b['risk_count']))
        self._kpi_vals['risk'].setStyleSheet(
            f"color: {'#C45371' if b['overdue_count'] else ('#A5772A' if b['imminent_count'] else '#247F75')};"
            ' font-size: 18px; font-weight: 800; border: none; background: transparent;'
        )
        self._kpi_subs['risk'].setText(f"已超期 {b['overdue_count']} · 3天内临近 {b['imminent_count']}")

        while self.focus_layout.count():
            child = self.focus_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.hide()
                w.deleteLater()

        focus_items = b.get('focus_items') or []
        active_total = int(b.get('active_total') or 0)
        if focus_items:
            if active_total > len(focus_items):
                self.left_title.setText(f'重点关注与待推进需求（前 {len(focus_items)} / {active_total} 项，点击直达）')
            else:
                self.left_title.setText(f'重点关注与待推进需求（共 {len(focus_items)} 项，点击直达）')
        else:
            self.left_title.setText('重点关注与待推进需求（点击直达）')

        if not focus_items:
            empty = QLabel('当前没有未完成的推进需求。')
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setStyleSheet('color: #615D73; font-size: 12.5px; padding: 24px 8px; border: none;')
            self.focus_layout.addWidget(empty)
        else:
            for item in focus_items:
                card = _FocusItemCard(item, self.focus_host)
                card.clicked.connect(self._jump_requirement)
                self.focus_layout.addWidget(card)
        self.focus_layout.addStretch(1)

    def _load_or_run_ai(self) -> None:
        cached = get_cached_ai_analysis(self._briefing['date'], self._briefing['fingerprint'])
        if cached and not cached.get('stale'):
            model_name = str(cached.get('model_name') or '内网模型')
            stamp = str(cached.get('generated_at') or '')
            self.ai_meta_label.setText(f"{model_name}{' · ' + stamp if stamp else ''}")
            self.ai_view.setPlainText(
                f"{cached['text']}\n\n—— 本地指标核对 ——\n{_format_fallback_analysis(self._briefing)}"
            )
            return
        if not self._settings.get('ai_enabled', True):
            self.ai_meta_label.setText('仅本地智能盘点')
            self.ai_view.setPlainText(_format_fallback_analysis(self._briefing))
            return
        self._trigger_ai_analysis(force=False)

    def _trigger_ai_analysis(self, *, force: bool = False) -> None:
        self.regen_ai_btn.setEnabled(False)
        self.ai_meta_label.setText('正在请求内网模型分析…')
        self.ai_view.setPlainText(
            f"正在通过内网模型生成项目进度研判，请稍候…\n\n—— 本地实时盘点 ——\n{_format_fallback_analysis(self._briefing)}"
        )
        draft_cfg = self._collect_inline_settings()
        self._worker = _start_ai_worker(
            self._briefing,
            draft_cfg,
            self._on_ai_done,
            force=force,
            on_cache_updated=self._on_ai_updated,
        )

    def _on_ai_done(self, res: dict) -> None:
        if not _is_qt_alive(self) or not self.isVisible():
            return
        self.regen_ai_btn.setEnabled(True)
        if res.get('ok') and res.get('text'):
            model_name = str(res.get('model_name') or '内网模型')
            stamp = str(res.get('generated_at') or '')
            self.ai_meta_label.setText(f"{model_name}{' · ' + stamp if stamp else ''}")
            self.ai_view.setPlainText(
                f"{res['text']}\n\n—— 本地指标核对 ——\n{_format_fallback_analysis(self._briefing)}"
            )
        else:
            reason = str(res.get('reason') or '已展示本地智能盘点')
            self.ai_meta_label.setText('本地智能盘点')
            self.ai_view.setPlainText(_format_fallback_analysis(self._briefing, reason))

    def _collect_inline_settings(self) -> dict[str, Any]:
        current = load_briefing_settings()
        current['enabled'] = self.cfg_enabled.isChecked()
        current['time'] = self.cfg_time.time().toString('HH:mm')
        current['weekdays_only'] = self.cfg_weekdays.isChecked()
        current['ai_enabled'] = self.cfg_ai.isChecked()
        current['model_id'] = str(self.cfg_model.currentData() or '')
        return current

    def _save_inline_settings(self) -> None:
        previous = load_briefing_settings()
        draft = self._collect_inline_settings()
        if previous.get('time') != draft['time'] or (not previous.get('enabled') and draft['enabled']):
            draft['last_shown_date'] = ''
            draft['muted_date'] = ''
            draft['snooze_until'] = ''
        saved = save_briefing_settings(draft)
        self._settings = saved
        if callable(self._on_settings_saved):
            self._on_settings_saved(saved)
        show_success(self, '早晨项目提醒', '早晨项目进度提醒配置已保存。')

    def _copy_report(self) -> None:
        full_text = f"【{self._briefing['date']} 项目进度简报】\n{self._briefing['headline']}\n\n{self.ai_view.toPlainText()}"
        QApplication.clipboard().setText(full_text)
        show_success(self, '项目进度简报', '简报内容已复制到剪贴板。')

    def _jump_requirement(self, req_id: str) -> None:
        if not req_id or not callable(self._on_open_requirement):
            return
        self.accept()
        self._on_open_requirement(req_id)


class MorningBriefingPopup(QWidget):
    """桌面右下角柔和滑入的早安项目进度简报浮窗（默认不抢键盘焦点）。"""

    POPUP_WIDTH = 428

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        on_action: Callable[[str], None] | None = None,
        on_open_full: Callable[[], None] | None = None,
        on_open_requirement: Callable[[str], None] | None = None,
        on_ai_updated: Callable[[], None] | None = None,
    ):
        super().__init__(None)
        self._host = parent
        self._on_action = on_action
        self._on_open_full = on_open_full
        self._on_open_requirement = on_open_requirement
        self._on_ai_updated = on_ai_updated
        self._drag_offset: QPoint | None = None
        self._anim_group: QParallelAnimationGroup | None = None
        self._briefing: dict[str, Any] = {}

        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(0)

        self.card = QFrame()
        self.card.setObjectName('morning-briefing-popup-card')
        self.card.setStyleSheet(
            """
            QFrame#morning-briefing-popup-card {
                background: rgba(253, 253, 255, 0.98);
                border: 1.5px solid rgba(108, 88, 217, 0.38);
                border-radius: 16px;
            }
            """
        )
        card_v = QVBoxLayout(self.card)
        card_v.setContentsMargins(14, 12, 14, 12)
        card_v.setSpacing(9)

        # 顶栏（可拖动）
        self.header = QWidget()
        head_l = QHBoxLayout(self.header)
        head_l.setContentsMargins(0, 0, 0, 0)
        head_l.setSpacing(6)
        self.title_lbl = QLabel('🌅 早安 · 项目进度简报')
        self.title_lbl.setStyleSheet('color: #262438; font-size: 13.5px; font-weight: 800; background: transparent;')
        head_l.addWidget(self.title_lbl)
        self.month_badge = QLabel('')
        self.month_badge.setStyleSheet(
            'background: #EEE9FF; color: #6C58D9; border-radius: 6px;'
            ' padding: 1px 7px; font-size: 11px; font-weight: 700;'
        )
        head_l.addWidget(self.month_badge)
        head_l.addStretch(1)
        close_btn = QPushButton('×')
        close_btn.setFixedSize(24, 24)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setToolTip('今日已阅并收起')
        close_btn.setStyleSheet(
            'QPushButton { border: none; border-radius: 6px; padding: 0px; min-width: 0px; min-height: 0px; color: #615D73; font-size: 16px; background: transparent; }'
            'QPushButton:hover { background: #F2EEFB; color: #262438; }'
        )
        close_btn.clicked.connect(lambda: self._handle_action('done'))
        head_l.addWidget(close_btn)
        self.header.installEventFilter(self)
        card_v.addWidget(self.header)

        # 一句话态势
        self.headline_lbl = QLabel('')
        self.headline_lbl.setWordWrap(True)
        self.headline_lbl.setStyleSheet('color: #3D3952; font-size: 12.5px; font-weight: 600; background: transparent;')
        card_v.addWidget(self.headline_lbl)

        # 3 格迷你指标条
        stat_row = QHBoxLayout()
        stat_row.setSpacing(6)
        self._mini_vals: dict[str, QLabel] = {}
        for key, cap_txt in (('month', '本月上线'), ('active', '未完成推进'), ('risk', '超期/临近')):
            pill = QFrame()
            pill.setStyleSheet('QFrame { background: #F6F4FC; border: 1px solid #E3DEF2; border-radius: 9px; }')
            pl = QVBoxLayout(pill)
            pl.setContentsMargins(8, 5, 8, 5)
            pl.setSpacing(1)
            c = QLabel(cap_txt)
            c.setStyleSheet('color: #615D73; font-size: 10.5px; border: none; background: transparent;')
            v = QLabel('0')
            v.setStyleSheet('color: #262438; font-size: 14px; font-weight: 800; border: none; background: transparent;')
            pl.addWidget(c)
            pl.addWidget(v)
            self._mini_vals[key] = v
            stat_row.addWidget(pill, 1)
        card_v.addLayout(stat_row)

        # 重点待推进 Top 3
        self.focus_box = QWidget()
        self.focus_list_l = QVBoxLayout(self.focus_box)
        self.focus_list_l.setContentsMargins(0, 0, 0, 0)
        self.focus_list_l.setSpacing(4)
        card_v.addWidget(self.focus_box)

        # 内网 AI 摘要块
        ai_frame = QFrame()
        ai_frame.setStyleSheet(
            'QFrame { background: #F7F5FE; border: 1px solid #DFD8F5; border-radius: 10px; }'
        )
        ai_v = QVBoxLayout(ai_frame)
        ai_v.setContentsMargins(10, 7, 10, 8)
        ai_v.setSpacing(4)
        ai_top = QHBoxLayout()
        self.ai_tag = QLabel('✨ 内网 AI 推进建议')
        self.ai_tag.setStyleSheet('color: #5B47D6; font-size: 11.5px; font-weight: 700; border: none; background: transparent;')
        ai_top.addWidget(self.ai_tag)
        ai_top.addStretch(1)
        self.ai_regen_btn = QPushButton('↻ 重算')
        self.ai_regen_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ai_regen_btn.setStyleSheet(
            'QPushButton { border: none; color: #6C58D9; font-size: 11px; font-weight: 600; background: transparent; padding: 1px 4px; }'
            'QPushButton:hover { text-decoration: underline; }'
        )
        self.ai_regen_btn.clicked.connect(lambda: self._run_popup_ai(force=True))
        ai_top.addWidget(self.ai_regen_btn)
        ai_v.addLayout(ai_top)

        self.ai_text_lbl = QLabel('')
        self.ai_text_lbl.setWordWrap(True)
        self.ai_text_lbl.setStyleSheet('color: #262438; font-size: 12px; border: none; background: transparent;')
        ai_v.addWidget(self.ai_text_lbl)
        card_v.addWidget(ai_frame)

        # 底部操作条
        foot = QHBoxLayout()
        foot.setSpacing(6)
        full_btn = QPushButton('完整分析 / 设置')
        _fit_compact_btn(full_btn, primary=True)
        full_btn.clicked.connect(self._open_full_and_close)
        foot.addWidget(full_btn)

        snooze_btn = QPushButton('30分钟后提醒')
        _fit_compact_btn(snooze_btn)
        snooze_btn.clicked.connect(lambda: self._handle_action('snooze'))
        foot.addWidget(snooze_btn)

        foot.addStretch(1)
        done_btn = QPushButton('今日已阅')
        _fit_compact_btn(done_btn)
        done_btn.clicked.connect(lambda: self._handle_action('done'))
        foot.addWidget(done_btn)
        card_v.addLayout(foot)

        outer.addWidget(self.card)

    def open_gentle(self, anchor_pos: QPoint | None = None) -> None:
        self._stop_anim()
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._briefing = build_morning_project_briefing()
        b = self._briefing
        self.month_badge.setText(f"{b['month']} 月度")
        self.headline_lbl.setText(str(b.get('headline') or ''))
        self._mini_vals['month'].setText(f"{b['month_done']}/{b['month_total']} ({b['month_percent']}%)")
        self._mini_vals['active'].setText(f"{b['active_total']} 项")
        self._mini_vals['risk'].setText(f"{b['risk_count']} 项")
        self._mini_vals['risk'].setStyleSheet(
            f"color: {'#C45371' if b['overdue_count'] else ('#A5772A' if b['imminent_count'] else '#247F75')};"
            ' font-size: 14px; font-weight: 800; border: none; background: transparent;'
        )

        while self.focus_list_l.count():
            child = self.focus_list_l.takeAt(0)
            w = child.widget()
            if w is not None:
                w.hide()
                w.deleteLater()

        for item in (b.get('focus_items') or [])[:3]:
            btn = QPushButton()
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            raw_line = f"[{item['reason_tag']}]  {item['title']}"
            elided = btn.fontMetrics().elidedText(raw_line, Qt.TextElideMode.ElideRight, self.POPUP_WIDTH - 68)
            btn.setText(elided)
            btn.setMinimumHeight(30)
            btn.setToolTip(f"{item['title']}\n系统：{item['system']} · 状态：{item['status']}\n点击打开该需求")
            btn.setStyleSheet(
                'QPushButton {'
                ' background: #FDFDFF; border: 1px solid #E5E0F3; border-radius: 7px;'
                ' color: #262438; font-size: 12px; font-weight: 600; text-align: left; padding: 5px 8px;'
                '}'
                'QPushButton:hover { background: #F1EDFC; border-color: #6C58D9; color: #503DBE; }'
            )
            rid = str(item.get('id') or '')
            btn.clicked.connect(lambda _c=False, r=rid: self._click_focus_item(r))
            self.focus_list_l.addWidget(btn)

        settings = load_briefing_settings()
        cached = get_cached_ai_analysis(b['date'], b['fingerprint'])
        if cached and not cached.get('stale'):
            self.ai_tag.setText(f"✨ 内网 AI 建议 · {cached.get('model_name') or ''}".strip(' ·'))
            self.ai_text_lbl.setText(self._trim_popup_text(cached['text']))
        elif settings.get('ai_enabled', True):
            self.ai_tag.setText('✨ 内网 AI 正在分析今日重点…')
            self.ai_text_lbl.setText(self._trim_popup_text(_format_fallback_analysis(b)))
            self._run_popup_ai(force=False)
        else:
            self.ai_tag.setText('📋 今日项目智能盘点')
            self.ai_text_lbl.setText(self._trim_popup_text(_format_fallback_analysis(b)))

        self.setFixedWidth(self.POPUP_WIDTH)
        self.adjustSize()
        pt = anchor_pos or QCursor.pos()
        screen = QGuiApplication.screenAt(pt) or QGuiApplication.primaryScreen()
        area = screen.availableGeometry() if screen is not None else QRect(0, 0, 1920, 1080)
        x = area.right() - self.width() - 20
        y = max(area.top() + 24, area.bottom() - self.height() - 28)
        end_pos = QPoint(x, y)
        start_pos = QPoint(min(area.right() - 16, x + 28), y)

        if os.environ.get('QT_QPA_PLATFORM') == 'offscreen':
            self.move(end_pos)
            self.show()
            return

        self.setWindowOpacity(0.0)
        self.move(start_pos)
        self.show()
        self.raise_()
        group = QParallelAnimationGroup(self)
        fade = QPropertyAnimation(self, b'windowOpacity', group)
        fade.setDuration(220)
        fade.setStartValue(0.0)
        fade.setEndValue(1.0)
        fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        glide = QPropertyAnimation(self, b'pos', group)
        glide.setDuration(220)
        glide.setStartValue(start_pos)
        glide.setEndValue(end_pos)
        glide.setEasingCurve(QEasingCurve.Type.OutCubic)
        group.addAnimation(fade)
        group.addAnimation(glide)
        self._anim_group = group
        group.start()

    @staticmethod
    def _trim_popup_text(text: str) -> str:
        cleaned = str(text or '').strip()
        if len(cleaned) > 260:
            return cleaned[:258] + '…'
        return cleaned

    def _run_popup_ai(self, *, force: bool = False) -> None:
        self.ai_regen_btn.setEnabled(False)
        if force:
            self.ai_tag.setText('✨ 内网 AI 正在重新分析…')
        settings = load_briefing_settings()
        _start_ai_worker(
            self._briefing,
            settings,
            self._on_popup_ai_done,
            force=force,
            on_cache_updated=self._on_ai_updated,
        )

    def _clamp_inside_screen(self) -> None:
        screen = QGuiApplication.screenAt(self.frameGeometry().center()) or QGuiApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        nx = max(area.left() + 12, min(self.x(), area.right() - self.width() - 16))
        ny = max(area.top() + 20, min(self.y(), area.bottom() - self.height() - 24))
        if nx != self.x() or ny != self.y():
            self.move(nx, ny)

    def _on_popup_ai_done(self, res: dict) -> None:
        if not _is_qt_alive(self) or not self.isVisible():
            return
        self.ai_regen_btn.setEnabled(True)
        if res.get('ok') and res.get('text'):
            self.ai_tag.setText(f"✨ 内网 AI 建议 · {res.get('model_name') or ''}".strip(' ·'))
            self.ai_text_lbl.setText(self._trim_popup_text(res['text']))
            self.adjustSize()
            self._clamp_inside_screen()
        else:
            self.ai_tag.setText('📋 今日项目智能盘点')
            self.ai_text_lbl.setText(self._trim_popup_text(_format_fallback_analysis(self._briefing)))
            self.adjustSize()
            self._clamp_inside_screen()

    def keyPressEvent(self, event):  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self._handle_action('done')
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):  # noqa: N802
        self._stop_anim()
        super().closeEvent(event)

    def _stop_anim(self) -> None:
        if self._anim_group is not None:
            try:
                self._anim_group.stop()
            except Exception:
                pass
            self._anim_group = None

    def _handle_action(self, action: str) -> None:
        if callable(self._on_action):
            self._on_action(action)
        self._stop_anim()
        self.hide()
        self.setWindowOpacity(1.0)

    def _open_full_and_close(self) -> None:
        self._handle_action('done')
        if callable(self._on_open_full):
            self._on_open_full()

    def _click_focus_item(self, req_id: str) -> None:
        self._handle_action('done')
        if req_id and callable(self._on_open_requirement):
            self._on_open_requirement(req_id)

    def eventFilter(self, watched, event):  # noqa: N802
        if watched is self.header:
            if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                return True
            if event.type() == QEvent.Type.MouseMove and self._drag_offset is not None:
                if event.buttons() & Qt.MouseButton.LeftButton:
                    self.move(event.globalPosition().toPoint() - self._drag_offset)
                    return True
            if event.type() == QEvent.Type.MouseButtonRelease:
                self._drag_offset = None
        return super().eventFilter(watched, event)
