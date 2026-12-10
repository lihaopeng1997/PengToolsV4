# -*- coding: utf-8 -*-
"""全应用统一的表单字段尺寸，保证下拉/录入/日期视觉整齐舒适。"""

from PyQt6.QtCore import QEvent, QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton, QSizePolicy, QWidget

# 统一控件高度：与「检出代码」等紧凑按钮对齐
FIELD_H = 28

# 下拉框
# pick：无封闭码值（服务器/分类/日志文件）— 固定宽度，禁止随选项忽大忽小
# enum：封闭码值（GET/模式/主题）— 按最长项 + 箭头一次定宽
COMBO_PICK_W = 200
COMBO_SM = (56, 220)
COMBO_MD = (72, 280)
COMBO_LG = (96, 360)

# 日期（yyyy-MM-dd 统一 150–160，避免各页长短不一）
DATE_W = (150, 160)
DATE_MONTH_W = (128, 150)  # yyyy-MM

# 录入框
LINE_STD_MIN = 160         # 普通文本
LINE_PATH_MIN = 200        # 路径 / URL（布局里通常 stretch）
LINE_NUM_W = 56            # 数量等短数字（不含步进按钮）
LINE_SEARCH_MIN = 180      # 搜索框下限

# 标签与胶囊：固定列宽，保证表单字段左缘对齐
CAPTION_W = 80
STATUS_PILL_MAX = 200
SYSTEM_CHIP_MAX = 220
BTN_COMPACT_MIN_W = 72
BTN_COMPACT_H = 28


def _apply_width(widget: QWidget, lo: int, hi: int | None = None) -> None:
    widget.setMinimumWidth(lo)
    if hi is not None:
        widget.setMaximumWidth(hi)
    else:
        widget.setMaximumWidth(16777215)


def size_field_height(widget: QWidget, height: int = FIELD_H) -> None:
    widget.setFixedHeight(height)


def size_combo(widget, size: str = 'md', *, fill: bool = False) -> None:
    """兼容入口。无封闭码值时请用 size_pick_combo；封闭码值用 size_enum_combo。"""
    if fill:
        size_field_height(widget)
        widget.setMinimumWidth(COMBO_MD[0])
        widget.setMaximumWidth(16777215)
        widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        return
    size_pick_combo(widget, COMBO_PICK_W)


def size_pick_combo(combo, width: int = COMBO_PICK_W) -> None:
    """动态列表：固定宽度，刷新选项时不要重算。"""
    from PyQt6.QtWidgets import QComboBox
    size_field_height(combo)
    combo.setFixedWidth(int(width))
    combo.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    if isinstance(combo, QComboBox):
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(6)
        view = combo.view()
        if view is not None:
            view.setTextElideMode(Qt.TextElideMode.ElideRight)


def size_enum_combo(combo, *, extra: int = 16, min_w: int = 80, max_w: int = 360) -> None:
    """封闭码值：用 Qt sizeHint（已含箭头/内边距）一次定宽，避免汉字被裁。"""
    from PyQt6.QtWidgets import QComboBox
    if not isinstance(combo, QComboBox):
        return
    size_field_height(combo)
    combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
    combo.setMinimumContentsLength(0)
    combo.setMinimumWidth(0)
    combo.setMaximumWidth(16777215)
    width = max(int(min_w), min(int(max_w), int(combo.sizeHint().width()) + int(extra)))
    combo.setFixedWidth(width)


def fit_combo(combo, *, extra: int = 72, min_w: int = 72, max_w: int = 400) -> None:
    """按最长选项留足箭头和内边距，完整显示，不拉满整行。"""
    from PyQt6.QtGui import QFontMetrics
    from PyQt6.QtWidgets import QApplication, QComboBox
    if not isinstance(combo, QComboBox):
        return
    size_field_height(combo)
    font = combo.font()
    app = QApplication.instance()
    if app is not None and (font.pointSize() < 10 or font.pixelSize() in (0, -1)):
        font = app.font()
    metrics = QFontMetrics(font)
    widest = 0
    for index in range(combo.count()):
        widest = max(widest, metrics.horizontalAdvance(combo.itemText(index)))
    # QSS 右侧箭头约 32px + 左右 padding，必须算进去，否则汉字被裁
    width = max(int(min_w), min(int(max_w), int(widest) + int(extra)))
    combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
    combo.setMinimumContentsLength(0)
    combo.setMinimumWidth(width)
    combo.setMaximumWidth(width)
    combo.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)


def size_date(widget, month: bool = False) -> None:
    """统一日期控件；month=True 用于 yyyy-MM。"""
    lo, hi = DATE_MONTH_W if month else DATE_W
    _apply_width(widget, lo, hi)
    size_field_height(widget)
    if hasattr(widget, 'setAlignment'):
        widget.setAlignment(Qt.AlignmentFlag.AlignCenter)
    if hasattr(widget, 'setCalendarPopup'):
        widget.setCalendarPopup(True)
    widget.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)


def size_line(widget, role: str = 'std') -> None:
    """统一录入框。role: std | path | search | num"""
    size_field_height(widget)
    if role == 'num':
        widget.setFixedWidth(LINE_NUM_W)
        if hasattr(widget, 'setAlignment'):
            widget.setAlignment(Qt.AlignmentFlag.AlignCenter)
        widget.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        return
    if role == 'path':
        widget.setMinimumWidth(LINE_PATH_MIN)
        widget.setMaximumWidth(16777215)
        widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        return
    if role == 'search':
        widget.setMinimumWidth(LINE_SEARCH_MIN)
        widget.setMaximumWidth(16777215)
        widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        return
    # std
    widget.setMinimumWidth(LINE_STD_MIN)
    widget.setMaximumWidth(16777215)
    widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)


def apply_caption(label, width: int = CAPTION_W) -> None:
    """表单/行内短标题：固定宽、与 28px 控件垂直居中。"""
    label.setObjectName('field-caption')
    label.setFixedWidth(int(width))
    label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)


def size_caption(label) -> None:
    """兼容旧名，转发 apply_caption。"""
    apply_caption(label)


def apply_form(form) -> None:
    """统一表单：标签左齐垂直居中，行距 8，字段可伸展。"""
    from PyQt6.QtWidgets import QFormLayout
    form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    form.setFormAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
    form.setHorizontalSpacing(8)
    form.setVerticalSpacing(8)
    try:
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
    except Exception:
        pass


def size_status_pill(label, max_width: int = STATUS_PILL_MAX) -> None:
    label.setMaximumWidth(max_width)
    label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)


def size_system_chip(label, max_width: int = SYSTEM_CHIP_MAX) -> None:
    label.setMaximumWidth(max_width)
    label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)


def wrap_path_field(edit: QLineEdit, *buttons: QWidget) -> QWidget:
    """路径完整展示（可伸展），右侧放浏览等按钮。"""
    size_line(edit, 'path')
    edit.setToolTip(edit.text())
    edit.textChanged.connect(edit.setToolTip)
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)
    layout.addWidget(edit, 1)
    for button in buttons:
        if button is not None:
            layout.addWidget(button)
    return row


class _ButtonMinWidthGuard(QObject):
    """在保证短按钮视觉下限（如 72px）的同时，绝不覆写长文案按钮的自然 minimumSizeHint。"""

    def __init__(self, button: QWidget, floor: int) -> None:
        super().__init__(button)
        self._button = button
        self._floor = max(0, int(floor))
        self._syncing = False
        button.installEventFilter(self)

    def set_floor(self, floor: int) -> None:
        self._floor = max(0, int(floor))
        self.sync()

    def sync(self) -> None:
        btn = self._button
        if self._syncing or btn is None:
            return
        if btn.property('iconSquare') or btn.maximumWidth() < 16777215:
            return
        self._syncing = True
        try:
            btn.setMinimumWidth(0)
            needed = btn.sizeHint().width()
            if self._floor > 0 and 0 < needed < self._floor:
                btn.setMinimumWidth(self._floor)
        finally:
            self._syncing = False

    def eventFilter(self, watched, event):  # noqa: N802
        if watched is self._button and event.type() in (
            QEvent.Type.Show,
            QEvent.Type.Polish,
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
        ):
            self.sync()
        return super().eventFilter(watched, event)


def fit_button_min_width(button: QWidget, floor: int = 0) -> None:
    """保持按钮至少为 ``floor`` 宽，同时确保长文案绝不被压扁裁切。"""
    if button is None:
        return
    guard = getattr(button, '_min_width_guard', None)
    if floor <= 0:
        if isinstance(guard, _ButtonMinWidthGuard):
            guard.set_floor(0)
        elif not button.property('iconSquare') and button.maximumWidth() >= 16777215:
            button.setMinimumWidth(0)
        return
    if not isinstance(guard, _ButtonMinWidthGuard):
        guard = _ButtonMinWidthGuard(button, floor)
        button._min_width_guard = guard
    guard.set_floor(floor)


def size_compact_button(button) -> None:
    """设置行内操作的紧凑规格：按文案自然定宽，既不拉满整行也不压扁裁切文字。"""
    button.setProperty('compactAction', True)
    button.setMinimumWidth(0)
    size_field_height(button, BTN_COMPACT_H)
    button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)


def apply_button_role(button, role: str = 'secondary', *, compact: bool = False) -> None:
    """按钮角色入口（转发 design_system，避免业务面板直接耦合）。"""
    from ui.design_system import apply_button
    apply_button(button, role, compact=compact)


_STEPPER_FULLWIDTH_MAP = str.maketrans('０１２３４５６７８９＋－−　', '0123456789+-- ')


def _normalize_stepper_text(text: str) -> str:
    """将全角数字/符号归一为 ASCII，便于中文输入法下正常输入数值。"""
    return str(text or '').translate(_STEPPER_FULLWIDTH_MAP).strip()


class CompactStepper(QWidget):
    """主题一致的数量步进：− 数字 +，统一分段外框与独立数值输入。"""

    valueChanged = pyqtSignal(int)
    invalidInput = pyqtSignal(str)

    def __init__(self, minimum=0, maximum=200, value=0, parent=None, *, edit_width=None, suffix=''):
        super().__init__(parent)
        self.setObjectName('compact-stepper')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._min = int(minimum)
        self._max = int(maximum)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        step_h = max(32, FIELD_H + 4)
        self.setFixedHeight(step_h)

        self.minus_btn = QPushButton('−')
        self.minus_btn.setObjectName('compact-step-minus')
        self.minus_btn.setAccessibleName('减少')
        self.minus_btn.setFixedSize(28, step_h - 2)
        self.minus_btn.setFlat(True)
        self.minus_btn.setCursor(Qt.CursorShape.PointingHandCursor)

        self.edit = QLineEdit()
        self.edit.setObjectName('compact-step-value')
        self.edit.setAccessibleName('数值')
        self.edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        value_w = int(edit_width or LINE_NUM_W)
        self.edit.setFixedSize(max(40, min(58, value_w) if edit_width is None else value_w), step_h - 2)
        self.edit.setFrame(False)

        self.plus_btn = QPushButton('+')
        self.plus_btn.setObjectName('compact-step-plus')
        self.plus_btn.setAccessibleName('增加')
        self.plus_btn.setFixedSize(28, step_h - 2)
        self.plus_btn.setFlat(True)
        self.plus_btn.setCursor(Qt.CursorShape.PointingHandCursor)

        clean_suffix = str(suffix or '').strip()
        self.suffix_label = QLabel(clean_suffix, self)  # 先挂父对象，避免 setVisible 弹出独立小窗
        self.suffix_label.setObjectName('field-hint')
        self.suffix_label.setContentsMargins(4, 0, 10, 0)
        self.suffix_label.setVisible(bool(clean_suffix))

        layout.addWidget(self.minus_btn)
        layout.addWidget(self.edit)
        layout.addWidget(self.plus_btn)
        layout.addWidget(self.suffix_label)

        QWidget.setTabOrder(self.minus_btn, self.edit)
        QWidget.setTabOrder(self.edit, self.plus_btn)

        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.minus_btn.clicked.connect(lambda: self.setValue(self.value() - 1))
        self.plus_btn.clicked.connect(lambda: self.setValue(self.value() + 1))
        self.edit.editingFinished.connect(self._commit_edit)
        self.edit.installEventFilter(self)
        self.setValue(value)

    def eventFilter(self, watched, event):
        if watched is self.edit and event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Up:
                self.setValue(self.value() + 1)
                return True
            elif event.key() == Qt.Key.Key_Down:
                self.setValue(self.value() - 1)
                return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Up:
            self.setValue(self.value() + 1)
            event.accept()
            return
        elif event.key() == Qt.Key.Key_Down:
            self.setValue(self.value() - 1)
            event.accept()
            return
        super().keyPressEvent(event)

    def has_invalid_text(self) -> bool:
        """当前编辑框文本非空且无法解析为整数时返回 True。"""
        raw = _normalize_stepper_text(self.edit.text())
        if not raw:
            return False
        try:
            int(raw)
            return False
        except ValueError:
            return True

    def value(self) -> int:
        raw = _normalize_stepper_text(self.edit.text())
        try:
            return int(raw)
        except ValueError:
            return self._min

    def setValue(self, value: int):
        clamped = max(self._min, min(self._max, int(value)))
        current = self.edit.text().strip()
        text = str(clamped)
        if current != text:
            self.edit.setText(text)
            self.valueChanged.emit(clamped)
        self.minus_btn.setEnabled(clamped > self._min)
        self.plus_btn.setEnabled(clamped < self._max)

    def setMinimum(self, minimum: int):
        self._min = int(minimum)
        if self._max < self._min:
            self._max = self._min
        self.setValue(self.value())

    def setMaximum(self, maximum: int):
        self._max = int(maximum)
        if self._max < self._min:
            self._min = self._max
        self.setValue(self.value())

    def setRange(self, minimum: int, maximum: int):
        self._min = int(minimum)
        self._max = int(maximum)
        self.setValue(self.value())

    def setSuffix(self, text: str):
        self.suffix_label.setText(text or '')
        self.suffix_label.setVisible(bool(text))

    def _commit_edit(self):
        raw_display = self.edit.text().strip()
        norm = _normalize_stepper_text(raw_display)
        if not norm:
            self.setValue(self._min)
            return
        try:
            self.setValue(int(norm))
        except ValueError:
            self.setValue(self._min)
            self.invalidInput.emit(raw_display)
