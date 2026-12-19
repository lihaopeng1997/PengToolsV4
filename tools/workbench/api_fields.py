"""Conservative JSON field evidence for the Workbench's matched API calls."""

from __future__ import annotations

from .cross_review import _display
from .java_review import _qualified
from .symbol_index import _IDENTIFIER


def _type(words, package, imports):
    if not words or not all(_IDENTIFIER.fullmatch(w) if i % 2 == 0 else w == '.'
                            for i, w in enumerate(words)):
        return ''
    if words[-1] in {'String', 'Object', 'Map', 'List', 'Integer', 'Long', 'Boolean', 'Void'}:
        return ''
    return _qualified(''.join(words), package, imports) if words[-1][:1].isupper() else ''


def controller_types(words, pairs, start, end, package, imports, *, response_body):
    """Only direct request types and direct or ResponseEntity-wrapped return types."""
    stop = start - 1
    if words[stop - 1] == '>':
        # Skip unknown wrappers. A custom envelope may change the field path.
        left = stop - 2
        while left > 0 and (_IDENTIFIER.fullmatch(words[left]) or words[left] == '.'):
            left -= 1
        result = (_type(words[left + 1:stop - 1], package, imports)
                  if words[left - 1:left + 1] == ['ResponseEntity', '<'] else '')
    elif response_body:
        left = stop - 1
        while left > 1 and words[left - 1] == '.':
            left -= 2
        result = _type(words[left:stop], package, imports)
    else:
        result = ''  # A plain MVC controller may return a view model.
    body, validated = '', False
    pos = start + 1
    while pos < end:
        annotated, required = False, False
        while pos < end and words[pos] in {'@', 'final'}:
            if words[pos] == 'final':
                pos += 1
                continue
            pos += 1
            while pos + 1 < end and words[pos + 1] == '.':
                pos += 2
            annotation = words[pos]
            pos += 1
            annotated |= annotation == 'RequestBody'
            required |= annotation in {'Valid', 'Validated'} and pairs.get(pos, pos + 1) == pos + 1
            if pos in pairs:
                pos = pairs[pos] + 1
        first = pos
        while pos < end and words[pos] != ',':
            pos += 1
        if annotated:
            body = _type(words[first:pos - 1], package, imports)
            validated = required
            break
        pos += 1
    return body, result, validated


def response_reads(words, lines, start, end, *, fetch=False, direct=False, members=None):
    """Follow a local awaited binding within its block. Never infer a wrapper's payload shape."""
    if start < 4 or words[start - 1] != 'await':
        return ()
    left = start - 2
    right = end + 1
    if words[left] == '(' and words[right:right + 3] == [')', '.', 'data'] and not fetch and not direct:
        direct = True
        left -= 1
        right += 3
    if words[left] != '=' or words[right] in {'.', '?', '[', '|', '&'}:
        return ()
    if not fetch and not direct and words[left - 3:left] == ['{', 'data', '}']:
        variable, direct = 'data', True
        declaration = left - 4
    elif (not fetch and not direct and words[left - 5:left - 2] == ['{', 'data', ':']
          and words[left - 1] == '}'):
        variable, direct = words[left - 2], True
        declaration = left - 6
    else:
        variable, declaration = words[left - 1], left - 2
    if declaration < 0 or words[declaration] not in {'const', 'let'} or not _IDENTIFIER.fullmatch(variable):
        return ()
    if words[declaration] != 'const':
        members = None  # A mutable binding may have another value when Vue renders.
    fields = {}
    # A variable may be rebound or shadowed. Stay inside the straight-line portion of the scope.
    for i in range(right, min(len(lines), right + 512)):
        if words[i] in {'}', 'function', '=>'}:
            break
        if words[i] == '{' and fetch and not direct:
            members = None  # A nested JSON binding is not a top-level setup variable.
        if words[i] != variable:
            continue
        if words[i - 1] == '.':
            continue
        if (words[i + 1] == '=' and words[i + 2] != '=') or words[i - 1] in {'const', 'let', 'var'}:
            members = None
            break
        if fetch and not direct:
            if (words[i - 4] == 'const' and words[i - 2:i] == ['=', 'await']
                    and words[i + 1:i + 5] == ['.', 'json', '(', ')']
                    and words[i + 5] not in {'.', '?', '[', '|', '&'}):
                variable, direct = words[i - 3], True
            continue
        pos = i + 1
        if not direct:
            if words[pos] == '?':
                pos += 1
            if words[pos:pos + 2] != ['.', 'data']:
                continue
            pos += 2
            if words[pos] == '=' and words[pos + 1] != '=':
                members = None
                break
        if words[pos] == '?':
            pos += 1
        if (words[pos] == '.' and _IDENTIFIER.fullmatch(words[pos + 1])
                and words[pos + 2] != '(' and (words[pos + 2] != '=' or words[pos + 3] == '=')):
            fields.setdefault(words[pos + 1], lines[pos + 1])
    if members and (not fetch or direct):
        prefix = () if direct else ('data',)
        for chain, line in members.get(variable, {}).items():
            if chain[:-1] == prefix:
                fields.setdefault(chain[-1], line)
    return tuple(fields.items())


def _field_issues(server, client, models):
    for direction, type_name in [('请求体', server.body_type), ('返回值', server.return_type)]:
        entry = models.get(type_name)
        if not entry:
            continue
        path, model = entry
        if model.inherited or model.custom_json:
            continue
        properties = model.setters if direction == '请求体' else model.getters
        public = (model.fields | properties) - model.ignored
        names = {prop: model.json_names.get(prop, prop) for prop in public}
        accepted = set(names.values())
        if direction == '请求体':
            if client.body is None:
                continue
            accepted.update(alias for prop, alias in model.json_aliases.items() if prop in public)
            if server.validated:
                for prop in sorted(model.required.keys() & public):
                    name = names[prop]
                    keys = {name, model.json_aliases.get(prop)} & client.body
                    if not keys:
                        if prop not in model.defaults:
                            yield (direction, name, 'missing'), (client.line, path, f'请求体缺少必填字段 {name}')
                    elif keys <= client.nulls:
                        yield (direction, name, 'null'), (client.line, path, f'请求体必填字段 {name} 显式传入 null')
                    elif model.required[prop] in {'NotBlank', 'NotEmpty'} and keys <= client.empty:
                        yield (direction, name, 'empty'), (client.line, path, f'请求体必填字段 {name} 为空字符串')
                    elif model.required[prop] == 'NotBlank' and keys <= client.blank:
                        yield (direction, name, 'blank'), (client.line, path, f'请求体必填字段 {name} 为空白')
            used = {key: client.line for key in sorted(client.body)}
        else:
            used = dict(client.read_lines)
        for key, line in used.items():
            if key not in accepted:
                yield (direction, key, 'unknown'), (line, path, f'{direction}字段 {key} 未找到对应属性')


def field_notes(old_server, old_client, server, client, before, after, caller):
    """A missing type or dynamic body is not evidence of a newly broken binding."""
    previous = dict(_field_issues(old_server, old_client, before))
    for key, (line, path, problem) in _field_issues(server, client, after):
        old_type = old_server.body_type if key[0] == '请求体' else old_server.return_type
        if key in previous or not before.get(old_type):
            continue
        old_model = before[old_type][1]
        if old_model.inherited or old_model.custom_json:
            continue
        if key[0] == '请求体' and old_client.body is None:
            continue
        yield f'{_display(caller)}:{line} {problem}，请核对 {_display(path)}。'
