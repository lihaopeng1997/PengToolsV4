"""Bounded checks for previously matching Spring mappings and browser requests."""

from __future__ import annotations

import hashlib
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from tools.text_file_codec import decode_text_bytes

from .api_fields import controller_types, field_notes, response_reads
from .api_links import Wrapper, consumers, imported_calls, linked_calls, wrapper_for, wrapper_starts
from .cross_review import CrossFileReview, _display
from .java_review import _classes, load_models
from .module_paths import PathAliases
from .sandbox import _file_fingerprint, _is_sensitive_credential_file, validate_path
from .symbol_index import _MAX_FILES, _MAX_SOURCE, _SCRIPT, _code_tokens
from .tools_fs import _search_files
from .web_review import _targets, parse_module

_VERBS = {'GET', 'POST', 'PUT', 'PATCH', 'DELETE'}
_MAPPING = {verb.title() + 'Mapping': verb for verb in _VERBS}
_MAPPING['RequestMapping'] = ''
_CLIENTS = {'axios', 'http', 'request', 'api', '$http'}
_API_SYMBOLS = _CLIENTS | {'fetch', 'Controller', 'RestController'}
_SOURCES = {'.java', '.ts', '.tsx', '.js', '.jsx', '.vue'}
_KEY = re.compile(r'[A-Za-z_][\w.-]{0,79}')


@dataclass(frozen=True)
class _Endpoint:
    verb: str
    path: str
    params: frozenset[str] | None
    line: int = field(compare=False)
    handler: str = field(default='', compare=False)
    body_type: str = ''
    return_type: str = ''
    validated: bool = False
    envelope: str = ''
    body: frozenset[str] | None = None
    nulls: frozenset[str] = frozenset()
    empty: frozenset[str] = frozenset()
    blank: frozenset[str] = frozenset()
    reads: frozenset[str] = frozenset()
    read_lines: tuple[tuple[str, int], ...] = field(default=(), compare=False)
    wrapper: Wrapper | None = None

    @property
    def request_fields(self):
        return self.body, self.nulls, self.empty, self.blank

    def same_payload(self, other):
        if (self.body_type != other.body_type or self.return_type != other.return_type or self.envelope != other.envelope
                or self.validated != other.validated or self.reads != other.reads or self.wrapper != other.wrapper
                or (self.wrapper and self.wrapper.name != other.wrapper.name)):
            return False
        # Changing GET to POST may require an empty object ahead of the options argument.
        return self.request_fields == other.request_fields or (
            self.verb != other.verb and not self.body and not other.body)


def _literal(words):
    if len(words) != 1:
        return None
    value = words[0]
    if len(value) >= 2 and value[0] in '"\x27\x60' and value[-1] == value[0] and '\\' not in value:
        return value[1:-1]
    return None


def _parts(words):
    """Split argument lists or object properties at the current nesting level only."""
    start = depth = 0
    for i, token in enumerate(words):
        if token in ('{', '(', '['):
            depth += 1
        elif token in ('}', ')', ']'):
            depth -= 1
        elif token == ',' and depth == 0:
            yield words[start:i]
            start = i + 1
    if start < len(words):
        yield words[start:]


def _route(path, *, spring):
    if not path.startswith('/') or '//' in path or len(path) > 300:
        return None
    # Only accept a placeholder occupying a whole path segment.
    variable = r'\{[\w-]+\}' if spring else r'\$\{\s*[\w$]+(?:\.[\w$]+)*\s*\}'
    path = re.sub(r'(?<=/)' + variable + r'(?=/|$)', '{}', path)
    if re.fullmatch(r'/(?:[\w.-]+|\{\})?(?:/(?:[\w.-]+|\{\}))*/?', path):
        return path
    return None


def _mapping(name, args):
    path = ''
    verb = _MAPPING[name]
    for part in _parts(args):
        if part[:2] == ['method', '=']:
            if len(part) != 5 or part[2:4] != ['RequestMethod', '.'] or part[4] not in _VERBS:
                return None
            verb = part[4]
        elif part[:2] in (['value', '='], ['path', '=']):
            path = _literal(part[2:])
        elif len(part) == 1:
            path = _literal(part)
        elif part[:1] != ['name']:
            return None  # alternative paths, headers or conditional mappings are ambiguous
    if path is None or not re.fullmatch(r'[\w./{}-]*', path):
        return None
    return verb, path


def _required(words, pairs, start, end):
    params = set()
    for i in range(start, end):
        if words[i:i + 2] != ['@', 'RequestParam']:
            continue
        j = i + 2
        name, optional = None, False
        if j in pairs:
            for part in _parts(words[j + 1:pairs[j]]):
                if part[:1] == ['defaultValue'] or part == ['required', '=', 'false']:
                    optional = True
                elif part[:2] in (['name', '='], ['value', '=']):
                    name = _literal(part[2:])
                    if name is None:
                        return None
                elif len(part) == 1:
                    name = _literal(part)
                    if name is None:
                        return None
                elif part != ['required', '=', 'true']:
                    return None
            j = pairs[j] + 1
        if optional or words[j] == 'Optional':
            continue
        if name is None:
            j += int(words[j] == 'final')
            if words[j + 2] not in {',', ')'} or words[j] in {'Map', 'MultiValueMap'}:
                return None
            name = words[j + 1]
        if not _KEY.fullmatch(name):
            return None
        params.add(name)
    return frozenset(params)


def _spring(text):
    if 'Controller' not in text or 'Mapping' not in text:
        return
    words, lines, pairs = _code_tokens(text, True, include_literals=True)
    words.extend([''] * 5)
    base = ''
    controller = False
    response_body = method_body = False
    mapping = None
    package, imports = '', {}
    depth = i = 0
    while i < len(lines):
        token = words[i]
        if depth == 0 and token in {'package', 'import'}:
            end = words.index(';', i + 1)
            if token == 'package':
                package = ''.join(words[i + 1:end]) + '.'
            elif words[end - 1] != '*' and words[i + 1] != 'static':
                imports[words[end - 1]] = ''.join(words[i + 1:end])
            i = end
        elif token == '@' and depth < 2:
            name = words[i + 1]
            end = pairs.get(i + 2, i + 1)
            if depth == 0 and name in {'Controller', 'RestController'}:
                controller = True
            if name in {'RestController', 'ResponseBody'}:
                if depth == 0:
                    response_body = True
                else:
                    method_body = True
            if name in _MAPPING:
                route = _mapping(name, words[i + 3:end])
                if depth == 0:
                    if not route or route[0]:
                        return
                    base = route[1]
                else:
                    mapping = (route, lines[i]) if route and route[0] else None
            i = end
        elif token == '{':
            mapping = None
            method_body = False
            depth += 1
        elif token == '}':
            depth -= 1
            if not depth:
                return
        elif depth == 1 and controller and mapping and i in pairs:
            (verb, suffix), line = mapping
            combined = base.rstrip('/') + '/' + suffix.lstrip('/') if suffix else base
            path = _route('/' + combined.lstrip('/'), spring=True)
            if path:
                body_type, return_type, validated, envelope = controller_types(
                    words, pairs, i, pairs[i], package, imports, response_body=response_body or method_body,
                )
                yield _Endpoint(verb, path, _required(words, pairs, i + 1, pairs[i]), line,
                                words[i - 1], body_type, return_type, validated, envelope)
            mapping = None
            method_body = False
            i = pairs[i]
        i += 1


def _object(words):
    if not words or words[0] != '{' or words[-1] != '}':
        return None
    result = {}
    for part in _parts(words[1:-1]):
        if not part:
            continue
        key = _literal(part[:1]) or part[0]
        if not _KEY.fullmatch(key) or (len(part) > 1 and part[1] != ':') or key in result:
            return None
        result[key] = part[2:] if len(part) > 1 else part
    return result


def _payload_fields(words):
    values = _object(words)
    if values is None:
        return None
    return (frozenset(values), frozenset(k for k, v in values.items() if v == ['null']),
            frozenset(k for k, v in values.items() if _literal(v) == ''),
            frozenset(k for k, v in values.items() if (_literal(v) or '').isspace()))


def _requests(text, first_line, members=None, *, body_tokens=None, bindings=None, calls=None):
    if not bindings and not any(word in text for word in (*_CLIENTS, 'fetch')):
        return
    words, lines, pairs = _code_tokens(text, False, first_line, include_literals=True)
    words.extend([''] * 5)
    if bindings and calls is not None:
        calls.extend(imported_calls(words, lines, pairs, bindings, members, _parts, _payload_fields))
    starts = wrapper_starts(words, lines, pairs, _parts) if 'export' in text else {}
    depth = 0
    for i, line in enumerate(lines):
        client = words[i]
        depth += (client == '{') - (client == '}')
        if client not in _CLIENTS and client != 'fetch':
            continue
        if i and words[i - 1] == '.' and client not in {'$http', 'fetch'}:
            continue
        j, verb = i + 1, ''
        if client != 'fetch' and words[j] == '.' and words[j + 1].upper() in _VERBS:
            verb = words[j + 1].upper()
            j += 2
        if words[j] == '<' and j in pairs:
            j = pairs[j] + 1
        if words[j] != '(' or j not in pairs:
            continue
        if pairs[j] - j > 2048:
            continue
        args = list(_parts(words[j + 1:pairs[j]]))
        if not args:
            continue
        url = _literal(args[0])
        body, payload = None, None
        if verb:
            # A post/put/patch body is not a source of query parameters.
            pos = 2 if verb in {'POST', 'PUT', 'PATCH'} else 1
            options = _object(args[pos]) if len(args) > pos else {}
            if pos == 2 and len(args) > 1:
                body = args[1]
                payload = _payload_fields(body)
            elif options and 'data' in options:
                body = options['data']
                payload = _payload_fields(body)
        else:
            if url is None:
                options = _object(args[0])
                url = _literal(options.get('url', [])) if options is not None else None
            else:
                options = _object(args[1]) if len(args) > 1 else {}
            if options is None:
                continue
            verb = (_literal(options.get('method', ['"GET"'])) or '').upper()
            if client == 'fetch':
                body = options.get('body', [])
                if body[:4] == ['JSON', '.', 'stringify', '('] and body[-1] == ')':
                    payload = _payload_fields(body[4:-1])
            else:
                body = options.get('data', [])
                payload = _payload_fields(body)
        if not url or verb not in _VERBS or len(url) > 2048 or ('\x24{' in url and not any(
                token.startswith('\x60') and token[1:-1] == url for token in args[0])):
            continue
        path, _, query = url.partition('?')
        path = _route(path, spring=False)
        if not path:
            continue
        if body_tokens is not None and body and body != ['{', '}']:
            body_tokens.append(body)
        keys = {part.partition('=')[0] for part in query.split('&') if part}
        if options is None or not all(_KEY.fullmatch(k) for k in keys):
            params = None
        else:
            obj = _object(options['params']) if 'params' in options else {}
            params = frozenset(keys | obj.keys()) if obj is not None else None
        reads = ()
        if client in {'axios', 'fetch'}:
            reads = response_reads(words, lines, i, pairs[j], fetch=client == 'fetch',
                                   members=members if depth == 0 else None)
        # Keep literal categories, never request values. Dynamic expressions stay unknown.
        wrapper = wrapper_for(starts[i], words, lines, pairs[j], client, body) if i in starts else None
        keys, nulls, empty, blank = payload or (None, frozenset(), frozenset(), frozenset())
        yield _Endpoint(verb, path, params, line, wrapper=wrapper,
                        body=keys, nulls=nulls, empty=empty, blank=blank,
                        reads=frozenset(k for k, _ in reads), read_lines=reads)


def endpoints(path, text, *, members=None, body_tokens=None, bindings=None, calls=None):
    """Retain method, route shape and parameter names only, never request values or bodies."""
    if path.lower().endswith('.java'):
        return tuple(_spring(text))
    if path.lower().endswith('.vue'):
        rows = []
        line, start = 1, 0
        for block in _SCRIPT.finditer(text):
            if block[1] is not None:
                line += text.count('\n', start, block.start(1))
                start = block.start(1)
                setup = re.search(r'\ssetup(?:\s|=|>)', block[0].split('>', 1)[0] + '>', re.I)
                if setup and members is None and ('axios' in block[1] or 'fetch' in block[1]):
                    from .web_review import template_members
                    members = template_members(text)
                rows.extend(_requests(block[1], line, members if setup else None, body_tokens=body_tokens,
                                      bindings=bindings, calls=calls))
        return tuple(rows)
    return tuple(_requests(text, 1, body_tokens=body_tokens, bindings=bindings, calls=calls))


def _replacements(previous, current):
    """Use a unique verb/path for field changes, then infer at most one unmatched route change."""
    old = set(previous)
    found = {endpoint: endpoint for endpoint in current}
    removed = old - found.keys()
    added = found.keys() - old
    if len(removed) > 1 or len(added) > 1:
        counts = Counter((item.verb, item.path) for item in previous)
        counts.update((item.verb, item.path) for item in current)
        candidates = {(item.verb, item.path): item for item in added}
        for item in tuple(removed):
            key = item.verb, item.path
            if counts[key] == 2 and key in candidates:
                found[item] = candidates[key]
                removed.remove(item)
                added.remove(candidates[key])
    if len(removed) == len(added) == 1:
        found[removed.pop()] = added.pop()
    return found


def _servers(files):
    routes = defaultdict(list)
    for path, endpoints_ in files.items():
        if path.lower().endswith('.java'):
            for endpoint in endpoints_:
                routes[endpoint.verb, endpoint.path].append((path, endpoint))
    return routes


def _difference(server, client):
    if server.path != client.path:
        return '请求路径不一致'
    if server.verb != client.verb:
        return f'请求方式不一致（后端 {server.verb}，前端 {client.verb}）'
    if server.params and client.params is not None:
        missing = server.params - client.params
        if missing:
            return '前端缺少必需查询参数 ' + '、'.join(sorted(missing)[:5])
    return ''


@dataclass(frozen=True)
class Repair:
    source: str
    target: str
    expected: _Endpoint
    client_side: bool
    feedback: str
    digest: str
    source_digest: str
    line: int

    def preserves_fields(self, change, original, updated):
        """Recheck the actual edit preview before requesting approval or using a path grant."""
        if not change.before_ok or not change.after_ok or change.before_hash != self.digest:
            return False
        if getattr(change.before, 'calls', ()) != getattr(change.after, 'calls', ()):
            return False
        before = Counter(getattr(change.before, 'routes', ()))
        after = Counter(getattr(change.after, 'routes', ()))
        removed, added = before - after, after - before
        if removed.total() != 1 or added.total() != 1:
            return False
        old, new = next(iter(removed)), next(iter(added))
        if old.line != self.line or old.handler != new.handler or not old.same_payload(new):
            return False
        if self.client_side:
            # Compare expressions only for the duration of this preview. A key can stay
            # unchanged while its value is silently switched to another business field.
            left, right = [], []
            endpoints(self.target, original, members={}, body_tokens=left)
            endpoints(self.target, updated, members={}, body_tokens=right)
            return left == right
        return True

    def allows(self, call, workspace, read_digest):
        path = str(call.arguments.get('path') or '').replace('\\', '/')
        if call.name == 'read_file':
            return path in {self.source, self.target}
        if call.name not in {'edit_file', 'multi_edit'} or path != self.target or read_digest != self.digest:
            return False
        return self.current(workspace)

    def current(self, workspace):
        for file, expected in ((self.target, self.digest), (self.source, self.source_digest)):
            ok, resolved, _ = validate_path(file, workspace)
            if not ok or _is_sensitive_credential_file(file, resolved):
                return False
            try:
                if _file_fingerprint(resolved) != (True, expected):
                    return False
            except OSError:
                return False
        return True


class ApiReview(CrossFileReview):
    label = 'Spring / 前端 API'
    scope = '静态比对，未发送请求'

    def __init__(self, workspace, cancel_cb, reviews):
        super().__init__(workspace, cancel_cb)
        self.repairs = []
        self.aligned = set()
        self.complete = False
        self.model_changes = set()
        for review in reviews:
            if review:
                self.model_changes.update(getattr(review, 'api_models', ()))
                self.changes.update((key, c) for key, c in review.changes.items()
                                    if any(getattr(unit, 'routes', ()) or getattr(unit, 'calls', ())
                                           or getattr(unit, 'name', '') in self.model_changes
                                           for unit in (c.before, c.after)))

    def _check(self, index):
        notes = super()._check(index)
        self.complete = not self.partial and len(notes) == len(self.repairs)
        return notes

    def compare(self, before, after, index):
        previous = {path: getattr(unit, 'routes', ()) for path, unit in before.items()}
        current = {path: getattr(unit, 'routes', ()) for path, unit in after.items()}
        old_calls = {p: u.calls for p, u in before.items() if getattr(u, 'calls', ())}
        new_calls = {p: u.calls for p, u in after.items() if getattr(u, 'calls', ())}
        page_only = previous == current and not self.model_changes
        calls_changed = old_calls != new_calls
        if page_only and not calls_changed:
            return
        # A page-only change needs its explicit imports, not every other consumer.
        aliases = PathAliases(self)
        targets = set()
        if page_only:
            for pages in (old_calls, new_calls):
                for path, calls in pages.items():
                    for call in calls:
                        targets.update(_targets(path, call.spec, aliases))
            if not targets:
                return
        old_paths = {os.path.normcase(p): p for p, u in before.items() if u}
        new_paths = {os.path.normcase(p): p for p, u in after.items() if u}

        def candidates():
            extensions = _SOURCES - {'.java'} if page_only else _SOURCES
            for rel, path in _search_files(self.workspace, '', self.cancel_cb, extensions=extensions):
                key = os.path.normcase(rel)
                if not rel.lower().endswith('.java'):
                    if page_only and key not in targets:
                        continue
                    # Include skipped files for extension/index ambiguity, even with a warm index.
                    if key not in self.changes:
                        old_paths[key] = new_paths[key] = rel
                yield rel, path
            if page_only and any(c.wrapper for group in current.values() for c in group):
                yield from _search_files(self.workspace, '', self.cancel_cb, extensions={'.java'})

        # Discover API modules first. Cached pages without HTTP calls need opening only
        # when their named imports can refer to one of the discovered exports.
        deferred = {} if index is not None and not page_only else None

        def sources():
            yield from self.sources(candidates(), _MAX_FILES, index=index, related=_API_SYMBOLS, deferred=deferred)
            if not deferred:
                return
            changed_routes = None
            if self.model_changes and previous == current:
                changed_routes = {key for key, servers in _servers(current).items()
                                  if any({s.body_type, s.return_type, s.envelope} & self.model_changes
                                         for _, s in servers)}
            names = {c.wrapper.name for clients in current.values() for c in clients if c.wrapper
                     and (changed_routes is None or (c.verb, c.path) in changed_routes)}
            if not names:
                return
            pages = []
            for rel, symbols in deferred.items():
                if rel.lower().endswith('.java') or names.isdisjoint(symbols):
                    continue
                ok, path, _ = validate_path(rel, self.workspace)
                if ok and not _is_sensitive_credential_file(rel, path):
                    pages.append((rel, path))
            yield from self.sources(pages, _MAX_FILES)

        digests = {}
        for rel, raw in sources():
            decoded = decode_text_bytes(raw, max_size=_MAX_SOURCE)
            if not decoded.get('ok') or decoded.get('binary'):
                self.partial = True
                continue
            try:
                text = decoded['text']
                if not page_only and not rel.lower().endswith('.java') and 'import' in text and 'from' in text:
                    module = parse_module(rel, text)
                    found = module.routes
                    if module.calls:
                        old_calls[rel] = new_calls[rel] = module.calls
                else:
                    found = endpoints(rel, text)
            except (ValueError, IndexError, KeyError):
                self.partial = True
                continue
            if found:
                previous[rel] = current[rel] = found
                digests[rel] = hashlib.sha256(raw).hexdigest()

        old_routes, new_routes = _servers(previous), _servers(current)
        prior = linked_calls(old_calls, old_paths, aliases)
        latest = linked_calls(new_calls, new_paths, aliases)
        models, field_pairs = set(), []
        replacements = {path: _replacements(old, current[path]) for path, old in previous.items()}
        callers = Counter((client.verb, client.path) for path, clients in previous.items()
                          if not path.lower().endswith('.java') for client in clients)
        by_path = defaultdict(list)
        for (_, route), matches in new_routes.items():
            by_path[route].extend(matches)
        for caller, clients in previous.items():
            if caller.lower().endswith('.java'):
                continue
            exports = Counter(c.wrapper.name for c in clients if c.wrapper)
            now = Counter(c.wrapper.name for c in current[caller] if c.wrapper)
            for old_client in clients:
                matches = old_routes.get((old_client.verb, old_client.path), ())
                if len(matches) != 1:
                    continue
                controller, old_server = matches[0]
                if _difference(old_server, old_client) or old_server.params is None:
                    continue  # already inconsistent before this run
                client = old_client if clients is current[caller] else replacements[caller].get(old_client)
                if not client:
                    continue
                servers = new_routes.get((client.verb, client.path), ())
                if len(servers) > 1:
                    continue
                server = replacements[controller].get(old_server)
                # A caller may deliberately switch to a different, already valid mapping.
                if servers and servers[0] != (controller, server):
                    continue
                if not servers and client.path in by_path and (not server or server.path != client.path):
                    if len(by_path[client.path]) == 1:
                        other_path, other = by_path[client.path][0]
                        yield f'{_display(other_path)}:{other.line} 与 {_display(caller)}:{client.line} {_difference(other, client)}。'
                    continue
                if not server:
                    if not servers:
                        yield (f'{_display(caller)}:{client.line} 仍有请求，原映射 '
                               f'{_display(controller)}:{old_server.line} 已移除或无法静态定位。')
                    continue
                reason = _difference(server, client)
                if not reason:
                    pairs = [(caller, old_client, client)]
                    if client.wrapper and exports[client.wrapper.name] == now[client.wrapper.name] == 1:
                        pairs.extend(consumers(caller, old_client, client, prior, latest))
                    for page, original, updated in pairs:
                        affected = self._affected_models(old_server, original, server, updated)
                        if affected:
                            models.update(affected)
                            trace = ''
                            if page != caller:
                                trace = (f'（经 {_display(caller)}:{client.line} 的 {client.wrapper.name}'
                                         f' → {_display(controller)}:{server.line}）')
                            field_pairs.append((old_server, original, server, updated, page, trace))
                    if server.params is not None and (client.params is not None or not server.params):
                        self.aligned.add((controller, caller, server, client))
                    continue
                note = f'{_display(controller)}:{server.line} 与 {_display(caller)}:{client.line} {reason}。'
                yield note
                # Only one side may have changed, with a stable, unambiguous counterpart.
                if (calls_changed or (server == old_server) == (client == old_client)
                        or callers[old_client.verb, old_client.path] != 1
                        or server.handler != old_server.handler
                        or not server.same_payload(old_server) or not client.same_payload(old_client)
                        or {server.body_type, server.return_type, server.envelope} & self.model_changes):
                    continue
                fix_client = server != old_server
                source, target = (controller, caller) if fix_client else (caller, controller)
                if (target not in digests or os.path.normcase(target) in self.changes
                        or old_client.params is None or client.params is None or server.params is None
                        or len(new_routes[server.verb, server.path]) != 1):
                    continue
                self.repairs.append(Repair(source.replace('\\', '/'), target.replace('\\', '/'),
                                           server if fix_client else client, fix_client, note, digests[target],
                                           self.changes[os.path.normcase(source)].after_hash,
                                           client.line if fix_client else server.line))

        if field_pairs:
            old_java = {p: u for p, u in before.items() if p.lower().endswith('.java')}
            new_java = {p: u for p, u in after.items() if p.lower().endswith('.java')}
            load_models(self, models, old_java, new_java)
            old_types, new_types = _classes(old_java), _classes(new_java)
            for old_server, old_client, server, client, caller, trace in field_pairs:
                for note in field_notes(old_server, old_client, server, client, old_types, new_types, caller):
                    yield note.removesuffix('。') + trace + '。'

    def _affected_models(self, old_server, old_client, server, client):
        body = old_server.body_type, server.body_type
        result = old_server.return_type, server.return_type
        names = set()
        if (all(body) and old_client.body is not None and client.body is not None
                and (body[0] != body[1] or body[1] in self.model_changes
                     or old_server.validated != server.validated or old_client.request_fields != client.request_fields)):
            names.update(body)
        if (all(result) and client.reads and
                (result[0] != result[1] or old_server.envelope != server.envelope
                 or {result[1], server.envelope} & self.model_changes or old_client.reads != client.reads)):
            names.update(result)
            names.update(name for name in (old_server.envelope, server.envelope) if name)
        return names

    def correction(self, prompt):
        if not self.complete or len(self.repairs) != 1:
            return None
        if not re.search(r'(同步|联动|对齐|统一).{0,12}前后端|前后端.{0,12}(同步|联动|对齐|统一)|'
                         r'后端.{0,18}同步.{0,8}前端|前端.{0,18}同步.{0,8}后端|'
                         r'\bsync(?:hronize)?\b.{0,25}\b(?:frontend.{1,12}backend|backend.{1,12}frontend)\b',
                         prompt, re.I):
            return None
        if re.search(r'只|仅|不|无需|禁止|别|分析|评估|示例|如果|检查|审查|说明|如何|怎么|是否|[?？>\x60]|'
                     r'\b(?:only|not|without|example|review|check|avoid)\b', prompt, re.I):
            return None
        repair = self.repairs[0]
        # Do not infer permission to change the authoritative side in a directional request.
        if re.search(r'前端.{0,12}为准|同步(?:到|至)后端', prompt) and repair.client_side:
            return None
        if re.search(r'后端.{0,12}为准|同步(?:到|至)前端', prompt) and not repair.client_side:
            return None
        if not all(re.fullmatch(r'[\w./-]{1,180}', path) for path in (repair.source, repair.target)):
            return None
        return repair if repair.current(self.workspace) else None

    def resolved(self, repair):
        if not self.complete or self.repairs:
            return False
        change = self.changes.get(os.path.normcase(repair.target))
        if not change or change.before_hash != repair.digest or change.before_hash == change.after_hash:
            return False
        for controller, caller, server, client in self.aligned:
            source, target = (controller, caller) if repair.client_side else (caller, controller)
            if (_display(source) == repair.source and _display(target) == repair.target
                    and (server if repair.client_side else client) == repair.expected):
                return True
        return False
