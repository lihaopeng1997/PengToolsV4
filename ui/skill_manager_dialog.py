# -*- coding: utf-8 -*-
"""Shared Skill Manager Dialog (extracted from model_chat_panel to break cross-panel private imports)."""

from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from tools import harness_project
from ui.confirm_dialog import confirm_action, show_error
from ui.design_system import apply_button
from ui.dialog_buttons import clamp_dialog_geometry
from ui.file_dialog import get_open_file_name
from ui.motion import play_dialog_enter


class SkillManagerDialog(QDialog):
    """skill 管理：内置 + 用户自定义任务的列表 / 新增 / 删除 / 启停 / 编辑。"""

    def __init__(self, parent=None, language: str = 'zh'):
        super().__init__(parent)
        self.language = language
        self.zh = language == 'zh'
        self.setWindowTitle('skill 管理' if self.zh else 'Skills')
        clamp_dialog_geometry(self, 860, 600, min_width=560, min_height=420)
        self._setup_ui()
        self._reload()

    def _setup_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        self.manifest_warning = QLabel()
        self.manifest_warning.setWordWrap(True)
        self.manifest_warning.hide()
        root.addWidget(self.manifest_warning)
        self.list_widget = QListWidget()
        self.list_widget.setProperty('prismDialogList', True)
        self.list_widget.currentItemChanged.connect(self._on_selection_changed)
        root.addWidget(self.list_widget, 1)

        btns = QHBoxLayout()
        self.add_btn = QPushButton('新增' if self.zh else 'Add')
        apply_button(self.add_btn, 'secondary', compact=True)
        self.add_btn.clicked.connect(self._add)
        self.edit_btn = QPushButton('编辑' if self.zh else 'Edit')
        apply_button(self.edit_btn, 'ghost', compact=True)
        self.edit_btn.clicked.connect(self._edit)
        self.toggle_btn = QPushButton('停用' if self.zh else 'Disable')
        apply_button(self.toggle_btn, 'ghost', compact=True)
        self.toggle_btn.clicked.connect(self._toggle)
        self.delete_btn = QPushButton('删除' if self.zh else 'Delete')
        apply_button(self.delete_btn, 'ghost', compact=True)
        self.delete_btn.clicked.connect(self._delete)
        self.close_btn = QPushButton('关闭' if self.zh else 'Close')
        apply_button(self.close_btn, 'secondary', compact=True)
        self.close_btn.clicked.connect(self.accept)
        btns.addWidget(self.add_btn)
        btns.addWidget(self.edit_btn)
        btns.addWidget(self.toggle_btn)
        btns.addWidget(self.delete_btn)
        btns.addStretch(1)
        btns.addWidget(self.close_btn)
        root.addLayout(btns)

        self._on_selection_changed()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        play_dialog_enter(self)

    def _current_task(self) -> dict | None:
        item = self.list_widget.currentItem()
        if item is None:
            return None
        data = item.data(Qt.ItemDataRole.UserRole)
        return data if isinstance(data, dict) else None

    def _reload(self) -> None:
        warning = ''
        try:
            tasks = harness_project.list_tasks(strict=True)
        except harness_project.SkillManifestError as exc:
            tasks = []
            warning = (
                str(exc)
                if self.zh
                else 'The skill manifest could not be read. Repair skills.json or restore a backup.'
            )
        self.manifest_warning.setText(warning)
        self.manifest_warning.setVisible(bool(warning))
        self.add_btn.setEnabled(not warning)
        self.list_widget.blockSignals(True)
        self.list_widget.clear()
        for task in tasks:
            label = self._format_task(task)
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, task)
            self.list_widget.addItem(item)
        self.list_widget.blockSignals(False)
        if self.list_widget.count():
            self.list_widget.setCurrentRow(0)
        self._on_selection_changed()

    def _format_task(self, task: dict) -> str:
        source = '内置' if task.get('builtin') else '用户'
        state = '启用' if task.get('enabled', True) else '停用'
        scope = {'agent_workbench': 'Agent 工作台', 'quick_task': '快捷任务'}.get(task.get('scope'), '未知入口')
        title = task.get('title') or task.get('task') or ''
        desc = task.get('desc') or ''
        parts = [f'{title}（{task.get("task")}）', source, state, scope]
        if desc:
            parts.append(desc)
        return ' · '.join(parts)

    def _on_selection_changed(self, *_args) -> None:
        task = self._current_task()
        has = task is not None
        self.edit_btn.setEnabled(has)
        self.toggle_btn.setEnabled(has)
        self.delete_btn.setEnabled(has and not task.get('builtin', False))
        if has:
            self.toggle_btn.setText(
                '停用' if (task.get('enabled', True) and self.zh) else
                '启用' if self.zh else
                'Disable' if task.get('enabled', True) else 'Enable'
            )

    def _add(self) -> None:
        zh = self.zh
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path

        start = get_dialog_start_dir('model_chat_skill_md')
        path, _filter = get_open_file_name(
            self,
            '选择 .md skill 文件' if zh else 'Pick .md skill file',
            start,
            'Markdown (*.md)',
            language=self.language,
        )
        if not path:
            return
        remember_dialog_path('model_chat_skill_md', path)
        task_name, ok = QInputDialog.getText(
            self,
            'task 名' if zh else 'Task name',
            'task 名（如 mongo.query）：' if zh else 'Task name (e.g. mongo.query):',
        )
        if not ok or not str(task_name).strip():
            return
        task_name = str(task_name).strip()
        title, ok = QInputDialog.getText(
            self,
            '标题' if zh else 'Title',
            '标题：' if zh else 'Title:',
            text=task_name,
        )
        if not ok:
            return
        desc, ok = QInputDialog.getText(
            self,
            '描述' if zh else 'Description',
            '描述：' if zh else 'Description:',
        )
        if not ok:
            return
        scope_options = ['快捷任务', 'Agent 工作台'] if zh else ['Quick tasks', 'Agent workbench']
        entry, ok = QInputDialog.getItem(
            self,
            '适用入口' if zh else 'Skill entry',
            '用于' if zh else 'Use in',
            scope_options,
            0,
            False,
        )
        if not ok:
            return
        scope = 'agent_workbench' if entry == scope_options[1] else 'quick_task'
        try:
            harness_project.import_task(path, task_name, str(title).strip(), str(desc).strip(), scope=scope)
        except (OSError, ValueError) as exc:
            show_error(self, 'skill 管理' if zh else 'Skills', str(exc))
            return
        self._reload()

    def _edit(self) -> None:
        task = self._current_task()
        if task is None:
            return
        zh = self.zh
        title, ok = QInputDialog.getText(
            self,
            '标题' if zh else 'Title',
            '标题：' if zh else 'Title:',
            text=str(task.get('title') or ''),
        )
        if not ok:
            return
        desc, ok = QInputDialog.getText(
            self,
            '描述' if zh else 'Description',
            '描述：' if zh else 'Description:',
            text=str(task.get('desc') or ''),
        )
        if not ok:
            return
        try:
            harness_project.update_task(task.get('task'), title=str(title).strip(), desc=str(desc).strip())
        except ValueError as exc:
            show_error(self, 'skill 管理' if zh else 'Skills', str(exc))
            return
        self._reload()

    def _toggle(self) -> None:
        task = self._current_task()
        if task is None:
            return
        zh = self.zh
        enabled = not bool(task.get('enabled', True))
        try:
            harness_project.update_task(task.get('task'), enabled=enabled)
        except ValueError as exc:
            show_error(self, 'skill 管理' if zh else 'Skills', str(exc))
            return
        self._reload()

    def _delete(self) -> None:
        task = self._current_task()
        if task is None or task.get('builtin', False):
            return
        zh = self.zh
        if not confirm_action(
            self,
            '删除 skill' if zh else 'Delete skill',
            f'确定删除用户 skill「{task.get("title") or task.get("task")}」？'
            if zh
            else f'Delete user skill "{task.get("title") or task.get("task")}"?',
            confirm_text='确认删除' if zh else 'Delete',
            danger=True,
        ):
            return
        try:
            harness_project.remove_task(task.get('task'), delete_file=True)
        except (OSError, ValueError) as exc:
            show_error(self, 'skill 管理' if zh else 'Skills', str(exc))
            return
        self._reload()


__all__ = ['SkillManagerDialog']
