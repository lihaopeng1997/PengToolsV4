# -*- coding: utf-8 -*-
"""共享数据库连接编辑对话框。

该控件属于通用 UI 层，供 SQL、Redis 和 MongoDB 工作台复用，
避免数据库页面之间通过私有类产生横向依赖。
"""

from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from tools.db_connect import (
    REDIS_AUTH_ACL,
    REDIS_AUTH_NONE,
    REDIS_AUTH_PASSWORD,
    DbError,
    is_mongo_uri,
    mongo_auth_mechanism,
    normalize_mongo_seed_nodes,
    normalize_redis_auth_mode,
    normalize_redis_seed_nodes,
    probe_connection,
)
from tools.db_contracts import DEFAULT_PORTS, DIALECTS, normalize_oceanbase_mode
from tools.db_url_parser import DatabaseUrlParseError, parse_database_url
from ui.confirm_dialog import show_success, show_warning
from ui.design_system import apply_button
from ui.dialog_buttons import clamp_dialog_geometry, size_dialog_button
from ui.field_metrics import size_compact_button, size_enum_combo, size_line
from ui.password_field import PasswordField


class ConnectionDialog(QDialog):
    """创建或编辑一个数据库连接。

    Args:
        language: 界面语言，支持 ``zh`` 或 ``en``。
        item: 已有连接配置；已保存密码默认遮盖。
        parent: Qt 父控件。
        locked_dialect: 非空时锁定数据库类型，供特定工作台使用。
    """

    def __init__(
        self,
        language: str = "zh",
        item: dict | None = None,
        parent=None,
        locked_dialect: str = "",
    ) -> None:
        super().__init__(parent)
        self.language = language
        self._locked_dialect = str(locked_dialect or "").strip().lower()
        zh = language == "zh"
        is_edit = bool(item and (item.get("id") or item.get("name") or item.get("host")))
        self.setWindowTitle(
            ("编辑连接" if is_edit else "新建连接") if zh else ("Edit connection" if is_edit else "New connection")
        )
        clamp_dialog_geometry(self, 620, 620, min_width=520, min_height=440)
        self._item = dict(item or {})
        if self._locked_dialect and not self._item.get("dialect"):
            self._item["dialect"] = self._locked_dialect
        self._seed_rows: list[tuple[QLineEdit, QLineEdit, QPushButton]] = []
        self._field_wrappers: list[tuple[QWidget, QWidget]] = []

        def _make_section_title(text: str) -> QLabel:
            lbl = QLabel(text)
            lbl.setObjectName("conn-section-title")
            return lbl

        def _make_divider() -> QFrame:
            line = QFrame()
            line.setObjectName("conn-divider")
            line.setFrameShape(QFrame.Shape.HLine)
            return line

        def _make_field(label: QLabel, control: QWidget) -> QWidget:
            label.setObjectName("conn-field-label")
            label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            label.setMinimumWidth(0)
            wrap = QWidget()
            wrap.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            v = QVBoxLayout(wrap)
            v.setContentsMargins(0, 0, 0, 0)
            v.setSpacing(5)
            v.addWidget(label)
            v.addWidget(control)
            self._field_wrappers.append((wrap, control))
            return wrap

        def _style_dialog_combo(combo: QComboBox) -> None:
            size_enum_combo(combo)
            combo.setMinimumWidth(130)
            combo.setMaximumWidth(16777215)
            combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            combo.setMaxVisibleItems(10)
            view = combo.view()
            if view is not None:
                view.setMinimumWidth(160)

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 18, 22, 16)
        root.setSpacing(12)

        self.content_scroll = QScrollArea()
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.content_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.form_host = QWidget()
        form_root = QVBoxLayout(self.form_host)
        form_root.setContentsMargins(2, 2, 8, 6)
        form_root.setSpacing(12)

        # ── 第 0 组：快速导入连接串（URL 导入） ──
        self.url_section_title = _make_section_title(
            "从连接串 / URL 导入" if zh else "Import from URL"
        )
        self.url_input = QLineEdit()
        size_line(self.url_input, "path")
        self.url_input.setMinimumWidth(180)
        self.url_input.setClearButtonEnabled(True)
        self.url_input.setPlaceholderText(
            (
                "粘贴 jdbc:oceanbase://、jdbc:oceanbase:oracle:// 或 jdbc:oceanbase:mysql://"
                if self._locked_dialect == "oceanbase"
                else "粘贴 jdbc:oceanbase://、jdbc:oracle:thin:@...、jdbc:mysql://、redis://、mongodb://"
            )
            if zh
            else (
                "Paste jdbc:oceanbase://, jdbc:oceanbase:oracle:// or jdbc:oceanbase:mysql://"
                if self._locked_dialect == "oceanbase"
                else "Paste jdbc:oceanbase://, jdbc:oracle:thin:@..., jdbc:mysql://, redis://, mongodb://"
            )
        )
        self.url_input.returnPressed.connect(self._on_import_url)
        self.import_url_btn = QPushButton("解析填充" if zh else "Parse")
        apply_button(self.import_url_btn, "secondary", compact=True)
        self.import_url_btn.setMinimumWidth(84)
        self.import_url_btn.setAutoDefault(False)
        self.import_url_btn.clicked.connect(self._on_import_url)
        self.url_status = QLabel()
        self.url_status.setObjectName("field-hint")
        self.url_status.setWordWrap(True)
        self.url_status.hide()

        self.name_label = QLabel("名称" if zh else "Name")
        self.name = QLineEdit(str(self._item.get("name") or ""))
        self.name.setPlaceholderText(
            ("例如：集成-车险承保 / 本地 OceanBase" if self._locked_dialect == "oceanbase" else "例如：生产 Oracle / 本地测试库")
            if zh
            else ("e.g. OceanBase Prod" if self._locked_dialect == "oceanbase" else "e.g. Prod Oracle")
        )
        size_line(self.name, "path")
        self.name.setMinimumWidth(160)

        self.dialect_label = QLabel("类型" if zh else "Type")
        self.dialect = QComboBox()
        for key, label in DIALECTS:
            if self._locked_dialect and key != self._locked_dialect:
                continue
            self.dialect.addItem(label, key)
        default_dialect = self._locked_dialect or str(self._item.get("dialect") or "oracle")
        index = self.dialect.findData(default_dialect)
        self.dialect.setCurrentIndex(index if index >= 0 else 0)
        _style_dialog_combo(self.dialect)
        self.dialect.currentIndexChanged.connect(self._on_dialect_changed)
        if self._locked_dialect:
            self.dialect.setEnabled(False)

        self.host = QLineEdit(str(self._item.get("host") or ""))
        self.host.setPlaceholderText("127.0.0.1 或主机名" if zh else "127.0.0.1 or hostname")
        size_line(self.host, "path")
        self.host.setMinimumWidth(160)
        self.host.textChanged.connect(self._on_host_changed)
        self.host_label = QLabel("主机" if zh else "Host")

        default_port = DEFAULT_PORTS.get(default_dialect, DEFAULT_PORTS["oracle"])
        self.port = QLineEdit(str(self._item.get("port") or default_port))
        size_line(self.port, "std")
        self.port.setMinimumWidth(96)
        self.port.setMaximumWidth(130)
        self.port_label = QLabel("端口" if zh else "Port")

        self.database = QLineEdit(str(self._item.get("database") or ""))
        self.database.setPlaceholderText("SID / Service / 库名")
        size_line(self.database, "path")
        self.database.setMinimumWidth(160)
        self.database_label = QLabel("库名" if zh else "Database")

        self.mode = QComboBox()
        self.mode.addItem("单机" if zh else "Standalone", "standalone")
        self.mode.addItem("集群" if zh else "Cluster", "cluster")
        mode_index = self.mode.findData(str(self._item.get("mode") or "standalone"))
        self.mode.setCurrentIndex(mode_index if mode_index >= 0 else 0)
        _style_dialog_combo(self.mode)
        self.mode.currentIndexChanged.connect(self._on_mode_changed)
        self.mode_label = QLabel("模式" if zh else "Mode")

        self.seed_host = QWidget()
        self.seed_layout = QVBoxLayout(self.seed_host)
        self.seed_layout.setContentsMargins(0, 0, 0, 0)
        self.seed_layout.setSpacing(6)
        self.seed_label = QLabel("集群节点" if zh else "Seed nodes")
        self.seed_label.setObjectName("conn-field-label")
        self.add_seed_btn = QPushButton("+ 添加节点" if zh else "+ Add node")
        apply_button(self.add_seed_btn, "ghost", compact=True)
        self.add_seed_btn.setAutoDefault(False)
        self.add_seed_btn.clicked.connect(
            lambda: self._add_seed_row("", 27017 if (self.dialect.currentData() or "") == "mongodb" else 6379)
        )
        self.cluster_hint = QLabel(
            "集群模式忽略 Redis DB 序号，使用上方种子节点发现集群。"
            if zh
            else "Cluster mode ignores Redis DB index and uses seed nodes."
        )
        self.cluster_hint.setObjectName("field-hint")
        self.cluster_hint.setWordWrap(True)

        self.auth_mode = QComboBox()
        self.auth_mode.addItem("无认证" if zh else "None", REDIS_AUTH_NONE)
        self.auth_mode.addItem("仅密码" if zh else "Password", REDIS_AUTH_PASSWORD)
        self.auth_mode.addItem("ACL 用户名 + 密码" if zh else "ACL", REDIS_AUTH_ACL)
        _style_dialog_combo(self.auth_mode)
        auth_idx = self.auth_mode.findData(normalize_redis_auth_mode(self._item))
        self.auth_mode.setCurrentIndex(auth_idx if auth_idx >= 0 else 0)
        self.auth_mode.currentIndexChanged.connect(self._on_auth_mode_changed)
        self.auth_mode_label = QLabel("认证方式" if zh else "Auth")

        self.username = QLineEdit(str(self._item.get("username") or ""))
        size_line(self.username, "path")
        self.username.setMinimumWidth(140)
        self.user_label = QLabel("用户" if zh else "User")
        self.password_row = PasswordField(language, self._item.get("password"))
        self.password = self.password_row.edit
        self.password_label = QLabel("密码" if zh else "Password")

        self.mongo_auth_source = QLineEdit(str(self._item.get("auth_source") or ""))
        self.mongo_auth_source.setPlaceholderText("默认：目标库，再否则 admin")
        size_line(self.mongo_auth_source, "path")
        self.mongo_auth_source.setMinimumWidth(140)
        self.mongo_auth_source_label = QLabel("认证库" if zh else "Auth DB")
        self.mongo_auth_mech = QComboBox()
        self.mongo_auth_mech.addItem("自动" if zh else "Auto", "auto")
        self.mongo_auth_mech.addItem("SCRAM-SHA-256", "SCRAM-SHA-256")
        self.mongo_auth_mech.addItem("SCRAM-SHA-1", "SCRAM-SHA-1")
        _style_dialog_combo(self.mongo_auth_mech)
        mech = mongo_auth_mechanism(self._item) or "auto"
        mech_idx = self.mongo_auth_mech.findData(mech if mech != "" else "auto")
        if mech and mech_idx < 0:
            self.mongo_auth_mech.addItem(mech, mech)
            mech_idx = self.mongo_auth_mech.findData(mech)
        self.mongo_auth_mech.setCurrentIndex(mech_idx if mech_idx >= 0 else 0)
        self.mongo_auth_mech_label = QLabel("认证机制" if zh else "Mechanism")
        self.mongo_uri_hint = QLabel(
            "已填写完整 URI：端口与认证库/机制以 URI 参数为准，不会改写连接串。"
            if zh
            else "Full URI takes precedence; split host/port/auth fields are not merged into it."
        )
        self.mongo_uri_hint.setObjectName("field-hint")
        self.mongo_uri_hint.setWordWrap(True)

        self.mongo_replica_set = QLineEdit(
            str(self._item.get("replica_set_name") or self._item.get("replicaSet") or "")
        )
        self.mongo_replica_set.setPlaceholderText(
            "可选，留空自动发现（mongos/分片集群通常无需填写）"
            if zh
            else "Optional, leave empty for auto discovery"
        )
        size_line(self.mongo_replica_set, "path")
        self.mongo_replica_set_label = QLabel("Replica Set")
        self.mongo_replica_set_hint = QLabel(
            "仅在已知名称时填写；mongos/sharded cluster 通常无需填写"
            if zh
            else "Fill only if known; mongos/sharded clusters usually do not need this"
        )
        self.mongo_replica_set_hint.setObjectName("field-hint")
        self.mongo_replica_set_hint.setWordWrap(True)

        self.oracle_hint = QLabel(
            "Oracle 客户端在「设置 → Oracle 兼容」中统一配置主目录和 oci.dll，所有 Oracle 连接共用。"
            if zh
            else "Oracle home and oci.dll are configured once in Settings → Oracle."
        )
        self.oracle_hint.setObjectName("field-hint")
        self.oracle_hint.setWordWrap(True)

        # ── 第 0 组：从连接串 / URL 导入 ──
        form_root.addWidget(self.url_section_title)
        row_url = QHBoxLayout()
        row_url.setContentsMargins(0, 0, 0, 0)
        row_url.setSpacing(8)
        row_url.addWidget(self.url_input, 1, Qt.AlignmentFlag.AlignVCenter)
        row_url.addWidget(self.import_url_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        form_root.addLayout(row_url)
        form_root.addWidget(self.url_status)

        form_root.addWidget(_make_divider())

        # ── 第 1 组：基本连接 ──
        form_root.addWidget(_make_section_title("基本连接" if zh else "Connection"))

        row_name_type = QHBoxLayout()
        row_name_type.setSpacing(12)
        row_name_type.addWidget(_make_field(self.name_label, self.name), 3, Qt.AlignmentFlag.AlignTop)
        row_name_type.addWidget(_make_field(self.dialect_label, self.dialect), 2, Qt.AlignmentFlag.AlignTop)
        form_root.addLayout(row_name_type)

        row_host_port = QHBoxLayout()
        row_host_port.setSpacing(12)
        row_host_port.addWidget(_make_field(self.host_label, self.host), 3, Qt.AlignmentFlag.AlignTop)
        row_host_port.addWidget(_make_field(self.port_label, self.port), 1, Qt.AlignmentFlag.AlignTop)
        form_root.addLayout(row_host_port)

        self._seed_block = QWidget()
        seed_block_l = QVBoxLayout(self._seed_block)
        seed_block_l.setContentsMargins(0, 0, 0, 0)
        seed_block_l.setSpacing(5)
        seed_head = QHBoxLayout()
        seed_head.setContentsMargins(0, 0, 0, 0)
        seed_head.addWidget(self.seed_label, 1)
        seed_head.addWidget(self.add_seed_btn)
        seed_block_l.addLayout(seed_head)
        seed_block_l.addWidget(self.seed_host)
        seed_block_l.addWidget(self.cluster_hint)
        form_root.addWidget(self._seed_block)

        row_db_mode = QHBoxLayout()
        row_db_mode.setSpacing(12)
        row_db_mode.addWidget(_make_field(self.database_label, self.database), 3, Qt.AlignmentFlag.AlignTop)
        row_db_mode.addWidget(_make_field(self.mode_label, self.mode), 2, Qt.AlignmentFlag.AlignTop)
        form_root.addLayout(row_db_mode)
        form_root.addWidget(self.mongo_uri_hint)

        form_root.addWidget(_make_divider())

        # ── 第 2 组：身份认证 ──
        form_root.addWidget(_make_section_title("身份认证" if zh else "Authentication"))
        form_root.addWidget(_make_field(self.auth_mode_label, self.auth_mode))

        row_auth = QHBoxLayout()
        row_auth.setSpacing(12)
        row_auth.addWidget(_make_field(self.user_label, self.username), 1, Qt.AlignmentFlag.AlignTop)
        row_auth.addWidget(_make_field(self.password_label, self.password_row), 1, Qt.AlignmentFlag.AlignTop)
        form_root.addLayout(row_auth)

        row_mongo_auth = QHBoxLayout()
        row_mongo_auth.setSpacing(12)
        row_mongo_auth.addWidget(_make_field(self.mongo_auth_source_label, self.mongo_auth_source), 1, Qt.AlignmentFlag.AlignTop)
        row_mongo_auth.addWidget(_make_field(self.mongo_auth_mech_label, self.mongo_auth_mech), 1, Qt.AlignmentFlag.AlignTop)
        form_root.addLayout(row_mongo_auth)

        form_root.addWidget(_make_field(self.mongo_replica_set_label, self.mongo_replica_set))
        form_root.addWidget(self.mongo_replica_set_hint)

        form_root.addWidget(_make_divider())

        # ── 第 3 组：高级选项（默认折叠） ──
        self._advanced_base_title = "高级选项" if zh else "Advanced"
        self._advanced_suffix = ""
        self.advanced_toggle = QPushButton()
        self.advanced_toggle.setObjectName("conn-advanced-toggle")
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setChecked(False)
        self.advanced_toggle.setAutoDefault(False)
        self.advanced_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.advanced_toggle.toggled.connect(self._on_advanced_toggled)
        form_root.addWidget(self.advanced_toggle)

        self.advanced_body = QWidget()
        self.advanced_layout = QVBoxLayout(self.advanced_body)
        self.advanced_layout.setContentsMargins(4, 2, 0, 2)
        self.advanced_layout.setSpacing(10)
        self.advanced_layout.addWidget(self.oracle_hint)
        self.advanced_body.hide()
        form_root.addWidget(self.advanced_body)
        form_root.addStretch(1)
        self._sync_advanced_label()

        self.content_scroll.setWidget(self.form_host)
        root.addWidget(self.content_scroll, 1)

        root.addWidget(_make_divider())
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.test_btn = QPushButton("测试连接" if zh else "Test")
        size_dialog_button(self.test_btn, "secondary")
        self.test_btn.setAutoDefault(False)
        self.test_btn.clicked.connect(self._on_test_connection)
        buttons.addWidget(self.test_btn)
        buttons.addStretch(1)
        self.cancel_btn = QPushButton("取消" if zh else "Cancel")
        size_dialog_button(self.cancel_btn, "secondary")
        self.cancel_btn.setAutoDefault(False)
        self.cancel_btn.clicked.connect(self.reject)
        self.save_btn = QPushButton("保存" if zh else "Save")
        size_dialog_button(self.save_btn, "primary")
        self.save_btn.setAutoDefault(False)
        self.save_btn.setDefault(False)
        self.save_btn.clicked.connect(self.accept)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.save_btn)
        root.addLayout(buttons)
        self._load_seed_rows()
        self._on_dialect_changed()

    def _set_url_status(self, message: str, *, error: bool = False) -> None:
        text = str(message or "").strip()
        if not text:
            self.url_status.clear()
            self.url_status.hide()
            return
        self.url_status.setText(text)
        self.url_status.setStyleSheet("color: #B42318;" if error else "color: #027A48;")
        self.url_status.show()

    def _on_import_url(self) -> None:
        zh = self.language == "zh"
        raw = self.url_input.text().strip()
        try:
            parsed = parse_database_url(raw)
        except DatabaseUrlParseError as exc:
            self._set_url_status(str(exc), error=True)
            return

        dialect = str(parsed.get("dialect") or "").strip().lower()
        labels = dict(DIALECTS)
        if self._locked_dialect and dialect != self._locked_dialect:
            locked_label = labels.get(self._locked_dialect, self._locked_dialect.upper())
            parsed_label = labels.get(dialect, dialect.upper())
            msg = (
                f"当前入口已锁定为 {locked_label}，无法导入 {parsed_label} 连接串。"
                if zh
                else f"This dialog is locked to {locked_label}; cannot import a {parsed_label} URL."
            )
            self._set_url_status(msg, error=True)
            return

        idx = self.dialect.findData(dialect)
        if idx >= 0:
            changed = self.dialect.currentIndex() != idx
            self.dialect.setCurrentIndex(idx)
            if not changed:
                self._on_dialect_changed()

        mode = str(parsed.get("mode") or "").strip().lower()
        if dialect in ("oceanbase", "redis", "mongodb") and mode:
            mode_idx = self.mode.findData(mode)
            if mode_idx >= 0:
                self.mode.setCurrentIndex(mode_idx)

        if (
            dialect in ("redis", "mongodb")
            and mode == "cluster"
            and not parsed.get("keep_full_uri")
            and parsed.get("seed_nodes")
        ):
            while self._seed_rows:
                self._remove_seed_row(self._seed_rows[0][0], force=True)
            default_port = DEFAULT_PORTS.get(dialect, 6379)
            for node in parsed["seed_nodes"]:
                self._add_seed_row(str(node.get("host") or ""), int(node.get("port") or default_port))
            first = parsed["seed_nodes"][0]
            self.host.setText(str(first.get("host") or ""))
            self.port.setText(str(int(first.get("port") or default_port)))
        else:
            self.host.setText(str(parsed.get("host") or ""))
            self.port.setText(str(int(parsed.get("port") or DEFAULT_PORTS.get(dialect, 1521))))

        self.database.setText(str(parsed.get("database") or ""))

        if dialect == "redis":
            auth_mode = str(parsed.get("auth_mode") or REDIS_AUTH_NONE)
            auth_idx = self.auth_mode.findData(auth_mode)
            if auth_idx >= 0:
                self.auth_mode.setCurrentIndex(auth_idx)

        if parsed.get("username") is not None:
            self.username.setText(str(parsed.get("username") or ""))
        if parsed.get("password") is not None:
            self.password_row.set_plain_value(str(parsed.get("password") or ""))

        if dialect == "mongodb":
            if parsed.get("auth_source") is not None:
                self.mongo_auth_source.setText(str(parsed.get("auth_source") or ""))
            mech = str(parsed.get("auth_mechanism") or "").strip()
            if mech:
                mech_idx = self.mongo_auth_mech.findData(mech)
                if mech_idx < 0:
                    self.mongo_auth_mech.addItem(mech, mech)
                    mech_idx = self.mongo_auth_mech.findData(mech)
                self.mongo_auth_mech.setCurrentIndex(mech_idx)
            else:
                self.mongo_auth_mech.setCurrentIndex(0)
            if parsed.get("replica_set_name") is not None:
                self.mongo_replica_set.setText(str(parsed.get("replica_set_name") or ""))

        if not self.name.text().strip() and parsed.get("suggested_name"):
            self.name.setText(str(parsed["suggested_name"]))

        self._on_mode_changed()
        self._sync_field_wrappers()

        summary = str(parsed.get("summary") or ("解析成功" if zh else "Parsed successfully"))
        notes = [str(n).strip() for n in (parsed.get("notes") or []) if str(n).strip()]
        if parsed.get("password") not in (None, ""):
            # 清空含明文密码的连接串输入框，避免凭据停留在可见文本框中
            self.url_input.clear()
            notes.append("已清空含密码的输入串" if zh else "Cleared URL input containing password")
        if notes:
            summary = f"{summary}；{'；'.join(notes)}"
        self._set_url_status(summary, error=False)

    def _sync_field_wrappers(self) -> None:
        for wrap, control in self._field_wrappers:
            wrap.setVisible(not control.isHidden())

    def _sync_advanced_label(self) -> None:
        arrow = "▾" if self.advanced_toggle.isChecked() else "▸"
        suffix = f" · {self._advanced_suffix}" if self._advanced_suffix else ""
        self.advanced_toggle.setText(f"{arrow} {self._advanced_base_title}{suffix}")

    def _on_advanced_toggled(self, checked: bool) -> None:
        self.advanced_body.setVisible(bool(checked))
        self._sync_advanced_label()

    def set_advanced_summary(self, summary: str) -> None:
        self._advanced_suffix = str(summary or "").strip()
        self._sync_advanced_label()

    def make_field_block(self, label_text: str, control: QWidget) -> QWidget:
        lbl = QLabel(label_text)
        lbl.setObjectName("conn-field-label")
        lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        wrap = QWidget()
        wrap.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        v = QVBoxLayout(wrap)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(5)
        v.addWidget(lbl)
        v.addWidget(control)
        return wrap

    def _load_seed_rows(self) -> None:
        while self._seed_rows:
            self._remove_seed_row(self._seed_rows[0][0], force=True)
        dialect = (self.dialect.currentData() or "").lower()
        default_port = 27017 if dialect == "mongodb" else 6379
        if dialect == "mongodb":
            try:
                seeds = normalize_mongo_seed_nodes(self._item)
            except DbError:
                seeds = [{"host": str(self._item.get("host") or ""), "port": default_port}]
        else:
            try:
                seeds = normalize_redis_seed_nodes(self._item)
            except DbError:
                seeds = [{"host": str(self._item.get("host") or ""), "port": default_port}]
        if not seeds:
            seeds = [{"host": "", "port": default_port}]
        for seed in seeds:
            self._add_seed_row(seed.get("host") or "", int(seed.get("port") or default_port))

    def _add_seed_row(self, host: str = "", port: int = 6379) -> None:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        host_edit = QLineEdit(str(host or ""))
        size_line(host_edit, "path")
        host_edit.setMinimumWidth(140)
        port_edit = QLineEdit(str(int(port or 6379)))
        size_line(port_edit, "std")
        port_edit.setMinimumWidth(84)
        port_edit.setMaximumWidth(110)
        delete_btn = QPushButton("删除" if self.language == "zh" else "Del")
        size_compact_button(delete_btn)
        apply_button(delete_btn, "ghost", compact=True)
        delete_btn.setAutoDefault(False)
        delete_btn.clicked.connect(lambda: self._remove_seed_row(host_edit))
        layout.addWidget(host_edit, 1, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(port_edit, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(delete_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.seed_layout.addWidget(row)
        self._seed_rows.append((host_edit, port_edit, delete_btn))
        self._refresh_seed_delete_state()

    def _remove_seed_row(self, host_edit: QLineEdit, force: bool = False) -> None:
        if not force and len(self._seed_rows) <= 1:
            return
        for index, (host_w, port_w, btn) in enumerate(self._seed_rows):
            if host_w is host_edit:
                self._seed_rows.pop(index)
                parent = host_w.parentWidget()
                if parent is not None:
                    self.seed_layout.removeWidget(parent)
                    parent.deleteLater()
                break
        self._refresh_seed_delete_state()

    def _refresh_seed_delete_state(self) -> None:
        disable = len(self._seed_rows) <= 1
        for _host, _port, btn in self._seed_rows:
            btn.setEnabled(not disable)

    def _collect_seed_nodes(self) -> list[dict]:
        dialect = (self.dialect.currentData() or "").lower()
        default_port = 27017 if dialect == "mongodb" else 6379
        label = "MongoDB" if dialect == "mongodb" else "Redis"
        seeds = []
        for host_w, port_w, _btn in self._seed_rows:
            host = host_w.text().strip()
            raw_port = port_w.text().strip()
            if not host and not raw_port:
                continue
            try:
                port = int(raw_port or default_port)
            except ValueError as exc:
                raise DbError(f"{label} 端口无效：{raw_port!r}（须为 1–65535）") from exc
            if not 1 <= port <= 65535:
                raise DbError(f"{label} 端口无效：{port}（须为 1–65535）")
            if not host:
                raise DbError("集群节点主机不能为空")
            seeds.append({"host": host, "port": port})
        if not seeds:
            raise DbError("至少保留一个集群节点")
        return seeds

    def _on_mode_changed(self) -> None:
        dialect = self.dialect.currentData() or "oracle"
        if dialect == "oceanbase":
            self._update_oceanbase_mode_ui()
        else:
            self._update_nosql_ui()

    def _on_auth_mode_changed(self) -> None:
        self._update_nosql_ui()

    def _on_host_changed(self, _text: str = "") -> None:
        if (self.dialect.currentData() or "") == "mongodb":
            self._update_nosql_ui()

    def _update_oceanbase_mode_ui(self) -> None:
        zh = self.language == "zh"
        mode = normalize_oceanbase_mode(self.mode.currentData())
        if mode == "oracle":
            orig_dialect = (self._item or {}).get("dialect")
            orig_mode = normalize_oceanbase_mode((self._item or {}).get("mode"))
            orig_marker = (self._item or {}).get("oceanbase_oracle_provider")
            # 只有原配置本身就是 oceanbase + oracle 模式且已具有 odbc 标记，才算已确认过 Schema 语义
            is_confirmed = bool(
                self._item
                and orig_dialect == "oceanbase"
                and orig_mode == "oracle"
                and orig_marker == "odbc"
            )
            needs_confirmation = bool(self._item and not is_confirmed)
            migration_msg = (
                "\n旧版本此字段可能保存的是 SID/服务名；Windows ODBC provider 中 Database 表示 Schema，请确认后重新保存。"
                if zh
                else "\nLegacy configurations may have saved SID/service; Windows ODBC provider uses Database as Schema, please verify and resave."
            ) if needs_confirmation else ""

            from tools.db_connect import oceanbase_oracle_provider_status
            import platform, sys
            arch = platform.machine() or ('x64' if sys.maxsize > 2**32 else 'x86')
            st = oceanbase_oracle_provider_status()
            pyodbc_avail = bool(st.get("pyodbc_available"))
            pyodbc_ver = str(st.get("pyodbc_version") or "")
            driver_avail = bool(st.get("driver_available"))
            driver_name = str(st.get("driver") or "")

            if not pyodbc_avail:
                status_tip = (
                    f"⚠️ 当前运行环境缺少 pyodbc 绑定库（Python 架构：{arch}）。\n"
                    "请先在 Python 环境中安装 pyodbc。"
                    if zh else
                    f"⚠️ pyodbc binding missing for current Python runtime ({arch})."
                )
            elif driver_avail:
                status_tip = (
                    f"✅ 已就绪（pyodbc {pyodbc_ver}，驱动：{driver_name}）。"
                    if zh else
                    f"✅ Ready (pyodbc {pyodbc_ver}, driver: {driver_name})."
                )
            else:
                status_tip = (
                    f"⚠️ 未检测到 Windows {arch} OceanBase ODBC 驱动（pyodbc {pyodbc_ver} 已就绪）。\n"
                    "需要驱动：OceanBase ODBC 2.0 Driver\n"
                    "请安装驱动，或到「设置 → 数据库客户端」选择已安装的驱动名称。"
                    if zh else
                    f"⚠️ Windows {arch} OceanBase ODBC driver not found (pyodbc {pyodbc_ver} ready).\n"
                    "Required: OceanBase ODBC 2.0 Driver."
                )

            self.oracle_hint.setText(
                ("提示：OceanBase Oracle 模式使用 Windows OceanBase Connector/ODBC（Python pyodbc 绑定）。\n"
                 f"{status_tip}" + migration_msg)
                if zh
                else ("Notice: OceanBase Oracle mode uses Windows OceanBase Connector/ODBC (pyodbc binding).\n"
                      f"{status_tip}" + migration_msg)
            )
            self.oracle_hint.setVisible(True)
            self.database_label.setText("Database / Schema")
            self.database.setPlaceholderText("Schema 名称，例如 sys / APP" if zh else "Schema name, e.g. sys / APP")
        else:
            self.oracle_hint.setVisible(False)
            self.database_label.setText("库名" if zh else "Database")
            self.database.setPlaceholderText("mysql 库名（可选，留空可浏览所有库）" if zh else "Database (optional)")

    def _set_redis_seed_visible(self, visible: bool) -> None:
        self._seed_block.setVisible(visible)
        self.seed_label.setVisible(visible)
        self.seed_host.setVisible(visible)
        self.add_seed_btn.setVisible(visible)
        self.cluster_hint.setVisible(visible)

    def _update_nosql_ui(self) -> None:
        dialect = self.dialect.currentData() or "oracle"
        zh = self.language == "zh"
        mode = str(self.mode.currentData() or "standalone").lower()
        redis_cluster = dialect == "redis" and mode == "cluster"
        mongo = dialect == "mongodb"
        mongo_cluster = mongo and mode == "cluster"
        cluster_active = redis_cluster or mongo_cluster
        uri = mongo and is_mongo_uri(self.host.text())

        self._set_redis_seed_visible(cluster_active and not uri)
        if mongo_cluster:
            self.cluster_hint.setText(
                "集群节点支持多 IP 部署（如多个 mongos 或 Replica Set 节点）；Replica Set 名称仅在已知时填写。"
                if zh
                else "Cluster nodes support multiple IPs (mongos or replica set members)."
            )
        elif redis_cluster:
            self.cluster_hint.setText(
                "集群模式忽略 Redis DB 序号，使用上方种子节点发现集群。"
                if zh
                else "Cluster mode ignores Redis DB index and uses seed nodes."
            )

        self.host.setVisible(not (cluster_active and not uri))
        self.host_label.setVisible(not (cluster_active and not uri))
        self.port.setVisible(not cluster_active and not uri)
        self.port_label.setVisible(not cluster_active and not uri)
        self.port.setEnabled(not uri)
        self.auth_mode_label.setVisible(dialect == "redis")
        self.auth_mode.setVisible(dialect == "redis")
        self.mongo_auth_source_label.setVisible(mongo)
        self.mongo_auth_source.setVisible(mongo)
        self.mongo_auth_mech_label.setVisible(mongo)
        self.mongo_auth_mech.setVisible(mongo)
        self.mongo_replica_set_label.setVisible(mongo_cluster and not uri)
        self.mongo_replica_set.setVisible(mongo_cluster and not uri)
        self.mongo_replica_set_hint.setVisible(mongo_cluster and not uri)
        self.mongo_uri_hint.setVisible(uri)
        if dialect == "redis":
            auth = self.auth_mode.currentData() or REDIS_AUTH_NONE
            self.user_label.setVisible(auth == REDIS_AUTH_ACL)
            self.username.setVisible(auth == REDIS_AUTH_ACL)
            self.password_label.setVisible(auth != REDIS_AUTH_NONE)
            self.password_row.setVisible(auth != REDIS_AUTH_NONE)
            self.database_label.setVisible(not redis_cluster)
            self.database.setVisible(not redis_cluster)
        else:
            self.user_label.setVisible(True)
            self.username.setVisible(True)
            self.password_label.setVisible(True)
            self.password_row.setVisible(True)
            self.database_label.setVisible(True)
            self.database.setVisible(True)
        self._sync_field_wrappers()

    def _on_dialect_changed(self) -> None:
        dialect = self.dialect.currentData() or "oracle"
        zh = self.language == "zh"
        self.mode.blockSignals(True)
        self.mode.clear()

        # 统一复位各字段的默认可见性、启用态与文案，杜绝跨数据库类型切换时的残留状态
        self._set_redis_seed_visible(False)
        self.auth_mode.setVisible(False)
        self.auth_mode_label.setVisible(False)
        self.mongo_auth_source.setVisible(False)
        self.mongo_auth_source_label.setVisible(False)
        self.mongo_auth_mech.setVisible(False)
        self.mongo_auth_mech_label.setVisible(False)
        self.mongo_replica_set_label.setVisible(False)
        self.mongo_replica_set.setVisible(False)
        self.mongo_replica_set_hint.setVisible(False)
        self.mongo_uri_hint.setVisible(False)
        self.oracle_hint.setVisible(False)
        self.mode.setVisible(False)
        self.mode_label.setVisible(False)

        self.host_label.setText("主机" if zh else "Host")
        self.host.setPlaceholderText("127.0.0.1 或主机名" if zh else "127.0.0.1 or hostname")
        self.host_label.setVisible(True)
        self.host.setVisible(True)
        self.port_label.setVisible(True)
        self.port.setVisible(True)
        self.port.setEnabled(True)
        self.database_label.setVisible(True)
        self.database.setVisible(True)
        self.user_label.setText("用户" if zh else "User")
        self.user_label.setVisible(True)
        self.username.setVisible(True)
        self.password_label.setVisible(True)
        self.password_row.setVisible(True)

        if dialect == "oceanbase":
            self.mode.addItem("Oracle 模式" if zh else "Oracle mode", "oracle")
            self.mode.addItem("MySQL 模式" if zh else "MySQL mode", "mysql")
            cur_mode = normalize_oceanbase_mode(self._item.get("mode"))
            idx = self.mode.findData(cur_mode)
            self.mode.setCurrentIndex(idx if idx >= 0 else 0)
            self.mode.setVisible(True)
            self.mode_label.setVisible(True)
            self.mode_label.setText("兼容模式" if zh else "Mode")
            self._update_oceanbase_mode_ui()
        elif dialect in ("redis", "mongodb"):
            self.mode.addItem("单机" if zh else "Standalone", "standalone")
            self.mode.addItem(
                "Redis Cluster" if dialect == "redis" else ("集群" if zh else "Cluster"),
                "cluster",
            )
            cur_mode = str(self._item.get("mode") or "standalone").strip().lower()
            idx = self.mode.findData(cur_mode)
            self.mode.setCurrentIndex(idx if idx >= 0 else 0)
            self.mode.setVisible(True)
            self.mode_label.setVisible(True)
            self.mode_label.setText("模式" if zh else "Mode")
            if dialect == "redis":
                self.database_label.setText("DB 序号" if zh else "DB index")
                self.database.setPlaceholderText("0（集群模式忽略）" if zh else "0 (ignored in cluster mode)")
                self.user_label.setText("用户名" if zh else "Username")
            else:
                self.database_label.setText("目标库" if zh else "Database")
                self.database.setPlaceholderText("例如 admin / prpcar" if zh else "e.g. admin / prpcar")
                self.host_label.setText("连接串 / 主机" if zh else "URL / Host")
                self.host.setPlaceholderText(
                    "mongodb://user:pass@host/?authSource=admin 或主机名"
                    if zh
                    else "mongodb://... or hostname"
                )
                self.user_label.setText("用户名" if zh else "Username")
            self._load_seed_rows()
            self._update_nosql_ui()
        elif dialect == "oracle":
            self.oracle_hint.setText(
                "Oracle 客户端在「设置 → Oracle 兼容」中统一配置主目录和 oci.dll，所有 Oracle 连接共用。"
                if zh
                else "Oracle home and oci.dll are configured once in Settings → Oracle."
            )
            self.oracle_hint.setVisible(True)
            self.database_label.setText("SID/服务名" if zh else "SID")
            self.database.setPlaceholderText("ORCL / 服务名" if zh else "ORCL / Service name")
        elif dialect == "dameng":
            self.database_label.setText("模式/库名" if zh else "Schema")
            self.database.setPlaceholderText("Schema 名称（可选）" if zh else "Schema (optional)")
        else:
            self.database_label.setText("库名" if zh else "Database")
            self.database.setPlaceholderText("mysql 库名（可选，留空可浏览所有库）" if zh else "Database (optional)")
        self.mode.blockSignals(False)

        defaults = {"1521", "2883", "3306", "5236", "6379", "27017"}
        if not self.port.text().strip() or self.port.text().strip() in defaults:
            self.port.setText(str(DEFAULT_PORTS.get(dialect, 3306)))
        self._sync_field_wrappers()

    def _draft_item(self) -> tuple[dict, str | None]:
        item = dict(self._item)
        item["name"] = self.name.text().strip()
        item["dialect"] = self._locked_dialect or self.dialect.currentData() or "oracle"
        item["host"] = self.host.text().strip()
        try:
            item["port"] = int(self.port.text().strip() or DEFAULT_PORTS.get(item["dialect"], 1521))
        except ValueError:
            item["port"] = DEFAULT_PORTS.get(item["dialect"], 1521)
        item["database"] = self.database.text().strip()
        item["username"] = self.username.text().strip()
        if item["dialect"] == "oceanbase":
            item["mode"] = normalize_oceanbase_mode(self.mode.currentData())
            if item["mode"] == "oracle":
                item["oceanbase_oracle_provider"] = "odbc"
            else:
                item.pop("oceanbase_oracle_provider", None)
        else:
            item.pop("oceanbase_oracle_provider", None)
            item["mode"] = self.mode.currentData() or "standalone"
        if item["dialect"] == "redis":
            item["auth_mode"] = self.auth_mode.currentData() or REDIS_AUTH_NONE
            if item["auth_mode"] != REDIS_AUTH_ACL:
                item["username"] = ""
            if item["mode"] == "cluster":
                seeds = self._collect_seed_nodes()
                item["seed_nodes"] = seeds
                item["host"] = seeds[0]["host"]
                item["port"] = seeds[0]["port"]
            else:
                item["seed_nodes"] = [{"host": item["host"] or "127.0.0.1", "port": int(item["port"] or 6379)}]
        if item["dialect"] == "mongodb":
            item["auth_source"] = self.mongo_auth_source.text().strip()
            mech = self.mongo_auth_mech.currentData() or "auto"
            item["auth_mechanism"] = "" if mech == "auto" else mech
            if item["mode"] == "cluster" and not is_mongo_uri(item["host"]):
                seeds = self._collect_seed_nodes()
                item["seed_nodes"] = seeds
                item["host"] = seeds[0]["host"]
                item["port"] = seeds[0]["port"]
                replica_set = self.mongo_replica_set.text().strip()
                item["replica_set_name"] = replica_set
                item["replicaSet"] = replica_set
            else:
                item["seed_nodes"] = [{"host": item["host"] or "127.0.0.1", "port": int(item["port"] or 27017)}]
                item.pop("replica_set_name", None)
                item.pop("replicaSet", None)
        return item, None if self.password_action() == "keep" else self.password.text()

    def password_action(self) -> str:
        return self.password_row.action()

    def payload(self) -> tuple[dict, str | None]:
        """返回连接配置和可选的密码覆盖值。"""
        return self._draft_item()

    def _on_test_connection(self) -> None:
        zh = self.language == "zh"
        try:
            item, password = self._draft_item()
            result = probe_connection(item, plain_password=password)
        except DbError as exc:
            show_warning(self, "测试连接" if zh else "Test", str(exc))
            return
        except Exception as exc:
            show_warning(self, "测试连接" if zh else "Test", str(exc))
            return
        show_success(self, "测试连接" if zh else "Test", result.get("summary") or "连接成功")

    def accept(self) -> None:
        try:
            self._draft_item()
        except DbError as exc:
            show_warning(self, "保存连接" if self.language == "zh" else "Save", str(exc))
            return
        super().accept()

    def showEvent(self, event):
        super().showEvent(event)
        from ui.motion import play_dialog_enter
        play_dialog_enter(self)
