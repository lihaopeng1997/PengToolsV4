"""Static links from named local imports to single-request API wrappers."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace

from .api_fields import response_reads
from .symbol_index import _IDENTIFIER
from .web_review import _targets


@dataclass(frozen=True)
class Wrapper:
    # A pure export rename belongs to the named-import review, not an API scan.
    name: str = field(compare=False)
    argument: int | None
    response: str


@dataclass(frozen=True)
class ImportedCall:
    spec: str
    name: str
    line: int = field(compare=False)
    arguments: tuple
    reads: tuple
    locations: dict = field(compare=False, repr=False)

    def bind(self, endpoint):
        wrapper = endpoint.wrapper
        arg = wrapper.argument
        body = self.arguments[arg] if arg is not None and arg < len(self.arguments) else None
        fields = self.locations.get(wrapper.response, ())
        if body is None and not fields:
            return None
        # The wrapper's own literal fields are checked at their definition, never on the page.
        return replace(endpoint, line=self.line, read_lines=fields, reads=frozenset(k for k, _ in fields),
                       body=body[0] if body else None, nulls=body[1] if body else frozenset(),
                       empty=body[2] if body else frozenset(), blank=body[3] if body else frozenset())


def wrapper_starts(words, lines, pairs, parts):
    """Index exact exported function/arrow return expressions. No flow inference."""
    starts = {}
    depth = 0
    for i, word in enumerate(words):
        depth += (word == '{') - (word == '}')
        if depth or word != 'export':
            continue
        pos = i + 1
        arrow = words[pos] == 'const'
        if arrow:
            name = words[pos + 1]
            if words[pos + 2] != '=':
                continue
            pos += 3
            pos += int(words[pos] == 'async')
        else:
            pos += int(words[pos] == 'async')
            if words[pos] != 'function':
                continue
            name = words[pos + 1]
            pos += 2
        if not _IDENTIFIER.fullmatch(name):
            continue
        if words[pos] == '(' and pos in pairs:
            args = list(parts(words[pos + 1:pairs[pos]]))
            pos = pairs[pos] + 1
        elif arrow and _IDENTIFIER.fullmatch(words[pos]):
            args = [[words[pos]]]
            pos += 1
        else:
            continue
        if any(not arg or not _IDENTIFIER.fullmatch(arg[0]) or '=' in arg
               or (len(arg) > 1 and arg[1] != ':') for arg in args):
            continue
        # TypeScript may declare a simple return type such as Promise<AxiosResponse<Order>>.
        if words[pos] == ':' and _IDENTIFIER.fullmatch(words[pos + 1]):
            pos += 2
            if words[pos] == '<' and pos in pairs:
                pos = pairs[pos] + 1
        if arrow:
            if words[pos] != '=>':
                continue
            pos += 1
        block = words[pos] == '{'
        if block:
            if words[pos + 1] != 'return' or pos + 2 >= len(lines) or lines[pos + 2] != lines[pos + 1]:
                continue
            pos += 2
        elif not arrow:
            continue
        unwrap = words[pos:pos + 2] == ['(', 'await']
        pos += 2 if unwrap else int(words[pos] == 'await')
        starts[pos] = name, [a[0] for a in args], block, unwrap
    return starts


def wrapper_for(start, words, lines, end, client, body):
    name, params, block, unwrap = start
    pos = end + 1
    mode = client if client in {'axios', 'fetch'} else ''
    if unwrap:
        if client != 'axios' or words[pos:pos + 3] != [')', '.', 'data']:
            return None
        mode = 'direct'
        pos += 3
    if block:
        pos += int(words[pos] == ';')
        if words[pos] != '}':
            return None
    elif words[pos] not in {';', ''} and not (
            words[pos] in {'import', 'export', 'const', 'function'} and lines[pos] > lines[pos - 1]):
        return None
    if client == 'fetch':
        body = body[4:-1] if body and body[:4] == ['JSON', '.', 'stringify', '('] and body[-1] == ')' else None
    argument = params.index(body[0]) if body and len(body) == 1 and params.count(body[0]) == 1 else None
    return Wrapper(name, argument, mode) if argument is not None or mode else None


def imported_calls(words, lines, pairs, bindings, members, parts, payload_fields):
    """A direct call must be the only use of a binding apart from its import and other calls."""
    candidates = []
    shadowed = set()
    depth = 0
    importing = False
    for i in range(len(lines)):
        word = words[i]
        if not depth and word == 'import' and words[i + 1] not in {'(', '.'}:
            importing = True
        depth += (word == '{') - (word == '}')
        if importing:
            if not depth and (word == ';' or word[:1] in {'"', "'"}):
                importing = False
            continue
        if word not in bindings or words[i - 1] == '.':
            continue
        pos = i + 1
        if words[pos] == '<' and pos in pairs:
            pos = pairs[pos] + 1
        if words[pos] != '(' or pos not in pairs or words[i - 1] in {'function', 'new'}:
            shadowed.add(word)
        elif pairs[pos] - pos <= 2048:
            candidates.append((i, pos, depth))

    for i, pos, depth in candidates:
        if words[i] in shadowed:
            continue
        spec, name = bindings[words[i]]
        end = pairs[pos]
        args = tuple(payload_fields(arg) for arg in parts(words[pos + 1:end]))
        locations = {}
        if words[i - 1] == 'await':
            for mode in ('axios', 'fetch', 'direct'):
                fields = response_reads(words, lines, i, end, fetch=mode == 'fetch', direct=mode == 'direct',
                                        members=members if depth == 0 else None)
                if fields:
                    locations[mode] = fields
        if any(args) or locations:
            reads = tuple((mode, frozenset(k for k, _ in fields)) for mode, fields in locations.items())
            yield ImportedCall(spec, name, lines[i], args, reads, locations)


def linked_calls(pages, paths, aliases):
    result = defaultdict(lambda: defaultdict(list))
    for page, calls in pages.items():
        for call in calls:
            matches = _targets(page, call.spec, aliases) & paths.keys()
            if len(matches) == 1:
                key = paths[matches.pop()], call.name
                result[key][page].append(call)
    return result


def consumers(path, old, new, prior, current):
    if not old.wrapper or not new.wrapper or old.wrapper.name != new.wrapper.name:
        return
    key = path, old.wrapper.name
    for page, previous in prior.get(key, {}).items():
        latest = current.get(key, {}).get(page, ())
        if len(previous) != 1 or len(latest) != 1:
            continue
        before = previous[0].bind(old)
        after = latest[0].bind(new)
        if before and after:
            yield page, before, after
