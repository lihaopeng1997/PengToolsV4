# -*- coding: utf-8 -*-
"""Lazy, run-local symbol lookup for programming Workbench searches."""

from __future__ import annotations

import ast
import json
import os
import re
import stat
from xml.parsers import expat

from tools.text_file_codec import decode_text_bytes

EXTENSIONS = frozenset({'.py', '.java', '.js', '.jsx', '.ts', '.tsx', '.vue', '.xml'})
_MAX_SOURCE = 256 * 1024
_MAX_FILES = 2048
_MAX_BYTES = 8 * 1024 * 1024
_MAX_ENTRIES = 100_000
_MAX_MATCHES = 80
_IDENTIFIER = re.compile(r'(?:[^\W\d]|\$)[\w$]{0,127}')
_REFERENCE = 'reference'


def _python_symbols(text):
    # Walk the tree without importing the project or retaining source text.
    pending = [(ast.parse(text), '', 'module')]
    while pending:
        node, owner, scope = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = 'class' if isinstance(node, ast.ClassDef) else ('method' if scope == 'class' else 'function')
            yield node.name, node.lineno, scope, owner
            owner = node.name
        elif scope in {'class', 'module'} and isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    yield target.id, target.lineno, 'variable', owner
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            yield node.id, node.lineno, _REFERENCE, owner
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            yield node.attr, node.end_lineno, _REFERENCE, owner
        elif isinstance(node, ast.alias):
            yield node.name.rsplit('.', 1)[-1], node.lineno, _REFERENCE, owner
        pending.extend((child, owner, scope) for child in ast.iter_child_nodes(node))


def _mapper_declarations(text, *, parameters=None, properties=None, nested=None, columns=None):
    """Only index MyBatis mapper identifiers. Do not load DTDs or expand custom entities."""
    parser = expat.ParserCreate()
    rows = []
    namespace = None
    owner = ''
    statement = None
    result_map = None
    input_types = {}
    parents = []

    def reject(*_):
        raise ValueError('unsupported XML declaration')

    def start(tag, attrs):
        nonlocal namespace, owner, statement, result_map
        parent = parents[-1] if parents else ''
        parents.append(tag)
        if namespace is None:
            if tag != 'mapper':
                namespace = ''
                return
            namespace = attrs.get('namespace', '').strip()
            owner = namespace.rsplit('.', 1)[-1]
            if owner:
                rows.append((owner, parser.CurrentLineNumber, 'mapper', ''))
        if not namespace:
            return
        if parent == 'mapper' and tag in {'resultMap', 'select', 'insert', 'update', 'delete'}:
            target = attrs.get('type' if tag == 'resultMap' else 'parameterType', '').strip()
            name = attrs.get('id', '')
            # A short alias depends on MyBatis configuration and cannot identify a Java type.
            if name and re.fullmatch(r'[\w$]+(?:\.[\w$]+)+', target):
                rows.append((target.rsplit('.', 1)[-1], parser.CurrentLineNumber, _REFERENCE, owner))
                if tag == 'resultMap':
                    result_map = target, name
                else:
                    input_types[name] = target, parser.CurrentLineNumber
        if (properties is not None and result_map and parent == 'resultMap'
                and tag in {'id', 'result', 'association', 'collection'}):
            prop = attrs.get('property', '')
            if _IDENTIFIER.fullmatch(prop):
                key = result_map[0], 'resultMap', result_map[1], prop
                properties[key] = parser.CurrentLineNumber
                column = attrs.get('column', '')
                if columns is not None and tag in {'id', 'result'} and _IDENTIFIER.fullmatch(column):
                    columns[key] = column if key not in columns else ''
        if tag in {'select', 'insert', 'update', 'delete', 'sql', 'resultMap'} and attrs.get('id'):
            rows.append((attrs['id'], parser.CurrentLineNumber, tag, owner))
            if parameters is not None and tag in {'select', 'insert', 'update', 'delete'}:
                statement = attrs['id']
                parameters.setdefault(statement, set())
        # Local bindings, included fragments and vendor variants require SQL expansion.
        if statement and (tag in {'foreach', 'bind', 'include'} or 'databaseId' in attrs):
            parameters[statement] = None
        for key in ('refid', 'resultMap', 'select'):
            if attrs.get(key):
                rows.append((attrs[key].rsplit('.', 1)[-1], parser.CurrentLineNumber, _REFERENCE, owner))

    def end(tag):
        nonlocal statement, result_map
        parents.pop()
        if tag == 'resultMap':
            result_map = None
        if tag in {'select', 'insert', 'update', 'delete'}:
            statement = None

    def placeholders(chunk):
        if statement and parameters[statement] is not None:
            parameters[statement].update(re.findall(r'#\{\s*([^\W\d]\w{0,127})\s*(?=[.,}\[])', chunk))
            if nested is not None:
                for root, prop in re.findall(r'#\{\s*([^\W\d]\w{0,127})\.([^\W\d]\w{0,127})\s*(?=[,}])', chunk):
                    nested.add((statement, root, prop))

    parser.EndElementHandler = end
    if parameters is not None:
        parser.buffer_text = True
        parser.CharacterDataHandler = placeholders
    parser.EntityDeclHandler = reject
    parser.ExternalEntityRefHandler = reject
    parser.StartElementHandler = start
    parser.Parse(text, True)
    if properties is not None and parameters is not None:
        for name, (target, line) in input_types.items():
            for prop in sorted(parameters.get(name) or ()):
                if prop not in {'_parameter', '_databaseId'} and not re.fullmatch(r'param[1-9]\d*', prop):
                    properties[target, 'parameterType', name, prop] = line
    return namespace, rows


# Java and JS-family hits are lexical candidates. Skip comments and literal bodies
# before matching declarations, including declarations spanning multiple lines.
_TOKEN = re.compile(
    r'(?P<skip>//[^\n]*|/\*.*?(?:\*/|\Z)|""".*?(?:"""|\Z)|'
    r'"(?:\\.|[^"\\])*(?:"|\Z)|\x27(?:\\.|[^\x27\\])*(?:\x27|\Z)|'
    r'\x60(?:\\.|[^\x60\\])*(?:\x60|\Z))|[\w$]+|=>|[^\s]', re.S,
)
_SCRIPT = re.compile(r'<!--.*?(?:-->|\Z)|<script\b[^>]*>(.*?)(?:</script\s*>|\Z)', re.I | re.S)
_TYPES = {'class', 'interface', 'enum', 'record'}
_KEYWORDS = {'if', 'else', 'for', 'while', 'switch', 'case', 'catch', 'try', 'super', 'this', 'new',
             'class', 'interface', 'enum', 'public', 'private', 'protected', 'return', 'throw',
             'true', 'false', 'null', 'void', 'function', 'const', 'let', 'var', 'import', 'export'}
_MEMBER_PREFIX = {'{', '}', ';', ',', 'public', 'private', 'protected', 'static', 'abstract',
                  'async', 'get', 'set', 'override', 'readonly', '*'}


def _code_tokens(text, java, first_line=1, *, param_names=None, module_paths=None, include_literals=False):
    tokens, lines = [], []
    line, start = first_line, 0
    pairs, opens, angles = {}, [], []
    for match in _TOKEN.finditer(text):
        if match.lastgroup and (not include_literals or match[0].startswith('/')):
            # Keep only simple annotation identifiers and static module specifiers.
            if (param_names is not None and len(tokens) >= 2 and match[0].startswith('"')
                    and re.fullmatch(r'[\w$-]{1,128}', match[0][1:-1])):
                if tokens[-1] == '(' and tokens[-2] in {'Param', 'JsonProperty', 'JsonAlias'}:
                    param_names[len(tokens) - 1] = match[0][1:-1]
                elif (tokens[-1] == '=' and opens and opens[-1] > 0
                      and tokens[opens[-1] - 1] in {'JsonProperty', 'JsonAlias', 'Mapping'}):
                    param_names[len(tokens) - 1] = match[0][1:-1]
            if (module_paths is not None and tokens and tokens[-1] == 'from'
                    and match[0][:1] in ('"', "'") and match[0][-1] == match[0][0]
                    and re.fullmatch(r'\.\.?/[\w$./ -]{1,240}|[\w$@#~][\w$@#~./-]{0,239}', match[0][1:-1])):
                module_paths[len(tokens) - 1] = match[0][1:-1]
            continue
        word = match[0]
        line += text.count('\n', start, match.start())
        start = match.start()
        if word == '(':
            opens.append(len(tokens))
        elif word == ')' and opens:
            pairs[opens.pop()] = len(tokens)
        elif not java and word == '<':
            angles.append(len(tokens))
        elif not java and word == '>' and angles:
            pairs[angles.pop()] = len(tokens)
        tokens.append(word)
        lines.append(line)
    return tokens, lines, pairs


def _lexical_symbols(text, java, first_line=1):
    tokens, lines, pairs = _code_tokens(text, java, first_line)
    scopes = []
    owner = pending = ''
    tokens.extend(('', '', ''))
    for i, lineno in enumerate(lines):
        name = tokens[i]
        if name == '{':
            scopes.append(owner)
            owner = pending or owner
            pending = ''
            continue
        if name == '}':
            owner = scopes.pop() if scopes else ''
            pending = ''
            continue
        if name == ';':
            pending = ''
            continue
        if name in _KEYWORDS or not _IDENTIFIER.fullmatch(name):
            continue
        prev, following = tokens[i - 1], tokens[i + 1]
        # TypeScript can put generic parameters between a method name and its argument list.
        args = pairs[i + 1] + 1 if following == '<' and i + 1 in pairs else i + 1
        kind = _REFERENCE
        if prev in _TYPES:
            kind = prev
            pending = name
        elif not java and (prev == 'function' or (prev == 'type' and following in {'=', '<'})):
            kind = prev
        elif not java and prev in {'const', 'let', 'var'}:
            kind = 'variable'
            if following == '=':
                value = i + 3 if tokens[i + 2] == 'async' else i + 2
                if tokens[value] == 'function' or tokens[pairs.get(value, value) + 1] == '=>':
                    kind = 'function'
        elif tokens[args] == '(' and args in pairs:
            tail = tokens[pairs[args] + 1]
            if java:
                typed = prev in {'>', ']'} or (
                    _IDENTIFIER.fullmatch(prev) and prev not in {'return', 'new', 'throw', 'yield', 'case'}
                )
                if name == owner and prev in _MEMBER_PREFIX and tail in {'{', 'throws'}:
                    kind = 'constructor'
                elif typed and tail in {'{', ';', 'throws'}:
                    kind = 'method'
            elif prev in _MEMBER_PREFIX and tail in {'{', ':'}:
                kind = 'method'
        yield name, lineno, kind, owner


def _symbols(text, ext):
    if ext == '.py':
        return _python_symbols(text)
    if ext == '.xml':
        return _mapper_declarations(text)[1]
    if ext == '.vue':
        return _vue_symbols(text)
    return _lexical_symbols(text, ext == '.java')


def _vue_symbols(text):
    start, line = 0, 1
    for block in _SCRIPT.finditer(text):
        if block[1] is not None:
            line += text.count('\n', start, block.start(1))
            start = block.start(1)
            yield from _lexical_symbols(block[1], False, line)


class SymbolIndex:
    """One registry owns one bounded cache. Always rediscover paths through the workspace sandbox."""

    def __init__(self):
        self._files = {}
        self._entries = 0

    def invalidate(self, resolved):
        cached = self._files.pop(os.path.normcase(resolved), None)
        if cached:
            self._entries -= cached[1]

    @staticmethod
    def _version(ext, info):
        return ext, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def cached_symbols(self, path, ext, info):
        """Return None on a cache miss. An empty index is a valid hit."""
        cached = self._files.get(os.path.normcase(path))
        if cached and cached[0] == self._version(ext, info):
            return cached[2]
        return None

    def _load(self, path, ext, info):
        cached = self.cached_symbols(path, ext, info)
        if cached is not None:
            return cached, True
        self.invalidate(path)
        with open(path, 'rb') as stream:
            raw = stream.read(info.st_size + 1)
            after = os.fstat(stream.fileno())
        if len(raw) != info.st_size or after.st_mtime_ns != info.st_mtime_ns:
            raise ValueError('file changed during indexing')
        decoded = decode_text_bytes(raw, filename=os.path.basename(path), max_size=_MAX_SOURCE)
        if not decoded.get('ok') or decoded.get('binary'):
            raise ValueError('not text')
        symbols = {}
        count = 0
        for name, line, kind, owner in _symbols(decoded['text'], ext):
            if not _IDENTIFIER.fullmatch(name):
                continue
            symbols.setdefault(name, set()).add((line, kind, owner if _IDENTIFIER.fullmatch(owner) else ''))
            count += 1
        if len(self._files) < _MAX_FILES and self._entries + count <= _MAX_ENTRIES:
            self._files[os.path.normcase(path)] = (self._version(ext, info), count, symbols)
            self._entries += count
        return symbols, False

    def search(self, pattern, mode, candidates, cancel_cb):
        outline = pattern == '*' and mode == 'definitions'
        scope, dot, symbol = pattern.rpartition('.')
        valid_scope = not dot or (mode == 'definitions' and _IDENTIFIER.fullmatch(scope))
        if mode not in ('definitions', 'references') or not valid_scope or not (outline or _IDENTIFIER.fullmatch(symbol)):
            return {'ok': False, 'code': 'INVALID_TOOL_ARGUMENTS',
                    'error': '符号搜索请用单个标识符，definitions 还支持 类名.方法名 或 *。正则搜索请用 text。'}
        matches = []
        files = hits = skipped = size = output_bytes = 0
        truncated = False
        for rel, path in candidates:
            if files + skipped >= _MAX_FILES:
                truncated = True
                break
            try:
                info = os.stat(path)
                if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_SOURCE:
                    skipped += 1
                    continue
                size += info.st_size
                if size > _MAX_BYTES:
                    truncated = True
                    break
                symbols, cached = self._load(path, os.path.splitext(rel)[1].lower(), info)
            except (OSError, ValueError, SyntaxError, RecursionError, expat.ExpatError):
                skipped += 1
                continue
            if cancel_cb and cancel_cb():
                raise InterruptedError
            files += 1
            hits += cached
            names = symbols if outline else (symbol,)
            rows = sorted((line, name, kind, owner) for name in names
                          for line, kind, owner in symbols.get(name, ())
                          if (not scope or owner == scope) and (kind == _REFERENCE) == (mode == 'references'))
            for line, name, kind, owner in rows:
                item = {'file': rel.replace('\\', '/'), 'line': line, 'name': name, 'kind': kind}
                if owner:
                    item['owner'] = owner
                output_bytes += len(json.dumps(item, ensure_ascii=False).encode('utf8')) + 1
                if len(matches) >= _MAX_MATCHES or output_bytes > 16 * 1024:
                    truncated = True
                    break
                matches.append(item)
            if truncated:
                break
        return {
            'ok': True, 'matches': matches, 'truncated': truncated or bool(skipped),
            'symbol_search': {'mode': mode, 'files': files, 'cache_hits': hits, 'skipped': skipped},
        }
