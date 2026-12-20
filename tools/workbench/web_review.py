# -*- coding: utf-8 -*-
"""Advisory checks for Vue setup bindings and explicit local JS/TS named imports."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

from tools.text_file_codec import decode_text_bytes

from .cross_review import CrossFileReview, _display
from .module_paths import PathAliases
from .symbol_index import _IDENTIFIER, _MAX_FILES, _MAX_SOURCE, _SCRIPT, _code_tokens
from .tools_fs import _search_files

EXTENSIONS = frozenset({'.ts', '.tsx', '.js', '.jsx', '.vue'})
_VOID = frozenset('area base br col embed hr img input link meta param source track wbr'.split())


@dataclass
class _Module:
    routes: tuple = ()
    calls: tuple = ()
    exports: set[str] = field(default_factory=set)
    imports: dict[tuple[str, str], int] = field(default_factory=dict)
    setup: set[str] = field(default_factory=set)
    uses: dict[str, int] = field(default_factory=dict)
    members: dict[str, dict[tuple[str, ...], int]] = field(default_factory=dict)
    handlers: dict[str, int] = field(default_factory=dict)
    explicit_setup: bool = True
    wildcard: bool = False


def _script(unit, text, line, setup):
    paths = {}
    bindings = {}
    words, lines, _ = _code_tokens(text, False, line, module_paths=paths)
    words.extend([''] * 5)
    # Props, other component scripts and destructuring may supply additional template names.
    if (not setup or 'defineProps' in words or 'defineModel' in words
            or any(word in {'const', 'let', 'var'} and words[p + 1] in {'{', '['}
                   for p, word in enumerate(words))):
        unit.explicit_setup = False
    depth = 0
    i = 0
    while i < len(lines):
        token = words[i]
        i += 1
        if token == '{':
            depth += 1
        elif token == '}':
            depth -= 1
        elif depth == 0:
            exporting = token == 'export'
            if token == 'import' or exporting:
                type_only = words[i] == 'type'
                j = i + int(type_only)
                if token == 'import' and _IDENTIFIER.fullmatch(words[j]):
                    if setup and not type_only:
                        unit.setup.add(words[j])
                    j += 1
                    j += int(words[j] == ',')
                if words[j] == '*':
                    if exporting:
                        unit.wildcard = True
                    elif setup and words[j + 1] == 'as':
                        unit.setup.add(words[j + 2])
                if words[j] == '{':
                    end = words.index('}', j + 1)
                    source = paths.get(end + 1)
                    j += 1
                    while j < end:
                        if words[j] == ',':
                            j += 1
                            continue
                        typed = words[j] == 'type' and words[j + 1] not in {',', '}', 'as'}
                        j += int(typed)
                        name, local = words[j], words[j]
                        if source and name != 'default' and _IDENTIFIER.fullmatch(name):
                            unit.imports[source, name] = lines[j]
                        if words[j + 1] == 'as':
                            local = words[j + 2]
                            j += 2
                        if exporting:
                            unit.exports.add(local)
                        elif not (type_only or typed):
                            if setup:
                                unit.setup.add(local)
                            if source and _IDENTIFIER.fullmatch(local) and name != 'default':
                                bindings[local] = (source, name) if local not in bindings else None
                        j += 1
                    i = end + 1
                    continue
            start = i if exporting else i - 1
            if words[start] in {'async', 'declare', 'abstract'}:
                start += 1
            kind, name = words[start:start + 2]
            if kind in {'const', 'let', 'var', 'function', 'class', 'enum', 'interface', 'type'} and _IDENTIFIER.fullmatch(name):
                if exporting:
                    unit.exports.add(name)
                if setup and kind not in {'interface', 'type'}:
                    unit.setup.add(name)
    return {name: binding for name, binding in bindings.items() if binding}


class _Template(HTMLParser):
    """Only record root identifiers in Vue expressions, excluding loop and slot locals."""

    def __init__(self, unit):
        super().__init__(convert_charrefs=False)
        self.unit = unit
        self.stack = []

    def expression(self, value, line, locals_):
        words, lines, pairs = _code_tokens(value, False, line)
        if '=>' in words:
            locals_ = set(locals_)
            openings = {end: start for start, end in pairs.items() if words[start] == '('}
            for pos, token in enumerate(words):
                if token == '=>' and pos:
                    start = openings.get(pos - 1)
                    locals_.update(words[start + 1:pos - 1] if start is not None else [words[pos - 1]])
        for i, name in enumerate(words):
            if name in locals_ or not _IDENTIFIER.fullmatch(name):
                continue
            if i and words[i - 1] == '.':
                continue
            if i + 1 < len(words) and words[i + 1] in {':', '=>'}:
                continue
            self.unit.uses.setdefault(name, lines[i])
            pos, chain = i + 1, []
            # Axios response.data, one confirmed Java envelope property, then the DTO field.
            while len(chain) < 3 and pos < len(words):
                pos += int(words[pos] == '?')
                if pos + 1 >= len(words) or words[pos] != '.' or not _IDENTIFIER.fullmatch(words[pos + 1]):
                    break
                chain.append(words[pos + 1])
                if pos + 2 >= len(words) or words[pos + 2] != '(':
                    self.unit.members.setdefault(name, {}).setdefault(tuple(chain), lines[pos + 1])
                pos += 2

    def handle_starttag(self, tag, attrs):
        if not self.stack and tag != 'template':
            return
        locals_ = set(self.stack[-1][1]) if self.stack else set()
        line = self.getpos()[0]
        for key, value in attrs:
            if key == 'v-for' and value:
                parts = re.split(r'\s+(?:of|in)\s+', value, maxsplit=1)
                if len(parts) == 2:
                    self.expression(parts[1], line, locals_)
                    locals_.update(_IDENTIFIER.findall(parts[0]))
            elif key.startswith(('v-slot', '#')) and value:
                locals_.update(_IDENTIFIER.findall(value))
        tag_source = self.get_starttag_text()
        for key, value in attrs:
            if value and key.startswith(('@', ':', 'v-')) and key != 'v-for' and not key.startswith('v-slot'):
                offset = max(0, tag_source.find(value))
                location = line + tag_source.count('\n', 0, offset)
                self.expression(value, location, locals_)
                if key.startswith(('@', 'v-on:')):
                    call = re.fullmatch(r'\s*([^\W\d]\w{0,127})\s*(?:\([^;]*\))?\s*', value)
                    if call and call[1] not in locals_:
                        self.unit.handlers.setdefault(call[1], location)
        if tag not in _VOID:
            self.stack.append((tag, locals_))

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1][0] == tag:
            self.stack.pop()

    def handle_data(self, data):
        if self.stack:
            line, start = self.getpos()[0], 0
            for match in re.finditer(r'\{\{([^{}]*)\}\}', data):
                line += data.count('\n', start, match.start())
                start = match.start()
                self.expression(match[1], line, self.stack[-1][1])


def template_members(text, unit=None):
    unit = unit or _Module()
    parser = _Template(unit)
    parser.feed(text)
    parser.close()
    return unit.members


def _parse(path, raw, *, template=True):
    if raw is None:
        return None
    decoded = decode_text_bytes(raw, max_size=_MAX_SOURCE)
    if not decoded.get('ok') or decoded.get('binary'):
        raise ValueError('unsupported source')
    return parse_module(path, decoded['text'], template=template)


def parse_module(path, text, *, template=True):
    unit = _Module()
    bindings = {}
    if path.lower().endswith('.vue'):
        line, start = 1, 0
        scripts = 0
        for block in _SCRIPT.finditer(text):
            if block[1] is None:
                continue
            setup = bool(re.search(r'\ssetup(?:\s|=|>)', block[0].split('>', 1)[0] + '>', re.I))
            line += text.count('\n', start, block.start(1))
            start = block.start(1)
            scripts += 1
            local = _script(unit, block[1], line, setup)
            bindings = local if scripts == 1 else {}
        if template:
            template_members(text, unit)
    else:
        bindings = _script(unit, text, 1, False)
    if template:
        from .api_review import endpoints
        calls = []
        unit.routes = endpoints(path, text, members=unit.members, bindings=bindings, calls=calls)
        unit.calls = tuple(calls)
    return unit


def _targets(importer, spec, aliases):
    """Return candidate keys only. A specifier from source is never opened directly."""
    if spec.startswith(('./', '../')):
        base = os.path.normpath(os.path.join(os.path.dirname(importer), spec))
    else:
        base = aliases.resolve(importer, spec)
    if not base or base == '..' or base.startswith('..' + os.sep) or os.path.isabs(base):
        return set()
    base = os.path.normcase(base)
    stem, ext = os.path.splitext(base)
    if ext in {'.js', '.jsx'}:
        return {base, stem + ('.ts' if ext == '.js' else '.tsx')}
    if ext in EXTENSIONS:
        return {base}
    return {prefix + suffix for prefix in (base, os.path.join(base, 'index')) for suffix in EXTENSIONS}


def _imports(before, after, aliases, unparsed):
    empty = _Module()
    paths = {os.path.normcase(p): p for p in before.keys() | after.keys()}
    for path, module in after.items():
        if not module:
            continue
        importer_before = before.get(path) or empty
        for (spec, name), line in module.imports.items():
            keys = _targets(path, spec, aliases)
            if not keys.isdisjoint(unparsed):
                continue  # An unparsed sibling may win module resolution.
            candidates = [paths[k] for k in keys if k in paths]
            current = [key for key in candidates if after.get(key)]
            prior = [key for key in candidates if before.get(key)]
            if len(current) > 1 or len(prior) > 1:
                continue
            old = before[prior[0]] if prior else empty
            new = after[current[0]] if current else empty
            if new.wildcard or name in new.exports:
                continue
            if name in old.exports or (current and (spec, name) not in importer_before.imports):
                target = current[0] if current else prior[0]
                yield f'{_display(path)}:{line} 导入了 {name}，请核对 {_display(target)} 的具名导出。'


class WebReview(CrossFileReview):
    label = 'Vue / TypeScript'
    receipt = 'web_review'
    scope = '静态提示，未执行项目代码'
    hint = '导入、导出或模板绑定已变化，请核对引用位置。'
    parse = staticmethod(_parse)

    @staticmethod
    def contract(unit):
        if unit:
            return unit.exports, unit.imports.keys(), unit.setup, unit.uses.keys(), unit.wildcard, unit.calls
        return None

    def compare(self, before, after, index):
        aliases = PathAliases(self)
        removed, targets = set(), set()
        empty = _Module()
        for path, original in before.items():
            old, new = original or empty, after[path] or empty
            for name in sorted((old.setup - new.setup) & new.uses.keys()):
                yield (f'{_display(path)}:{new.uses[name]} 模板仍引用 {name}，'
                       '但本轮已移除或改名对应的 script setup 声明。')
            # Only flag a newly introduced handler when a previously bound handler was
            # removed from the template and its original script declaration still exists.
            displaced = (old.handlers.keys() - new.handlers.keys()) & old.setup & new.setup
            if displaced and new.explicit_setup:
                for name in sorted(new.handlers.keys() - old.handlers.keys() - new.setup - old.setup):
                    yield (f'{_display(path)}:{new.handlers[name]} 模板改用了事件处理函数 {name}，'
                           '未找到对应的 script setup 声明，请核对事件绑定。')
            removed.update(old.exports - new.exports)
            for spec, _ in new.imports.keys() - old.imports.keys():
                targets.update(_targets(path, spec, aliases))
        if not removed and not targets:
            return

        # An export removal needs its consumers. An import-only edit needs just its targets.
        unparsed = set()

        def candidates():
            for rel, path in _search_files(self.workspace, '', self.cancel_cb, extensions=EXTENSIONS):
                key = os.path.normcase(rel)
                if removed or key in targets:
                    if key not in self.changes:
                        unparsed.add(key)
                    yield rel, path

        for rel, raw in self.sources(candidates(), _MAX_FILES, index=index, related=removed if not targets else None):
            try:
                module = _parse(rel, raw, template=False)
            except (ValueError, IndexError):
                self.partial = True
                continue
            before[rel] = after[rel] = module
            unparsed.discard(os.path.normcase(rel))
        yield from _imports(before, after, aliases, unparsed)
