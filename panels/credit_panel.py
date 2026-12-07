# -*- coding: utf-8 -*-
import csv

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFrame, QHeaderView,
    QHBoxLayout, QLabel, QLineEdit, QPushButton, QSizePolicy, QTabWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)
from ui.file_dialog import get_save_file_name

from ui.confirm_dialog import show_error, show_warning
from tools.credit_code import (
    BUSINESS_SCOPES, ORG_TYPES, PROVINCES, generate_unit_records, validate_code,
)
from tools.id_documents import (
    DOCUMENT_TYPES, ETHNIC_GROUPS, generate_personal_records,
    validate_personal_document,
)
from tools.china_regions import REGIONS
from ui.design_system import apply_button
from ui.field_metrics import CompactStepper, apply_caption, size_enum_combo, size_pick_combo
from ui.guided_tour import make_guide_button, start_guided_tour
from ui.page_chrome import make_page_header


class CreditCodePanel(QWidget):
    """个人与单位证件模拟数据生成器；保留旧类名以兼容现有导航。"""

    PERSONAL_HEADERS_ZH = (
        '序号', '证件类型', '姓名', '证件号码', '民族', '有效起期', '有效止期',
        '签发机关', '手机号', '电子邮箱', '邮政编码', '身份证地址',
    )
    PERSONAL_HEADERS_EN = (
        '#', 'Type', 'Name', 'Number', 'Ethnicity', 'Valid from', 'Valid to',
        'Issuer', 'Mobile', 'Email', 'Postcode', 'Address',
    )
    PERSONAL_KEYS = (
        'index', 'type', 'name', 'document', 'ethnicity', 'valid_from', 'valid_to',
        'issuer', 'mobile', 'email', 'postal_code', 'address',
    )
    UNIT_HEADERS_ZH = (
        '序号', '证件类型', '企业名称', '统一社会信用代码', '有效起期', '有效止期',
        '经营范围', '企业电话', '企业邮箱', '企业邮编', '企业地址',
    )
    UNIT_HEADERS_EN = (
        '#', 'Type', 'Company', 'USCC', 'Valid from', 'Valid to',
        'Scope', 'Phone', 'Email', 'Postcode', 'Address',
    )
    UNIT_KEYS = (
        'index', 'type', 'name', 'document', 'valid_from', 'valid_to',
        'business_scope', 'phone', 'email', 'postal_code', 'address',
    )

    def __init__(self):
        super().__init__()
        self.language = 'zh'
        self._personal_results = []
        self._unit_results = []
        self._setup_ui()
        self.set_language('zh')

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)
        self._root_layout = root

        self.bundle_btn = QPushButton()
        apply_button(self.bundle_btn, 'primary', compact=True)
        self.bundle_btn.clicked.connect(self._open_test_bundle_dialog)
        self.guide_btn = make_guide_button(self._start_guided_tour, self.language, self)
        header, self.title, self.subtitle = make_page_header(
            '测试数据',
            '个人证件 / 单位证件 / 车辆 VIN 离线模拟生成，不落盘',
            'document-id',
            primary_button=self.bundle_btn,
            trailing=self.guide_btn,
        )
        root.addWidget(header)
        self.page_title = self.title
        self.page_subtitle = self.subtitle

        from panels.vin_panel import VinPanel
        self.vin_panel = VinPanel(self.language, embedded=True)
        self.category_tabs = QTabWidget()
        self.category_tabs.setObjectName('module-tabs')
        self.category_tabs.setDocumentMode(False)
        self.category_tabs.addTab(self._create_personal_tab(), '')
        self.category_tabs.addTab(self._create_unit_tab(), '')
        self.category_tabs.addTab(self.vin_panel, '')
        self.category_tabs.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.category_tabs.currentChanged.connect(self._on_category_tab_changed)
        root.addWidget(self.category_tabs, 0)
        self._sync_tab_height()

        self.format_note = QLabel()
        self.format_note.setObjectName('path-note')
        self.format_note.setWordWrap(True)
        self.format_note.hide()  # 仅切换类型或非法输入时显示
        root.addWidget(self.format_note)

        self.table = QTableWidget()
        self.table.setColumnCount(len(self.PERSONAL_HEADERS_ZH))
        try:
            from ui.design_system import apply_list_header, apply_table
            apply_table(self.table)
            apply_list_header(self.table.horizontalHeader())
        except Exception:
            pass
        self._apply_column_widths(len(self.PERSONAL_HEADERS_ZH))
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table.setHorizontalScrollMode(QTableWidget.ScrollMode.ScrollPerPixel)
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(32)
        self.table.setMinimumHeight(280)
        self.table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.table.verticalHeader().setMinimumSectionSize(32)
        self.table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.table.itemDoubleClicked.connect(self._copy_cell)
        root.addWidget(self.table, 1)

        self._bottom_host = QWidget(self)
        bottom = QHBoxLayout(self._bottom_host)
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(8)
        self.result_label = QLabel()
        self.result_label.setObjectName('small-label')
        bottom.addWidget(self.result_label)
        bottom.addStretch()
        self.copy_btn = QPushButton()
        apply_button(self.copy_btn, 'secondary', compact=True)
        self.copy_btn.clicked.connect(self._copy_all)
        bottom.addWidget(self.copy_btn)
        self.export_btn = QPushButton()
        apply_button(self.export_btn, 'secondary', compact=True)
        self.export_btn.clicked.connect(self._export_csv)
        bottom.addWidget(self.export_btn)
        self.clear_btn = QPushButton()
        apply_button(self.clear_btn, 'ghost', compact=True)
        self.clear_btn.clicked.connect(self._clear)
        bottom.addWidget(self.clear_btn)
        root.addWidget(self._bottom_host)

    @staticmethod
    def _filter_card():
        card = QFrame()
        card.setObjectName('credit-filter-card')
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        return card, layout

    def _create_personal_tab(self):
        tab = QWidget()
        tab.setObjectName('credit-tab')
        tab.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(4, 6, 4, 4)
        outer.setSpacing(8)
        outer.setSizeConstraint(QVBoxLayout.SizeConstraint.SetMinimumSize)
        card, layout = self._filter_card()
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        outer.addWidget(card)

        first = QHBoxLayout()
        first.setSpacing(8)
        self.personal_type_label = QLabel()
        apply_caption(self.personal_type_label)
        first.addWidget(self.personal_type_label)
        self.personal_type = QComboBox()
        for key, labels in DOCUMENT_TYPES.items():
            self.personal_type.addItem(labels[0], key)
        size_enum_combo(self.personal_type)
        self.personal_type.currentIndexChanged.connect(self._on_personal_type_changed)
        first.addWidget(self.personal_type)
        self.personal_mode_label = QLabel()
        apply_caption(self.personal_mode_label)
        first.addWidget(self.personal_mode_label)
        self.personal_mode = QComboBox()
        self.personal_mode.addItems(['全随机', '指定条件'])
        size_enum_combo(self.personal_mode)
        self.personal_mode.currentIndexChanged.connect(self._on_personal_mode_changed)
        first.addWidget(self.personal_mode)
        self.personal_qty_label = QLabel()
        apply_caption(self.personal_qty_label)
        first.addWidget(self.personal_qty_label)
        self.personal_qty = self._quantity_box()
        first.addWidget(self.personal_qty)
        self.personal_generate = QPushButton()
        apply_button(self.personal_generate, 'primary', compact=True)
        self.personal_generate.clicked.connect(self._generate_personal)
        first.addWidget(self.personal_generate)
        first.addStretch(1)
        layout.addLayout(first)

        self.id_custom = QWidget()
        self.id_custom.setObjectName('credit-tab')
        custom = QVBoxLayout(self.id_custom)
        custom.setContentsMargins(0, 0, 0, 0)
        custom.setSpacing(8)

        region = QHBoxLayout()
        region.setSpacing(8)
        self.id_province_label = QLabel()
        apply_caption(self.id_province_label)
        region.addWidget(self.id_province_label)
        self.id_province = QComboBox()
        size_enum_combo(self.id_province)
        self.id_province.currentIndexChanged.connect(self._load_id_cities)
        region.addWidget(self.id_province)
        self.id_city_label = QLabel()
        apply_caption(self.id_city_label)
        region.addWidget(self.id_city_label)
        self.id_city = QComboBox()
        size_pick_combo(self.id_city)
        self.id_city.currentIndexChanged.connect(self._load_id_districts)
        region.addWidget(self.id_city)
        self.id_district_label = QLabel()
        apply_caption(self.id_district_label)
        region.addWidget(self.id_district_label)
        self.id_district = QComboBox()
        size_pick_combo(self.id_district)
        region.addWidget(self.id_district)
        region.addStretch(1)
        custom.addLayout(region)

        demo = QHBoxLayout()
        demo.setSpacing(8)
        self.id_age_label = QLabel()
        apply_caption(self.id_age_label)
        demo.addWidget(self.id_age_label)
        self.id_min_age = CompactStepper(0, 120, 18)
        self.id_min_age.valueChanged.connect(self._sync_age_range)
        demo.addWidget(self.id_min_age)
        self.id_age_separator = QLabel('—')
        demo.addWidget(self.id_age_separator)
        self.id_max_age = CompactStepper(18, 120, 60)
        demo.addWidget(self.id_max_age)
        self.id_gender_label = QLabel()
        apply_caption(self.id_gender_label)
        demo.addWidget(self.id_gender_label)
        self.id_gender = QComboBox()
        self.id_gender.addItem('随机', 'random')
        self.id_gender.addItem('男', 'male')
        self.id_gender.addItem('女', 'female')
        size_enum_combo(self.id_gender)
        demo.addWidget(self.id_gender)
        demo.addStretch(1)
        custom.addLayout(demo)

        extra = QHBoxLayout()
        extra.setSpacing(8)
        self.id_nation_label = QLabel()
        apply_caption(self.id_nation_label)
        extra.addWidget(self.id_nation_label)
        self.id_nation = QComboBox()
        self.id_nation.addItem('随机', '')
        for name in ETHNIC_GROUPS:
            self.id_nation.addItem(name, name)
        size_enum_combo(self.id_nation)
        extra.addWidget(self.id_nation)
        self.id_term_label = QLabel()
        apply_caption(self.id_term_label)
        extra.addWidget(self.id_term_label)
        self.id_term = QComboBox()
        self.id_term.addItem('按年龄规则', '')
        self.id_term.addItem('5年', 5)
        self.id_term.addItem('10年', 10)
        self.id_term.addItem('20年', 20)
        self.id_term.addItem('长期', 'long')
        size_enum_combo(self.id_term)
        extra.addWidget(self.id_term)
        extra.addStretch(1)
        custom.addLayout(extra)
        self._id_region_row = region
        self._id_demo_row = demo
        layout.addWidget(self.id_custom)
        self._load_id_provinces()
        self._on_personal_type_changed()
        return tab

    def _create_unit_tab(self):
        tab = QWidget()
        tab.setObjectName('credit-tab')
        tab.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(4, 6, 4, 4)
        outer.setSpacing(8)
        outer.setSizeConstraint(QVBoxLayout.SizeConstraint.SetMinimumSize)
        card, layout = self._filter_card()
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        outer.addWidget(card)

        first = QHBoxLayout()
        first.setSpacing(8)
        self.unit_mode_label = QLabel()
        apply_caption(self.unit_mode_label)
        first.addWidget(self.unit_mode_label)
        self.unit_mode = QComboBox()
        self.unit_mode.addItems(['随机', '指定条件'])
        size_enum_combo(self.unit_mode)
        self.unit_mode.currentIndexChanged.connect(self._on_unit_mode_changed)
        first.addWidget(self.unit_mode)
        self.unit_qty_label = QLabel()
        apply_caption(self.unit_qty_label)
        first.addWidget(self.unit_qty_label)
        self.unit_qty = self._quantity_box()
        first.addWidget(self.unit_qty)
        self.unit_generate = QPushButton()
        apply_button(self.unit_generate, 'primary', compact=True)
        self.unit_generate.clicked.connect(self._generate_unit)
        first.addWidget(self.unit_generate)
        first.addStretch(1)
        layout.addLayout(first)

        self.unit_custom = QWidget()
        self.unit_custom.setObjectName('credit-tab')
        custom = QHBoxLayout(self.unit_custom)
        custom.setContentsMargins(0, 0, 0, 0)
        custom.setSpacing(8)
        self.province_label = QLabel()
        apply_caption(self.province_label)
        custom.addWidget(self.province_label)
        self.province_combo = QComboBox()
        self.province_combo.addItems([f'{key} - {value}' for key, value in sorted(PROVINCES.items())])
        size_enum_combo(self.province_combo)
        custom.addWidget(self.province_combo)
        self.org_type_label = QLabel()
        apply_caption(self.org_type_label)
        custom.addWidget(self.org_type_label)
        self.org_type_combo = QComboBox()
        self.org_type_combo.addItems([f'{key} - {value}' for key, value in sorted(ORG_TYPES.items())])
        size_enum_combo(self.org_type_combo)
        custom.addWidget(self.org_type_combo)
        self.unit_scope_label = QLabel()
        apply_caption(self.unit_scope_label)
        custom.addWidget(self.unit_scope_label)
        self.unit_scope = QComboBox()
        self.unit_scope.addItem('随机', '')
        for scope in BUSINESS_SCOPES:
            self.unit_scope.addItem(scope.split('；', 1)[0], scope)
        size_enum_combo(self.unit_scope)
        custom.addWidget(self.unit_scope)
        self.unit_term_label = QLabel()
        apply_caption(self.unit_term_label)
        custom.addWidget(self.unit_term_label)
        self.unit_term = QComboBox()
        self.unit_term.addItem('随机', '')
        self.unit_term.addItem('3年', 3)
        self.unit_term.addItem('5年', 5)
        self.unit_term.addItem('10年', 10)
        self.unit_term.addItem('长期', 'long')
        size_enum_combo(self.unit_term)
        custom.addWidget(self.unit_term)
        custom.addStretch(1)
        self.unit_custom.hide()
        layout.addWidget(self.unit_custom)
        return tab

    @staticmethod
    def _quantity_box():
        return CompactStepper(1, 200, 10)

    def _quantity(self, box):
        try:
            return max(1, min(200, int(box.value() if hasattr(box, 'value') else box.text())))
        except ValueError:
            show_warning(
                self, '数量无效' if self.language == 'zh' else 'Invalid Quantity',
                '请输入 1 到 200 之间的数字。' if self.language == 'zh' else 'Enter a number from 1 to 200.',
            )
            return None

    def _generate_personal(self):
        quantity = self._quantity(self.personal_qty)
        if quantity is None:
            return
        kind = self.personal_type.currentData()
        options = {}
        if self.personal_mode.currentIndex() == 1:
            options['ethnicity'] = self.id_nation.currentData() or ''
            options['valid_term'] = self.id_term.currentData()
            if kind == 'resident_id':
                options.update({
                    'area_code': self.id_district.currentData(),
                    'min_age': self.id_min_age.value(),
                    'max_age': self.id_max_age.value(),
                    'gender': self.id_gender.currentData(),
                })
        records = generate_personal_records(kind, quantity, **options)
        self._personal_results = records
        valid = sum(validate_personal_document(kind, item['document']) for item in records)
        self._update_table()
        self._show_result(quantity, valid)

    def _generate_unit(self):
        quantity = self._quantity(self.unit_qty)
        if quantity is None:
            return
        province = org_type = business = ''
        valid_term = None
        if self.unit_mode.currentIndex() == 1:
            province = self.province_combo.currentText().split(' - ', 1)[0]
            org_type = self.org_type_combo.currentText().split(' - ', 1)[0]
            business = self.unit_scope.currentData() or ''
            valid_term = self.unit_term.currentData()
        records = generate_unit_records(
            quantity, province=province, org_type=org_type,
            business=business, valid_term=valid_term,
        )
        self._unit_results = records
        valid = sum(validate_code(item['document']) for item in records)
        self._update_table()
        self._show_result(quantity, valid)

    def _show_result(self, quantity, valid):
        self.result_label.setText(
            f'已生成 {quantity} 条（{valid} 条格式有效）'
            if self.language == 'zh' else
            f'Generated {quantity} records ({valid} format-valid)'
        )

    def _type_label(self, kind):
        if kind == 'credit_code':
            return '统一社会信用代码' if self.language == 'zh' else 'Unified Social Credit Code'
        return DOCUMENT_TYPES[kind][0 if self.language == 'zh' else 1]

    def _fit_fixed_combos(self):
        for combo in (
            self.personal_type, self.personal_mode, self.id_gender,
            self.id_nation, self.id_term, self.unit_mode, self.province_combo,
            self.org_type_combo, self.unit_scope, self.unit_term, self.id_province,
        ):
            if combo is not None and combo.count():
                size_enum_combo(combo)
        size_pick_combo(self.id_city)
        size_pick_combo(self.id_district)

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_fixed_combos()
        self._sync_tab_height()

    def select_vin_tab(self):
        """供旧「车辆 VIN」快捷方式兼容跳转，直接切到第 3 个页签。"""
        if hasattr(self, 'category_tabs') and self.category_tabs.count() >= 3:
            self.category_tabs.setCurrentIndex(2)

    def _start_guided_tour(self):
        zh = self.language == 'zh'
        steps = [
            (
                self.category_tabs.tabBar(),
                '一站式切换 3 类测试数据' if zh else 'Switch 3 test data generators',
                '「个人证件」「单位证件」与「车辆 VIN」已合并在同一页面，点击上方页签即可切换，全宽对齐无留白。'
                if zh else
                'Personal IDs, Unit USCC, and Vehicle VIN are merged here in one full-width workspace.',
            ),
            (
                self.personal_generate if self.category_tabs.currentIndex() == 0 else (
                    self.unit_generate if self.category_tabs.currentIndex() == 1 else self.vin_panel.generate_btn
                ),
                '按条件或全随机批量生成' if zh else 'Generate random or custom batches',
                '支持全随机与按省市区/年龄/车型/能源类型定向生成，所有号码均通过校验位算法且离线不落盘。'
                if zh else
                'Generate random or filtered batches offline with valid check digits.',
            ),
            (
                self.table if self.category_tabs.currentIndex() != 2 else self.vin_panel.table,
                '双击单格复制或一键导出 CSV' if zh else 'Double-click to copy or export CSV',
                '双击任意单元格立即复制单个值，也可在底部一键复制全部或导出为 CSV 测试文件。'
                if zh else
                'Double-click any cell to copy, or use Copy All / Export CSV at the bottom.',
            ),
        ]
        start_guided_tour(self, steps, module_title='测试数据' if zh else 'Test Data', language=self.language)

    def _sync_tab_height(self):
        """证件页按当前条件卡紧贴定高；切到车辆 VIN 页签时整页拉伸铺满。"""
        is_vin = self.category_tabs.currentIndex() == 2
        if hasattr(self, 'table'):
            self.table.setVisible(not is_vin)
        if hasattr(self, '_bottom_host'):
            self._bottom_host.setVisible(not is_vin)
        if is_vin and hasattr(self, 'format_note'):
            self.format_note.hide()
        if is_vin:
            self.category_tabs.setMinimumHeight(0)
            self.category_tabs.setMaximumHeight(16777215)
            self.category_tabs.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            if hasattr(self, '_root_layout'):
                self._root_layout.setStretchFactor(self.category_tabs, 1)
            return
        if hasattr(self, '_root_layout'):
            self._root_layout.setStretchFactor(self.category_tabs, 0)
        self.category_tabs.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        current = self.category_tabs.currentWidget()
        if current is None:
            return
        current.adjustSize()
        bar = self.category_tabs.tabBar()
        bar_h = bar.sizeHint().height() if bar is not None else 28
        height = max(72, min(360, int(current.sizeHint().height()) + int(bar_h) + 16))
        self.category_tabs.setMinimumHeight(height)
        self.category_tabs.setMaximumHeight(height)

    @property
    def _results(self):
        if getattr(self, 'category_tabs', None) is not None and self.category_tabs.currentIndex() == 1:
            return self._unit_results
        return self._personal_results

    def _result_kind(self):
        if getattr(self, 'category_tabs', None) is not None and self.category_tabs.currentIndex() == 1:
            return 'unit'
        return 'personal'

    def _on_category_tab_changed(self, *_):
        self._sync_tab_height()
        if self.category_tabs.currentIndex() == 2:
            return
        self._update_table()
        if self._results:
            self._show_result(len(self._results), len(self._results))
        else:
            zh = self.language == 'zh'
            self.result_label.setText('选择个人或单位证件后生成' if zh else 'Choose personal or unit documents to generate')

    def _headers_and_keys(self):
        zh = self.language == 'zh'
        if self._result_kind() == 'unit':
            headers = self.UNIT_HEADERS_ZH if zh else self.UNIT_HEADERS_EN
            return headers, self.UNIT_KEYS
        headers = self.PERSONAL_HEADERS_ZH if zh else self.PERSONAL_HEADERS_EN
        return headers, self.PERSONAL_KEYS

    def _apply_column_widths(self, count):
        if count <= 0:
            return
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 48)

    def _fit_table_to_row(self):
        """序号固定、中间列交互拖拽、最后一列地址拉伸铺满。"""
        table = self.table
        count = table.columnCount()
        if count <= 0:
            return
        self._apply_column_widths(count)

    def _record_value(self, record, key, index):
        if key == 'index':
            return str(index)
        if key == 'type':
            return self._type_label(record.get('kind'))
        return str(record.get(key) or '')

    def _update_table(self):
        headers, keys = self._headers_and_keys()
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self._apply_column_widths(len(headers))
        self.table.setRowCount(len(self._results))
        self.table.verticalHeader().setDefaultSectionSize(32)
        for row, record in enumerate(self._results):
            for column, key in enumerate(keys):
                item = QTableWidgetItem(self._record_value(record, key, row + 1))
                self.table.setItem(row, column, item)
            self.table.setRowHeight(row, 32)
        try:
            from ui.design_system import finish_result_rows
            finish_result_rows(self.table)
        except Exception:
            if self._results:
                self.table.scrollToTop()
        self._fit_table_to_row()

    def _on_unit_mode_changed(self, index):
        self.unit_custom.setVisible(index == 1)
        self._sync_tab_height()

    def _on_personal_type_changed(self, *_):
        is_resident_id = self.personal_type.currentData() == 'resident_id'
        custom = self.personal_mode.currentIndex() == 1
        self.id_custom.setVisible(custom)
        for widget in (
            self.id_province_label, self.id_province, self.id_city_label, self.id_city,
            self.id_district_label, self.id_district, self.id_age_label, self.id_min_age,
            self.id_age_separator, self.id_max_age, self.id_gender_label, self.id_gender,
        ):
            widget.setVisible(custom and is_resident_id)
        if hasattr(self, 'format_note') and self.format_note.text():
            self.format_note.show()
        self._sync_tab_height()

    def _on_personal_mode_changed(self, index):
        self._on_personal_type_changed()

    def _load_id_provinces(self):
        self.id_province.blockSignals(True)
        self.id_province.clear()
        for code, (name, _) in REGIONS.items():
            self.id_province.addItem(name, code)
        self.id_province.blockSignals(False)
        size_enum_combo(self.id_province)
        self._load_id_cities()

    def _load_id_cities(self, *_):
        province = REGIONS.get(self.id_province.currentData())
        self.id_city.blockSignals(True)
        self.id_city.clear()
        if province:
            for code, (name, _) in province[1].items():
                self.id_city.addItem(name, code)
        self.id_city.blockSignals(False)
        size_pick_combo(self.id_city)
        self._load_id_districts()

    def _load_id_districts(self, *_):
        province = REGIONS.get(self.id_province.currentData())
        city = province[1].get(self.id_city.currentData()) if province else None
        self.id_district.clear()
        if city:
            for code, name in city[1].items():
                self.id_district.addItem(name, code)
        size_pick_combo(self.id_district)

    def _sync_age_range(self, minimum):
        self.id_max_age.setMinimum(minimum)

    def _copy_all(self):
        if not self._results:
            return
        headers, keys = self._headers_and_keys()
        lines = ['\t'.join(headers)]
        for index, record in enumerate(self._results, 1):
            lines.append('\t'.join(self._record_value(record, key, index) for key in keys))
        QApplication.clipboard().setText('\n'.join(lines))
        self.result_label.setText('已复制到剪贴板' if self.language == 'zh' else 'Copied to clipboard')

    def _copy_cell(self, item):
        QApplication.clipboard().setText(item.text())
        self.result_label.setText(f'已复制：{item.text()}' if self.language == 'zh' else f'Copied: {item.text()}')

    def _export_csv(self):
        if not self._results:
            return
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        start = get_dialog_start_dir('credit_csv_export')
        zh = self.language == 'zh'
        path, _ = get_save_file_name(
            self, '导出 CSV' if zh else 'Export CSV', start, 'CSV (*.csv)',
            language=self.language,
        )
        if not path:
            return
        remember_dialog_path('credit_csv_export', path)
        try:
            with open(path, 'w', newline='', encoding='utf-8-sig') as stream:
                writer = csv.writer(stream)
                headers, keys = self._headers_and_keys()
                writer.writerow(headers)
                for index, record in enumerate(self._results, 1):
                    writer.writerow([self._record_value(record, key, index) for key in keys])
            self.result_label.setText(('已导出：' if self.language == 'zh' else 'Exported to ') + path)
        except OSError as exc:
            show_error(self, 'Export Failed', str(exc))

    def _clear(self):
        if self.category_tabs.currentIndex() == 1:
            self._unit_results = []
        else:
            self._personal_results = []
        self._update_table()
        self.result_label.setText('已清空' if self.language == 'zh' else 'Cleared')

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_table_to_row()

    def refresh_config(self):
        pass

    def apply_layout_mode(self, mode, low_height=False):
        from ui.responsive import set_subtitle_visible
        self.table.setMinimumHeight(180 if low_height else 280)
        set_subtitle_visible(getattr(self, 'page_subtitle', None), low_height)
        set_subtitle_visible(getattr(self, 'subtitle', None), low_height)

    def set_language(self, language):
        self.language = language
        zh = language == 'zh'
        self.title.setText('测试数据' if zh else 'Test Data')
        self.subtitle.setText(
            '个人证件 / 单位证件 / 车辆 VIN 离线模拟生成，不落盘'
            if zh else
            'Offline ID documents & vehicle VIN test data. Nothing is saved.'
        )
        if hasattr(self, 'bundle_btn'):
            self.bundle_btn.setText('⚡ 一键人+车全套要素' if zh else '⚡ Full Test Bundle')
            self.bundle_btn.setToolTip(
                '一键生成同地域匹配的「姓名 + 身份证 + 手机号 + 车牌 + VIN + 发动机号 + 银行卡 + 企业信用代码」并复制'
                if zh else 'Generate & copy coherent Person + Vehicle + Company test bundle'
            )
        if hasattr(self, 'guide_btn'):
            self.guide_btn.setText('引导' if zh else 'Guide')
        self.category_tabs.setTabText(0, '个人证件' if zh else 'Personal Documents')
        self.category_tabs.setTabText(1, '单位证件' if zh else 'Unit Documents')
        if self.category_tabs.count() >= 3:
            self.category_tabs.setTabText(2, '车辆 VIN' if zh else 'Vehicle VIN')
        if hasattr(self, 'vin_panel') and self.vin_panel is not None:
            self.vin_panel.set_language(language)
        self.personal_type_label.setText('证件类型' if zh else 'Type')
        for index, (_, labels) in enumerate(DOCUMENT_TYPES.items()):
            self.personal_type.setItemText(index, labels[0 if zh else 1])
        self.personal_qty_label.setText('数量' if zh else 'Qty')
        self.personal_mode_label.setText('模式' if zh else 'Mode')
        self.personal_mode.setItemText(0, '全随机' if zh else 'Fully random')
        self.personal_mode.setItemText(1, '指定条件' if zh else 'Custom')
        self.id_province_label.setText('省份' if zh else 'Province')
        self.id_city_label.setText('城市' if zh else 'City')
        self.id_district_label.setText('区县' if zh else 'District')
        self.id_age_label.setText('年龄' if zh else 'Age')
        self.id_gender_label.setText('性别' if zh else 'Gender')
        self.id_gender.setItemText(0, '随机' if zh else 'Random')
        self.id_gender.setItemText(1, '男' if zh else 'Male')
        self.id_gender.setItemText(2, '女' if zh else 'Female')
        self.id_nation_label.setText('民族' if zh else 'Ethnicity')
        self.id_nation.setItemText(0, '随机' if zh else 'Any')
        self.id_term_label.setText('有效期限' if zh else 'Validity')
        self.id_term.setItemText(0, '按年龄规则' if zh else 'By age')
        self.id_term.setItemText(1, '5年' if zh else '5 years')
        self.id_term.setItemText(2, '10年' if zh else '10 years')
        self.id_term.setItemText(3, '20年' if zh else '20 years')
        self.id_term.setItemText(4, '长期' if zh else 'Long-term')
        self.personal_generate.setText('生成' if zh else 'Generate')
        self.unit_mode_label.setText('模式' if zh else 'Mode')
        self.unit_mode.setItemText(0, '随机' if zh else 'Random')
        self.unit_mode.setItemText(1, '指定条件' if zh else 'Custom')
        self.unit_qty_label.setText('数量' if zh else 'Qty')
        self.unit_generate.setText('生成' if zh else 'Generate')
        self.province_label.setText('省份' if zh else 'Province')
        self.org_type_label.setText('机构类型' if zh else 'Org type')
        self.unit_scope_label.setText('经营范围' if zh else 'Scope')
        self.unit_scope.setItemText(0, '随机' if zh else 'Any')
        self.unit_term_label.setText('有效期限' if zh else 'Validity')
        self.unit_term.setItemText(0, '随机' if zh else 'Any')
        self.unit_term.setItemText(1, '3年' if zh else '3 years')
        self.unit_term.setItemText(2, '5年' if zh else '5 years')
        self.unit_term.setItemText(3, '10年' if zh else '10 years')
        self.unit_term.setItemText(4, '长期' if zh else 'Long-term')
        self.format_note.setText(
            '格式说明：身份证支持全随机或按真实省市区代码、年龄范围和性别定向生成，并计算 MOD 11-2 校验码；护照为 E+8 位数字；军官证、武警身份证件使用常见模拟格式。'
            if zh else
            'Formats: 18-character resident ID with MOD 11-2 check digit; passport E + 8 digits; military and armed-police documents use common Chinese business-system display formats.'
        )
        self.format_note.hide()
        self.format_note.setToolTip(self.format_note.text())
        headers, _keys = self._headers_and_keys()
        self.table.setHorizontalHeaderLabels(headers)
        self.copy_btn.setText('复制全部' if zh else 'Copy All')
        self.export_btn.setText('导出 CSV' if zh else 'Export CSV')
        self.clear_btn.setText('清空' if zh else 'Clear')
        self._fit_fixed_combos()
        self._update_table()
        if not self._results:
            self.result_label.setText('选择个人或单位证件后生成' if zh else 'Choose personal or unit documents to generate')

    def _open_test_bundle_dialog(self):
        dlg = _TestBundleDialog(language=self.language, parent=self)
        dlg.exec()


class _TestBundleDialog(QDialog):
    """测试录单专用：一键生成并自动复制同地域「人 + 车 + 银行卡 + 企业」全套模拟要素。"""

    def __init__(self, *, language: str = 'zh', parent=None):
        super().__init__(parent)
        self.language = language
        self._bundle: dict = {}
        zh = language == 'zh'
        self.setWindowTitle('⚡ 一键人+车全套测试要素包' if zh else '⚡ Coherent Test Data Bundle')
        from ui.dialog_buttons import clamp_dialog_geometry
        clamp_dialog_geometry(self, 620, 480, min_width=520, min_height=400)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(10)
        self.bank_cb = QCheckBox('含模拟银行卡号（Luhn 校验）' if zh else 'Include Bank Card')
        self.bank_cb.setChecked(True)
        self.bank_cb.toggled.connect(self._refresh_table_and_copy)
        top.addWidget(self.bank_cb)

        self.unit_cb = QCheckBox('含企业名称与统一信用代码' if zh else 'Include Company & USCC')
        self.unit_cb.setChecked(True)
        self.unit_cb.toggled.connect(self._refresh_table_and_copy)
        top.addWidget(self.unit_cb)
        top.addStretch(1)

        self.regen_btn = QPushButton('🔄 换一套并复制' if zh else '🔄 Regenerate & Copy')
        apply_button(self.regen_btn, 'primary', compact=True)
        self.regen_btn.clicked.connect(self._regenerate)
        top.addWidget(self.regen_btn)
        layout.addLayout(top)

        self.status_lbl = QLabel()
        self.status_lbl.setObjectName('field-hint')
        layout.addWidget(self.status_lbl)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(
            ['要素字段', '测试值（同省份联动校验有效）', '单拷'] if zh else ['Field', 'Value', 'Copy']
        )
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(0, 128)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(2, 76)
        self.table.itemDoubleClicked.connect(self._on_item_double_clicked)
        layout.addWidget(self.table, 1)

        bottom = QHBoxLayout()
        hint = QLabel('打开即已复制整套文本；双击任意行或点右侧「复制」可单独复制单个号码。' if zh else 'Double-click any row to copy single field.')
        hint.setObjectName('field-hint')
        bottom.addWidget(hint, 1)
        copy_all_btn = QPushButton('复制整套文本' if zh else 'Copy Bundle')
        apply_button(copy_all_btn, 'secondary', compact=True, icon='copy', icon_size=15)
        copy_all_btn.clicked.connect(self._copy_whole_bundle)
        bottom.addWidget(copy_all_btn)
        close_btn = QPushButton('关闭' if zh else 'Close')
        apply_button(close_btn, 'ghost', compact=True)
        close_btn.clicked.connect(self.accept)
        bottom.addWidget(close_btn)
        layout.addLayout(bottom)

        self._regenerate()

    def showEvent(self, event):
        super().showEvent(event)
        from ui.motion import play_dialog_enter
        play_dialog_enter(self)

    def _regenerate(self):
        from tools.test_bundle import generate_test_bundle
        self._bundle = generate_test_bundle(include_unit=True, include_bank_card=True)
        self._refresh_table_and_copy()

    def _refresh_table_and_copy(self):
        from tools.test_bundle import bundle_preview_rows
        zh = self.language == 'zh'
        rows = bundle_preview_rows(
            self._bundle,
            include_unit=self.unit_cb.isChecked(),
            include_bank_card=self.bank_cb.isChecked(),
            language=self.language,
        )
        self.table.setRowCount(len(rows))
        for r_idx, (label_text, val_text) in enumerate(rows):
            lbl = QTableWidgetItem(label_text)
            lbl.setData(Qt.ItemDataRole.UserRole, val_text)
            val = QTableWidgetItem(val_text)
            val.setData(Qt.ItemDataRole.UserRole, val_text)
            self.table.setItem(r_idx, 0, lbl)
            self.table.setItem(r_idx, 1, val)
            btn = QPushButton('复制' if zh else 'Copy')
            apply_button(btn, 'ghost', compact=True)
            btn.clicked.connect(lambda _=False, v=val_text, k=label_text: self._copy_single(k, v))
            self.table.setCellWidget(r_idx, 2, btn)
            self.table.setRowHeight(r_idx, 34)
        self._copy_whole_bundle()

    def _copy_single(self, label_text: str, value: str):
        if not value:
            return
        QApplication.clipboard().setText(value)
        self.status_lbl.setText(
            f'✓ 已单独复制【{label_text}】：{value}' if self.language == 'zh' else f'✓ Copied {label_text}: {value}'
        )

    def _on_item_double_clicked(self, item: QTableWidgetItem):
        val = str(item.data(Qt.ItemDataRole.UserRole) or item.text() or '')
        row = item.row()
        lbl_item = self.table.item(row, 0)
        label_text = lbl_item.text() if lbl_item else ''
        self._copy_single(label_text, val)

    def _copy_whole_bundle(self):
        from tools.test_bundle import format_test_bundle_text
        text = format_test_bundle_text(
            self._bundle,
            include_unit=self.unit_cb.isChecked(),
            include_bank_card=self.bank_cb.isChecked(),
            language=self.language,
        )
        QApplication.clipboard().setText(text)
        self.status_lbl.setText(
            f"✓ 已自动复制整套要素到剪贴板（{self._bundle.get('name', '')} · {self._bundle.get('plate', '')}）"
            if self.language == 'zh' else '✓ Copied full bundle to clipboard'
        )
