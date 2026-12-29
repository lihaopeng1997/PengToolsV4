# -*- coding: utf-8 -*-
"""Stage 2：按证据分级的前置依赖预警引擎（严格只读、独立于页面分页、跨版本净增量、参数类型与可续扫大仓索引）。

分级原则（对照设计定稿第 3.2 节与验收场景 1）：
1. `definite_missing`（明确缺失 -> 强制拦截）：
   - 基于本次所有已选版本最终批准的净增量（覆盖跨版本排除差异块、前序新增后序删除）与目标工作副本核对；
   - Java 核对所属类、包路径、调用对象、参数个数与可推断参数类型及可见范围；局部变量严格核对所属方法与作用域；
     MyBatis 核对 `namespace + id`；
2. `suspected`（疑似依赖 -> 人工确认）：
   - Lombok 注解生成方法（按目标类精确推导）、Spring 注入/@Value 外部配置、第三方外部包引用；
   - 同名同参数数量但参数类型无法可靠推断、接收者类型/包路径无法确定、或目标扫描存在覆盖缺口时，
     一律降级为疑似依赖交人工核实；
3. `coverage_gap`（检查不完整 -> 独立记录，暂停放行，大仓支持分批续扫）：
   - 目标文件跳过/超限/超时、源端文件读取/解码/解析失败、或未选前置历史达到单批预算，均显式记为覆盖缺口；
   - 借助 `Stage2ScanCache` 支持“继续核查剩余范围”复用已完成进度，直至大型仓库扫描完整得出可靠结论。
"""

from __future__ import annotations

import ast
import hashlib
import os
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from tools.code_merge.diff_hunks import (
    STAGE2_LARGE_FILE_MAX_BYTES,
    is_config_file_path,
    parse_unified_diff_bytes,
)
from tools.code_merge.models import (
    DependencyFinding,
    RawDiffHunk,
    RevisionSplitAssessment,
    Stage2ScanCache,
    SvnLogEntry,
)
from tools.code_merge.svn_readonly import (
    CodeMergeSvnError,
    SvnCancelToken,
    cat_file_bytes,
    get_log,
    get_revision_diff_bytes,
)
from tools.text_file_codec import decode_text_bytes

_SKIP_DIRS = frozenset({
    '.svn', '.git', '.idea', '.vscode', 'node_modules', 'target', 'build',
    'dist', 'out', '__pycache__', '.gradle', '.mvn', 'venv', '.venv',
})

_JAVA_KEYWORDS = frozenset({
    'if', 'else', 'for', 'while', 'do', 'switch', 'case', 'default', 'try', 'catch', 'finally',
    'return', 'throw', 'new', 'super', 'this', 'synchronized', 'assert', 'instanceof', 'class',
    'interface', 'enum', 'record', 'extends', 'implements', 'package', 'import', 'public',
    'private', 'protected', 'static', 'final', 'abstract', 'void', 'boolean', 'byte', 'short',
    'int', 'long', 'float', 'double', 'char', 'true', 'false', 'null', 'var', 'yield',
})

_JAVA_PRIMITIVES_AND_JDK = frozenset({
    'String', 'StringBuilder', 'StringBuffer', 'Object', 'Integer', 'Long', 'Double', 'Float',
    'Boolean', 'Short', 'Byte', 'Character', 'BigDecimal', 'BigInteger', 'Date', 'LocalDate',
    'LocalDateTime', 'Instant', 'List', 'ArrayList', 'LinkedList', 'Map', 'HashMap', 'LinkedHashMap',
    'ConcurrentHashMap', 'Set', 'HashSet', 'Optional', 'Stream', 'Collection', 'Collections',
    'Arrays', 'Objects', 'Math', 'System', 'RuntimeException', 'IllegalArgumentException',
    'IllegalStateException', 'Exception', 'Throwable', 'UUID',
})

_JAVA_BOXING_PAIRS = {
    'int': 'Integer', 'Integer': 'int',
    'long': 'Long', 'Long': 'long',
    'boolean': 'Boolean', 'Boolean': 'boolean',
    'double': 'Double', 'Double': 'double',
    'float': 'Float', 'Float': 'float',
    'short': 'Short', 'Short': 'short',
    'byte': 'Byte', 'Byte': 'byte',
    'char': 'Character', 'Character': 'char',
}
_JAVA_NUMERIC_WIDENING = {
    ('byte', 'short'), ('byte', 'int'), ('byte', 'long'), ('byte', 'float'), ('byte', 'double'),
    ('short', 'int'), ('short', 'long'), ('short', 'float'), ('short', 'double'),
    ('int', 'long'), ('int', 'float'), ('int', 'double'),
    ('long', 'float'), ('long', 'double'),
    ('float', 'double'),
}

_COMMON_STDLIB_METHODS = frozenset({
    'equals', 'hashCode', 'toString', 'getClass', 'notify', 'notifyAll', 'wait', 'clone',
    'size', 'length', 'isEmpty', 'isBlank', 'trim', 'strip', 'split', 'replace', 'replaceAll',
    'contains', 'startsWith', 'endsWith', 'substring', 'indexOf', 'lastIndexOf', 'charAt',
    'toLowerCase', 'toUpperCase', 'format', 'valueOf', 'parseInt', 'parseLong', 'parseDouble',
    'get', 'set', 'put', 'add', 'addAll', 'remove', 'clear', 'containsKey', 'containsValue',
    'keySet', 'values', 'entrySet', 'stream', 'filter', 'map', 'flatMap', 'collect', 'forEach',
    'findFirst', 'orElse', 'orElseThrow', 'isPresent', 'of', 'empty', 'asList', 'toList',
    'append', 'println', 'print', 'printf', 'compareTo', 'compare', 'abs', 'max', 'min',
    'info', 'debug', 'warn', 'error', 'trace', 'getMessage', 'printStackTrace',
    'len', 'str', 'int', 'float', 'bool', 'dict', 'list', 'tuple', 'set', 'range', 'enumerate',
    'zip', 'isinstance', 'hasattr', 'getattr', 'setattr', 'sorted', 'any', 'all', 'sum', 'open',
    'join', 'items', 'keys', 'update', 'pop', 'extend', 'startswith', 'endswith', 'lower', 'upper',
})

_EXTERNAL_PACKAGE_PREFIXES = (
    'org.apache.',
    'com.alibaba.',
    'cn.hutool.',
    'com.google.',
    'org.springframework.',
    'org.slf4j.',
    'com.fasterxml.',
    'io.netty.',
    'org.mybatis.',
    'com.baomidou.',
    'lombok.',
    'jakarta.',
    'javax.',
    'java.',
)

_LOMBOK_CLASS_ANNOTATIONS = frozenset({
    'Data', 'Getter', 'Setter', 'Value', 'Builder', 'Slf4j', 'Log4j2',
    'RequiredArgsConstructor', 'AllArgsConstructor', 'NoArgsConstructor',
})

_JAVA_PACKAGE_RE = re.compile(r'^\s*package\s+([A-Za-z0-9_$.]+)\s*;')
_JAVA_IMPORT_RE = re.compile(r'^\s*import\s+(?:static\s+)?([A-Za-z0-9_$.*]+)\s*;')
_JAVA_CLASS_DECL_RE = re.compile(
    r'\b(?:class|interface|enum|record)\s+([A-Z][A-Za-z0-9_$]*)\b'
    r'(?:<[^>{]+>)?'
    r'(?:\s+extends\s+([A-Za-z0-9_$.<>,\s]+?))?'
    r'(?:\s+implements\s+([A-Za-z0-9_$.<>,\s]+?))?'
    r'\s*(?:\{|$)'
)
_JAVA_METHOD_SIG_RE = re.compile(
    r'^\s*(?:(?:public|protected|private|static|final|synchronized|abstract|default|native)\s+)*'
    r'(?:<[^>{;]+>\s+)?'
    r'([A-Za-z_$][\w$.<>\[\],\s?]*?)\s+'
    r'([a-z_$][A-Za-z0-9_$]*)\s*\(([^;{}]*)\)\s*(?:throws\s+[^{;]+)?(\{|;)'
)
_JAVA_FIELD_DECL_RE = re.compile(
    r'^\s*(?:(?:private|protected|public|static|final|volatile|transient)\s+)*'
    r'([A-Za-z_$][A-Za-z0-9_$.<>\[\],\s?]*?)\s+([a-zA-Z_$][A-Za-z0-9_$]*)\s*(?:=[^;]+)?;'
)
_JAVA_LOCAL_VAR_RE = re.compile(
    r'^\s*(?:final\s+)?(var|(?:[a-z_][a-z0-9_]*\.)+[A-Z][A-Za-z0-9_$.<>\[\],\s?]*|[A-Z][A-Za-z0-9_$.<>\[\],\s?]*|(?:int|long|double|float|boolean|char|byte|short)(?:\s*\[\s*\])*)\s+'
    r'([a-z_$][A-Za-z0-9_$]*(?:\s*\[\s*\])*)\s*(?:=|;)'
)
_JAVA_FOR_EACH_RE = re.compile(
    r'\bfor\s*\(\s*(?:final\s+)?(var|(?:[a-z_][a-z0-9_]*\.)+[A-Z][A-Za-z0-9_$.<>\[\],\s?]*|[A-Z][A-Za-z0-9_$.<>\[\],\s?]*|(?:int|long|double|float|boolean|char|byte|short)(?:\s*\[\s*\])*)\s+'
    r'([a-z_$][A-Za-z0-9_$]*(?:\s*\[\s*\])*)\s*:'
)
_JAVA_CALL_RE = re.compile(r'(?:([A-Za-z_$][A-Za-z0-9_$]*)\s*\.\s*)?([a-z_$][A-Za-z0-9_$]*)\s*\(')
_JAVA_NEW_RE = re.compile(r'\bnew\s+([A-Z][A-Za-z0-9_$]*)\s*(?:<[^>]*>)?\s*\(')
_SPRING_VALUE_RE = re.compile(r'@Value\s*\(\s*"\$\{([A-Za-z0-9_.-]+)(?::[^}]*)?\}"\s*\)')
_GET_PROP_RE = re.compile(r'\bgetProperty\s*\(\s*"([A-Za-z0-9_.-]+)"')
_PROP_LINE_RE = re.compile(r'^\s*([A-Za-z0-9_.-]+)\s*[:=]')
_XML_REFID_RE = re.compile(r'refid\s*=\s*"([^"]+)"')
_XML_RESULTMAP_RE = re.compile(r'resultMap\s*=\s*"([^"]+)"')
_ANNOTATION_RE = re.compile(r'@([A-Z][A-Za-z0-9_]*)')
_PY_CALL_RE = re.compile(r'(?:([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\(')


# ---------------------------------------------------------------------------
# 结构化符号与作用域模型
# ---------------------------------------------------------------------------


@dataclass
class _JavaFieldInfo:
    name: str
    type_name: str
    visibility: str = 'package'
    is_static: bool = False


@dataclass
class _JavaMethodInfo:
    owner_class: str
    package_name: str
    name: str
    param_count: int
    param_types: tuple[str, ...]
    param_names: dict[str, str]
    visibility: str = 'package'
    is_static: bool = False
    is_varargs: bool = False
    start_line: int = 0
    end_line: int = 0
    local_vars: dict[str, str] = field(default_factory=dict)
    relative_path: str = ''

    @property
    def scope_key(self) -> str:
        return f'{self.name}({",".join(self.param_types) if self.param_types else self.param_count})'

    def matches_arity(self, arg_count: int) -> bool:
        if self.is_varargs:
            return arg_count >= max(0, self.param_count - 1)
        return arg_count == self.param_count

    def is_visible_from(
        self,
        caller_class: str,
        caller_package: str,
        caller_ancestors: set[tuple[str, str]] | None = None,
        *,
        target_index: '_TargetIndex | None' = None,
        receiver_class: str = '',
        receiver_package: str = '',
        receiver_expr: str = '',
    ) -> bool:
        if target_index is not None:
            status, _ = target_index.check_method_visibility(
                visibility=self.visibility,
                is_static=self.is_static,
                declaring_class=self.owner_class,
                declaring_package=self.package_name,
                caller_class=caller_class,
                caller_package=caller_package,
                receiver_class=receiver_class,
                receiver_package=receiver_package,
                receiver_expr=receiver_expr,
            )
            return status == 'allowed'
        if self.visibility == 'public':
            return True
        if self.visibility == 'private':
            return bool(caller_class) and caller_class == self.owner_class and caller_package == self.package_name
        if self.visibility == 'protected':
            if caller_package == self.package_name:
                return True
            if caller_ancestors and (self.owner_class, self.package_name) in caller_ancestors:
                return self.is_static or receiver_expr in ('', 'this', 'super')
            return False
        return caller_package == self.package_name


@dataclass
class _JavaClassInfo:
    name: str
    package_name: str
    relative_path: str
    superclass: str = ''
    interfaces: tuple[str, ...] = ()
    annotations: frozenset[str] = frozenset()
    fields: dict[str, _JavaFieldInfo] = field(default_factory=dict)
    methods: list[_JavaMethodInfo] = field(default_factory=list)
    lombok_methods: dict[tuple[str, int], str] = field(default_factory=dict)
    start_line: int = 0
    end_line: int = 0
    wildcard_imports: tuple[str, ...] = ()


@dataclass
class _JavaFileModel:
    relative_path: str
    package_name: str = ''
    imports: dict[str, str] = field(default_factory=dict)
    wildcard_imports: tuple[str, ...] = ()
    classes: list[_JavaClassInfo] = field(default_factory=list)
    parse_error: str = ''

    def find_scope_at_line(self, line_no: int) -> tuple[_JavaClassInfo | None, _JavaMethodInfo | None]:
        best_cls: _JavaClassInfo | None = None
        for cls in self.classes:
            if cls.start_line <= line_no <= (cls.end_line or 10**9):
                if best_cls is None or cls.start_line >= best_cls.start_line:
                    best_cls = cls
        if best_cls is None:
            return None, None
        best_m: _JavaMethodInfo | None = None
        for m in best_cls.methods:
            if m.start_line <= line_no <= (m.end_line or 10**9):
                if best_m is None or m.start_line >= best_m.start_line:
                    best_m = m
        return best_cls, best_m


@dataclass
class _PyFunctionInfo:
    owner_class: str
    name: str
    min_args: int
    max_args: int | None
    start_line: int
    end_line: int
    params: set[str] = field(default_factory=set)
    local_vars: set[str] = field(default_factory=set)
    relative_path: str = ''

    def matches_arity(self, arg_count: int) -> bool:
        if arg_count < self.min_args:
            return False
        if self.max_args is not None and arg_count > self.max_args:
            return False
        return True


@dataclass
class _PyFileModel:
    relative_path: str
    classes: dict[str, tuple[int, int]] = field(default_factory=dict)
    functions: list[_PyFunctionInfo] = field(default_factory=list)
    module_globals: set[str] = field(default_factory=set)

    def find_scope_at_line(self, line_no: int) -> tuple[str, _PyFunctionInfo | None]:
        best_fn: _PyFunctionInfo | None = None
        for fn in self.functions:
            if fn.start_line <= line_no <= fn.end_line:
                if best_fn is None or fn.start_line >= best_fn.start_line:
                    best_fn = fn
        if best_fn is not None:
            return best_fn.owner_class, best_fn
        best_cls = ''
        best_start = -1
        for cname, (s, e) in self.classes.items():
            if s <= line_no <= e and s >= best_start:
                best_cls = cname
                best_start = s
        return best_cls, None


@dataclass
class _SymbolDef:
    name: str
    kind: str  # 'method' | 'class' | 'field' | 'local' | 'config' | 'mapper'
    relative_path: str
    revision: int = 0
    hunk_id: str = ''
    owner_class: str = ''
    package_name: str = ''
    enclosing_method: str = ''
    param_count: int | None = None
    param_types: tuple[str, ...] = ()
    is_varargs: bool = False
    visibility: str = 'public'
    is_static: bool = False
    namespace: str = ''

    def identity_key(self) -> tuple:
        if self.kind == 'method':
            return (self.kind, self.package_name, self.owner_class, self.name, self.param_count, self.param_types)
        if self.kind == 'mapper':
            return (self.kind, self.namespace, self.name)
        if self.kind == 'local':
            return (self.kind, self.relative_path, self.owner_class, self.enclosing_method, self.name)
        if self.kind == 'class':
            return (self.kind, self.package_name, self.name)
        return (self.kind, self.name)


@dataclass(frozen=True)
class _SymbolRef:
    name: str
    kind: str  # 'method' | 'class' | 'local' | 'config' | 'mapper' | 'external_import'
    revision: int
    relative_path: str
    hunk_id: str
    receiver: str = ''
    receiver_type: str = ''
    receiver_package: str = ''
    arg_count: int | None = None
    arg_types: tuple[str, ...] = ()
    enclosing_class: str = ''
    package_name: str = ''
    enclosing_method: str = ''
    namespace: str = ''
    full_import: str = ''
    binding_reliable: bool = True
    unreliable_reason: str = ''


@dataclass
class _TargetIndex:
    java_classes: dict[str, list[_JavaClassInfo]] = field(default_factory=dict)
    java_files: dict[str, _JavaFileModel] = field(default_factory=dict)
    py_files: dict[str, _PyFileModel] = field(default_factory=dict)
    py_functions: dict[str, list[_PyFunctionInfo]] = field(default_factory=dict)
    py_classes: set[str] = field(default_factory=set)
    defined_configs: set[str] = field(default_factory=set)
    defined_mappers: set[tuple[str, str]] = field(default_factory=set)
    mapper_ids_by_file: dict[str, tuple[str, set[str]]] = field(default_factory=dict)
    files_scanned: int = 0
    files_skipped: int = 0
    skipped_paths: set[str] = field(default_factory=set)
    permanent_gaps: list[DependencyFinding] = field(default_factory=list)
    batch_gaps: list[DependencyFinding] = field(default_factory=list)

    @property
    def gaps(self) -> list[DependencyFinding]:
        return [*self.permanent_gaps, *self.batch_gaps]

    @property
    def has_scan_gaps(self) -> bool:
        return bool(self.permanent_gaps or self.batch_gaps or self.files_skipped > 0)

    def has_java_class(self, class_name: str, package_name: str = '') -> bool:
        candidates = self.java_classes.get(class_name, ())
        if not candidates:
            return False
        if package_name:
            return any(c.package_name == package_name for c in candidates)
        return True

    def _collect_ancestors(self, class_name: str, package_name: str = '') -> list[_JavaClassInfo]:
        ancestors, _direct_refs, _amb_names, _is_amb = self._collect_ancestors_detailed(class_name, package_name)
        return ancestors

    def types_compatible(
        self,
        actual_type: str,
        expected_type: str,
        *,
        actual_context_pkg: str = '',
        expected_context_pkg: str = '',
    ) -> str:
        """核对实参类型与形参类型兼容性（保留数组维度、区分跨包同名类、支持跨包父子类与接口继承）：

        返回 `'match'` | `'mismatch'` | `'unknown'`。
        """
        act = str(actual_type or '').strip()
        exp = str(expected_type or '').strip()
        if not act or not exp:
            return 'unknown'

        act_pkg, act_simple, act_dims = _split_java_type_parts(act)
        exp_pkg, exp_simple, exp_dims = _split_java_type_parts(exp)
        if not act_simple or not exp_simple:
            return 'unknown'

        # P1-04：数组维度不同一律不兼容（仅 Object 可承接数组；String 与 String[] / String[][] 绝不等价）
        if act_dims != exp_dims:
            if exp_dims == 0 and exp_simple in ('Object', 'T', 'E', 'K', 'V', 'R'):
                return 'match'
            return 'mismatch'

        # 尝试结合同包上下文补全未显式带包名的类型（仅在目标索引确认该包下存在该类时生效）
        if not act_pkg and actual_context_pkg and act_simple not in _JAVA_PRIMITIVES_AND_JDK and self.has_java_class(act_simple, actual_context_pkg):
            act_pkg = actual_context_pkg
        if not exp_pkg and expected_context_pkg and exp_simple not in _JAVA_PRIMITIVES_AND_JDK and self.has_java_class(exp_simple, expected_context_pkg):
            exp_pkg = expected_context_pkg

        if exp_simple in ('Object', 'T', 'E', 'K', 'V', 'R'):
            return 'match'

        # 同名类先核对包路径：明确不同包（com.a.ProposalVO vs com.b.ProposalVO）立即判不兼容；
        # 绝不在不同类名时提前因包不同短路，以免阻断跨包父子类/接口继承关系（P1-03）！
        if act_simple == exp_simple:
            if act_pkg and exp_pkg and act_pkg != exp_pkg:
                return 'mismatch'
            if act_pkg and exp_pkg:
                return 'match'
            distinct_pkgs = {c.package_name for c in self.java_classes.get(act_simple, ()) if c.package_name}
            if len(distinct_pkgs) > 1 and (not act_pkg or not exp_pkg):
                return 'unknown'
            return 'match'

        if act_dims == 0 and exp_dims == 0:
            if _JAVA_BOXING_PAIRS.get(act_simple) == exp_simple:
                return 'match'
            if (act_simple, exp_simple) in _JAVA_NUMERIC_WIDENING:
                return 'match'
            # P1-03 / R7：按声明类所在包与显式/通配符 import 精确解析继承链，避免同名父类误兼容
            ancestors, direct_refs, _amb_names, has_amb = self._collect_ancestors_detailed(act_simple, act_pkg)
            distinct_exp_pkgs = {c.package_name for c in self.java_classes.get(exp_simple, ()) if c.package_name}
            for anc in ancestors:
                if anc.name == exp_simple:
                    if exp_pkg and anc.package_name:
                        if anc.package_name == exp_pkg:
                            return 'match'
                        continue
                    if exp_pkg and not anc.package_name:
                        return 'unknown'
                    if len(distinct_exp_pkgs) > 1 and not exp_pkg:
                        return 'unknown'
                    return 'match'
            for d_simple, d_pkg in direct_refs:
                if d_simple == exp_simple:
                    if exp_pkg and d_pkg:
                        if d_pkg == exp_pkg:
                            return 'match'
                        continue
                    if exp_pkg and not d_pkg:
                        # 无法确认直接声明的父类包路径与目标包一致 -> 绝不按简单类名直接放行
                        return 'unknown'
                    if len(distinct_exp_pkgs) > 1 and not exp_pkg:
                        return 'unknown'
                    return 'match'
            if has_amb:
                return 'unknown'
            # 若实参自定义类型在目标索引中尚无定义（如新引入的子类或外部类型），无法证明不继承 -> 降级 unknown 交人工核实
            if (
                not ancestors
                and act_simple not in _JAVA_PRIMITIVES_AND_JDK
                and exp_simple not in _JAVA_PRIMITIVES_AND_JDK
                and act_simple not in _JAVA_KEYWORDS
                and exp_simple not in _JAVA_KEYWORDS
            ):
                return 'unknown'
        return 'mismatch'

    def check_java_method(
        self,
        *,
        owner_class: str,
        owner_package: str,
        method_name: str,
        arg_count: int | None,
        arg_types: tuple[str, ...],
        caller_class: str,
        caller_package: str,
        receiver_expr: str = '',
    ) -> str:
        """核对目标工作副本中指定类（含包路径与继承链）是否存在可见、参数个数及参数类型均兼容的方法。

        返回：`'found'` | `'missing'` | `'owner_unknown'` | `'ambiguous'`
        """
        if not owner_class:
            return 'ambiguous'
        candidates = self.java_classes.get(owner_class, ())
        if not candidates:
            return 'owner_unknown'
        # 不同包同名类：若未解析出包路径且存在多个不同包定义，标为 ambiguous 交人工核实
        distinct_pkgs = {c.package_name for c in candidates}
        if not owner_package and len(distinct_pkgs) > 1:
            return 'ambiguous'
        if owner_package and all(c.package_name != owner_package for c in candidates):
            return 'owner_unknown'

        chain, _direct_refs, _amb_names, chain_ambiguous = self._collect_ancestors_detailed(owner_class, owner_package)
        saw_same_name = False
        saw_unknown_param_type = False
        saw_ambiguous_visibility = False

        for cls_info in chain:
            for m in cls_info.methods:
                if m.name != method_name:
                    continue
                saw_same_name = True
                vis_status, _vis_reason = self.check_method_visibility(
                    visibility=m.visibility,
                    is_static=m.is_static,
                    declaring_class=cls_info.name,
                    declaring_package=cls_info.package_name,
                    caller_class=caller_class,
                    caller_package=caller_package,
                    receiver_class=owner_class,
                    receiver_package=owner_package,
                    receiver_expr=receiver_expr,
                )
                if vis_status == 'denied':
                    continue
                if arg_count is None:
                    return 'ambiguous'
                if not m.matches_arity(arg_count):
                    continue
                # 逐实参核对参数类型（区分同参数数量重载！）
                if arg_count == 0:
                    if vis_status == 'ambiguous':
                        saw_ambiguous_visibility = True
                        continue
                    return 'found'
                all_match = True
                any_mismatch = False
                for idx in range(min(len(arg_types), len(m.param_types))):
                    exp_t = m.param_types[idx]
                    act_t = arg_types[idx]
                    comp = self.types_compatible(
                        act_t,
                        exp_t,
                        actual_context_pkg=caller_package,
                        expected_context_pkg=cls_info.package_name,
                    )
                    if comp == 'mismatch':
                        any_mismatch = True
                        all_match = False
                        break
                    if comp == 'unknown':
                        all_match = False
                if any_mismatch:
                    continue
                if all_match and len(arg_types) >= min(arg_count, len(m.param_types)):
                    if vis_status == 'ambiguous':
                        saw_ambiguous_visibility = True
                        continue
                    return 'found'
                saw_unknown_param_type = True

        if arg_count is None and saw_same_name:
            return 'ambiguous'
        if saw_unknown_param_type or saw_ambiguous_visibility or chain_ambiguous:
            return 'ambiguous'
        return 'missing'

    def find_lombok_method(self, owner_class: str, owner_package: str, method_name: str, arg_count: int | None) -> str:
        if not owner_class:
            return ''
        for cls_info in self._collect_ancestors(owner_class, owner_package):
            if arg_count is None:
                for (mname, _arity), desc in cls_info.lombok_methods.items():
                    if mname == method_name:
                        return desc
            else:
                desc = cls_info.lombok_methods.get((method_name, arg_count))
                if desc:
                    return desc
        return ''

    def has_py_method(self, func_name: str, arg_count: int | None, owner_class: str = '') -> bool:
        funcs = self.py_functions.get(func_name, ())
        for fn in funcs:
            if owner_class and fn.owner_class and fn.owner_class != owner_class:
                continue
            if arg_count is None or fn.matches_arity(arg_count):
                return True
        return False

    def has_mapper(self, namespace: str, stmt_id: str) -> bool:
        return (namespace, stmt_id) in self.defined_mappers

    def has_config(self, key: str) -> bool:
        return key in self.defined_configs

    def _resolve_declared_type_package(
        self,
        owner: _JavaClassInfo,
        raw_ref: str,
    ) -> tuple[str, str, bool]:
        """按 Java 语义解析类声明中父类/接口引用的包路径：

        优先级：显式全限定名/显式 import -> 声明类所在包 -> 唯一匹配的通配符 import。
        返回 `(resolved_pkg, simple_name, is_ambiguous)`。
        """
        r_pkg, r_simple, _ = _split_java_type_parts(raw_ref)
        if not r_simple:
            return '', '', False
        if r_pkg:
            return r_pkg, r_simple, False
        if r_simple in _JAVA_PRIMITIVES_AND_JDK:
            return '', r_simple, False
        if owner.package_name and self.has_java_class(r_simple, owner.package_name):
            return owner.package_name, r_simple, False
        wc_matches = [
            pkg for pkg in owner.wildcard_imports
            if pkg and self.has_java_class(r_simple, pkg)
        ]
        if len(wc_matches) == 1:
            return wc_matches[0], r_simple, False
        if len(wc_matches) > 1:
            return '', r_simple, True
        if not owner.wildcard_imports:
            if owner.package_name:
                # 无显式 import 且无通配符 import 时，非 JDK 简单类名只能属于同包，绝不能匹配其他未导入包的同名类
                return owner.package_name, r_simple, False
            if self.has_java_class(r_simple, ''):
                return '', r_simple, False
            distinct_pkgs = {c.package_name for c in self.java_classes.get(r_simple, ()) if c.package_name}
            if len(distinct_pkgs) > 1:
                return '', r_simple, True
            return '', r_simple, False
        return '', r_simple, True

    def _collect_ancestors_detailed(
        self,
        class_name: str,
        package_name: str = '',
    ) -> tuple[list[_JavaClassInfo], set[tuple[str, str]], set[str], bool]:
        """收集带包路径精确约束的祖先类、直接父类/接口引用以及跨包同名歧义集合。"""
        result: list[_JavaClassInfo] = []
        direct_refs: set[tuple[str, str]] = set()
        ambiguous_names: set[str] = set()
        visited: set[tuple[str, str]] = set()
        queue: list[tuple[str, str]] = [(class_name, package_name)]
        while queue:
            cur_name, cur_pkg = queue.pop(0)
            if not cur_name:
                continue
            all_cands = list(self.java_classes.get(cur_name, ()))
            if cur_pkg:
                candidates = [c for c in all_cands if c.package_name == cur_pkg]
            else:
                distinct_pkgs = {c.package_name for c in all_cands}
                if len(distinct_pkgs) > 1:
                    ambiguous_names.add(cur_name)
                    continue
                candidates = all_cands
            for info in candidates:
                key = (info.package_name, info.name)
                if key in visited:
                    continue
                visited.add(key)
                result.append(info)
                for raw_ref in ((info.superclass,) if info.superclass else ()) + info.interfaces:
                    if not raw_ref:
                        continue
                    ref_pkg, ref_simple, ref_amb = self._resolve_declared_type_package(info, raw_ref)
                    if not ref_simple:
                        continue
                    if ref_amb:
                        ambiguous_names.add(ref_simple)
                        continue
                    direct_refs.add((ref_simple, ref_pkg))
                    queue.append((ref_simple, ref_pkg))
        return result, direct_refs, ambiguous_names, bool(ambiguous_names)

    def resolve_owner_hierarchy(
        self,
        class_name: str,
        package_name: str = '',
    ) -> tuple[set[tuple[str, str]], set[str]]:
        """返回类自身及其所有可确认父类/接口的 `(class_name, package_name)` 集合，以及存在歧义的简单类名集合。"""
        owners: set[tuple[str, str]] = set()
        if class_name:
            owners.add((class_name, package_name))
        ancestors, direct_refs, amb_names, _is_amb = self._collect_ancestors_detailed(class_name, package_name)
        for anc in ancestors:
            owners.add((anc.name, anc.package_name))
        for d_simple, d_pkg in direct_refs:
            owners.add((d_simple, d_pkg))
        return owners, amb_names

    def check_method_visibility(
        self,
        *,
        visibility: str,
        is_static: bool,
        declaring_class: str,
        declaring_package: str,
        caller_class: str,
        caller_package: str,
        receiver_class: str = '',
        receiver_package: str = '',
        receiver_expr: str = '',
    ) -> tuple[str, str]:
        """统一 Java 方法访问权限判定（遵循 JLS §6.6.2.1，供目标索引与已批准/未选定义检查共用）：

        返回 `('allowed' | 'denied' | 'ambiguous', reason)`。
        """
        vis = str(visibility or 'package').strip()
        if vis == 'public':
            return 'allowed', ''

        if vis == 'private':
            if not caller_class or not declaring_class:
                return 'ambiguous', '无法可靠确认 private 方法的调用类上下文，降级为疑似依赖交人工核实'
            if caller_class != declaring_class:
                return 'denied', ''
            if caller_package and declaring_package and caller_package != declaring_package:
                return 'denied', ''
            if (not caller_package or not declaring_package):
                distinct_pkgs = {c.package_name for c in self.java_classes.get(declaring_class, ()) if c.package_name}
                if len(distinct_pkgs) > 1:
                    return 'ambiguous', f'类 `{declaring_class}` 存在跨包同名定义，无法确认 private 可见性，降级为疑似依赖'
            return 'allowed', ''

        if vis == 'package':
            if not declaring_package and not caller_package:
                return 'allowed', ''
            if declaring_package and caller_package:
                return ('allowed', '') if declaring_package == caller_package else ('denied', '')
            return 'ambiguous', f'包级方法 `{declaring_class}` 所属包信息不完整，无法确认可见性，降级为疑似依赖'

        if vis == 'protected':
            # 同包内 protected 允许任意访问
            if declaring_package and caller_package and declaring_package == caller_package:
                return 'allowed', ''
            if not declaring_package and not caller_package:
                return 'allowed', ''
            if not declaring_package or not caller_package:
                return 'ambiguous', f'跨包 protected 方法 `{declaring_class}` 所属包信息不完整，降级为疑似依赖交人工核实'
            if not caller_class:
                return 'ambiguous', f'无法定位调用类以确认跨包 protected 方法 `{declaring_class}` 可见性，降级为疑似依赖'

            # 1) 调用者类必须明确继承带完整包路径的声明类 (declaring_class, declaring_package)
            caller_owners, caller_amb = self.resolve_owner_hierarchy(caller_class, caller_package)
            if (declaring_class, declaring_package) not in caller_owners:
                if declaring_class in caller_amb:
                    return (
                        'ambiguous',
                        f'调用类 `{caller_class}` 对跨包 protected 父类 `{declaring_package}.{declaring_class}` 的继承关系存在歧义，降级为疑似依赖',
                    )
                return 'denied', ''

            # 2) JLS §6.6.2.1：跨包访问 protected 实例方法时，调用对象类型必须为调用者类或其子类
            if is_static or receiver_expr in ('', 'this', 'super'):
                return 'allowed', ''
            if not receiver_class:
                return 'ambiguous', f'无法确认跨包 protected 实例方法 `{declaring_class}` 的调用对象类型，降级为疑似依赖'

            recv_pkg = receiver_package
            if not recv_pkg:
                recv_cands = self.java_classes.get(receiver_class, ())
                recv_pkgs = {c.package_name for c in recv_cands}
                if len(recv_pkgs) == 1:
                    recv_pkg = next(iter(recv_pkgs))
                elif len(recv_pkgs) > 1:
                    return (
                        'ambiguous',
                        f'调用对象类 `{receiver_class}` 存在跨包同名定义，无法确认跨包 protected 实例访问权限，降级为疑似依赖',
                    )

            recv_owners, recv_amb = self.resolve_owner_hierarchy(receiver_class, recv_pkg)
            if (caller_class, caller_package) in recv_owners:
                return 'allowed', ''
            if caller_class in recv_amb:
                return (
                    'ambiguous',
                    f'调用对象 `{receiver_class}` 与调用子类 `{caller_class}` 的继承关系存在歧义，无法确认跨包 protected 访问权限，降级为疑似依赖',
                )
            # 若调用对象类在目标索引中存在定义但未继承调用者类，则明确违反 JLS §6.6.2.1；未索引类型降级为 ambiguous
            if self.has_java_class(receiver_class, recv_pkg) if recv_pkg else bool(self.java_classes.get(receiver_class)):
                return 'denied', ''
            return (
                'ambiguous',
                f'无法在索引中确认调用对象 `{receiver_class}` 是否为 `{caller_class}` 或其子类，跨包 protected 访问降级为疑似依赖',
            )

        return 'ambiguous', f'未识别的访问修饰符 `{vis}`，降级为疑似依赖交人工核实'


# ---------------------------------------------------------------------------
# Java / Python / MyBatis 轻量确定性结构解析器
# ---------------------------------------------------------------------------


def _camel_cap(field_name: str) -> str:
    if not field_name:
        return ''
    return field_name[0].upper() + field_name[1:]


def _split_java_type_parts(type_str: str) -> tuple[str, str, int]:
    """拆分 Java 规范类型串为 `(package_name, simple_name, array_dims)`，如 `com.a.ProposalVO[]` -> `('com.a', 'ProposalVO', 1)`。"""
    t = str(type_str or '').strip()
    if not t:
        return '', '', 0
    dims = 0
    while t.endswith('[]'):
        dims += 1
        t = t[:-2].strip()
    if '.' in t:
        pkg, simple = t.rsplit('.', 1)
        return pkg.strip(), simple.strip(), dims
    return '', t, dims


def _clean_java_type(raw_type: str, *, preserve_package: bool = False) -> str:
    """规范化 Java 类型名：剥离泛型与注解，但严格保留数组维度（`[]`）与可选包前缀。"""
    t = str(raw_type or '').strip()
    if not t:
        return ''
    out_chars: list[str] = []
    depth = 0
    for ch in t:
        if ch == '<':
            depth += 1
        elif ch == '>':
            depth = max(0, depth - 1)
        elif depth == 0:
            out_chars.append(ch)
    no_gen = ''.join(out_chars)
    arr_dims = len(re.findall(r'\[\s*\]', no_gen))
    cleaned = re.sub(r'\[\s*\]', ' ', no_gen).replace('...', ' ').strip()
    tokens = [tok for tok in cleaned.split() if not tok.startswith('@') and tok != 'final']
    if not tokens:
        return ''
    last = tokens[-1].strip()
    if not preserve_package and '.' in last:
        last = last.rsplit('.', 1)[-1]
    return f'{last}{"[]" * arr_dims}'


def _qualify_java_type_in_file(raw_type: str, jmodel: _JavaFileModel | None, *, extra_arr_dims: int = 0) -> str:
    """结合当前 Java 文件的显式 FQCN / import / 同文件声明补全类型包名，并保留完整数组维度。"""
    cleaned = _clean_java_type(raw_type, preserve_package=True)
    if not cleaned:
        return ''
    pkg, simple, dims = _split_java_type_parts(cleaned)
    dims += max(0, int(extra_arr_dims))
    arr_suffix = '[]' * dims
    if not simple:
        return ''
    if pkg:
        return f'{pkg}.{simple}{arr_suffix}'
    if simple in _JAVA_PRIMITIVES_AND_JDK or simple in _JAVA_KEYWORDS or len(simple) == 1:
        return f'{simple}{arr_suffix}'
    if jmodel is not None:
        if simple in jmodel.imports:
            return f'{jmodel.imports[simple]}{arr_suffix}'
        if jmodel.package_name and any(c.name == simple for c in jmodel.classes):
            return f'{jmodel.package_name}.{simple}{arr_suffix}'
    return f'{simple}{arr_suffix}'


def _strip_java_comments_and_strings(text: str) -> str:
    """按字节等长替换 Java 注释为空格、字符串字面量首字符为 `0` 其余为空格，严格保留行列偏移与实参占位。"""
    out: list[str] = []
    i = 0
    n = len(text)
    in_line_comment = False
    in_block_comment = False
    in_string = False
    in_char = False

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ''

        if in_line_comment:
            if ch == '\n':
                in_line_comment = False
                out.append('\n')
            else:
                out.append(' ')
            i += 1
            continue

        if in_block_comment:
            if ch == '*' and nxt == '/':
                out.append('  ')
                in_block_comment = False
                i += 2
            elif ch == '\n':
                out.append('\n')
                i += 1
            else:
                out.append(' ')
                i += 1
            continue

        if in_string:
            if ch == '\\' and nxt:
                out.append('  ')
                i += 2
            elif ch == '"':
                out.append(' ')
                in_string = False
                i += 1
            elif ch == '\n':
                out.append('\n')
                in_string = False
                i += 1
            else:
                out.append(' ')
                i += 1
            continue

        if in_char:
            if ch == '\\' and nxt:
                out.append('  ')
                i += 2
            elif ch == "'":
                out.append(' ')
                in_char = False
                i += 1
            elif ch == '\n':
                out.append('\n')
                in_char = False
                i += 1
            else:
                out.append(' ')
                i += 1
            continue

        if ch == '/' and nxt == '/':
            out.append('  ')
            in_line_comment = True
            i += 2
            continue
        if ch == '/' and nxt == '*':
            out.append('  ')
            in_block_comment = True
            i += 2
            continue
        if ch == '"':
            out.append('0')
            in_string = True
            i += 1
            continue
        if ch == "'":
            out.append('0')
            in_char = True
            i += 1
            continue

        out.append(ch)
        i += 1

    return ''.join(out)


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    angle = 0
    paren = 0
    bracket = 0
    in_str = ''
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            buf.append(ch)
            if ch == '\\' and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = ''
            i += 1
            continue
        if ch in ('"', "'"):
            in_str = ch
            buf.append(ch)
            i += 1
            continue
        if ch == '<':
            angle += 1
        elif ch == '>':
            angle = max(0, angle - 1)
        elif ch == '(':
            paren += 1
        elif ch == ')':
            paren = max(0, paren - 1)
        elif ch == '[':
            bracket += 1
        elif ch == ']':
            bracket = max(0, bracket - 1)
        elif ch == ',' and angle == 0 and paren == 0 and bracket == 0:
            parts.append(''.join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = ''.join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_java_params(
    params_raw: str,
    *,
    jmodel: _JavaFileModel | None = None,
) -> tuple[int, tuple[str, ...], dict[str, str], bool]:
    cleaned = str(params_raw or '').strip()
    if not cleaned:
        return 0, (), {}, False
    parts = _split_top_level_commas(cleaned)
    types: list[str] = []
    names: dict[str, str] = {}
    is_varargs = False
    for part in parts:
        p_clean = re.sub(r'@[A-Za-z0-9_$.]+(?:\s*\([^)]*\))?', ' ', part).strip()
        if '...' in p_clean:
            is_varargs = True
        tokens = [t for t in p_clean.split() if t != 'final']
        if len(tokens) >= 2:
            raw_pname = tokens[-1]
            c_arr_dims = len(re.findall(r'\[\s*\]', raw_pname))
            pname = re.sub(r'\[\s*\]', '', raw_pname).strip()
            ptype = _qualify_java_type_in_file(' '.join(tokens[:-1]), jmodel, extra_arr_dims=c_arr_dims)
            types.append(ptype)
            if pname:
                names[pname] = ptype
        elif tokens:
            types.append(_qualify_java_type_in_file(tokens[0], jmodel))
    return len(parts), tuple(types), names, is_varargs


def _extract_visibility(line: str, *, default_vis: str = 'package') -> str:
    tokens = set(re.findall(r'\b(public|protected|private)\b', line))
    if 'public' in tokens:
        return 'public'
    if 'protected' in tokens:
        return 'protected'
    if 'private' in tokens:
        return 'private'
    return default_vis


def _extract_call_arg_exprs(raw_line: str, open_paren_idx: int) -> list[str] | None:
    """从原始行提取调用括号内各顶层实参表达式列表；跨行未闭合返回 None。"""
    n = len(raw_line)
    if open_paren_idx < 0 or open_paren_idx >= n or raw_line[open_paren_idx] != '(':
        return None
    depth = 0
    bracket = 0
    brace = 0
    in_str = ''
    i = open_paren_idx
    inner_chars: list[str] = []
    while i < n:
        ch = raw_line[i]
        if in_str:
            if depth >= 1:
                inner_chars.append(ch)
            if ch == '\\' and i + 1 < n:
                if depth >= 1:
                    inner_chars.append(raw_line[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = ''
            i += 1
            continue
        if ch in ('"', "'"):
            in_str = ch
            if depth >= 1:
                inner_chars.append(ch)
            i += 1
            continue
        if ch == '(':
            if depth >= 1:
                inner_chars.append(ch)
            depth += 1
        elif ch == ')':
            depth -= 1
            if depth == 0:
                inner_text = ''.join(inner_chars).strip()
                if not inner_text:
                    return []
                return _split_top_level_commas(inner_text)
            inner_chars.append(ch)
        else:
            if ch == '[':
                bracket += 1
            elif ch == ']':
                bracket = max(0, bracket - 1)
            elif ch == '{':
                brace += 1
            elif ch == '}':
                brace = max(0, brace - 1)
            if depth >= 1:
                inner_chars.append(ch)
        i += 1
    return None


def _infer_java_arg_type(
    expr: str,
    *,
    cls_info: _JavaClassInfo | None,
    m_info: _JavaMethodInfo | None,
    jmodel: _JavaFileModel | None = None,
) -> str:
    """确定性推断简单 Java 实参表达式类型（保留数组维度与包路径）；复杂或动态表达式返回空字符串。"""
    e = str(expr or '').strip()
    if not e:
        return ''
    if (e.startswith('"') and e.endswith('"')) or ('"' in e and '+' in e and not re.search(r'[A-Za-z_]\s*\(', e)):
        return 'String'
    if e.startswith("'") and e.endswith("'"):
        return 'char'
    if e in ('true', 'false'):
        return 'boolean'
    if re.fullmatch(r'-?\d+', e):
        return 'int'
    if re.fullmatch(r'-?\d+[lL]', e):
        return 'long'
    if re.fullmatch(r'-?\d+\.\d+[fF]', e):
        return 'float'
    if re.fullmatch(r'-?\d+\.\d+[dD]?', e):
        return 'double'
    if e == 'this' and cls_info is not None:
        return f'{cls_info.package_name}.{cls_info.name}' if cls_info.package_name else cls_info.name
    # 数组构造 `new String[]{...}` / `new com.a.ProposalVO[2]` / `new int[2][3]`
    m_new_arr = re.match(r'^new\s+([A-Za-z0-9_$.]+)\s*((?:\[[^\]]*\])+)', e)
    if m_new_arr:
        arr_dims = len(re.findall(r'\[[^\]]*\]', m_new_arr.group(2)))
        return _qualify_java_type_in_file(m_new_arr.group(1), jmodel, extra_arr_dims=arr_dims)
    m_new = re.match(r'^new\s+([A-Za-z0-9_$.]+)\s*(?:<[^>]*>)?\s*\(', e)
    if m_new:
        return _qualify_java_type_in_file(m_new.group(1), jmodel)
    # 强转 `(ProposalVO) obj` / `(com.a.ProposalVO[]) obj`
    m_cast = re.match(r'^\(\s*([A-Za-z0-9_$.]+(?:\s*\[\s*\])*)\s*\)', e)
    if m_cast:
        return _qualify_java_type_in_file(m_cast.group(1), jmodel)
    # 简单变量/形参/字段标识
    if re.fullmatch(r'[a-zA-Z_$][A-Za-z0-9_$]*', e):
        if m_info is not None:
            if e in m_info.local_vars:
                return m_info.local_vars[e]
            if e in m_info.param_names:
                return m_info.param_names[e]
        if cls_info is not None and e in cls_info.fields:
            return cls_info.fields[e].type_name
    # `this.fieldName`
    if e.startswith('this.') and cls_info is not None:
        fname = e[5:]
        if fname in cls_info.fields:
            return cls_info.fields[fname].type_name
    return ''


def _parse_java_file(text: str, rel_path: str) -> _JavaFileModel:
    model = _JavaFileModel(relative_path=rel_path)
    stripped_text = _strip_java_comments_and_strings(text)
    raw_lines = text.splitlines()
    clean_lines = stripped_text.splitlines()
    if len(clean_lines) < len(raw_lines):
        clean_lines.extend([''] * (len(raw_lines) - len(clean_lines)))

    brace_depth = 0
    class_stack: list[tuple[_JavaClassInfo, int, bool]] = []
    active_method: tuple[_JavaMethodInfo, int] | None = None
    pending_annotations: list[str] = []
    wildcard_imports: list[str] = []
    brace_imbalance = False

    for idx, clean_line in enumerate(clean_lines):
        line_no = idx + 1
        raw_line = raw_lines[idx] if idx < len(raw_lines) else clean_line
        s = clean_line.strip()
        if not s:
            continue

        if brace_depth == 0:
            pm = _JAVA_PACKAGE_RE.match(clean_line)
            if pm:
                model.package_name = pm.group(1)
                continue
            im = _JAVA_IMPORT_RE.match(clean_line)
            if im:
                full = im.group(1)
                if full.endswith('.*'):
                    wildcard_imports.append(full[:-2])
                else:
                    short = full.rsplit('.', 1)[-1]
                    if short:
                        model.imports[short] = full
                continue

        ann_hits = _ANNOTATION_RE.findall(raw_line)
        if s.startswith('@'):
            pending_annotations.extend(ann_hits)
            if not any(kw in s for kw in ('class ', 'interface ', 'enum ', 'record ', '{', ';')):
                continue

        open_braces = clean_line.count('{')
        close_braces = clean_line.count('}')
        pre_depth = brace_depth

        cm = _JAVA_CLASS_DECL_RE.search(clean_line) if active_method is None else None
        if cm:
            cls_name = cm.group(1)
            is_iface = 'interface ' in clean_line
            ext_raw = cm.group(2) or ''
            imp_raw = cm.group(3) or ''
            super_cls = ''
            ifaces: list[str] = []
            if ext_raw.strip():
                ext_parts = [_qualify_java_type_in_file(p, model) for p in _split_top_level_commas(ext_raw)]
                if is_iface:
                    ifaces.extend(p for p in ext_parts if p)
                elif ext_parts and ext_parts[0]:
                    super_cls = ext_parts[0]
            if imp_raw.strip():
                ifaces.extend(
                    q for p in _split_top_level_commas(imp_raw)
                    for q in (_qualify_java_type_in_file(p, model),)
                    if q
                )

            cls_anns = frozenset(pending_annotations + ann_hits)
            pending_annotations.clear()
            cls_info = _JavaClassInfo(
                name=cls_name,
                package_name=model.package_name,
                relative_path=rel_path,
                superclass=super_cls,
                interfaces=tuple(ifaces),
                annotations=cls_anns,
                start_line=line_no,
                wildcard_imports=tuple(wildcard_imports),
            )
            model.classes.append(cls_info)
            body_depth = pre_depth + max(1, open_braces)
            class_stack.append((cls_info, body_depth, is_iface))
            brace_depth = pre_depth + open_braces - close_braces
            if brace_depth < 0:
                brace_imbalance = True
                brace_depth = 0
            while class_stack and brace_depth < class_stack[-1][1]:
                finished_cls, _, _ = class_stack.pop()
                finished_cls.end_line = line_no
            continue

        if class_stack and active_method is None and pre_depth == class_stack[-1][1]:
            cur_cls, _cls_depth, cur_is_iface = class_stack[-1]
            no_ann_line = re.sub(r'@[A-Za-z0-9_$.]+(?:\s*\([^)]*\))?', ' ', clean_line)
            mm = _JAVA_METHOD_SIG_RE.match(no_ann_line)
            if mm and mm.group(2) not in _JAVA_KEYWORDS and mm.group(2) != cur_cls.name:
                m_name = mm.group(2)
                params_raw = mm.group(3)
                terminator = mm.group(4)
                p_cnt, p_types, p_names, is_varargs = _parse_java_params(params_raw, jmodel=model)
                vis = _extract_visibility(no_ann_line, default_vis=('public' if cur_is_iface else 'package'))
                is_static = bool(re.search(r'\bstatic\b', no_ann_line))
                m_info = _JavaMethodInfo(
                    owner_class=cur_cls.name,
                    package_name=cur_cls.package_name,
                    name=m_name,
                    param_count=p_cnt,
                    param_types=p_types,
                    param_names=p_names,
                    visibility=vis,
                    is_static=is_static,
                    is_varargs=is_varargs,
                    start_line=line_no,
                    end_line=line_no if terminator == ';' else 0,
                    relative_path=rel_path,
                )
                cur_cls.methods.append(m_info)
                pending_annotations.clear()
                brace_depth = pre_depth + open_braces - close_braces
                if brace_depth < 0:
                    brace_imbalance = True
                    brace_depth = 0
                if terminator == '{' and brace_depth >= pre_depth + 1:
                    active_method = (m_info, pre_depth + 1)
                elif terminator == '{':
                    m_info.end_line = line_no
                while class_stack and brace_depth < class_stack[-1][1]:
                    finished_cls, _, _ = class_stack.pop()
                    finished_cls.end_line = line_no
                continue

            fm = _JAVA_FIELD_DECL_RE.match(no_ann_line)
            if fm and fm.group(2) not in _JAVA_KEYWORDS:
                f_type = _qualify_java_type_in_file(fm.group(1), model)
                f_name = fm.group(2)
                if f_type and f_type not in _JAVA_KEYWORDS:
                    vis = _extract_visibility(no_ann_line, default_vis=('public' if cur_is_iface else 'package'))
                    is_static = bool(re.search(r'\bstatic\b', no_ann_line))
                    cur_cls.fields[f_name] = _JavaFieldInfo(
                        name=f_name,
                        type_name=f_type,
                        visibility=vis,
                        is_static=is_static,
                    )
                    pending_annotations.clear()

        if active_method is not None:
            m_info, _m_depth = active_method
            lm = _JAVA_LOCAL_VAR_RE.match(clean_line)
            if lm:
                raw_lname = lm.group(2)
                c_dims = len(re.findall(r'\[\s*\]', raw_lname))
                lname = re.sub(r'\[\s*\]', '', raw_lname).strip()
                if lname and lname not in _JAVA_KEYWORDS:
                    ltype = _qualify_java_type_in_file(lm.group(1), model, extra_arr_dims=c_dims)
                    if ltype == 'var':
                        nm = _JAVA_NEW_RE.search(clean_line)
                        ltype = _qualify_java_type_in_file(nm.group(1), model) if nm else ''
                    m_info.local_vars[lname] = ltype
            for fe in _JAVA_FOR_EACH_RE.finditer(clean_line):
                raw_lname = fe.group(2)
                c_dims = len(re.findall(r'\[\s*\]', raw_lname))
                lname = re.sub(r'\[\s*\]', '', raw_lname).strip()
                if lname and lname not in _JAVA_KEYWORDS:
                    ltype = _qualify_java_type_in_file(fe.group(1), model, extra_arr_dims=c_dims)
                    m_info.local_vars[lname] = '' if ltype == 'var' else ltype

        if not s.startswith('@'):
            pending_annotations.clear()

        new_depth = pre_depth + open_braces - close_braces
        if new_depth < 0:
            brace_imbalance = True
            brace_depth = 0
        else:
            brace_depth = new_depth
        if active_method is not None and brace_depth < active_method[1]:
            active_method[0].end_line = line_no
            active_method = None
        while class_stack and brace_depth < class_stack[-1][1]:
            finished_cls, _, _ = class_stack.pop()
            finished_cls.end_line = line_no

    model.wildcard_imports = tuple(wildcard_imports)
    if brace_imbalance or brace_depth != 0:
        model.parse_error = f'Java 文件 `{rel_path}` 花括号未配平（剩余层级 {brace_depth}），结构解析不完整。'

    total_lines = len(raw_lines)
    if active_method is not None and active_method[0].end_line == 0:
        active_method[0].end_line = total_lines
    for cls_info in model.classes:
        if cls_info.end_line == 0:
            cls_info.end_line = total_lines
        lombok_hit = cls_info.annotations & _LOMBOK_CLASS_ANNOTATIONS
        if lombok_hit:
            ann_str = ', '.join(sorted(lombok_hit))
            if 'Slf4j' in lombok_hit or 'Log4j2' in lombok_hit:
                cls_info.lombok_methods[('log', 0)] = f'{rel_path} ({cls_info.name}) 使用 @Slf4j/@Log4j2 自动生成 log'
            if 'Builder' in lombok_hit:
                cls_info.lombok_methods[('builder', 0)] = f'{rel_path} ({cls_info.name}) 使用 @Builder 自动生成 builder()'
            has_getter = bool(lombok_hit & {'Data', 'Getter', 'Value'})
            has_setter = bool(lombok_hit & {'Data', 'Setter'})
            for fname, finfo in cls_info.fields.items():
                if finfo.is_static:
                    continue
                cap = _camel_cap(fname)
                if has_getter:
                    cls_info.lombok_methods[(f'get{cap}', 0)] = (
                        f'{rel_path} ({cls_info.name}) 含 Lombok 注解 ({ann_str}) 与字段 `{fname}`'
                    )
                    if finfo.type_name in ('boolean', 'Boolean'):
                        cls_info.lombok_methods[(f'is{cap}', 0)] = (
                            f'{rel_path} ({cls_info.name}) 含 Lombok 注解 ({ann_str}) 与布尔字段 `{fname}`'
                        )
                if has_setter:
                    cls_info.lombok_methods[(f'set{cap}', 1)] = (
                        f'{rel_path} ({cls_info.name}) 含 Lombok 注解 ({ann_str}) 与字段 `{fname}`'
                    )
                if 'Builder' in lombok_hit:
                    cls_info.lombok_methods[(fname, 1)] = (
                        f'{rel_path} ({cls_info.name}) 含 @Builder 字段构建方法 `{fname}()`'
                    )
    return model


def _parse_python_file(text: str, rel_path: str) -> _PyFileModel:
    tree = ast.parse(text, filename=rel_path)
    model = _PyFileModel(relative_path=rel_path)

    def _fn_info(node: ast.FunctionDef | ast.AsyncFunctionDef, owner_cls: str) -> _PyFunctionInfo:
        args = node.args
        pos_count = len(args.posonlyargs) + len(args.args)
        if owner_cls and pos_count > 0:
            first_arg = (args.posonlyargs + args.args)[0].arg
            if first_arg in ('self', 'cls'):
                pos_count -= 1
        defaults_count = len(args.defaults)
        min_args = max(0, pos_count - defaults_count)
        max_args = None if args.vararg is not None else pos_count
        params = {a.arg for a in (args.posonlyargs + args.args + args.kwonlyargs)}
        if args.vararg:
            params.add(args.vararg.arg)
        if args.kwarg:
            params.add(args.kwarg.arg)
        locals_set: set[str] = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Assign):
                for tgt in sub.targets:
                    if isinstance(tgt, ast.Name):
                        locals_set.add(tgt.id)
            elif isinstance(sub, ast.AnnAssign) and isinstance(sub.target, ast.Name):
                locals_set.add(sub.target.id)
        return _PyFunctionInfo(
            owner_class=owner_cls,
            name=node.name,
            min_args=min_args,
            max_args=max_args,
            start_line=getattr(node, 'lineno', 0),
            end_line=getattr(node, 'end_lineno', getattr(node, 'lineno', 0)),
            params=params,
            local_vars=locals_set,
            relative_path=rel_path,
        )

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            model.functions.append(_fn_info(node, ''))
        elif isinstance(node, ast.ClassDef):
            model.classes[node.name] = (
                getattr(node, 'lineno', 0),
                getattr(node, 'end_lineno', getattr(node, 'lineno', 0)),
            )
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    model.functions.append(_fn_info(item, node.name))
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    model.module_globals.add(tgt.id)
    return model


def _parse_mybatis_xml(text: str) -> tuple[str, set[str]] | None:
    xml_root = ET.fromstring(text)
    if not xml_root.tag.endswith('mapper'):
        return None
    ns = (xml_root.get('namespace') or '').strip()
    ids: set[str] = set()
    for child in xml_root:
        cid = (child.get('id') or '').strip()
        if cid:
            ids.add(cid)
    return ns, ids


def _extract_yaml_keys(text: str) -> set[str]:
    keys: set[str] = set()
    stack: list[tuple[int, str]] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith('#') or stripped.startswith('- '):
            continue
        if ':' not in stripped:
            continue
        indent = len(raw) - len(raw.lstrip(' '))
        key_part = stripped.split(':', 1)[0].strip().strip('"\'')
        if not key_part or ' ' in key_part:
            continue
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, key_part))
        full_key = '.'.join(k for _i, k in stack)
        keys.add(full_key)
        keys.add(key_part)
    return keys


# ---------------------------------------------------------------------------
# P1-05：可续扫目标工作副本索引（复用已完成进度，支持大仓分批完成）
# ---------------------------------------------------------------------------


def _enumerate_candidate_wc_files(abs_wc: str) -> list[str]:
    candidates: list[str] = []
    for root, dirs, files in os.walk(abs_wc):
        dirs[:] = [d for d in sorted(dirs) if d not in _SKIP_DIRS]
        for fname in sorted(files):
            ext = os.path.splitext(fname)[1].lower()
            if ext in ('.java', '.py', '.xml', '.yml', '.yaml', '.properties', '.env') or is_config_file_path(fname):
                full_path = os.path.join(root, fname)
                candidates.append(os.path.relpath(full_path, abs_wc).replace('\\', '/'))
    return candidates


def _validate_wc_cache_fingerprints(abs_wc: str, scan_cache: Stage2ScanCache) -> bool:
    """续查前逐文件核验目标工作副本已扫描文件的元信息与内容指纹，发现外部编辑/增删立即作废旧索引。"""
    current_candidates = _enumerate_candidate_wc_files(abs_wc)
    if scan_cache.wc_candidate_files and current_candidates != scan_cache.wc_candidate_files:
        return False
    for rel_path, (old_size, old_mtime_ns, old_sha) in scan_cache.wc_file_fingerprints.items():
        full_path = os.path.join(abs_wc, rel_path.replace('/', os.sep))
        try:
            st = os.stat(full_path)
        except OSError:
            return False
        if st.st_size != old_size:
            return False
        if st.st_mtime_ns != old_mtime_ns:
            # mtime 变化时复算真实内容指纹，确保外部保存（含同秒写入或 IDEA 改写）零漏检
            try:
                with open(full_path, 'rb') as stream:
                    cur_sha = hashlib.sha256(stream.read()).hexdigest()[:24]
            except OSError:
                return False
            if cur_sha != old_sha:
                return False
    return True


def _index_single_wc_file(
    index: _TargetIndex,
    *,
    abs_wc: str,
    rel_path: str,
    max_decode_bytes: int,
    scan_cache: Stage2ScanCache | None,
) -> tuple[bool, int]:
    """只读解码并索引单个目标工作副本文件，并登记其 `(size, mtime_ns, sha256)` 校验指纹。返回 `(ok, raw_bytes_len)`。"""
    full_path = os.path.join(abs_wc, rel_path.replace('/', os.sep))
    ext = os.path.splitext(rel_path)[1].lower()
    is_cfg = is_config_file_path(rel_path)

    try:
        st = os.stat(full_path)
        with open(full_path, 'rb') as stream:
            raw = stream.read(max_decode_bytes + 1)
    except OSError as exc:
        index.files_skipped += 1
        index.skipped_paths.add(rel_path)
        index.permanent_gaps.append(DependencyFinding(
            finding_id=f'gap:read:{rel_path}',
            grade='coverage_gap',
            symbol='',
            revision=0,
            relative_path=rel_path,
            category='scan_gap',
            message=f'读取目标文件失败：{exc}',
        ))
        return False, 0

    decoded = decode_text_bytes(raw, filename=rel_path, max_size=max_decode_bytes)
    if not decoded.get('ok'):
        index.files_skipped += 1
        index.skipped_paths.add(rel_path)
        index.permanent_gaps.append(DependencyFinding(
            finding_id=f'gap:decode:{rel_path}',
            grade='coverage_gap',
            symbol='',
            revision=0,
            relative_path=rel_path,
            category='scan_gap',
            message=str(decoded.get('error') or '文件解码失败，已记为覆盖缺口。'),
        ))
        return False, 0

    text = decoded['text']
    index.files_scanned += 1
    if scan_cache is not None:
        scan_cache.wc_total_bytes_scanned += len(raw)
        sha = hashlib.sha256(raw).hexdigest()[:24]
        scan_cache.wc_file_fingerprints[rel_path] = (st.st_size, st.st_mtime_ns, sha)

    if ext == '.java':
        jmodel = _parse_java_file(text, rel_path)
        index.java_files[rel_path] = jmodel
        if jmodel.parse_error:
            index.skipped_paths.add(rel_path)
            index.permanent_gaps.append(DependencyFinding(
                finding_id=f'gap:java_parse:{rel_path}',
                grade='coverage_gap',
                symbol='',
                revision=0,
                relative_path=rel_path,
                category='scan_gap',
                message=jmodel.parse_error,
            ))
        for cls_info in jmodel.classes:
            index.java_classes.setdefault(cls_info.name, []).append(cls_info)
    elif ext == '.py':
        try:
            pmodel = _parse_python_file(text, rel_path)
            index.py_files[rel_path] = pmodel
            index.py_classes.update(pmodel.classes.keys())
            for fn in pmodel.functions:
                index.py_functions.setdefault(fn.name, []).append(fn)
        except SyntaxError as exc:
            index.skipped_paths.add(rel_path)
            index.permanent_gaps.append(DependencyFinding(
                finding_id=f'gap:py_parse:{rel_path}',
                grade='coverage_gap',
                symbol='',
                revision=0,
                relative_path=rel_path,
                category='scan_gap',
                message=f'Python AST 解析失败：{exc}',
            ))
    elif ext == '.xml':
        try:
            parsed_mapper = _parse_mybatis_xml(text)
            if parsed_mapper is not None:
                ns, ids = parsed_mapper
                index.mapper_ids_by_file[rel_path] = (ns, ids)
                for cid in ids:
                    index.defined_mappers.add((ns, cid))
        except ET.ParseError:
            if 'mapper' in text.lower():
                index.skipped_paths.add(rel_path)
                index.permanent_gaps.append(DependencyFinding(
                    finding_id=f'gap:xml_parse:{rel_path}',
                    grade='coverage_gap',
                    symbol='',
                    revision=0,
                    relative_path=rel_path,
                    category='scan_gap',
                    message='MyBatis Mapper XML 解析失败，已记为覆盖缺口。',
                ))
    elif ext in ('.yml', '.yaml'):
        index.defined_configs.update(_extract_yaml_keys(text))
    elif ext in ('.properties', '.env') or is_cfg:
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith('#') or s.startswith('!'):
                continue
            pm = _PROP_LINE_RE.match(s)
            if pm:
                index.defined_configs.add(pm.group(1))
    return True, len(raw)


def _index_target_workcopy(
    target_wc_path: str,
    *,
    max_files: int = 4000,
    max_file_bytes: int = 512 * 1024,
    max_large_file_bytes: int = 16 * 1024 * 1024,
    max_total_bytes: int = 32 * 1024 * 1024,
    timeout_seconds: float = 15.0,
    scan_cache: Stage2ScanCache | None = None,
) -> tuple[_TargetIndex, bool, str]:
    """只读扫描目标工作副本建立作用域符号与配置索引，支持单文件指纹复核与 `>512 KiB` 超大文件专项续扫。"""
    abs_wc = os.path.abspath(target_wc_path)
    if not os.path.isdir(abs_wc):
        index = _TargetIndex()
        index.permanent_gaps.append(DependencyFinding(
            finding_id='gap:wc_missing',
            grade='coverage_gap',
            symbol='',
            revision=0,
            relative_path='',
            category='scan_gap',
            message=f'目标工作副本目录不存在，无法建立符号索引：{abs_wc}',
        ))
        return index, False, ''

    # 复核续查缓存中的所有已扫文件指纹：若 IDEA/外部工具修改或增删了文件，立即作废旧索引重新扫描！
    if scan_cache is not None and isinstance(scan_cache.target_index, _TargetIndex):
        if not _validate_wc_cache_fingerprints(abs_wc, scan_cache):
            scan_cache.reset_wc_index_only()

    if scan_cache is not None and isinstance(scan_cache.target_index, _TargetIndex):
        index = scan_cache.target_index
        index.batch_gaps.clear()
        if scan_cache.wc_complete and not any(
            lp not in scan_cache.wc_large_files_scanned for lp in scan_cache.wc_large_files_queue
        ):
            return index, False, ''
    else:
        index = _TargetIndex()
        if scan_cache is not None:
            scan_cache.target_index = index

    if scan_cache is not None and scan_cache.wc_candidate_files:
        candidates = scan_cache.wc_candidate_files
        start_idx = scan_cache.wc_next_index
    else:
        candidates = _enumerate_candidate_wc_files(abs_wc)
        start_idx = 0
        if scan_cache is not None:
            scan_cache.wc_candidate_files = candidates
            scan_cache.wc_next_index = 0

    started = time.monotonic()
    batch_files = 0
    batch_bytes = 0
    idx = start_idx
    total_candidates = len(candidates)

    while idx < total_candidates:
        if (time.monotonic() - started) > timeout_seconds:
            remaining = total_candidates - idx
            msg = f'目标工作副本单批静态扫描超时（{timeout_seconds:.1f}s），剩余 {remaining} 个文件未扫描，可点击「继续核查剩余范围」续扫。'
            index.batch_gaps.append(DependencyFinding(
                finding_id='gap:scan_timeout',
                grade='coverage_gap',
                symbol='',
                revision=0,
                relative_path='',
                category='scan_gap',
                message=msg,
            ))
            if scan_cache is not None:
                scan_cache.wc_next_index = idx
                scan_cache.wc_complete = False
            return index, True, f'剩余目标文件 {remaining} 个（单批超时）'

        if batch_files >= max_files:
            remaining = total_candidates - idx
            msg = f'目标工作副本达到单批文件扫描上限（{max_files}，已扫 {index.files_scanned}/{total_candidates}），可点击「继续核查剩余范围」续扫剩余 {remaining} 个文件。'
            index.batch_gaps.append(DependencyFinding(
                finding_id='gap:scan_file_limit',
                grade='coverage_gap',
                symbol='',
                revision=0,
                relative_path='',
                category='scan_gap',
                message=msg,
            ))
            if scan_cache is not None:
                scan_cache.wc_next_index = idx
                scan_cache.wc_complete = False
            return index, True, f'剩余目标文件 {remaining} 个'

        rel_path = candidates[idx]
        full_path = os.path.join(abs_wc, rel_path.replace('/', os.sep))

        try:
            size = os.path.getsize(full_path)
        except OSError as exc:
            index.files_skipped += 1
            index.skipped_paths.add(rel_path)
            index.permanent_gaps.append(DependencyFinding(
                finding_id=f'gap:stat:{rel_path}',
                grade='coverage_gap',
                symbol='',
                revision=0,
                relative_path=rel_path,
                category='scan_gap',
                message=f'无法读取文件元信息：{exc}',
            ))
            idx += 1
            continue

        if size > max_file_bytes:
            # 若存在可续扫缓存且文件在 16 MiB 专项上限内，排入超大文件专项队列续扫（避免大仓因 >512KiB 永久卡死！）
            if scan_cache is not None and size <= max_large_file_bytes:
                if rel_path not in scan_cache.wc_large_files_queue and rel_path not in scan_cache.wc_large_files_scanned:
                    scan_cache.wc_large_files_queue.append(rel_path)
                idx += 1
                continue
            index.files_skipped += 1
            index.skipped_paths.add(rel_path)
            index.permanent_gaps.append(DependencyFinding(
                finding_id=f'gap:too_large:{rel_path}',
                grade='coverage_gap',
                symbol='',
                revision=0,
                relative_path=rel_path,
                category='scan_gap',
                message=f'文件超出单文件扫描上限（{max_file_bytes // 1024} KiB），已跳过索引。',
            ))
            idx += 1
            continue

        if batch_bytes + size > max_total_bytes and batch_files > 0:
            remaining = total_candidates - idx
            msg = f'目标工作副本达到单批字节扫描上限（{max_total_bytes // (1024 * 1024)} MiB），可点击「继续核查剩余范围」续扫剩余 {remaining} 个文件。'
            index.batch_gaps.append(DependencyFinding(
                finding_id='gap:scan_byte_limit',
                grade='coverage_gap',
                symbol='',
                revision=0,
                relative_path=rel_path,
                category='scan_gap',
                message=msg,
            ))
            if scan_cache is not None:
                scan_cache.wc_next_index = idx
                scan_cache.wc_complete = False
            return index, True, f'剩余目标文件 {remaining} 个（单批字节上限）'

        ok, raw_n = _index_single_wc_file(
            index,
            abs_wc=abs_wc,
            rel_path=rel_path,
            max_decode_bytes=max_file_bytes,
            scan_cache=scan_cache,
        )
        if ok:
            batch_bytes += raw_n
            batch_files += 1
        idx += 1

    if scan_cache is not None:
        scan_cache.wc_next_index = idx

    # 常规文件扫描完毕后，专项分批扫描队列中的 `> 512 KiB` 超大 Java/XML/Python/配置文件（最高 16 MiB）
    if scan_cache is not None:
        pending_large = [lp for lp in scan_cache.wc_large_files_queue if lp not in scan_cache.wc_large_files_scanned]
        if pending_large:
            # 若本批已经扫描了大量常规文件且临近时限/文件数预算，留待下一批专项续扫；否则立即执行专项扫描
            if batch_files >= max_files or (time.monotonic() - started) > timeout_seconds:
                msg = (
                    f'发现 {len(pending_large)} 个超过 {max_file_bytes // 1024} KiB 的超大目标文件'
                    f'（如 {pending_large[0]}），可点击「继续核查剩余范围」执行超大文件专项扫描。'
                )
                index.batch_gaps.append(DependencyFinding(
                    finding_id='gap:large_files_pending',
                    grade='coverage_gap',
                    symbol='',
                    revision=0,
                    relative_path=pending_large[0],
                    category='scan_gap',
                    message=msg,
                ))
                scan_cache.wc_complete = False
                return index, True, f'待专项扫描 {len(pending_large)} 个超大文件'

            large_scanned_this_batch = 0
            for lp in pending_large:
                if (time.monotonic() - started) > timeout_seconds and large_scanned_this_batch > 0:
                    left = [x for x in scan_cache.wc_large_files_queue if x not in scan_cache.wc_large_files_scanned]
                    msg = f'超大文件专项扫描达到单批时限，仍有 {len(left)} 个超大文件待续扫。'
                    index.batch_gaps.append(DependencyFinding(
                        finding_id='gap:large_files_pending',
                        grade='coverage_gap',
                        symbol='',
                        revision=0,
                        relative_path=left[0],
                        category='scan_gap',
                        message=msg,
                    ))
                    scan_cache.wc_complete = False
                    return index, True, f'待专项扫描 {len(left)} 个超大文件'
                _index_single_wc_file(
                    index,
                    abs_wc=abs_wc,
                    rel_path=lp,
                    max_decode_bytes=max_large_file_bytes,
                    scan_cache=scan_cache,
                )
                scan_cache.wc_large_files_scanned.add(lp)
                large_scanned_this_batch += 1

        scan_cache.wc_complete = True
    return index, False, ''


# ---------------------------------------------------------------------------
# 差异块行号映射与源文件上下文缓存（P1-06：读取/解码/解析失败统一登记覆盖缺口）
# ---------------------------------------------------------------------------


def _iter_added_lines_with_lineno(hunk: RawDiffHunk) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    cur_new = max(1, hunk.new_start)
    for raw in hunk.raw_lines:
        if raw.startswith(' '):
            cur_new += 1
        elif raw.startswith('+'):
            out.append((cur_new, raw[1:]))
            cur_new += 1
    return out


def _iter_removed_lines_with_lineno(hunk: RawDiffHunk) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    cur_old = max(1, hunk.old_start)
    for raw in hunk.raw_lines:
        if raw.startswith(' '):
            cur_old += 1
        elif raw.startswith('-'):
            out.append((cur_old, raw[1:]))
            cur_old += 1
    return out


class _SourceContextCache:
    """只读缓存源分支在指定修订下的结构化解析结果（三态：成功 / 明确不存在 / 临时失败）。

    P2-02 不变式：
    - 读取成功或明确路径不存在时允许缓存；
    - 临时网络/权限/超时失败绝不缓存 `None`，并记录缺口；
    - 续查重试一旦成功，立即清除旧缺口并缓存解析结果。
    """

    def __init__(
        self,
        source_url: str,
        *,
        peg_revision: int | None = None,
        max_source_file_bytes: int = STAGE2_LARGE_FILE_MAX_BYTES,
        cancel_token: SvnCancelToken | None = None,
    ):
        self._source_url = source_url.rstrip('/')
        self._peg_revision = peg_revision
        self._max_source_file_bytes = max_source_file_bytes
        self._cancel_token = cancel_token
        self._java_cache: dict[tuple[str, int], _JavaFileModel | None] = {}
        self._py_cache: dict[tuple[str, int], _PyFileModel | None] = {}
        self._xml_ns_cache: dict[tuple[str, int], str | None] = {}
        self._gaps_by_id: dict[str, DependencyFinding] = {}
        self._transient_failed_keys: set[tuple[str, int]] = set()

    @property
    def gaps(self) -> list[DependencyFinding]:
        return list(self._gaps_by_id.values())

    @property
    def has_transient_errors(self) -> bool:
        return bool(self._transient_failed_keys)

    def gaps_for_revision(self, revision: int) -> list[DependencyFinding]:
        return [g for g in self._gaps_by_id.values() if g.revision == revision]

    def _record_gap(self, finding_id: str, revision: int, rel_path: str, message: str) -> None:
        self._gaps_by_id[finding_id] = DependencyFinding(
            finding_id=finding_id,
            grade='coverage_gap',
            symbol='',
            revision=revision,
            relative_path=rel_path,
            category='scan_gap',
            message=message,
        )

    def _clear_read_gaps(self, rel_path: str, revision: int) -> None:
        self._transient_failed_keys.discard((rel_path, revision))
        for prefix in ('gap:src_read:', 'gap:src_decode:', 'gap:src_too_large:'):
            self._gaps_by_id.pop(f'{prefix}r{revision}:{rel_path}', None)

    def _read_text(self, rel_path: str, revision: int, *, allow_missing: bool = False) -> tuple[str, str | None]:
        """三态读取源端指定版本文件：返回 `('ok'|'not_found'|'transient_error'|'too_large'|'decode_error', text)`。"""
        if not self._source_url or not rel_path or revision <= 0:
            return 'not_found', None
        file_url = f'{self._source_url}/{rel_path.lstrip("/")}'
        try:
            raw = cat_file_bytes(
                file_url,
                revision=revision,
                peg_revision=revision,
                cancel_token=self._cancel_token,
            )
        except CodeMergeSvnError as exc:
            err_blob = f'{exc} {exc.stderr_text}'.lower()
            is_not_found = any(
                marker in err_blob
                for marker in ('e160013', 'e195012', 'e160006', 'path not found', 'not found in revision', 'was not found')
            )
            if allow_missing and is_not_found:
                self._clear_read_gaps(rel_path, revision)
                return 'not_found', None
            # 临时读取失败：记录缺口且标记待重试，绝不将失败状态当作永久缓存！
            self._transient_failed_keys.add((rel_path, revision))
            self._record_gap(
                f'gap:src_read:r{revision}:{rel_path}',
                revision,
                rel_path,
                f'读取源分支 r{revision} 文件 `{rel_path}` 失败（留待续查重试）：{exc}',
            )
            return 'transient_error', None

        if len(raw) > self._max_source_file_bytes:
            self._clear_read_gaps(rel_path, revision)
            limit_mb = self._max_source_file_bytes / (1024 * 1024)
            self._record_gap(
                f'gap:src_too_large:r{revision}:{rel_path}',
                revision,
                rel_path,
                f'源分支 r{revision} 文件 `{rel_path}` 超过单文件依赖解析上限（{limit_mb:.1f} MiB），暂停自动依赖判断并交由人工核实。',
            )
            return 'too_large', None

        decoded = decode_text_bytes(raw, filename=rel_path, max_size=self._max_source_file_bytes)
        if not decoded.get('ok'):
            self._clear_read_gaps(rel_path, revision)
            self._record_gap(
                f'gap:src_decode:r{revision}:{rel_path}',
                revision,
                rel_path,
                f'解码源分支 r{revision} 文件 `{rel_path}` 失败：{decoded.get("error") or "编码无法识别或超限"}',
            )
            return 'decode_error', None

        self._clear_read_gaps(rel_path, revision)
        return 'ok', decoded['text']

    def get_java(self, rel_path: str, revision: int, *, allow_missing: bool = False) -> _JavaFileModel | None:
        key = (rel_path, revision)
        if key in self._java_cache:
            return self._java_cache[key]
        status, text = self._read_text(rel_path, revision, allow_missing=allow_missing)
        if status == 'transient_error':
            return None
        model = _parse_java_file(text, rel_path) if (status == 'ok' and text is not None) else None
        if model is not None and model.parse_error:
            self._record_gap(
                f'gap:src_java_parse:r{revision}:{rel_path}',
                revision,
                rel_path,
                f'源分支 r{revision} {model.parse_error}',
            )
        else:
            self._gaps_by_id.pop(f'gap:src_java_parse:r{revision}:{rel_path}', None)
        self._java_cache[key] = model
        return model

    def get_python(self, rel_path: str, revision: int, *, allow_missing: bool = False) -> _PyFileModel | None:
        key = (rel_path, revision)
        if key in self._py_cache:
            return self._py_cache[key]
        status, text = self._read_text(rel_path, revision, allow_missing=allow_missing)
        if status == 'transient_error':
            return None
        model: _PyFileModel | None = None
        if status == 'ok' and text is not None:
            try:
                model = _parse_python_file(text, rel_path)
                self._gaps_by_id.pop(f'gap:src_py_parse:r{revision}:{rel_path}', None)
            except SyntaxError as exc:
                self._record_gap(
                    f'gap:src_py_parse:r{revision}:{rel_path}',
                    revision,
                    rel_path,
                    f'源分支 r{revision} Python 文件 `{rel_path}` AST 解析失败：{exc}',
                )
                model = None
        self._py_cache[key] = model
        return model

    def get_xml_namespace(self, rel_path: str, revision: int, *, allow_missing: bool = False) -> str | None:
        key = (rel_path, revision)
        if key in self._xml_ns_cache:
            return self._xml_ns_cache[key]
        status, text = self._read_text(rel_path, revision, allow_missing=allow_missing)
        if status == 'transient_error':
            return None
        ns: str | None = None
        if status == 'ok' and text is not None:
            try:
                parsed = _parse_mybatis_xml(text)
                if parsed is not None:
                    ns = parsed[0]
                self._gaps_by_id.pop(f'gap:src_xml_parse:r{revision}:{rel_path}', None)
            except ET.ParseError as exc:
                if 'mapper' in text.lower():
                    self._record_gap(
                        f'gap:src_xml_parse:r{revision}:{rel_path}',
                        revision,
                        rel_path,
                        f'源分支 r{revision} Mapper XML `{rel_path}` 解析失败：{exc}',
                    )
        self._xml_ns_cache[key] = ns
        return ns


def _extract_defs_from_numbered_lines(
    *,
    hunk: RawDiffHunk,
    numbered_lines: list[tuple[int, str]],
    source_rev: int,
    ctx_cache: _SourceContextCache,
    allow_missing_source: bool = False,
) -> list[_SymbolDef]:
    defs: list[_SymbolDef] = []
    rel = hunk.relative_path
    ext = os.path.splitext(rel)[1].lower()
    if not numbered_lines:
        return defs

    if ext == '.java':
        jmodel = ctx_cache.get_java(rel, source_rev, allow_missing=allow_missing_source)
        line_nums = {ln for ln, _ in numbered_lines}
        if jmodel is not None:
            for cls in jmodel.classes:
                if cls.start_line in line_nums:
                    defs.append(_SymbolDef(
                        name=cls.name, kind='class', relative_path=rel,
                        revision=hunk.revision, hunk_id=hunk.hunk_id,
                        owner_class=cls.name, package_name=cls.package_name, visibility='public',
                    ))
                for m in cls.methods:
                    if m.start_line in line_nums:
                        defs.append(_SymbolDef(
                            name=m.name, kind='method', relative_path=rel,
                            revision=hunk.revision, hunk_id=hunk.hunk_id,
                            owner_class=cls.name, package_name=cls.package_name,
                            enclosing_method=m.scope_key,
                            param_count=m.param_count, param_types=m.param_types,
                            is_varargs=m.is_varargs, visibility=m.visibility, is_static=m.is_static,
                        ))
            for ln, raw_line in numbered_lines:
                clean_line = _strip_java_comments_and_strings(raw_line)
                cls_info, m_info = jmodel.find_scope_at_line(ln)
                cls_name = cls_info.name if cls_info else ''
                pkg_name = cls_info.package_name if cls_info else jmodel.package_name
                if m_info is not None:
                    lm = _JAVA_LOCAL_VAR_RE.match(clean_line)
                    if lm and lm.group(2) not in _JAVA_KEYWORDS:
                        defs.append(_SymbolDef(
                            name=lm.group(2), kind='local', relative_path=rel,
                            revision=hunk.revision, hunk_id=hunk.hunk_id,
                            owner_class=cls_name, package_name=pkg_name,
                            enclosing_method=m_info.scope_key,
                        ))
                elif cls_info is not None:
                    no_ann = re.sub(r'@[A-Za-z0-9_$.]+(?:\s*\([^)]*\))?', ' ', clean_line)
                    fm = _JAVA_FIELD_DECL_RE.match(no_ann)
                    if fm and fm.group(2) not in _JAVA_KEYWORDS:
                        fname = fm.group(2)
                        fvis = _extract_visibility(no_ann, default_vis='package')
                        defs.append(_SymbolDef(
                            name=fname, kind='field', relative_path=rel,
                            revision=hunk.revision, hunk_id=hunk.hunk_id,
                            owner_class=cls_name, package_name=pkg_name, visibility=fvis,
                        ))
                        lombok_hit = cls_info.annotations & _LOMBOK_CLASS_ANNOTATIONS
                        if lombok_hit:
                            cap = _camel_cap(fname)
                            if lombok_hit & {'Data', 'Getter', 'Value'}:
                                defs.append(_SymbolDef(
                                    name=f'get{cap}', kind='method', relative_path=rel,
                                    revision=hunk.revision, hunk_id=hunk.hunk_id,
                                    owner_class=cls_name, package_name=pkg_name,
                                    param_count=0, param_types=(), visibility='public',
                                ))
                            if lombok_hit & {'Data', 'Setter'}:
                                defs.append(_SymbolDef(
                                    name=f'set{cap}', kind='method', relative_path=rel,
                                    revision=hunk.revision, hunk_id=hunk.hunk_id,
                                    owner_class=cls_name, package_name=pkg_name,
                                    param_count=1, param_types=(_clean_java_type(fm.group(1)),),
                                    visibility='public',
                                ))
        else:
            fallback_cls = os.path.splitext(os.path.basename(rel))[0]
            for _ln, raw_line in numbered_lines:
                clean_line = _strip_java_comments_and_strings(raw_line)
                mm = _JAVA_METHOD_SIG_RE.match(clean_line)
                if mm and mm.group(2) not in _JAVA_KEYWORDS:
                    p_cnt, p_types, _, is_va = _parse_java_params(mm.group(3))
                    defs.append(_SymbolDef(
                        name=mm.group(2), kind='method', relative_path=rel,
                        revision=hunk.revision, hunk_id=hunk.hunk_id,
                        owner_class=fallback_cls, param_count=p_cnt, param_types=p_types,
                        is_varargs=is_va, visibility=_extract_visibility(clean_line),
                    ))
    elif ext == '.py':
        pmodel = ctx_cache.get_python(rel, source_rev, allow_missing=allow_missing_source)
        line_nums = {ln for ln, _ in numbered_lines}
        if pmodel is not None:
            for cname, (s, _e) in pmodel.classes.items():
                if s in line_nums:
                    defs.append(_SymbolDef(
                        name=cname, kind='class', relative_path=rel,
                        revision=hunk.revision, hunk_id=hunk.hunk_id, owner_class=cname,
                    ))
            for fn in pmodel.functions:
                if fn.start_line in line_nums:
                    defs.append(_SymbolDef(
                        name=fn.name, kind='method', relative_path=rel,
                        revision=hunk.revision, hunk_id=hunk.hunk_id,
                        owner_class=fn.owner_class, enclosing_method=fn.name,
                        param_count=fn.min_args, is_varargs=(fn.max_args is None),
                    ))
            for ln, raw_line in numbered_lines:
                owner_cls, fn = pmodel.find_scope_at_line(ln)
                m_var = re.match(r'^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=]+)?=\s*', raw_line)
                if m_var and m_var.group(1) not in ('return', 'if', 'for', 'while', 'assert') and fn is not None:
                    defs.append(_SymbolDef(
                        name=m_var.group(1), kind='local', relative_path=rel,
                        revision=hunk.revision, hunk_id=hunk.hunk_id,
                        owner_class=owner_cls, enclosing_method=fn.name,
                    ))
    elif ext == '.xml':
        ns = ctx_cache.get_xml_namespace(rel, source_rev, allow_missing=allow_missing_source) or ''
        body_text = '\n'.join(line for _ln, line in numbered_lines)
        for m in re.finditer(r'<(?:select|insert|update|delete|sql|resultMap)\b[^>]*\bid\s*=\s*"([^"]+)"', body_text):
            defs.append(_SymbolDef(
                name=m.group(1), kind='mapper', relative_path=rel,
                revision=hunk.revision, hunk_id=hunk.hunk_id, namespace=ns,
            ))
    elif ext in ('.yml', '.yaml'):
        body_text = '\n'.join(line for _ln, line in numbered_lines)
        for key in _extract_yaml_keys(body_text):
            defs.append(_SymbolDef(key, 'config', rel, hunk.revision, hunk.hunk_id))
    elif ext in ('.properties', '.env') or is_config_file_path(rel):
        for _ln, raw_line in numbered_lines:
            s = raw_line.strip()
            if not s or s.startswith('#') or s.startswith('!'):
                continue
            pm = _PROP_LINE_RE.match(s)
            if pm:
                defs.append(_SymbolDef(pm.group(1), 'config', rel, hunk.revision, hunk.hunk_id))

    return defs


def _extract_defs_from_hunk(hunk: RawDiffHunk, ctx_cache: _SourceContextCache) -> list[_SymbolDef]:
    return _extract_defs_from_numbered_lines(
        hunk=hunk,
        numbered_lines=_iter_added_lines_with_lineno(hunk),
        source_rev=hunk.revision,
        ctx_cache=ctx_cache,
        allow_missing_source=(hunk.file_action == 'D'),
    )


def _extract_removed_defs_from_hunk(hunk: RawDiffHunk, ctx_cache: _SourceContextCache) -> list[_SymbolDef]:
    """提取一条已批准差异块删除行所移除的方法/类/字段/Mapper/配置定义（用于 P1-01 前增后删净增量核算）。"""
    removed_numbered = _iter_removed_lines_with_lineno(hunk)
    if not removed_numbered or hunk.revision <= 1:
        return []
    return _extract_defs_from_numbered_lines(
        hunk=hunk,
        numbered_lines=removed_numbered,
        source_rev=hunk.revision - 1,
        ctx_cache=ctx_cache,
        allow_missing_source=True,
    )


def _resolve_java_receiver_package(
    receiver_type: str,
    jmodel: _JavaFileModel | None,
    target_index: _TargetIndex,
) -> str:
    if not receiver_type:
        return ''
    pkg_inline, simple_recv, _dims = _split_java_type_parts(receiver_type)
    if pkg_inline:
        return pkg_inline
    if jmodel is None:
        return ''
    if simple_recv in jmodel.imports:
        full = jmodel.imports[simple_recv]
        return full.rsplit('.', 1)[0] if '.' in full else ''
    # 同包或同文件类
    if any(c.name == simple_recv for c in jmodel.classes):
        return jmodel.package_name
    if jmodel.package_name and target_index.has_java_class(simple_recv, jmodel.package_name):
        return jmodel.package_name
    # 通配符 import（仅在唯一匹配单个已知包时解析）
    matched_pkgs = [
        pkg for pkg in jmodel.wildcard_imports
        if target_index.has_java_class(simple_recv, pkg)
    ]
    if len(matched_pkgs) == 1:
        return matched_pkgs[0]
    # 若目标仅存在唯一包下的该类，默认使用同包（跨包同名类将在 check_java_method 中标为 ambiguous）
    return jmodel.package_name if not target_index.java_classes.get(simple_recv) else ''


def _resolve_java_receiver_type(
    receiver: str,
    *,
    cls_info: _JavaClassInfo | None,
    m_info: _JavaMethodInfo | None,
    jmodel: _JavaFileModel | None,
    line_before_receiver: str,
) -> tuple[str, bool, str]:
    if line_before_receiver.rstrip().endswith((')', ']', '.')):
        return '', False, f'链式调用表达式 `{receiver}` 无法静态确认接收者类型'
    if not receiver or receiver == 'this':
        if cls_info is not None:
            return cls_info.name, True, ''
        return '', False, '无法定位当前调用所属类'
    if receiver == 'super':
        if cls_info is not None and cls_info.superclass:
            return cls_info.superclass, True, ''
        return '', False, '无法确定 super 对应父类'
    if m_info is not None and receiver in m_info.local_vars:
        ltype = m_info.local_vars[receiver]
        if ltype:
            return ltype, True, ''
        return '', False, f'局部变量 `{receiver}` 使用类型推断（var），无法静态确认类型'
    if m_info is not None and receiver in m_info.param_names:
        ptype = m_info.param_names[receiver]
        if ptype:
            return ptype, True, ''
        return '', False, f'方法参数 `{receiver}` 类型无法静态解析'
    if cls_info is not None and receiver in cls_info.fields:
        ftype = cls_info.fields[receiver].type_name
        if ftype:
            return ftype, True, ''
        return '', False, f'类字段 `{receiver}` 类型无法静态解析'
    if receiver[0].isupper():
        return receiver, True, ''
    return '', False, f'调用对象 `{receiver}` 未在当前方法参数/局部变量/类字段中找到声明类型'


def _extract_refs_from_numbered_lines(
    *,
    hunk: RawDiffHunk,
    numbered_lines: list[tuple[int, str]],
    source_rev: int,
    ctx_cache: _SourceContextCache,
    target_index: _TargetIndex,
    allow_missing_source: bool = False,
) -> list[_SymbolRef]:
    refs: list[_SymbolRef] = []
    rel = hunk.relative_path
    ext = os.path.splitext(rel)[1].lower()
    if not numbered_lines:
        return refs

    seen: set[tuple] = set()

    def _add(ref: _SymbolRef) -> None:
        key = (
            ref.name, ref.kind, ref.receiver_package, ref.receiver_type,
            ref.arg_count, ref.arg_types, ref.enclosing_class, ref.enclosing_method, ref.namespace,
        )
        if not ref.name or key in seen:
            return
        seen.add(key)
        refs.append(ref)

    if ext == '.java':
        jmodel = ctx_cache.get_java(rel, source_rev, allow_missing=allow_missing_source)
        local_defined_in_hunk = {
            d.name for d in _extract_defs_from_numbered_lines(
                hunk=hunk,
                numbered_lines=numbered_lines,
                source_rev=source_rev,
                ctx_cache=ctx_cache,
                allow_missing_source=allow_missing_source,
            )
        }
        for ln, raw_line in numbered_lines:
            stripped_raw = raw_line.strip()
            if not stripped_raw or stripped_raw.startswith('//') or stripped_raw.startswith('*'):
                continue

            im = _JAVA_IMPORT_RE.match(raw_line)
            if im:
                pkg = im.group(1)
                if any(pkg.startswith(p) for p in _EXTERNAL_PACKAGE_PREFIXES) and not pkg.startswith('java.'):
                    short = pkg.rsplit('.', 1)[-1]
                    if short != '*':
                        _add(_SymbolRef(
                            name=short, kind='external_import', revision=hunk.revision,
                            relative_path=rel, hunk_id=hunk.hunk_id, full_import=pkg,
                        ))
                continue

            for m in _SPRING_VALUE_RE.finditer(raw_line):
                _add(_SymbolRef(
                    name=m.group(1), kind='config', revision=hunk.revision,
                    relative_path=rel, hunk_id=hunk.hunk_id,
                ))
            for m in _GET_PROP_RE.finditer(raw_line):
                _add(_SymbolRef(
                    name=m.group(1), kind='config', revision=hunk.revision,
                    relative_path=rel, hunk_id=hunk.hunk_id,
                ))

            clean_line = _strip_java_comments_and_strings(raw_line)
            if not clean_line.strip():
                continue

            no_ann = re.sub(r'@[A-Za-z0-9_$.]+(?:\s*\([^)]*\))?', ' ', clean_line)
            if _JAVA_METHOD_SIG_RE.match(no_ann):
                continue

            cls_info, m_info = jmodel.find_scope_at_line(ln) if jmodel is not None else (None, None)
            cls_name = cls_info.name if cls_info else ''
            pkg_name = cls_info.package_name if cls_info else (jmodel.package_name if jmodel else '')
            method_scope = m_info.scope_key if m_info else ''

            for m in _JAVA_NEW_RE.finditer(clean_line):
                cname = m.group(1)
                if cname not in local_defined_in_hunk and cname not in _JAVA_PRIMITIVES_AND_JDK:
                    c_pkg = _resolve_java_receiver_package(cname, jmodel, target_index)
                    _add(_SymbolRef(
                        name=cname, kind='class', revision=hunk.revision,
                        relative_path=rel, hunk_id=hunk.hunk_id,
                        receiver_package=c_pkg,
                        enclosing_class=cls_name, package_name=pkg_name,
                        enclosing_method=method_scope,
                    ))

            for m in _JAVA_CALL_RE.finditer(clean_line):
                receiver = m.group(1) or ''
                mname = m.group(2)
                if mname in _JAVA_KEYWORDS or mname in _COMMON_STDLIB_METHODS or mname in local_defined_in_hunk:
                    continue
                open_paren_idx = m.end() - 1
                arg_exprs = _extract_call_arg_exprs(raw_line, open_paren_idx)
                arg_count = len(arg_exprs) if arg_exprs is not None else None
                arg_types = (
                    tuple(_infer_java_arg_type(ae, cls_info=cls_info, m_info=m_info, jmodel=jmodel) for ae in arg_exprs)
                    if arg_exprs is not None
                    else ()
                )
                before_str = clean_line[:m.start()]
                raw_recv_type, reliable, reason = _resolve_java_receiver_type(
                    receiver,
                    cls_info=cls_info,
                    m_info=m_info,
                    jmodel=jmodel,
                    line_before_receiver=before_str,
                )
                recv_pkg = _resolve_java_receiver_package(raw_recv_type, jmodel, target_index) if raw_recv_type else ''
                _rp, recv_type, _rdims = _split_java_type_parts(raw_recv_type)
                if recv_type in _JAVA_PRIMITIVES_AND_JDK:
                    continue
                if arg_count is None and reliable:
                    reliable = False
                    reason = f'调用 `{mname}(...)` 跨多行，无法可靠确定参数个数与类型'
                _add(_SymbolRef(
                    name=mname, kind='method', revision=hunk.revision,
                    relative_path=rel, hunk_id=hunk.hunk_id,
                    receiver=receiver, receiver_type=recv_type, receiver_package=recv_pkg,
                    arg_count=arg_count, arg_types=arg_types,
                    enclosing_class=cls_name, package_name=pkg_name,
                    enclosing_method=method_scope,
                    binding_reliable=reliable, unreliable_reason=reason,
                ))

            if m_info is not None:
                for tm in re.finditer(r'(?<![.\w$])([a-z_$][A-Za-z0-9_$]{1,})\b(?!\s*\()', clean_line):
                    tok = tm.group(1)
                    if (
                        tok in _JAVA_KEYWORDS
                        or tok in _COMMON_STDLIB_METHODS
                        or tok in local_defined_in_hunk
                        or tok in m_info.param_names
                        or (cls_info is not None and tok in cls_info.fields)
                    ):
                        continue
                    _add(_SymbolRef(
                        name=tok, kind='local', revision=hunk.revision,
                        relative_path=rel, hunk_id=hunk.hunk_id,
                        enclosing_class=cls_name, package_name=pkg_name,
                        enclosing_method=method_scope, binding_reliable=bool(method_scope),
                    ))
    elif ext == '.py':
        pmodel = ctx_cache.get_python(rel, source_rev, allow_missing=allow_missing_source)
        local_defined_in_hunk = {
            d.name for d in _extract_defs_from_numbered_lines(
                hunk=hunk,
                numbered_lines=numbered_lines,
                source_rev=source_rev,
                ctx_cache=ctx_cache,
                allow_missing_source=allow_missing_source,
            )
        }
        for ln, raw_line in numbered_lines:
            stripped = raw_line.strip()
            if not stripped or stripped.startswith('#') or stripped.startswith(('def ', 'async def ', 'class ')):
                continue
            owner_cls, fn = pmodel.find_scope_at_line(ln) if pmodel is not None else ('', None)
            method_scope = fn.name if fn else ''
            for m in _PY_CALL_RE.finditer(raw_line):
                receiver = m.group(1) or ''
                fn_name = m.group(2)
                if fn_name in _COMMON_STDLIB_METHODS or fn_name in local_defined_in_hunk:
                    continue
                arg_exprs = _extract_call_arg_exprs(raw_line, m.end() - 1)
                arg_count = len(arg_exprs) if arg_exprs is not None else None
                recv_type = owner_cls if receiver in ('self', 'cls') else ''
                _add(_SymbolRef(
                    name=fn_name, kind='method', revision=hunk.revision,
                    relative_path=rel, hunk_id=hunk.hunk_id,
                    receiver=receiver, receiver_type=recv_type, arg_count=arg_count,
                    enclosing_class=owner_cls, enclosing_method=method_scope,
                    binding_reliable=(not receiver or receiver in ('self', 'cls')),
                    unreliable_reason=('Python 动态对象调用无法静态确认接收者类型' if receiver and receiver not in ('self', 'cls') else ''),
                ))
            if fn is not None:
                for tm in re.finditer(r'(?<![.\w])([a-z_][A-Za-z0-9_]{1,})\b(?!\s*\()', raw_line):
                    tok = tm.group(1)
                    if (
                        tok in _COMMON_STDLIB_METHODS
                        or tok in local_defined_in_hunk
                        or tok in fn.params
                        or tok in ('return', 'True', 'False', 'None', 'self', 'and', 'not', 'from', 'import', 'pass', 'else', 'elif', 'with', 'raise', 'yield', 'in', 'is', 'or', 'if', 'for', 'while')
                    ):
                        continue
                    _add(_SymbolRef(
                        name=tok, kind='local', revision=hunk.revision,
                        relative_path=rel, hunk_id=hunk.hunk_id,
                        enclosing_class=owner_cls, enclosing_method=method_scope,
                    ))
    elif ext == '.xml':
        file_ns = ctx_cache.get_xml_namespace(rel, source_rev, allow_missing=allow_missing_source)
        added_text = '\n'.join(line for _ln, line in numbered_lines)
        for pattern in (_XML_REFID_RE, _XML_RESULTMAP_RE):
            for m in pattern.finditer(added_text):
                raw_ref = m.group(1).strip()
                if not raw_ref:
                    continue
                if '.' in raw_ref:
                    ref_ns, ref_id = raw_ref.rsplit('.', 1)
                    reliable = True
                    reason = ''
                elif file_ns:
                    ref_ns, ref_id = file_ns, raw_ref
                    reliable = True
                    reason = ''
                else:
                    ref_ns, ref_id = '', raw_ref
                    reliable = False
                    reason = f'无法确定 Mapper XML `{rel}` 的 namespace，无法精确绑定语句 `{raw_ref}`'
                _add(_SymbolRef(
                    name=ref_id, kind='mapper', revision=hunk.revision,
                    relative_path=rel, hunk_id=hunk.hunk_id,
                    namespace=ref_ns, binding_reliable=reliable, unreliable_reason=reason,
                ))

    return refs


def _extract_refs_from_hunk(
    hunk: RawDiffHunk,
    ctx_cache: _SourceContextCache,
    target_index: _TargetIndex,
) -> list[_SymbolRef]:
    return _extract_refs_from_numbered_lines(
        hunk=hunk,
        numbered_lines=_iter_added_lines_with_lineno(hunk),
        source_rev=hunk.revision,
        ctx_cache=ctx_cache,
        target_index=target_index,
        allow_missing_source=(hunk.file_action == 'D'),
    )


def _extract_removed_refs_from_hunk(
    hunk: RawDiffHunk,
    ctx_cache: _SourceContextCache,
    target_index: _TargetIndex,
) -> list[_SymbolRef]:
    """提取被后续已批准差异块删除的引用（用于抵消前序版本新增后又被后序版本一起删除的调用）。"""
    removed_numbered = _iter_removed_lines_with_lineno(hunk)
    if not removed_numbered or hunk.revision <= 1:
        return []
    return _extract_refs_from_numbered_lines(
        hunk=hunk,
        numbered_lines=removed_numbered,
        source_rev=hunk.revision - 1,
        ctx_cache=ctx_cache,
        target_index=target_index,
        allow_missing_source=True,
    )


def _ref_cancel_key(ref: _SymbolRef) -> tuple:
    """严格抵消键：必须同时核对文件、所属类、所属方法作用域、完整参数类型与接收者包/类型。"""
    return (
        ref.relative_path,
        ref.enclosing_class,
        ref.enclosing_method,
        ref.kind,
        ref.name,
        ref.receiver_type,
        ref.receiver_package,
        ref.arg_count,
        ref.arg_types,
        ref.namespace,
    )


def _ref_eligible_for_cancellation(ref: _SymbolRef) -> bool:
    """无法可靠确定所属方法、绑定关系或参数类型（含空字符串/None）时，严禁直接抵消存留调用（P1-02 / P1-04）。"""
    if not ref.binding_reliable:
        return False
    if ref.kind == 'method':
        if not ref.enclosing_method:
            return False
        if ref.arg_count is not None and ref.arg_count > 0:
            if len(ref.arg_types) != ref.arg_count or any(not str(t or '').strip() for t in ref.arg_types):
                return False
    elif ref.kind == 'local':
        if not ref.enclosing_method:
            return False
    return True


def _count_matching_refs_in_simulated_java(
    *,
    sim_text: str,
    rel_path: str,
    target_ref: _SymbolRef,
    target_index: _TargetIndex,
    sim_model_cache: dict[str, _JavaFileModel | None],
) -> int | None:
    """解析最终内存模拟态 Java 文件，统计所属方法内与 `target_ref` 同签名的存留调用次数。"""
    if rel_path not in sim_model_cache:
        jm = _parse_java_file(sim_text, rel_path)
        sim_model_cache[rel_path] = None if jm.parse_error else jm
    jm = sim_model_cache[rel_path]
    if jm is None:
        return None
    target_method = None
    for cls in jm.classes:
        if target_ref.enclosing_class and cls.name != target_ref.enclosing_class:
            continue
        for m in cls.methods:
            if m.scope_key == target_ref.enclosing_method:
                target_method = (cls, m)
                break
        if target_method is not None:
            break
    if target_method is None:
        return 0
    cls_info, m_info = target_method
    lines = sim_text.splitlines()
    target_key = _ref_cancel_key(target_ref)
    count = 0
    for ln in range(max(1, m_info.start_line + 1), min(len(lines), m_info.end_line) + 1):
        raw_line = lines[ln - 1]
        clean_line = _strip_java_comments_and_strings(raw_line)
        if not clean_line.strip():
            continue
        for cm in _JAVA_CALL_RE.finditer(clean_line):
            m_name = cm.group(2)
            if m_name != target_ref.name:
                continue
            recv = cm.group(1) or ''
            arg_exprs = _extract_call_arg_exprs(raw_line, cm.end() - 1)
            arg_count = len(arg_exprs) if arg_exprs is not None else None
            if target_ref.arg_count is not None and arg_count != target_ref.arg_count:
                continue
            arg_types = (
                tuple(_infer_java_arg_type(ae, cls_info=cls_info, m_info=m_info, jmodel=jm) for ae in arg_exprs)
                if arg_exprs is not None
                else ()
            )
            before_str = clean_line[:cm.start()]
            raw_recv_type, _rel, _rsn = _resolve_java_receiver_type(
                recv,
                cls_info=cls_info,
                m_info=m_info,
                jmodel=jm,
                line_before_receiver=before_str,
            )
            recv_pkg = _resolve_java_receiver_package(raw_recv_type, jm, target_index) if raw_recv_type else ''
            _rp, recv_type, _rdims = _split_java_type_parts(raw_recv_type)
            cand_key = (
                rel_path,
                cls_info.name,
                m_info.scope_key,
                'method',
                m_name,
                recv_type,
                recv_pkg,
                arg_count,
                arg_types,
                '',
            )
            if cand_key == target_key:
                count += 1
    return count


def _owner_matches_hierarchy(
    ref: _SymbolRef,
    owner_class: str,
    owner_package: str,
    target_index: _TargetIndex,
) -> tuple[bool, bool, str]:
    """按实际声明类及其包路径核对方法归属（支持跨包继承，同时阻止同名不同包父类误匹配）。"""
    if not ref.receiver_type or not owner_class:
        if ref.receiver_package and owner_package and ref.receiver_package != owner_package:
            return False, False, ''
        return True, True, ''

    owners, amb_names = target_index.resolve_owner_hierarchy(ref.receiver_type, ref.receiver_package)
    saw_partial_pkg_match = False
    for o_name, o_pkg in owners:
        if o_name != owner_class:
            continue
        if o_pkg and owner_package:
            if o_pkg == owner_package:
                return True, True, ''
            continue
        saw_partial_pkg_match = True

    if saw_partial_pkg_match:
        distinct_pkgs = {c.package_name for c in target_index.java_classes.get(owner_class, ()) if c.package_name}
        if len(distinct_pkgs) > 1:
            return True, False, f'类 `{owner_class}` 存在跨包同名定义且包路径未完全确定，降级为疑似依赖交人工核实'
        return True, True, ''

    if owner_class in amb_names:
        return True, False, f'父类/接口 `{owner_class}` 存在跨包同名歧义，无法唯一确定继承目标，降级为疑似依赖交人工核实'
    return False, False, ''


def _method_visibility_allows_ref(
    ref: _SymbolRef,
    visibility: str,
    owner_class: str,
    owner_package: str,
    target_index: _TargetIndex,
    *,
    is_static: bool = False,
) -> tuple[bool, bool, str]:
    """统一复用 `_TargetIndex.check_method_visibility` 核对方法访问权限（public / private / protected / package）。

    返回 `(allowed, reliable, reason)`；不可访问的方法绝不可被认定为满足依赖，无法确认时降级为疑似依赖。
    """
    status, reason = target_index.check_method_visibility(
        visibility=visibility,
        is_static=is_static,
        declaring_class=owner_class,
        declaring_package=owner_package,
        caller_class=ref.enclosing_class,
        caller_package=ref.package_name,
        receiver_class=ref.receiver_type,
        receiver_package=ref.receiver_package,
        receiver_expr=ref.receiver,
    )
    if status == 'allowed':
        return True, True, ''
    if status == 'ambiguous':
        return True, False, reason
    return False, False, ''


_JAVA_HIERARCHY_CHANGE_RE = re.compile(
    r'\b(?:class|interface|enum|record|extends|implements|import|package)\b'
)


def _overlay_simulated_java_files(
    base_index: _TargetIndex,
    simulated_files: dict[str, str] | None,
    *,
    approved_hunks: list[RawDiffHunk],
) -> tuple[_TargetIndex, list[DependencyFinding]]:
    """基于最终内存模拟结果生成非破坏性的有效符号/继承索引副本，不修改续查缓存中的原始 INT 索引。"""
    sim_texts: dict[str, str] = {}
    for p, txt in (simulated_files or {}).items():
        norm_p = str(p or '').replace('\\', '/').lstrip('/')
        if norm_p.lower().endswith('.java') and txt is not None:
            sim_texts[norm_p] = txt

    unsimulated_hierarchy_paths: set[str] = set()
    for hunk in approved_hunks:
        norm_p = hunk.relative_path.replace('\\', '/').lstrip('/')
        if not norm_p.lower().endswith('.java') or norm_p in sim_texts:
            continue
        if any(_JAVA_HIERARCHY_CHANGE_RE.search(line) for line in (*hunk.added_lines, *hunk.removed_lines)):
            unsimulated_hierarchy_paths.add(norm_p)

    if not sim_texts and not unsimulated_hierarchy_paths:
        return base_index, []

    eff = _TargetIndex(
        java_classes={k: list(v) for k, v in base_index.java_classes.items()},
        java_files=dict(base_index.java_files),
        py_files=base_index.py_files,
        py_functions=base_index.py_functions,
        py_classes=base_index.py_classes,
        defined_configs=base_index.defined_configs,
        defined_mappers=base_index.defined_mappers,
        mapper_ids_by_file=base_index.mapper_ids_by_file,
        files_scanned=base_index.files_scanned,
        files_skipped=base_index.files_skipped,
        skipped_paths=set(base_index.skipped_paths),
        permanent_gaps=list(base_index.permanent_gaps),
        batch_gaps=list(base_index.batch_gaps),
    )
    overlay_gaps: list[DependencyFinding] = []

    def _remove_file_classes(norm_path: str) -> None:
        empty_keys: list[str] = []
        for cname, clist in eff.java_classes.items():
            kept = [c for c in clist if c.relative_path.replace('\\', '/').lstrip('/') != norm_path]
            if kept:
                eff.java_classes[cname] = kept
            else:
                empty_keys.append(cname)
        for k in empty_keys:
            eff.java_classes.pop(k, None)
        eff.java_files.pop(norm_path, None)

    for norm_p, sim_text in sim_texts.items():
        _remove_file_classes(norm_p)
        if not sim_text.strip():
            continue
        jmodel = _parse_java_file(sim_text, norm_p)
        eff.java_files[norm_p] = jmodel
        if jmodel.parse_error:
            eff.skipped_paths.add(norm_p)
            gap = DependencyFinding(
                finding_id=f'gap:sim_java_parse:{norm_p}',
                grade='coverage_gap',
                symbol='',
                revision=0,
                relative_path=norm_p,
                category='scan_gap',
                message=f'模拟合并后的 Java 文件 `{norm_p}` 解析失败，无法确认最终类继承/导入关系：{jmodel.parse_error}',
            )
            eff.batch_gaps.append(gap)
            overlay_gaps.append(gap)
            continue
        for cls_info in jmodel.classes:
            eff.java_classes.setdefault(cls_info.name, []).append(cls_info)

    for norm_p in sorted(unsimulated_hierarchy_paths):
        _remove_file_classes(norm_p)
        eff.skipped_paths.add(norm_p)
        gap = DependencyFinding(
            finding_id=f'gap:sim_java_hierarchy_missing:{norm_p}',
            grade='coverage_gap',
            symbol='',
            revision=0,
            relative_path=norm_p,
            category='scan_gap',
            message=f'已批准变更涉及 `{norm_p}` 的类声明/继承/导入调整，但未能生成最终模拟内容，相关依赖已降级为待人工核实。',
        )
        eff.batch_gaps.append(gap)
        overlay_gaps.append(gap)

    return eff, overlay_gaps


def _def_satisfies_ref(
    ref: _SymbolRef,
    d: _SymbolDef,
    target_index: _TargetIndex,
    *,
    require_definite_types: bool = False,
) -> bool:
    if d.name != ref.name:
        return False
    if ref.kind == 'config':
        return d.kind == 'config'
    if ref.kind == 'mapper':
        return d.kind == 'mapper' and d.namespace == ref.namespace
    if ref.kind == 'class':
        if d.kind != 'class':
            return False
        if ref.receiver_package and d.package_name and ref.receiver_package != d.package_name:
            return False
        return True
    if ref.kind == 'local':
        return (
            d.kind == 'local'
            and d.relative_path == ref.relative_path
            and d.owner_class == ref.enclosing_class
            and d.enclosing_method == ref.enclosing_method
        )
    if ref.kind == 'method':
        if d.kind != 'method':
            return False
        owner_ok, owner_reliable, _ = _owner_matches_hierarchy(ref, d.owner_class, d.package_name, target_index)
        if not owner_ok:
            return False
        if require_definite_types and not owner_reliable:
            return False
        vis_ok, vis_reliable, _ = _method_visibility_allows_ref(
            ref, d.visibility, d.owner_class, d.package_name, target_index, is_static=d.is_static
        )
        if not vis_ok:
            return False
        if require_definite_types and not vis_reliable:
            return False
        if ref.arg_count is not None and d.param_count is not None:
            if d.is_varargs:
                if ref.arg_count < max(0, d.param_count - 1):
                    return False
            elif d.param_count != ref.arg_count:
                return False
        if ref.arg_types and d.param_types:
            for idx in range(min(len(ref.arg_types), len(d.param_types))):
                comp = target_index.types_compatible(
                    ref.arg_types[idx],
                    d.param_types[idx],
                    actual_context_pkg=ref.package_name,
                    expected_context_pkg=d.package_name,
                )
                if comp == 'mismatch':
                    return False
                # P1-03：验证“依赖已被已批准定义满足”时，unknown 绝不可当作已满足！
                if require_definite_types and comp != 'match':
                    return False
        elif require_definite_types and ref.arg_count and ref.arg_count > 0:
            return False
        return True
    return False


def _approved_defs_satisfy(
    ref: _SymbolRef,
    approved_defs: list[_SymbolDef],
    target_index: _TargetIndex,
) -> bool:
    return any(_def_satisfies_ref(ref, d, target_index, require_definite_types=True) for d in approved_defs)


def _approved_defs_potentially_match(
    ref: _SymbolRef,
    approved_defs: list[_SymbolDef],
    target_index: _TargetIndex,
) -> bool:
    """检查已批准定义中是否存在同签名/同参数个数但类型关系为 unknown 的候选重载。"""
    return any(_def_satisfies_ref(ref, d, target_index, require_definite_types=False) for d in approved_defs)


def _provider_matches_ref(
    ref: _SymbolRef,
    prov: _SymbolDef,
    target_index: _TargetIndex,
) -> tuple[bool, bool, str]:
    if prov.name != ref.name:
        return False, False, ''

    if ref.kind == 'local':
        if prov.kind != 'local' or prov.relative_path != ref.relative_path:
            return False, False, ''
        if not ref.enclosing_method or not prov.enclosing_method:
            return True, False, '无法可靠定位局部变量所属方法，降级为疑似依赖交人工核实'
        if prov.owner_class == ref.enclosing_class and prov.enclosing_method == ref.enclosing_method:
            return True, True, ''
        return False, False, ''

    if ref.kind == 'mapper':
        if prov.kind != 'mapper':
            return False, False, ''
        if not ref.binding_reliable or not prov.namespace:
            return True, False, ref.unreliable_reason or 'MyBatis Mapper namespace 无法可靠确认，降级为疑似依赖'
        return (prov.namespace == ref.namespace), True, ''

    if ref.kind == 'config':
        return (prov.kind == 'config'), True, ''

    if ref.kind == 'class':
        if prov.kind != 'class':
            return False, False, ''
        if ref.receiver_package and prov.package_name and ref.receiver_package != prov.package_name:
            return False, False, ''
        return True, True, ''

    if ref.kind == 'method':
        if prov.kind != 'method':
            return False, False, ''
        if not ref.binding_reliable:
            return True, False, ref.unreliable_reason or '调用绑定关系无法静态确认，降级为疑似依赖'
        owner_ok, owner_reliable, owner_reason = _owner_matches_hierarchy(ref, prov.owner_class, prov.package_name, target_index)
        if not owner_ok:
            return False, False, ''
        if ref.arg_count is not None and prov.param_count is not None:
            if prov.is_varargs:
                if ref.arg_count < max(0, prov.param_count - 1):
                    return False, False, ''
            elif prov.param_count != ref.arg_count:
                return False, False, ''
        # 核对参数类型（区分同参数个数重载与跨包继承；非空实参类型关系为 unknown 时降级为疑似依赖交人工核实）
        has_unknown_type_comp = False
        if ref.arg_types and prov.param_types:
            for idx in range(min(len(ref.arg_types), len(prov.param_types))):
                act_t = str(ref.arg_types[idx] or '').strip()
                comp = target_index.types_compatible(
                    act_t,
                    prov.param_types[idx],
                    actual_context_pkg=ref.package_name,
                    expected_context_pkg=prov.package_name,
                )
                if comp == 'mismatch':
                    return False, False, ''
                if comp == 'unknown' and act_t:
                    has_unknown_type_comp = True
        vis_ok, vis_reliable, vis_reason = _method_visibility_allows_ref(
            ref, prov.visibility, prov.owner_class, prov.package_name, target_index, is_static=prov.is_static
        )
        if not vis_ok:
            return False, False, ''
        if not owner_reliable:
            return True, False, owner_reason
        if not vis_reliable:
            return True, False, vis_reason
        if has_unknown_type_comp:
            return True, False, '实参类型与重载形参的兼容/继承关系无法静态确定，降级为疑似依赖交人工核实'
        return True, True, ''

    return False, False, ''


def analyze_dependencies(
    *,
    source_url: str,
    source_repo_uuid: str,
    source_rel_path: str,
    target_wc_path: str,
    split_assessments: tuple[RevisionSplitAssessment, ...],
    source_log_entries: list[SvnLogEntry] | None = None,
    source_peg_revision: int | None = None,
    max_unselected_revs: int = 80,
    max_target_files: int = 4000,
    max_target_file_bytes: int = 512 * 1024,
    max_source_file_bytes: int = STAGE2_LARGE_FILE_MAX_BYTES,
    timeout_seconds: float = 15.0,
    simulated_files: dict[str, str] | None = None,
    scan_cache: Stage2ScanCache | None = None,
    cancel_token: SvnCancelToken | None = None,
) -> tuple[tuple[DependencyFinding, ...], int, int, int, tuple[str, ...], bool, str]:
    """执行 Stage 2 前置依赖预警（跨版本净增量 + 参数类型/包分辨 + 独立历史 + 大仓可续扫）。

    返回 `(findings, files_scanned, files_skipped, unselected_inspected, coverage_gaps, can_continue, cont_note)`。
    """
    findings: list[DependencyFinding] = []
    coverage_gaps: list[str] = []
    cont_notes: list[str] = []
    can_continue = False

    ordered_assessments = tuple(sorted(split_assessments, key=lambda a: a.revision))
    selected_rev_set = {a.revision for a in ordered_assessments}
    if not selected_rev_set:
        return (), 0, 0, 0, (), False, ''

    if scan_cache is not None and isinstance(scan_cache.source_context_cache, _SourceContextCache):
        ctx_cache = scan_cache.source_context_cache
        ctx_cache._cancel_token = cancel_token
        ctx_cache._max_source_file_bytes = max_source_file_bytes
    else:
        ctx_cache = _SourceContextCache(
            source_url,
            peg_revision=source_peg_revision,
            max_source_file_bytes=max_source_file_bytes,
            cancel_token=cancel_token,
        )
        if scan_cache is not None:
            scan_cache.source_context_cache = ctx_cache

    # 1. 只读建立（或续扫）目标工作副本作用域符号与配置索引
    target_index, can_cont_wc, wc_note = _index_target_workcopy(
        target_wc_path,
        max_files=max_target_files,
        max_file_bytes=max_target_file_bytes,
        timeout_seconds=timeout_seconds,
        scan_cache=scan_cache,
    )
    if can_cont_wc:
        can_continue = True
        if wc_note:
            cont_notes.append(wc_note)
    findings.extend(target_index.gaps)
    coverage_gaps.extend(g.message for g in target_index.gaps)

    # 2. P1-01：按版本升序统一汇总本次所有已选版本的最终净批准增量、净删除定义与跨版本排除定义
    approved_hunks: list[RawDiffHunk] = []
    approved_defs_net: dict[tuple, _SymbolDef] = {}
    net_removed_defs: dict[tuple, _SymbolDef] = {}
    excluded_providers_all: dict[str, list[_SymbolDef]] = {}
    excluded_locals_by_rev: dict[int, dict[str, list[_SymbolDef]]] = {}

    for assessment in ordered_assessments:
        approved_set = set(assessment.approved_hunk_ids)
        excluded_set = set(assessment.excluded_hunk_ids)
        for patch in assessment.files:
            for hunk in patch.hunks:
                if hunk.hunk_id in approved_set:
                    approved_hunks.append(hunk)
                    # 先应用本差异块移除的定义，再应用本差异块新增的定义（精确反映前增后删/改签）
                    for rd in _extract_removed_defs_from_hunk(hunk, ctx_cache):
                        if rd.kind == 'local':
                            continue
                        rkey = rd.identity_key()
                        approved_defs_net.pop(rkey, None)
                        net_removed_defs[rkey] = rd
                    for ad in _extract_defs_from_hunk(hunk, ctx_cache):
                        akey = ad.identity_key()
                        approved_defs_net[akey] = ad
                        net_removed_defs.pop(akey, None)
                elif hunk.hunk_id in excluded_set:
                    for ed in _extract_defs_from_hunk(hunk, ctx_cache):
                        if ed.kind == 'local':
                            rev_map = excluded_locals_by_rev.setdefault(assessment.revision, {})
                            rev_map.setdefault(ed.name, []).append(ed)
                        else:
                            # 跨版本汇总全部被排除的非局部定义（如 r102 排除方法而 r103 调用）
                            excluded_providers_all.setdefault(ed.name, []).append(ed)

    final_approved_defs = list(approved_defs_net.values())
    final_removed_defs = list(net_removed_defs.values())

    # 3. 始终独立查询源分支未选前置提交，支持失败重试（只有完全成功才标完成，绝不因重查让失败缺口消失！）
    max_selected = max(selected_rev_set)
    unselected_providers: dict[str, list[_SymbolDef]] = (
        scan_cache.unselected_providers if scan_cache is not None else {}
    )
    inspected_set: set[int] = (
        scan_cache.unselected_inspected_revs if scan_cache is not None else set()
    )
    failed_revs: set[int] = (
        scan_cache.unselected_failed_revs if scan_cache is not None else set()
    )
    persisted_unsel_gaps: dict[str, DependencyFinding] = (
        scan_cache.unselected_gaps if scan_cache is not None else {}
    )

    need_unselected_scan = (
        scan_cache is None
        or not scan_cache.unselected_complete
        or scan_cache.unselected_log_failed
        or bool(failed_revs)
    )

    if need_unselected_scan:
        start_from = (
            scan_cache.unselected_next_rev
            if (scan_cache is not None and scan_cache.unselected_next_rev is not None)
            else max_selected
        )
        query_limit = int(max_unselected_revs) + len(selected_rev_set) + 2
        fetched_logs: list[SvnLogEntry] = []
        log_query_failed = False

        if source_url and start_from > 0:
            try:
                _info, fetched_logs = get_log(
                    source_url,
                    limit=query_limit,
                    start_revision=start_from,
                    peg_revision=source_peg_revision,
                    stop_on_copy=True,
                    cancel_token=cancel_token,
                )
                persisted_unsel_gaps.pop('gap:unselected_log_failed', None)
                if scan_cache is not None:
                    scan_cache.unselected_log_failed = False
            except CodeMergeSvnError as exc:
                log_query_failed = True
                can_continue = True
                msg = f'读取源分支未选前置历史失败，前置依赖核查不完整（需重试）：{exc}'
                persisted_unsel_gaps['gap:unselected_log_failed'] = DependencyFinding(
                    finding_id='gap:unselected_log_failed',
                    grade='coverage_gap',
                    symbol='',
                    revision=0,
                    relative_path='',
                    category='scan_gap',
                    message=msg,
                )
                if scan_cache is not None:
                    scan_cache.unselected_log_failed = True
                    scan_cache.unselected_complete = False
                cont_notes.append('源分支前置日志读取失败待重试')
                fetched_logs = []
        elif not source_url:
            fetched_logs = list(source_log_entries or [])

        # 始终优先重试此前失败的未选提交，再叠加本批新发现的未选提交
        new_unselected = [
            entry.revision
            for entry in fetched_logs
            if entry.revision < max_selected
            and entry.revision not in selected_rev_set
            and entry.revision not in inspected_set
        ]
        candidate_revs = sorted(set(failed_revs) | set(new_unselected), reverse=True)
        truncated_batch = (
            (not log_query_failed)
            and ((len(candidate_revs) > max_unselected_revs) or (len(fetched_logs) >= query_limit))
        )
        to_inspect = candidate_revs[:max_unselected_revs]

        for urev in to_inspect:
            urev_failed = False
            rev_gap_prefix = f'gap:unsel:r{urev}:'
            # 先清除上一轮该版本的旧失败记录，仅在本次全部成功后再标记完成
            for old_k in [k for k in persisted_unsel_gaps if k.startswith(rev_gap_prefix)]:
                persisted_unsel_gaps.pop(old_k, None)
            try:
                raw_diff = get_revision_diff_bytes(
                    source_url,
                    urev,
                    peg_revision=source_peg_revision,
                    cancel_token=cancel_token,
                )
                patches = parse_unified_diff_bytes(raw_diff, revision=urev, repo_uuid=source_repo_uuid)
                extracted_defs: list[_SymbolDef] = []
                for patch in patches:
                    if patch.parse_error:
                        urev_failed = True
                        msg = f'解析未选前置提交 r{urev} 差异不完整（{patch.relative_path}）：{patch.parse_error}'
                        gid = f'{rev_gap_prefix}parse:{patch.relative_path}'
                        persisted_unsel_gaps[gid] = DependencyFinding(
                            finding_id=gid,
                            grade='coverage_gap',
                            symbol='',
                            revision=urev,
                            relative_path=patch.relative_path,
                            category='scan_gap',
                            message=msg,
                        )
                        continue
                    for hunk in patch.hunks:
                        for d in _extract_defs_from_hunk(hunk, ctx_cache):
                            if d.kind != 'local':
                                extracted_defs.append(d)
                # P2-02：直接检查该修订在三态源缓存中是否仍存在未消除的读取/解码/解析缺口
                for rev_gap in ctx_cache.gaps_for_revision(urev):
                    urev_failed = True
                    persisted_unsel_gaps[f'{rev_gap_prefix}src:{rev_gap.relative_path}'] = rev_gap

                if not urev_failed:
                    for d in extracted_defs:
                        unselected_providers.setdefault(d.name, []).append(d)
                    inspected_set.add(urev)
                    failed_revs.discard(urev)
                else:
                    failed_revs.add(urev)
                    can_continue = True
            except CodeMergeSvnError as exc:
                urev_failed = True
                failed_revs.add(urev)
                can_continue = True
                msg = f'读取未选前置提交 r{urev} 差异失败（留待重试）：{exc}'
                gid = f'{rev_gap_prefix}diff'
                persisted_unsel_gaps[gid] = DependencyFinding(
                    finding_id=gid,
                    grade='coverage_gap',
                    symbol='',
                    revision=urev,
                    relative_path='',
                    category='scan_gap',
                    message=msg,
                )

        if log_query_failed:
            if scan_cache is not None:
                scan_cache.unselected_complete = False
        elif truncated_batch and fetched_logs:
            can_continue = True
            next_cursor = (min(to_inspect) - 1) if to_inspect else (min(e.revision for e in fetched_logs) - 1)
            if scan_cache is not None:
                scan_cache.unselected_next_rev = next_cursor if next_cursor > 0 else None
                scan_cache.unselected_complete = False
            if next_cursor > 0:
                trunc_msg = (
                    f'源分支未选前置提交超出单批预算（单批上限 {max_unselected_revs} 条，已核查 {len(inspected_set)} 条），'
                    '可点击「继续核查剩余范围」续扫更早历史。'
                )
                persisted_unsel_gaps['gap:unselected_history_truncated'] = DependencyFinding(
                    finding_id='gap:unselected_history_truncated',
                    grade='coverage_gap',
                    symbol='',
                    revision=0,
                    relative_path='',
                    category='scan_gap',
                    message=trunc_msg,
                )
                cont_notes.append(f'源分支 r{next_cursor} 之前未选历史待续扫')
        else:
            persisted_unsel_gaps.pop('gap:unselected_history_truncated', None)
            if failed_revs:
                can_continue = True
                cont_notes.append(f'{len(failed_revs)} 个失败前置提交待重试')
                if scan_cache is not None:
                    scan_cache.unselected_complete = False
            else:
                if scan_cache is not None:
                    scan_cache.unselected_next_rev = None
                    scan_cache.unselected_complete = True

    # 始终将所有尚未消除的未选历史缺口写入报告，绝不因缓存复用而悄悄消失！
    existing_fids = {f.finding_id for f in findings}
    for gap_finding in persisted_unsel_gaps.values():
        if isinstance(gap_finding, DependencyFinding) and gap_finding.finding_id not in existing_fids:
            findings.append(gap_finding)
            coverage_gaps.append(gap_finding.message)
            existing_fids.add(gap_finding.finding_id)

    unselected_inspected = len(inspected_set)

    # 4. P1-02 / R8：先将最终内存模拟态叠加到独立索引副本（同步本次已批准的类声明/extends/implements/import 变更，不污染续查缓存）
    target_index, sim_overlay_gaps = _overlay_simulated_java_files(
        target_index,
        simulated_files,
        approved_hunks=approved_hunks,
    )
    for sg in sim_overlay_gaps:
        if sg.finding_id not in existing_fids:
            findings.append(sg)
            coverage_gaps.append(sg.message)
            existing_fids.add(sg.finding_id)

    # 严格按所属作用域 + 完整参数类型签名 + 最终内存模拟文件存留校验计算存活引用
    # 严禁跨方法、跨重载参数类型或将仍存留的调用错误抵消！
    sim_texts = simulated_files or {}
    sim_java_cache: dict[str, _JavaFileModel | None] = {}
    surviving_ref_pairs: list[tuple[RawDiffHunk, _SymbolRef]] = []
    for hunk in approved_hunks:
        for rem_ref in _extract_removed_refs_from_hunk(hunk, ctx_cache, target_index):
            if not _ref_eligible_for_cancellation(rem_ref):
                continue
            rkey = _ref_cancel_key(rem_ref)
            matching_indices = [
                idx_s
                for idx_s, (_sh, sref) in enumerate(surviving_ref_pairs)
                if _ref_eligible_for_cancellation(sref) and _ref_cancel_key(sref) == rkey
            ]
            if not matching_indices:
                continue
            # 若已有该文件最终内存模拟态，且抵消后该同签名调用计数会归零，则必须核实最终方法中确实已无该调用！
            if len(matching_indices) == 1 and rem_ref.kind == 'method':
                norm_rel = rem_ref.relative_path.replace('\\', '/').lstrip('/')
                sim_txt = sim_texts.get(norm_rel)
                if sim_txt is not None and norm_rel.lower().endswith('.java'):
                    still_present = _count_matching_refs_in_simulated_java(
                        sim_text=sim_txt,
                        rel_path=norm_rel,
                        target_ref=rem_ref,
                        target_index=target_index,
                        sim_model_cache=sim_java_cache,
                    )
                    if still_present is None or still_present > 0:
                        # 最终模拟代码中仍存在该调用（或无法可靠解析确认已消失），禁止抵消！
                        continue
            surviving_ref_pairs.pop(matching_indices[-1])

        for add_ref in _extract_refs_from_hunk(hunk, ctx_cache, target_index):
            surviving_ref_pairs.append((hunk, add_ref))

    emitted_keys: set[tuple] = set()

    def _is_removed_by_selected(ref: _SymbolRef) -> _SymbolDef | None:
        for rd in final_removed_defs:
            if _def_satisfies_ref(ref, rd, target_index):
                return rd
        return None

    def _target_has_ref(ref: _SymbolRef) -> tuple[bool, bool, str]:
        if _is_removed_by_selected(ref) is not None:
            return False, False, ''
        if ref.kind == 'config':
            return target_index.has_config(ref.name), False, ''
        if ref.kind == 'mapper':
            if not ref.binding_reliable:
                return False, True, ref.unreliable_reason
            return target_index.has_mapper(ref.namespace, ref.name), False, ''
        if ref.kind == 'class':
            return (
                target_index.has_java_class(ref.name, ref.receiver_package)
                or (ref.name in target_index.py_classes)
            ), False, ''
        if ref.kind == 'local':
            jfile = target_index.java_files.get(ref.relative_path)
            if jfile is not None:
                for cls in jfile.classes:
                    if ref.enclosing_class and cls.name != ref.enclosing_class:
                        continue
                    for m in cls.methods:
                        if m.scope_key == ref.enclosing_method and (ref.name in m.local_vars or ref.name in m.param_names):
                            return True, False, ''
            pfile = target_index.py_files.get(ref.relative_path)
            if pfile is not None:
                for fn in pfile.functions:
                    if fn.name == ref.enclosing_method and (ref.name in fn.local_vars or ref.name in fn.params):
                        return True, False, ''
            return False, False, ''
        if ref.kind == 'method':
            ext = os.path.splitext(ref.relative_path)[1].lower()
            if ext == '.py':
                if not ref.binding_reliable:
                    return False, True, ref.unreliable_reason
                return target_index.has_py_method(ref.name, ref.arg_count, ref.receiver_type), False, ''
            if not ref.binding_reliable:
                return False, True, ref.unreliable_reason
            res = target_index.check_java_method(
                owner_class=ref.receiver_type,
                owner_package=ref.receiver_package,
                method_name=ref.name,
                arg_count=ref.arg_count,
                arg_types=ref.arg_types,
                caller_class=ref.enclosing_class,
                caller_package=ref.package_name,
                receiver_expr=ref.receiver,
            )
            if res == 'found':
                return True, False, ''
            if res == 'ambiguous':
                return False, True, f'目标类 `{ref.receiver_type}` 存在同名方法或跨包同名类，但参数类型/包绑定无法可靠确认'
            return False, False, ''
        return False, False, ''

    def _format_ref_symbol(ref: _SymbolRef) -> str:
        if ref.kind == 'mapper' and ref.namespace:
            return f'{ref.namespace}.{ref.name}'
        if ref.kind == 'method' and ref.receiver_type:
            if ref.arg_types and all(str(t or '').strip() for t in ref.arg_types):
                disp_types: list[str] = []
                for t in ref.arg_types:
                    pkg_t, simple_t, dims_t = _split_java_type_parts(t)
                    if pkg_t and pkg_t == ref.package_name and len({c.package_name for c in target_index.java_classes.get(simple_t, ()) if c.package_name}) <= 1:
                        disp_types.append(f'{simple_t}{"[]" * dims_t}')
                    else:
                        disp_types.append(t)
                sig = ', '.join(disp_types)
            else:
                sig = f'{ref.arg_count if ref.arg_count is not None else "?"}参'
            return f'{ref.receiver_type}.{ref.name}({sig})'
        return ref.name

    for hunk, ref in surviving_ref_pairs:
        excluded_locals_same_rev = excluded_locals_by_rev.get(hunk.revision, {})
        if True:
            # 4a. P1-01：本次后续已选批准版本删除了该定义（如 r102 新增、r103 删除，或删除了 INT 原有方法但仍被调用）
            removed_def = _is_removed_by_selected(ref)
            if removed_def is not None and ref.kind != 'local':
                if not _approved_defs_satisfy(ref, final_approved_defs, target_index):
                    is_definite = ref.binding_reliable and not target_index.has_scan_gaps
                    grade = 'definite_missing' if is_definite else 'suspected'
                    sym_display = _format_ref_symbol(ref)
                    key = (grade, hunk.revision, sym_display, 'removed_in_selected')
                    if key not in emitted_keys:
                        emitted_keys.add(key)
                        findings.append(DependencyFinding(
                            finding_id=f'dep:rem:r{hunk.revision}:r{removed_def.revision}:{sym_display}',
                            grade=grade,
                            symbol=sym_display,
                            revision=hunk.revision,
                            relative_path=hunk.relative_path,
                            hunk_id=hunk.hunk_id,
                            source_provider_rev=removed_def.revision,
                            source_provider_hunk_id=removed_def.hunk_id,
                            provider_path=removed_def.relative_path,
                            category='removed_in_selected' if is_definite else 'unresolved_unverified',
                            message=(
                                f'r{hunk.revision} 已批准差异块 `{hunk.hunk_id}` 依赖 `{sym_display}`，'
                                f'但该定义在本次已选版本 r{removed_def.revision}（`{removed_def.hunk_id}`）中被删除，最终有效增量缺失该定义，强制拦截。'
                                if is_definite
                                else f'r{hunk.revision} 引用的 `{sym_display}` 在 r{removed_def.revision} 中被删除（绑定或扫描不完整），请人工核实。'
                            ),
                            evidence=(
                                f'引用位置：{hunk.relative_path}（{hunk.hunk_id}）',
                                f'删除位置：r{removed_def.revision} / {removed_def.relative_path}（{removed_def.hunk_id}）',
                            ),
                            requires_human_confirmation=not is_definite,
                        ))
                    continue

            # 4b. P1-01：同版本或跨版本被排除差异块提供了必需定义（局部变量限同版本同方法；非局部覆盖全部 <= hunk.revision 的排除块！）
            excluded_candidates: list[_SymbolDef] = []
            if ref.kind == 'local':
                excluded_candidates = list(excluded_locals_same_rev.get(ref.name, ()))
            elif ref.name in excluded_providers_all:
                excluded_candidates = [
                    p for p in excluded_providers_all[ref.name]
                    if p.revision <= hunk.revision
                ]

            if excluded_candidates:
                matched_excl: list[tuple[_SymbolDef, bool, str]] = []
                for prov in excluded_candidates:
                    ok, reliable, reason = _provider_matches_ref(ref, prov, target_index)
                    if ok:
                        matched_excl.append((prov, reliable, reason))
                if matched_excl:
                    prov, bind_reliable, bind_reason = matched_excl[0]
                    in_approved = _approved_defs_satisfy(ref, final_approved_defs, target_index)
                    approved_uncertain = (not in_approved) and _approved_defs_potentially_match(ref, final_approved_defs, target_index)
                    in_target, target_uncertain, target_reason = _target_has_ref(ref)
                    if not in_approved and not in_target:
                        file_skipped = ref.relative_path in target_index.skipped_paths
                        scan_gap_blocks_definite = file_skipped if ref.kind == 'local' else target_index.has_scan_gaps
                        is_definite = (
                            bind_reliable
                            and not target_uncertain
                            and not approved_uncertain
                            and not scan_gap_blocks_definite
                        )
                        grade = 'definite_missing' if is_definite else 'suspected'
                        sym_display = _format_ref_symbol(ref)
                        key = (grade, hunk.revision, sym_display, 'excluded_hunk', ref.enclosing_method)
                        if key not in emitted_keys:
                            emitted_keys.add(key)
                            scope_note = (
                                f'同版 r{prov.revision}'
                                if prov.revision == hunk.revision
                                else f'已选前置版本 r{prov.revision}'
                            )
                            ev = [
                                f'引用位置：r{hunk.revision} {hunk.relative_path}（{hunk.hunk_id}'
                                + (f'，作用域：{ref.enclosing_class}.{ref.enclosing_method}' if ref.enclosing_method else '')
                                + '）',
                                f'被排除定义：{scope_note} {prov.relative_path}（{prov.hunk_id}，类型：{prov.kind}'
                                + (f'，作用域：{prov.owner_class}.{prov.enclosing_method}' if prov.enclosing_method else '')
                                + '）',
                            ]
                            if not is_definite:
                                approved_reason = (
                                    '本次已批准变更中存在同参数个数重载但实参类型未完全确定，无法确认是否已满足，降级为疑似依赖交人工核实'
                                    if approved_uncertain
                                    else ''
                                )
                                ev.append(bind_reason or target_reason or approved_reason or '目标工作副本扫描存在覆盖缺口，降级为疑似依赖交人工核实')
                            findings.append(DependencyFinding(
                                finding_id=f'dep:excl:r{hunk.revision}:r{prov.revision}:{sym_display}:{ref.enclosing_method or "scope"}',
                                grade=grade,
                                symbol=sym_display,
                                revision=hunk.revision,
                                relative_path=hunk.relative_path,
                                hunk_id=hunk.hunk_id,
                                source_provider_rev=prov.revision,
                                source_provider_hunk_id=prov.hunk_id,
                                provider_path=prov.relative_path,
                                category='excluded_hunk' if is_definite else 'unresolved_unverified',
                                message=(
                                    f'r{hunk.revision} 已批准差异块 `{hunk.hunk_id}` 依赖 `{sym_display}`，'
                                    f'但该定义位于{scope_note}被排除的差异块 `{prov.hunk_id}` 中且目标无其他实现，强制拦截。'
                                    if is_definite
                                    else f'r{hunk.revision} 已批准差异块 `{hunk.hunk_id}` 可能依赖{scope_note}被排除的 `{sym_display}`（绑定或扫描证据不完整），请人工核实。'
                                ),
                                evidence=tuple(ev),
                                requires_human_confirmation=not is_definite,
                            ))
                    continue

            # 4c. 外部第三方包导入 -> 疑似依赖
            if ref.kind == 'external_import':
                if not target_index.has_java_class(ref.name):
                    key = ('suspected', hunk.revision, ref.name, 'external_dependency')
                    if key not in emitted_keys:
                        emitted_keys.add(key)
                        findings.append(DependencyFinding(
                            finding_id=f'dep:ext:r{hunk.revision}:{ref.name}',
                            grade='suspected',
                            symbol=ref.full_import or ref.name,
                            revision=hunk.revision,
                            relative_path=hunk.relative_path,
                            hunk_id=hunk.hunk_id,
                            category='external_dependency',
                            message=(
                                f'r{hunk.revision} 引入外部依赖包 `{ref.full_import or ref.name}`，'
                                '目标工作副本源码中无本地定义，请人工核实目标构建配置/依赖包是否已具备。'
                            ),
                            evidence=(
                                f'导入位置：{hunk.relative_path}（{hunk.hunk_id}）',
                                '证据不足以静态确认外部 JAR/依赖版本，归类为疑似依赖（须人工确认）',
                            ),
                            requires_human_confirmation=True,
                        ))
                continue

            # 4d. 未选源版本提供了匹配定义（核对类、包、参数个数与参数类型、可见性、namespace）
            if ref.kind != 'local' and ref.name in unselected_providers:
                matched_unsel: list[tuple[_SymbolDef, bool, str]] = []
                for prov in unselected_providers[ref.name]:
                    if prov.revision >= hunk.revision:
                        continue
                    ok, reliable, reason = _provider_matches_ref(ref, prov, target_index)
                    if ok:
                        matched_unsel.append((prov, reliable, reason))

                if matched_unsel:
                    prov, bind_reliable, bind_reason = matched_unsel[0]
                    in_approved = _approved_defs_satisfy(ref, final_approved_defs, target_index)
                    approved_uncertain = (not in_approved) and _approved_defs_potentially_match(ref, final_approved_defs, target_index)
                    in_target, target_uncertain, target_reason = _target_has_ref(ref)
                    lombok_desc = (
                        target_index.find_lombok_method(ref.receiver_type, ref.receiver_package, ref.name, ref.arg_count)
                        if ref.kind == 'method'
                        else ''
                    )
                    if not in_approved and not in_target and not lombok_desc:
                        is_definite = (
                            bind_reliable
                            and not target_uncertain
                            and not approved_uncertain
                            and not target_index.has_scan_gaps
                        )
                        grade = 'definite_missing' if is_definite else 'suspected'
                        sym_display = _format_ref_symbol(ref)
                        cat = (
                            ('config_missing' if ref.kind == 'config' else 'unselected_commit')
                            if is_definite
                            else 'unresolved_unverified'
                        )
                        key = (grade, hunk.revision, sym_display, cat)
                        if key not in emitted_keys:
                            emitted_keys.add(key)
                            ev = [
                                f'引用位置：{hunk.relative_path}（{hunk.hunk_id}）',
                                f'缺失定义来源：未选提交 r{prov.revision} / {prov.relative_path}（{prov.hunk_id}）',
                                f'目标核对：已扫描目标工作副本 {target_index.files_scanned} 个文件'
                                + (f'（跳过 {target_index.files_skipped} 个，存在覆盖缺口）' if target_index.has_scan_gaps else '，未发现匹配实现'),
                            ]
                            if not is_definite:
                                approved_reason = (
                                    '本次已批准变更中存在同参数个数重载但实参类型未完全确定，无法确认是否已满足，降级为疑似依赖交人工核实'
                                    if approved_uncertain
                                    else ''
                                )
                                ev.append(
                                    bind_reason
                                    or target_reason
                                    or approved_reason
                                    or '目标扫描存在覆盖缺口，不能仅凭不完整索引判定明确缺失，已降级为疑似依赖'
                                )
                            findings.append(DependencyFinding(
                                finding_id=f'dep:unsel:r{hunk.revision}:r{prov.revision}:{sym_display}',
                                grade=grade,
                                symbol=sym_display,
                                revision=hunk.revision,
                                relative_path=hunk.relative_path,
                                hunk_id=hunk.hunk_id,
                                source_provider_rev=prov.revision,
                                source_provider_hunk_id=prov.hunk_id,
                                provider_path=prov.relative_path,
                                category=cat,
                                message=(
                                    f'r{hunk.revision} 依赖 `{sym_display}`，该定义由未选前置版本 r{prov.revision} 引入且目标工作副本缺失，'
                                    f'强制拦截（请返回日志列表手动补选 r{prov.revision} 后重新预检，程序不会自动补选）。'
                                    if is_definite
                                    else f'r{hunk.revision} 可能依赖未选前置版本 r{prov.revision} 引入的 `{sym_display}`（参数类型/绑定或目标扫描不完整），已降级为疑似依赖请人工核实。'
                                ),
                                evidence=tuple(ev),
                                requires_human_confirmation=not is_definite,
                            ))
                        continue

            # 4e. Lombok 生成方法 -> 疑似依赖
            if ref.kind == 'method' and ref.receiver_type:
                lombok_desc = target_index.find_lombok_method(ref.receiver_type, ref.receiver_package, ref.name, ref.arg_count)
                if lombok_desc:
                    in_target, _, _ = _target_has_ref(ref)
                    if not in_target and not _approved_defs_satisfy(ref, final_approved_defs, target_index):
                        sym_display = f'{ref.receiver_type}.{ref.name}'
                        key = ('suspected', hunk.revision, sym_display, 'lombok_generated')
                        if key not in emitted_keys:
                            emitted_keys.add(key)
                            findings.append(DependencyFinding(
                                finding_id=f'dep:lombok:r{hunk.revision}:{sym_display}',
                                grade='suspected',
                                symbol=sym_display,
                                revision=hunk.revision,
                                relative_path=hunk.relative_path,
                                hunk_id=hunk.hunk_id,
                                category='lombok_generated',
                                message=(
                                    f'r{hunk.revision} 调用的 `{sym_display}()` 疑似由 Lombok 注解自动生成（非显式手写方法），请人工确认字段与注解一致。'
                                ),
                                evidence=(
                                    f'调用位置：{hunk.relative_path}（{hunk.hunk_id}）',
                                    lombok_desc,
                                ),
                                requires_human_confirmation=True,
                            ))
                        continue

            # 4f. Spring @Value / getProperty 外部配置 -> 疑似依赖
            if ref.kind == 'config':
                if not target_index.has_config(ref.name) and not _approved_defs_satisfy(ref, final_approved_defs, target_index):
                    key = ('suspected', hunk.revision, ref.name, 'spring_injection')
                    if key not in emitted_keys:
                        emitted_keys.add(key)
                        findings.append(DependencyFinding(
                            finding_id=f'dep:cfg:r{hunk.revision}:{ref.name}',
                            grade='suspected',
                            symbol=ref.name,
                            revision=hunk.revision,
                            relative_path=hunk.relative_path,
                            hunk_id=hunk.hunk_id,
                            category='spring_injection',
                            message=(
                                f'r{hunk.revision} 引用配置项 `{ref.name}`，目标仓库配置文件中未发现该键（可能由外部配置中心/环境变量提供），请人工核实。'
                            ),
                            evidence=(
                                f'引用位置：{hunk.relative_path}（{hunk.hunk_id}）',
                                '未在未选源提交中发现该配置新增，按外部配置疑似项交人工核实',
                            ),
                            requires_human_confirmation=True,
                        ))

    # P1-06 / P2-02：合并源端读取、解码或结构解析失败登记的全部覆盖缺口；临时读取失败允许续查重试
    if ctx_cache.has_transient_errors:
        can_continue = True
        cont_notes.append('源分支文件读取存在临时失败待重试')
    if ctx_cache.gaps:
        existing_ids = {f.finding_id for f in findings}
        for gap in ctx_cache.gaps:
            if gap.finding_id not in existing_ids:
                findings.append(gap)
                coverage_gaps.append(gap.message)
                existing_ids.add(gap.finding_id)

    return (
        tuple(findings),
        target_index.files_scanned,
        target_index.files_skipped,
        unselected_inspected,
        tuple(coverage_gaps),
        can_continue,
        '；'.join(cont_notes),
    )
