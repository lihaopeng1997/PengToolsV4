# -*- coding: utf-8 -*-
"""内网大模型状态横幅（空态未配置引导 + 宕机/异常提示 + 一键切换备用模型 / 跳转设置）。

纯 ``ui/`` 复用组件，绝不导入 ``panels``；供「模型聊天」「Agent 工作台」及次级 AI 入口复用。
"""

from __future__ import annotations

from typing import Mapping

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from tools.llm_health import LlmDiagnostic
from ui.design_system import apply_button


def switch_to_fallback_model(panel, model_id: str):
    target = str(model_id or '').strip()
    if not target:
        return
    for idx in range(panel.model_combo.count()):
        data = panel.model_combo.itemData(idx)
        if isinstance(data, dict) and str(data.get('id') or '') == target:
            panel.model_combo.setCurrentIndex(idx)
            if hasattr(panel, 'model_pill'):
                panel.model_pill.sync()
            panel.refresh_llm_health_banner()
            return


def import_models_from_banner(panel):
    from ui.connection_transfer_dialog import open_import_connections_dialog
    result = open_import_connections_dialog(
        panel,
        language=panel.language,
        preferred_categories=('models',),
    )
    if result is not None and result.changed_categories:
        if 'models' in result.changed_categories:
            panel._reload_models()
        win = panel.window()
        if hasattr(win, '_on_connections_imported'):
            win._on_connections_imported(result.changed_categories)


class LlmStatusBanner(QFrame):
    """紧凑、低打扰的模型不可用/宕机状态提示条（健康时自动隐藏，不阻断历史浏览）。"""

    open_settings_requested = pyqtSignal()
    switch_model_requested = pyqtSignal(str)
    retry_requested = pyqtSignal()
    import_requested = pyqtSignal()

    def __init__(self, parent: QWidget | None = None, *, language: str = 'zh'):
        super().__init__(parent)
        self.language = 'en' if str(language or '').lower().startswith('en') else 'zh'
        self._mode = 'hidden'  # 'hidden' | 'no_model' | 'outage'
        self._diagnostic: LlmDiagnostic | None = None
        self._model_label: str = ''
        self._fallback_id: str = ''
        self._fallback_label: str = ''
        self._retrying = False
        self.setObjectName('llm-status-banner')
        self._build_ui()
        self.hide()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 9, 10, 9)
        root.setSpacing(6)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        self.dot_label = QLabel('●', self)
        self.dot_label.setFixedWidth(14)
        self.title_label = QLabel('', self)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(True)
        self.title_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        self.close_btn = QPushButton('×', self)
        apply_button(self.close_btn, 'ghost', compact=True)
        self.close_btn.setProperty('iconSquare', True)
        self.close_btn.setFixedSize(24, 24)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.clicked.connect(self.hide)

        top_row.addWidget(self.dot_label, 0, Qt.AlignmentFlag.AlignTop)
        top_row.addWidget(self.title_label, 1)
        top_row.addWidget(self.close_btn, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(top_row)

        self.body_label = QLabel('', self)
        self.body_label.setTextFormat(Qt.TextFormat.PlainText)
        self.body_label.setWordWrap(True)
        self.body_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self.body_label)

        self.detail_label = QLabel('', self)
        self.detail_label.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_label.setWordWrap(True)
        self.detail_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.detail_label.hide()
        root.addWidget(self.detail_label)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn_row.setSpacing(8)

        self.switch_btn = QPushButton('', self)
        apply_button(self.switch_btn, 'primary', compact=True)
        self.switch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.switch_btn.clicked.connect(self._on_switch_clicked)

        self.retry_btn = QPushButton('', self)
        apply_button(self.retry_btn, 'secondary', compact=True)
        self.retry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retry_btn.clicked.connect(self.retry_requested.emit)

        self.settings_btn = QPushButton('', self)
        apply_button(self.settings_btn, 'secondary', compact=True)
        self.settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_btn.clicked.connect(self.open_settings_requested.emit)

        self.import_btn = QPushButton('', self)
        apply_button(self.import_btn, 'ghost', compact=True)
        self.import_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.import_btn.clicked.connect(self.import_requested.emit)

        btn_row.addWidget(self.switch_btn)
        btn_row.addWidget(self.retry_btn)
        btn_row.addWidget(self.settings_btn)
        btn_row.addWidget(self.import_btn)
        btn_row.addStretch(1)
        root.addLayout(btn_row)

    def _on_switch_clicked(self) -> None:
        if self._fallback_id:
            self.switch_model_requested.emit(self._fallback_id)

    def _apply_tone(self, tone: str) -> None:
        if tone == 'outage':
            bg = '#FFF5F5'
            border = '#F3C6C6'
            dot = '#C62828'
            title_fg = '#7F1D1D'
            body_fg = '#5C3A3A'
            detail_fg = '#8A6363'
        else:
            bg = '#F6F4FE'
            border = '#D9D0F5'
            dot = '#6C58D9'
            title_fg = '#2E2554'
            body_fg = '#4F496B'
            detail_fg = '#736C91'
        self.setStyleSheet(
            f'QFrame#llm-status-banner {{'
            f' background: {bg}; border: 1px solid {border}; border-radius: 10px;'
            f'}}'
        )
        self.dot_label.setStyleSheet(f'color: {dot}; font-size: 11px; background: transparent; border: none;')
        self.title_label.setStyleSheet(
            f'color: {title_fg}; font-weight: 600; font-size: 13px; background: transparent; border: none;'
        )
        self.body_label.setStyleSheet(
            f'color: {body_fg}; font-size: 12px; background: transparent; border: none;'
        )
        self.detail_label.setStyleSheet(
            f'color: {detail_fg}; font-size: 11px; background: transparent; border: none;'
        )

    def set_language(self, language: str) -> None:
        self.language = 'en' if str(language or '').lower().startswith('en') else 'zh'
        self._render()

    def set_retrying(self, retrying: bool) -> None:
        self._retrying = bool(retrying)
        self._render()

    def clear_banner(self) -> None:
        self._mode = 'hidden'
        self._diagnostic = None
        self._retrying = False
        self.hide()

    def show_no_model(self, *, has_disabled_profiles: bool = False) -> None:
        self._mode = 'no_model'
        self._diagnostic = None
        self._has_disabled = bool(has_disabled_profiles)
        self._fallback_id = ''
        self._fallback_label = ''
        self._retrying = False
        self._render()
        self.show()

    def show_outage(
        self,
        diagnostic: LlmDiagnostic,
        *,
        model_label: str = '',
        fallback_model: Mapping | None = None,
    ) -> None:
        self._mode = 'outage'
        self._diagnostic = diagnostic
        self._model_label = str(model_label or '').strip()
        if isinstance(fallback_model, Mapping) and str(fallback_model.get('id') or '').strip():
            self._fallback_id = str(fallback_model.get('id') or '').strip()
            fb_name = str(fallback_model.get('name') or fallback_model.get('model') or '').strip()
            fb_model = str(fallback_model.get('model') or '').strip()
            if fb_name and fb_model and fb_model not in fb_name:
                self._fallback_label = f'{fb_name} ({fb_model})'
            else:
                self._fallback_label = fb_name or fb_model
        else:
            self._fallback_id = ''
            self._fallback_label = ''
        self._render()
        self.show()

    def _render(self) -> None:
        zh = self.language == 'zh'
        if self._mode == 'hidden':
            self.hide()
            return
        if self._mode == 'no_model':
            self._apply_tone('info')
            has_disabled = bool(getattr(self, '_has_disabled', False))
            self.title_label.setText(
                ('当前没有已启用的大模型配置' if has_disabled else '尚未配置可用的内网大模型')
                if zh else
                ('No enabled model profile' if has_disabled else 'No model profile configured')
            )
            self.body_label.setText(
                '本地历史对话、文件浏览与其它离线工具不受影响；在「设置 → 模型」添加/启用模型，或直接导入已有连接包即可开始使用。'
                if zh else
                'History, local file browsing, and offline tools remain available. Configure a model in Settings or import a connection bundle to chat.'
            )
            self.detail_label.hide()
            self.close_btn.hide()
            self.switch_btn.hide()
            self.retry_btn.hide()
            self.settings_btn.setText('前往模型设置' if zh else 'Open Model Settings')
            apply_button(self.settings_btn, 'primary', compact=True)
            self.settings_btn.show()
            self.import_btn.setText('导入连接…' if zh else 'Import connections…')
            self.import_btn.show()
            return

        # outage mode
        self._apply_tone('outage')
        diag = self._diagnostic
        title = diag.title(self.language) if diag else ('模型服务暂时不可用' if zh else 'Model service unavailable')
        if self._model_label:
            title = f'{title} · {self._model_label}'
        self.title_label.setText(title)
        self.body_label.setText(
            diag.guidance(self.language) if diag else
            ('请检查内网连接、服务状态，或切换其他可用模型。' if zh else 'Check network/service status or switch to a fallback model.')
        )
        detail = diag.detail if diag else ''
        if detail:
            prefix = '技术信息：' if zh else 'Detail: '
            self.detail_label.setText(f'{prefix}{detail}')
            self.detail_label.show()
        else:
            self.detail_label.hide()

        self.close_btn.show()
        self.close_btn.setToolTip('收起提示' if zh else 'Dismiss')
        self.import_btn.hide()

        if self._fallback_id and self._fallback_label:
            self.switch_btn.setText(
                f'切换备用模型：{self._fallback_label}' if zh else f'Switch to {self._fallback_label}'
            )
            self.switch_btn.show()
        else:
            self.switch_btn.hide()

        self.retry_btn.setText(
            ('正在测试连通…' if self._retrying else '重试测试')
            if zh else
            ('Testing…' if self._retrying else 'Retry ping')
        )
        self.retry_btn.setEnabled(not self._retrying)
        self.retry_btn.show()

        self.settings_btn.setText('前往模型设置' if zh else 'Open Model Settings')
        apply_button(self.settings_btn, 'secondary', compact=True)
        self.settings_btn.show()

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def fallback_model_id(self) -> str:
        return self._fallback_id


__all__ = ['LlmStatusBanner']
