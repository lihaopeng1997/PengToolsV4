# -*- coding: utf-8 -*-
"""Non-blocking inline approval card styled with Prism calm semantic tokens.

Replaces modal ``ConfirmActionDialog.exec()`` inside Agent workflows so window
closing, tab switching, cancellation, and multi-desktop focus changes never
deadlock or re-enter the Qt event loop.
"""

from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

from ui.design_system import apply_button
from ui.theme_manager import FONT_MONO_FAMILIES, ThemeManager


_COLLAPSED_PREVIEW_LINES = 12
_COLLAPSED_MAX_HEIGHT = 176
_EXPANDED_MAX_HEIGHT = 420


class InlineApprovalCard(QFrame):
    """Inline approval card embedded directly inside a chat thread."""

    decided = pyqtSignal(bool, bool)  # (accepted, allow_continued)

    def __init__(
        self,
        request_id: str,
        title: str,
        content: str = '',
        *,
        confirm_text: str = '',
        reject_text: str = '',
        danger: bool = False,
        file_scope: bool = False,
        scope_text: str = '',
        language: str = 'zh',
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.request_id = str(request_id or '')
        self._language = language
        self._zh = language == 'zh'
        self._danger = bool(danger)
        self._file_scope = bool(file_scope)
        self._full_content = str(content or '').strip()
        self._expanded = False
        self._resolved = False

        self.setObjectName('inline-approval-card')
        self.setProperty('danger', self._danger)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._apply_prism_tokens()

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        # Header: risk badge + title + resolved status pill
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)

        self.badge_label = QLabel(
            ('高风险确认' if self._zh else 'Destructive')
            if self._danger
            else ('操作确认' if self._zh else 'Approval')
        )
        self.badge_label.setObjectName('inline-approval-badge')
        self.badge_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._style_badge()
        header.addWidget(self.badge_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.title_label = QLabel(str(title or ('请确认操作' if self._zh else 'Confirm action')))
        self.title_label.setObjectName('inline-approval-title')
        self.title_label.setWordWrap(True)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        header.addWidget(self.title_label, 1, Qt.AlignmentFlag.AlignVCenter)

        self.status_pill = QLabel()
        self.status_pill.setObjectName('inline-approval-status')
        self.status_pill.hide()
        header.addWidget(self.status_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        # Collapsible diff / preview body
        self.preview_edit = QPlainTextEdit()
        self.preview_edit.setObjectName('inline-approval-preview')
        self.preview_edit.setReadOnly(True)
        self.preview_edit.setUndoRedoEnabled(False)
        mono = QFont()
        mono.setFamilies(list(FONT_MONO_FAMILIES))
        mono.setPixelSize(12)
        self.preview_edit.setFont(mono)
        self.preview_edit.setFrameShape(QFrame.Shape.NoFrame)
        self.preview_edit.setMinimumHeight(44)
        self.preview_edit.setMaximumHeight(_COLLAPSED_MAX_HEIGHT)

        self.expand_btn = QPushButton()
        self.expand_btn.setObjectName('inline-approval-expand-btn')
        apply_button(self.expand_btn, 'ghost', compact=True)
        self.expand_btn.clicked.connect(self._toggle_expand)

        lines = self._full_content.splitlines() if self._full_content else []
        self._has_more = len(lines) > _COLLAPSED_PREVIEW_LINES or len(self._full_content) > 900
        if self._full_content:
            self._sync_preview_text()
            root.addWidget(self.preview_edit)
            if self._has_more:
                expand_row = QHBoxLayout()
                expand_row.setContentsMargins(0, 0, 0, 0)
                expand_row.addWidget(self.expand_btn, 0, Qt.AlignmentFlag.AlignLeft)
                expand_row.addStretch(1)
                root.addLayout(expand_row)
            else:
                self.expand_btn.hide()
        else:
            self.preview_edit.hide()
            self.expand_btn.hide()

        # Optional per-file continuation grant checkbox
        self.scope_checkbox = QCheckBox(
            scope_text
            or ('本次任务允许继续写入此文件' if self._zh else 'Allow this file for this task')
        )
        self.scope_checkbox.setObjectName('inline-approval-scope-check')
        self.scope_checkbox.setVisible(self._file_scope)
        if self._file_scope:
            root.addWidget(self.scope_checkbox)

        # Action footer
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 2, 0, 0)
        footer.setSpacing(8)
        footer.addStretch(1)

        self.reject_btn = QPushButton(reject_text or ('拒绝' if self._zh else 'Reject'))
        self.reject_btn.setObjectName('inline-approval-reject-btn')
        apply_button(self.reject_btn, 'secondary', compact=True)
        self.reject_btn.clicked.connect(self._on_reject)
        footer.addWidget(self.reject_btn, 0)

        self.approve_btn = QPushButton(
            confirm_text or (('确认删除' if self._zh else 'Confirm delete') if self._danger else ('确认并应用' if self._zh else 'Approve'))
        )
        self.approve_btn.setObjectName('inline-approval-approve-btn')
        apply_button(self.approve_btn, 'danger' if self._danger else 'primary', compact=True)
        self.approve_btn.clicked.connect(self._on_approve)
        footer.addWidget(self.approve_btn, 0)
        root.addLayout(footer)

    @property
    def is_pending(self) -> bool:
        return not self._resolved

    def _apply_prism_tokens(self) -> None:
        pal = ThemeManager.instance().palette('calm')
        bg = pal.get('DANGER_BG', '#FCECEF') if self._danger else pal.get('ELEVATED_SURFACE', '#FFFFFF')
        border = pal.get('DANGER_BORDER', '#F4C9CE') if self._danger else pal.get('INFO_BORDER', '#B7D0D3')
        code_bg = pal.get('CODE_BG', '#F0ECFA')
        text_color = pal.get('TEXT', '#262438')
        self.setStyleSheet(
            f'QFrame#inline-approval-card {{ background: {bg}; border: 1px solid {border}; border-radius: 10px; }}'
            f'QLabel#inline-approval-title {{ color: {text_color}; font-weight: 600; font-size: 13px; }}'
            f'QPlainTextEdit#inline-approval-preview {{ background: {code_bg}; color: {text_color}; '
            f'border-radius: 6px; padding: 6px 8px; }}'
        )

    def _style_badge(self) -> None:
        pal = ThemeManager.instance().palette('calm')
        if self._danger:
            bg = pal.get('ACCENT_ROSE', '#C45371')
            fg = pal.get('ON_STATUS', '#FFFFFF')
        else:
            bg = pal.get('ACCENT_INDIGO', '#6C58D9')
            fg = pal.get('ON_PRIMARY', '#FFFFFF')
        self.badge_label.setStyleSheet(
            f'QLabel#inline-approval-badge {{ background: {bg}; color: {fg}; '
            f'font-size: 11px; font-weight: 600; border-radius: 5px; padding: 2px 7px; }}'
        )

    def _sync_preview_text(self) -> None:
        lines = self._full_content.splitlines()
        if self._expanded or not self._has_more:
            self.preview_edit.setPlainText(self._full_content)
            self.preview_edit.setMaximumHeight(_EXPANDED_MAX_HEIGHT)
            self.expand_btn.setText('收起预览 ▴' if self._zh else 'Collapse ▴')
        else:
            preview = '\n'.join(lines[:_COLLAPSED_PREVIEW_LINES])
            if len(preview) > 900:
                preview = preview[:900] + '…'
            self.preview_edit.setPlainText(preview)
            self.preview_edit.setMaximumHeight(_COLLAPSED_MAX_HEIGHT)
            self.expand_btn.setText(
                f'展开完整变更（共 {len(lines)} 行）▾' if self._zh else f'Show full diff ({len(lines)} lines) ▾'
            )

    def _toggle_expand(self) -> None:
        self._expanded = not self._expanded
        self._sync_preview_text()

    def _finalize_ui(self, status_text: str, *, tone: str = 'neutral') -> None:
        self._resolved = True
        self.approve_btn.setEnabled(False)
        self.reject_btn.setEnabled(False)
        self.scope_checkbox.setEnabled(False)
        self.approve_btn.hide()
        self.reject_btn.hide()
        self.scope_checkbox.hide()
        pal = ThemeManager.instance().palette('calm')
        bg, fg = {
            'success': (pal.get('SUCCESS_BG', '#E5F4F1'), pal.get('ACCENT_EMERALD', '#247F75')),
            'danger': (pal.get('DANGER_BG', '#FCECEF'), pal.get('ACCENT_ROSE', '#C45371')),
            'neutral': (pal.get('WARNING_BG', '#FAF3E6'), pal.get('SIDEBAR_TEXT_MUTED', '#615D73')),
        }.get(tone, (pal.get('WARNING_BG', '#FAF3E6'), pal.get('SIDEBAR_TEXT_MUTED', '#615D73')))
        self.status_pill.setText(status_text)
        self.status_pill.setStyleSheet(
            f'QLabel#inline-approval-status {{ background: {bg}; color: {fg}; '
            f'font-size: 11px; font-weight: 600; border-radius: 5px; padding: 2px 8px; }}'
        )
        self.status_pill.show()

    def _on_approve(self) -> None:
        if self._resolved:
            return
        allow_continued = bool(self._file_scope and self.scope_checkbox.isChecked())
        label = (
            ('✓ 已批准（本任务放行此文件）' if allow_continued else '✓ 已批准')
            if self._zh
            else ('✓ Approved (file granted)' if allow_continued else '✓ Approved')
        )
        self._finalize_ui(label, tone='success')
        self.decided.emit(True, allow_continued)

    def _on_reject(self) -> None:
        if self._resolved:
            return
        self._finalize_ui('✕ 已拒绝' if self._zh else '✕ Rejected', tone='danger')
        self.decided.emit(False, False)

    def resolve_external(self, reason_text: str = '') -> None:
        """Resolve card externally (e.g., task stopped, switched, or window closing)."""
        if self._resolved:
            return
        label = str(reason_text or ('已取消' if self._zh else 'Cancelled'))
        self._finalize_ui(label, tone='neutral')


__all__ = ['InlineApprovalCard']
