"""Resolve explicit TS/JS/Vite/Vue CLI path mappings without executing code or guessing defaults."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat

from .sandbox import _is_sensitive_credential_file, validate_path

_MAX_CONFIG = 128 * 1024
_JSON_CONFIG_NAMES = ('tsconfig.json', 'jsconfig.json')
_BUNDLER_CONFIG_NAMES = (
    'vite.config.ts',
    'vite.config.js',
    'vite.config.mts',
    'vite.config.mjs',
    'vite.config.cjs',
    'vue.config.js',
    'vue.config.cjs',
    'vue.config.mjs',
)
_JS_STRIP_COMMENTS = re.compile(
    r'("(?:\\.|[^"\\])*"|\x27(?:\\.|[^\x27\\])*\x27|\x60(?:\\.|[^\x60\\])*\x60)'
    r'|//[^\n]*|/\*.*?\*/',
    re.S,
)
_ALIAS_BLOCK_START = re.compile(r'\balias\s*:\s*([\{\[])')
_CHAIN_ALIAS_SET = re.compile(r'\.alias\s*\.set\s*\(')
_CHAIN_NEXT_SET = re.compile(r'\s*\.set\s*\(')
_SAFE_ALIAS_KEY = re.compile(r'[@~#][\w$-]*(?:/\*)?/?|[\w$-]+(?:/\*)?/?')
_QUOTED_LITERAL = re.compile(r'^([\'"])([^\'"{}$\\]+)\1$')
_URL_TO_PATH = re.compile(
    r'^(?:fileURLToPath\s*\(\s*new\s+URL\s*\(\s*([\'"])([^\'"{}$\\]+)\1\s*,\s*import\.meta\.url\s*,?\s*\)\s*,?\s*\)'
    r'|new\s+URL\s*\(\s*([\'"])([^\'"{}$\\]+)\3\s*,\s*import\.meta\.url\s*,?\s*\)\.pathname)$'
)
_RESOLVE_CALL = re.compile(r'^(?:[A-Za-z_$][\w$]*\.)?(?:resolve|join)\s*\((.*)\)$', re.S)


def _config(workspace, rel):
    """Only probe fixed config names in the importer's ancestor directories."""
    ok, path, _ = validate_path(rel, workspace)
    if (not ok or _is_sensitive_credential_file(rel, path)
            or os.path.normcase(path) != os.path.normcase(os.path.join(workspace, rel))):
        raise ValueError('unsafe config')
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None, None
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CONFIG:
        raise ValueError('unsupported config')
    with open(path, 'rb') as stream:
        raw = stream.read(info.st_size + 1)
    if len(raw) != info.st_size:
        raise ValueError('changed config')
    return hashlib.sha256(raw).digest(), raw


def configs_unchanged(workspace, versions):
    # Missing nearer configs also matter: creating one can change the applicable mappings.
    return all(_config(workspace, rel)[0] == version for rel, version in versions.items())


def _local(base, value):
    if not isinstance(value, str) or not re.fullmatch(r'[\w$@#~./ -]{1,256}', value) or value.startswith('/'):
        return ''
    path = os.path.normpath(os.path.join(base, value))
    return '' if path == '..' or path.startswith('..' + os.sep) else path


def _rules(raw, directory):
    from tools.claude_code_import import strip_jsonc

    config = json.loads(strip_jsonc(raw.decode('utf-8-sig')))
    if not isinstance(config, dict):
        return None
    options = config.get('compilerOptions')
    if not isinstance(options, dict) or ('extends' in config and 'baseUrl' not in options):
        return None
    base, paths = _local(directory, options.get('baseUrl', '.')), options.get('paths')
    if not base or not isinstance(paths, dict) or len(paths) > 128:
        return None
    return base, paths


def _strip_js_comments(text: str) -> str:
    return _JS_STRIP_COMMENTS.sub(lambda m: m.group(1) if m.group(1) is not None else ' ', text)


def _match_delimited(text: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    quote = ''
    escaped = False
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if quote:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == quote:
                quote = ''
            continue
        if ch in {'"', "'", '`'}:
            quote = ch
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _split_top_level(text: str, sep: str = ',') -> list[str]:
    parts: list[str] = []
    start = 0
    quote = ''
    escaped = False
    depth_paren = depth_brace = depth_bracket = 0
    for idx, ch in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == quote:
                quote = ''
            continue
        if ch in {'"', "'", '`'}:
            quote = ch
        elif ch == '(':
            depth_paren += 1
        elif ch == ')':
            depth_paren = max(0, depth_paren - 1)
        elif ch == '{':
            depth_brace += 1
        elif ch == '}':
            depth_brace = max(0, depth_brace - 1)
        elif ch == '[':
            depth_bracket += 1
        elif ch == ']':
            depth_bracket = max(0, depth_bracket - 1)
        elif ch == sep and not (depth_paren or depth_brace or depth_bracket):
            parts.append(text[start:idx])
            start = idx + 1
    parts.append(text[start:])
    return parts


def _split_key_value(entry: str) -> tuple[str, str] | None:
    quote = ''
    escaped = False
    depth_paren = depth_brace = depth_bracket = 0
    for idx, ch in enumerate(entry):
        if quote:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == quote:
                quote = ''
            continue
        if ch in {'"', "'", '`'}:
            quote = ch
        elif ch == '(':
            depth_paren += 1
        elif ch == ')':
            depth_paren = max(0, depth_paren - 1)
        elif ch == '{':
            depth_brace += 1
        elif ch == '}':
            depth_brace = max(0, depth_brace - 1)
        elif ch == '[':
            depth_bracket += 1
        elif ch == ']':
            depth_bracket = max(0, depth_bracket - 1)
        elif ch == ':' and not (depth_paren or depth_brace or depth_bracket):
            return entry[:idx].strip(), entry[idx + 1:].strip()
    return None


def _unquote_literal(expr: str) -> str | None:
    m = _QUOTED_LITERAL.match(expr.strip())
    return m.group(2) if m else None


def _extract_static_target(expr: str) -> str | None:
    s = expr.strip().rstrip(';').strip()
    if not s or len(s) > 300:
        return None
    direct = _unquote_literal(s)
    if direct is not None:
        return direct
    m_url = _URL_TO_PATH.match(s)
    if m_url:
        return m_url.group(2) if m_url.group(2) is not None else m_url.group(4)
    m_call = _RESOLVE_CALL.match(s)
    if m_call:
        args = [a.strip() for a in _split_top_level(m_call.group(1), ',') if a.strip()]
        if not args or len(args) > 8:
            return None
        if args[0] in {'__dirname', 'process.cwd()', 'root', 'rootDir'}:
            args = args[1:]
        if not args:
            return None
        segs: list[str] = []
        for arg in args:
            lit = _unquote_literal(arg)
            if lit is None:
                return None
            segs.append(lit)
        return '/'.join(segs)
    return None


def _register_alias_mapping(paths: dict[str, list[str]], base: str, raw_key: str, raw_target: str) -> None:
    key = raw_key.strip()
    if not key or not _SAFE_ALIAS_KEY.fullmatch(key):
        return
    clean_target = raw_target.strip().replace('\\', '/')
    if clean_target.startswith('/'):
        clean_target = clean_target.lstrip('/')
    rel_target = clean_target.rstrip('/') or '.'
    if not _local(base, rel_target):
        return
    if key.endswith('/*'):
        entries = [(key, f'{rel_target}/*')]
    elif key.endswith('/'):
        entries = [(f'{key}*', f'{rel_target}/*')]
    else:
        entries = [(f'{key}/*', f'{rel_target}/*'), (key, rel_target)]
    for pattern, mapped in entries:
        existing = paths.get(pattern)
        if existing is None:
            paths[pattern] = [mapped]
        elif existing != [mapped]:
            # Conflicting alias definitions for the same prefix must be skipped.
            paths[pattern] = []


def _bundler_rules(raw: bytes, directory: str):
    """Extract only static literal alias rules from vite.config.* / vue.config.* without execution."""
    text = _strip_js_comments(raw.decode('utf-8-sig', errors='ignore'))
    base = _local(directory, '.')
    if not base:
        return None
    paths: dict[str, list[str]] = {}

    for match in _ALIAS_BLOCK_START.finditer(text):
        open_ch = match.group(1)
        close_ch = '}' if open_ch == '{' else ']'
        open_idx = match.end() - 1
        close_idx = _match_delimited(text, open_idx, open_ch, close_ch)
        if close_idx <= open_idx:
            continue
        body = text[open_idx + 1:close_idx]
        if open_ch == '{':
            for part in _split_top_level(body, ','):
                kv = _split_key_value(part)
                if not kv:
                    continue
                k_raw, v_raw = kv
                key = _unquote_literal(k_raw)
                if key is None:
                    key = k_raw if re.fullmatch(r'[\w$]+', k_raw) else None
                if not key:
                    continue
                target = _extract_static_target(v_raw)
                if target is not None:
                    _register_alias_mapping(paths, base, key, target)
        else:
            for elem in _split_top_level(body, ','):
                item = elem.strip()
                if not (item.startswith('{') and item.endswith('}')):
                    continue
                find_val = None
                rep_val = None
                for field in _split_top_level(item[1:-1], ','):
                    kv = _split_key_value(field)
                    if not kv:
                        continue
                    fk, fv = kv
                    fk_name = _unquote_literal(fk) or fk
                    if fk_name == 'find':
                        find_val = _unquote_literal(fv)
                    elif fk_name == 'replacement':
                        rep_val = _extract_static_target(fv)
                if find_val and rep_val is not None:
                    _register_alias_mapping(paths, base, find_val, rep_val)

    for match in _CHAIN_ALIAS_SET.finditer(text):
        pos = match.end() - 1
        while pos < len(text) and text[pos] == '(':
            end_idx = _match_delimited(text, pos, '(', ')')
            if end_idx <= pos:
                break
            args = _split_top_level(text[pos + 1:end_idx], ',')
            if len(args) == 2:
                key = _unquote_literal(args[0])
                target = _extract_static_target(args[1])
                if key and target is not None:
                    _register_alias_mapping(paths, base, key, target)
            nxt = _CHAIN_NEXT_SET.match(text, end_idx + 1)
            if not nxt:
                break
            pos = nxt.end() - 1

    if not paths or len(paths) > 128 or not any(paths.values()):
        return None
    return base, paths


class PathAliases:
    """One review's nearest-config lookup. Do not assume unconfigured defaults or baseUrl-only imports."""

    def __init__(self, review):
        self.review = review
        self.scopes = {}

    def _scope(self, directory):
        if directory in self.scopes:
            return self.scopes[directory]
        if len(self.scopes) >= 256 or self.review.cancel_cb and self.review.cancel_cb():
            self.review.partial = True
            return None
        self.scopes[directory] = None
        saw_config = False
        for name in _JSON_CONFIG_NAMES:
            rel = os.path.join(directory, name)
            try:
                version, raw = _config(self.review.workspace, rel)
                evidence = self.review.evidence
                if evidence is not None and evidence.configs.setdefault(rel, version) != version:
                    evidence.complete = False
                if raw is None:
                    continue
                saw_config = True
                parsed = _rules(raw, directory)
                if parsed is not None:
                    self.scopes[directory] = parsed
                    return parsed
            except (OSError, ValueError, RecursionError):
                if self.review.evidence is not None:
                    self.review.evidence.complete = False
                saw_config = True
        for name in _BUNDLER_CONFIG_NAMES:
            rel = os.path.join(directory, name)
            try:
                version, raw = _config(self.review.workspace, rel)
                evidence = self.review.evidence
                if evidence is not None and evidence.configs.setdefault(rel, version) != version:
                    evidence.complete = False
                if raw is None:
                    continue
                saw_config = True
                parsed = _bundler_rules(raw, directory)
                if parsed is not None:
                    self.scopes[directory] = parsed
                    return parsed
            except (OSError, ValueError, RecursionError):
                if self.review.evidence is not None:
                    self.review.evidence.complete = False
                saw_config = True
        if saw_config:
            return None
        if directory:
            self.scopes[directory] = self._scope(os.path.dirname(directory))
        return self.scopes[directory]

    def resolve(self, importer, spec):
        if any(part in {'', '.', '..'} for part in spec.split('/')):
            return ''
        scope = self._scope(os.path.dirname(importer))
        if not scope:
            return ''
        base, paths = scope
        target = paths.get(spec)
        capture = ''
        if spec not in paths:
            # A more specific prefix shadows a broader rule, even if it cannot be resolved.
            best = 0
            for pattern, values in paths.items():
                if pattern.count('*') != 1:
                    continue
                prefix, suffix = pattern.split('*')
                if (not prefix or len(prefix) < best or not spec.startswith(prefix)
                        or not spec.endswith(suffix) or len(spec) <= len(prefix) + len(suffix)):
                    continue
                target = values if len(prefix) > best else None
                best = len(prefix)
                capture = spec[best:len(spec) - len(suffix)]
        if not isinstance(target, list) or len(target) != 1 or not isinstance(target[0], str):
            return ''
        pattern = target[0]
        if pattern.count('*') > 1 or ('*' in pattern and not capture):
            return ''
        return _local(base, pattern.replace('*', capture))
