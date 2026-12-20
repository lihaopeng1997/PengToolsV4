# -*- coding: utf-8 -*-
"""Advisory Java / MyBatis checks for changes made during one Workbench run."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from xml.parsers.expat import ExpatError

from tools.text_file_codec import decode_text_bytes

from .cross_review import CrossFileReview, _display
from .symbol_index import _IDENTIFIER, _MAX_FILES, _MAX_SOURCE, _code_tokens, _mapper_declarations
from .tools_fs import _search_files

_SQL_ANNOTATIONS = {'Select', 'Insert', 'Update', 'Delete', 'SelectProvider', 'InsertProvider',
                    'UpdateProvider', 'DeleteProvider'}
_QUALIFIED = re.compile(r'[\w$]+(?:\.[\w$]+)*')
_Signature = tuple[str, tuple[str, ...]]


@dataclass
class _Unit:
    kind: str
    name: str
    methods: dict[_Signature, int] = field(default_factory=dict)
    implements: set[str] = field(default_factory=set)
    annotated: set[str] = field(default_factory=set)
    parameters: dict[str, set[str] | None] = field(default_factory=dict)
    inputs: dict[str, str] = field(default_factory=dict)
    forwards: dict[str, tuple[str, str, int]] = field(default_factory=dict)
    nested: set[tuple[str, str, str]] = field(default_factory=set)
    columns: dict[tuple[str, str, str, str], str] = field(default_factory=dict)
    fields: set[str] = field(default_factory=set)
    properties: dict[tuple[str, str, str, str], int] = field(default_factory=dict)
    accesses: dict[tuple[str, str, str], int] = field(default_factory=dict)
    inherited: bool = False
    routes: tuple = ()
    json_names: dict[str, str] = field(default_factory=dict)
    json_aliases: dict[str, str] = field(default_factory=dict)
    getters: set[str] = field(default_factory=set)
    setters: set[str] = field(default_factory=set)
    required: dict[str, str] = field(default_factory=dict)
    defaults: set[str] = field(default_factory=set)
    ignored: set[str] = field(default_factory=set)
    custom_json: bool = False
    type_parameter: str = ''
    payload_properties: set[str] = field(default_factory=set)
    copies: dict[tuple[str, str], int] = field(default_factory=dict)
    mappings: dict[tuple[str, str, str, str], int] = field(default_factory=dict)


def _model_shape(unit):
    if unit and unit.kind == 'class' and not unit.routes:
        return (unit.name, unit.fields, unit.getters, unit.setters, unit.json_names, unit.json_aliases,
                unit.required, unit.defaults, unit.ignored, unit.custom_json, unit.inherited,
                unit.type_parameter, unit.payload_properties)


def _contract(unit):
    if unit:
        return (unit.kind, unit.name, unit.methods.keys(), unit.implements, unit.annotated,
                unit.parameters, unit.inputs, unit.nested, unit.fields, unit.properties.keys(), _model_shape(unit),
                unit.copies.keys(), unit.mappings.keys())


def _json_property(unit, name, flags, annotations):
    if 'JsonIgnore' in flags:
        unit.ignored.add(name)
    for tag, names in (('JsonProperty', unit.json_names), ('JsonAlias', unit.json_aliases)):
        if tag in annotations:
            if name in names and names[name] != annotations[tag]:
                unit.custom_json = True
            names[name] = annotations[tag]


def _bean_property(unit, head, types, flags, annotations):
    """Recognize public JavaBean properties even when there is no matching backing field."""
    match = re.fullmatch(r'(get|set|is)([A-Z]\w*)', head[-1])
    if not match or 'public' not in head:
        return
    prefix, suffix = match.groups()
    name = suffix if suffix[1:2].isupper() else suffix[0].lower() + suffix[1:]
    if prefix == 'set' and len(types) == 1:
        unit.setters.add(name)
    elif not types and ((prefix == 'get' and head[-2] != 'void')
                        or (prefix == 'is' and head[-2] in {'boolean', 'Boolean'})):
        unit.getters.add(name)
        if prefix == 'get' and head[-2] == unit.type_parameter and '<' not in head:
            unit.payload_properties.add(name)
    else:
        return
    _json_property(unit, name, flags, annotations)


def _parameters(tokens, start, end, pairs, param_names, receivers):
    """Split top-level commas and retain bindings only when every parameter has a literal @Param."""
    types = []
    bindings = set()
    group = []
    depth = 0
    pos = start
    while pos <= end:
        token = tokens[pos] if pos < end else ','
        pos += 1
        if token == '@':
            pos += 1
            while pos < end and tokens[pos] == '.':
                pos += 2
            if tokens[pos - 1] == 'Param' and pos in param_names and pairs.get(pos) == pos + 1:
                bindings.add(param_names[pos])
            if pos in pairs:
                pos = pairs[pos] + 1
            continue
        if token == ',' and depth == 0:
            if group:
                # Java permits either String[] args or String args[].
                name = max(i for i, part in enumerate(group) if _IDENTIFIER.fullmatch(part))
                if not name:
                    raise ValueError('incomplete parameter')
                variable = group.pop(name)
                text = ''.join(group).replace('...', '[]')
                if _QUALIFIED.fullmatch(text):
                    receivers[variable] = text
                types.append(re.sub(r'(?<![\w$])[\w$]+\.', '', text))
                group = []
        elif token != 'final':
            depth += (token == '<') - (token == '>')
            group.append(token)
    if depth:
        raise ValueError('incomplete generic type')
    return tuple(types), bindings if bindings and len(bindings) == len(types) else None


def _declared_type(head, package, imports):
    kind = next((kind for kind in ('interface', 'class') if kind in head), '')
    if not kind:
        raise ValueError('unsupported top-level type')
    unit = _Unit(kind, package + head[head.index(kind) + 1])
    unit.inherited = 'extends' in head
    start = head.index(kind) + 2
    if (kind == 'class' and head[start:start + 1] == ['<'] and head[start + 2:start + 3] == ['>']
            and _IDENTIFIER.fullmatch(head[start + 1])):
        unit.type_parameter = head[start + 1]
    if kind == 'class' and 'implements' in head and 'abstract' not in head:
        # Strip generic arguments before splitting the list of direct interfaces.
        parents = []
        nesting = 0
        for part in head[head.index('implements') + 1:]:
            if part == '<':
                nesting += 1
            elif part == '>':
                nesting -= 1
            elif not nesting:
                parents.append(part)
        for parent in ''.join(parents).split(','):
            if _QUALIFIED.fullmatch(parent):
                unit.implements.add(parent if '.' in parent else imports.get(parent, package + parent))
    return unit


def _fields(head):
    """Collect instance declarators, ignoring generic type commas and initializer expressions."""
    if '=' in head:
        head = head[:head.index('=')]
    if 'static' in head or '(' in head or len(head) < 2:
        return
    nesting = 0
    for pos, token in enumerate([*head, ';']):
        if not nesting and token in {'=', ',', ';'}:
            end = pos - 1
            while end >= 0 and head[end] in {'[', ']'}:
                end -= 1
            if end > 0 and _IDENTIFIER.fullmatch(head[end]):
                yield head[end]
        nesting += (token == '<') - (token == '>')


def _bean_access(unit, tokens, lines, i, receivers, package, imports):
    """Keep only direct uses of a typed parameter/local, or a named type's method reference."""
    receiver = tokens[i - 2]
    if tokens[i - 1] == '.' and receiver in receivers and tokens[i - 3] != '.':
        target = receivers[receiver]
        call = tokens[i + 1] == '('
    elif i >= 3 and tokens[i - 2:i] == [':', ':'] and tokens[i - 3][:1].isupper():
        target = tokens[i - 3]
        call = True
    else:
        return
    member = tokens[i]
    if not target or not _IDENTIFIER.fullmatch(member):
        return
    if call and not re.fullmatch(r'(get|set|is)[A-Z]\w*', member):
        return
    if '.' not in target:
        target = imports.get(target, package + target)
    unit.accesses.setdefault((target, member, 'method' if call else 'field'), lines[i])


def _qualified(name, package, imports):
    if not name or not _QUALIFIED.fullmatch(name):
        return ''
    return name if '.' in name else imports.get(name, package + name)


def _copy_call(unit, tokens, lines, i, pairs, receivers, package, imports):
    """Only two direct typed arguments and a known BeanUtils implementation are unambiguous."""
    if tokens[i - 2:i] != ['BeanUtils', '.'] or pairs.get(i + 1) != i + 5 or tokens[i + 3] != ',':
        return
    owner = imports.get('BeanUtils')
    source, target = tokens[i + 2], tokens[i + 4]
    if owner == 'org.apache.commons.beanutils.BeanUtils':
        source, target = target, source
    elif owner != 'org.springframework.beans.BeanUtils':
        return
    src = _qualified(receivers.get(source), package, imports)
    dst = _qualified(receivers.get(target), package, imports)
    if src and dst and src != dst:
        unit.copies.setdefault((src, dst), lines[i])


def _java_unit(text):
    param_names = {}
    tokens, lines, pairs = _code_tokens(text, True, param_names=param_names)
    package, imports = '', {}
    flags = set()
    annotations = {}
    mappings = []
    head = []
    receivers = {}
    field_types = {}
    local_scopes = []
    unit = None
    depth = i = 0
    while i < len(tokens):
        token = tokens[i]
        if token in ('{', '}', ';'):
            if token == '{':
                if depth == 0:
                    if unit is not None:
                        raise ValueError('multiple top-level types')
                    unit = _declared_type(head, package, imports)
                    unit.custom_json = bool(flags & {'JsonNaming', 'JsonIgnoreProperties', 'JsonDeserialize', 'JsonSerialize'})
                else:
                    local_scopes.append(set())
                depth += 1
            elif token == '}':
                depth -= 1
                if depth >= 1:
                    for variable in local_scopes.pop():
                        receivers.pop(variable, None)
                if depth == 1:
                    receivers.clear()
            elif depth == 1 and unit.kind == 'class':
                for name in _fields(head):
                    unit.fields.add(name)
                    if unit.type_parameter:
                        declaration = head[:head.index('=')] if '=' in head else head
                        if declaration[-2:] == [unit.type_parameter, name] and ',' not in declaration:
                            unit.payload_properties.add(name)
                    if head[-1] == name and head[-2][:1].isupper() and '.' not in head and ',' not in head:
                        field_types[name] = _qualified(head[-2], package, imports)
                    _json_property(unit, name, flags, annotations)
                    if 'transient' in head:
                        unit.ignored.add(name)
                    for constraint in ('NotBlank', 'NotEmpty', 'NotNull'):
                        if constraint in flags:
                            unit.required[name] = constraint
                            if '=' in head or set(head) & {'boolean', 'byte', 'short', 'int', 'long', 'float', 'double', 'char'}:
                                unit.defaults.add(name)
                            break
            elif depth == 0 and head:
                if head[0] == 'package':
                    package = ''.join(head[1:]) + '.'
                elif head[0] == 'import' and head[-1] != '*' and 'static' not in head:
                    imports[head[-1]] = ''.join(head[1:])
            flags.clear()
            annotations.clear()
            mappings.clear()
            head.clear()
            if depth == 1 and token == ';':
                receivers.clear()
        elif depth >= 2 and unit and i + 1 < len(tokens):
            if (tokens[i + 1] in {'=', ';', ':'} and _IDENTIFIER.fullmatch(token)
                    and tokens[i - 1][:1].isupper() and _IDENTIFIER.fullmatch(tokens[i - 1])):
                # Unqualified types only. Suppress a local that shadows another binding.
                receivers[token] = tokens[i - 1] if token not in receivers and tokens[i - 2] != '.' else None
                local_scopes[-1].add(token)
            if tokens[i - 1] in {'.', ':'}:
                _bean_access(unit, tokens, lines, i, receivers, package, imports)
            if token == 'copyProperties':
                _copy_call(unit, tokens, lines, i, pairs, receivers, package, imports)
        elif depth < 2:
            if token == '@':
                i += 1
                while i + 2 < len(tokens) and tokens[i + 1] == '.':
                    i += 2
                annotation = tokens[i]
                flags.add(annotation)
                if unit and annotation in {'JsonAnyGetter', 'JsonAnySetter', 'JsonUnwrapped', 'JsonValue',
                                           'JsonGetter', 'JsonSetter', 'JsonSerialize', 'JsonDeserialize'}:
                    unit.custom_json = True
                if i + 1 in pairs:
                    start, end = i + 1, pairs[i + 1]
                    if annotation in {'NotNull', 'NotBlank', 'NotEmpty'} and 'groups' in tokens[start:end]:
                        flags.discard(annotation)
                    elif annotation == 'JsonIgnore' and 'false' in tokens[start:end]:
                        flags.discard(annotation)
                    elif annotation in {'JsonProperty', 'JsonAlias'} and unit:
                        key = start + 2 if tokens[start + 1:start + 3] == ['value', '='] else start
                        if key in param_names and end == key + 1:
                            annotations[annotation] = param_names[key]
                        else:
                            unit.custom_json = True
                    elif annotation == 'Mapping' and imports.get('Mapping') == 'org.mapstruct.Mapping':
                        args = {tokens[p - 1]: param_names[p] for p in range(start + 1, end)
                                if tokens[p] == '=' and p in param_names}
                        if args.keys() == {'source', 'target'}:
                            mappings.append((args['source'], args['target'], lines[i]))
                    i = end
            elif token == '(' and depth == 1 and unit and len(head) >= 2 and '=' not in head:
                end = pairs[i]
                excluded = {'private', 'static', 'default'} & set(head)
                if (_IDENTIFIER.fullmatch(head[-1]) and head[-1] != unit.name.split('.')[-1]
                        and tokens[end + 1] in ('{', ';', 'throws')):
                    method = head[-1]
                    types, bindings = _parameters(tokens, i + 1, end, pairs, param_names, receivers)
                    if mappings and len(types) == len(receivers) == 1:
                        src = _qualified(next(iter(receivers.values())), package, imports)
                        left = len(head) - 2
                        while left >= 2 and head[left - 1] == '.':
                            left -= 2
                        dst = _qualified(''.join(head[left:-1]), package, imports)
                        if src and dst:
                            for source, target, line in mappings:
                                if source not in receivers:
                                    unit.mappings[src, dst, source, target] = line
                    if not excluded:
                        unit.methods[(method, types)] = lines[i - 1]
                        if unit.kind == 'class':
                            _bean_property(unit, head, types, flags, annotations)
                        if method in unit.parameters:
                            unit.inputs.pop(method, None)
                            unit.forwards.pop(method, None)
                        elif len(types) == len(receivers) == 1:
                            var, declared = next(iter(receivers.items()))
                            if not bindings or imports.get('Param') in {None, 'org.apache.ibatis.annotations.Param'}:
                                unit.inputs[method] = _qualified(declared, package, imports)
                            # Follow only a whole method that forwards the same parameter unchanged.
                            if tokens[end + 1] == '{':
                                pos = end + 2
                                pos += int(tokens[pos:pos + 1] == ['return'])
                                if tokens[pos:pos + 2] == ['this', '.']:
                                    pos += 2
                                if (tokens[pos + 3:pos + 8] == ['(', var, ')', ';', '}']
                                        and tokens[pos + 1] == '.' and tokens[pos] in field_types
                                        and tokens[pos] != var):
                                    unit.forwards[method] = field_types[tokens[pos]], tokens[pos + 2], lines[pos]
                        # An overloaded name does not identify a unique XML statement signature.
                        unit.parameters[method] = None if method in unit.parameters else bindings
                        if flags & _SQL_ANNOTATIONS:
                            unit.annotated.add(method)
                head.append('(')
                i = end
            else:
                head.append(token)
        i += 1
    if depth or unit is None:
        raise ValueError('incomplete Java type')
    return unit


def _parse(path, raw, related=None):
    if raw is None:
        return None
    decoded = decode_text_bytes(raw, max_size=_MAX_SOURCE)
    if not decoded.get('ok') or decoded.get('binary'):
        raise ValueError('unsupported source')
    text = decoded['text']
    if related is not None:
        if len(related) <= 8:
            if not any(name in text for name in related):
                return None
        elif not any(word[0] in related for word in re.finditer(r'[\w$]+', text)):
            return None
    if path.lower().endswith('.java'):
        unit = _java_unit(text)
        if 'Mapping' in text and 'Controller' in text:
            from .api_review import endpoints
            unit.routes = endpoints(path, text)
        return unit
    parameters, properties, nested, columns = {}, {}, set(), {}
    namespace, rows = _mapper_declarations(text, parameters=parameters, properties=properties,
                                          nested=nested, columns=columns)
    if namespace and _QUALIFIED.fullmatch(namespace):
        unit = _Unit('mapper', namespace, parameters=parameters, properties=properties,
                     nested={key for key in nested if parameters.get(key[0])}, columns=columns)
        for name, line, kind, _ in rows:
            if kind in {'select', 'update', 'insert', 'delete'} and _IDENTIFIER.fullmatch(name):
                unit.methods[(name, ())] = line
        return unit
    return None


def _links(units):
    # Never pair by filename or short class name. Duplicate FQNs across modules are ambiguous.
    unique = {}
    for path, unit in units.items():
        if unit:
            key = unit.kind, unit.name
            unique[key] = None if key in unique else (path, unit)
    links = {}
    for pair in unique.values():
        if not pair:
            continue
        path, peer = pair
        for name in ([peer.name] if peer.kind == 'mapper' else sorted(peer.implements)):
            interface = unique.get(('interface', name))
            if interface:
                links[(name, peer.kind, peer.name)] = (*interface, path, peer)
    return links


def _gaps(link):
    interface_path, interface, peer_path, peer = link
    mapper = peer.kind == 'mapper'
    for (name, params), line in interface.methods.items():
        if mapper and name in interface.annotated:
            continue
        signature = (name, () if mapper else params)
        if signature not in peer.methods:
            label = name if mapper else f"{name}({', '.join(params)})"
            missing = '同名 SQL 语句' if mapper else '匹配的方法签名'
            yield signature, (f'{_display(interface_path)}:{line} 的 {label[:160]} '
                              f'在 {_display(peer_path)} 中未找到{missing}。')
        elif mapper and interface.parameters.get(name):
            unknown = (peer.parameters.get(name) or set()) - interface.parameters[name]
            for parameter in sorted(unknown):
                if parameter in {'_parameter', '_databaseId'} or re.fullmatch(r'param[1-9]\d*', parameter):
                    continue
                yield (name, parameter), (
                    f'{_display(peer_path)}:{peer.methods[signature]} 的 {name} 引用了参数 {parameter}，'
                    f'在 {_display(interface_path)}:{line} 未找到对应的 @Param。'
                )


def _classes(units):
    classes = {}
    for path, unit in units.items():
        if unit and unit.kind == 'class':
            classes[unit.name] = None if unit.name in classes else (path, unit)
    return classes


def load_models(review, names, before, after):
    """Resolve missing peers by declared FQN. Filenames only narrow the sandboxed candidates."""
    if not names:
        return
    files = {name.rsplit('.', 1)[-1] + '.java' for name in names}
    candidates = _search_files(review.workspace, '', review.cancel_cb, extensions={'.java'})
    # A second module can declare the same FQN. Keep both so _classes can reject ambiguity.
    candidates = ((rel, path) for rel, path in candidates
                  if rel not in before and rel.replace('\\', '/').split('/')[-1] in files)
    for rel, raw in review.sources(candidates, _MAX_FILES):
        try:
            unit = _parse(rel, raw)
        except (ValueError, IndexError, KeyError):
            review.partial = True
            continue
        if unit.name in names:
            before[rel] = after[rel] = unit


def _transfer_gaps(before, after):
    old, current = _classes(before), _classes(after)
    for path, unit in after.items():
        if not unit or not (unit.copies or unit.mappings):
            continue
        previous = before.get(path)
        for key, line in unit.mappings.items():
            src, dst, source, target = key
            for name, prop, side in ((src, source, 'source'), (dst, target, 'target')):
                if not current.get(name):
                    continue
                model_path, model = current[name]
                access = 'getters' if side == 'source' else 'setters'
                if model.inherited or prop in model.fields or prop in getattr(model, access):
                    continue
                if previous and key in previous.mappings:
                    if not old.get(name) or old[name][1].inherited:
                        continue
                    prior = old[name][1]
                    if prop not in prior.fields and prop not in getattr(prior, access):
                        continue
                yield (f'{_display(path)}:{line} 的 MapStruct {side} 引用了 {prop}，'
                       f'在 {_display(model_path)} 未找到对应字段。')
        for (src, dst), line in unit.copies.items():
            if not previous or (src, dst) not in previous.copies:
                continue
            if not all(group.get(name) and not group[name][1].inherited
                       for group in (old, current) for name in (src, dst)):
                continue
            common = (old[src][1].fields | old[src][1].getters) & (old[dst][1].fields | old[dst][1].setters)
            lost = common & ((current[src][1].fields | current[src][1].getters)
                             ^ (current[dst][1].fields | current[dst][1].setters))
            for prop in sorted(lost):
                yield (f'{_display(path)}:{line} 的 BeanUtils.copyProperties 从 {src} 复制到 {dst}，'
                       f'字段 {prop} 已失去同名对应，请核对赋值。')


def _property_gaps(units):
    classes = _classes(units)
    for path, mapper in units.items():
        if not mapper or mapper.kind != 'mapper':
            continue
        for key, line in mapper.properties.items():
            target, kind, entry, prop = key
            if not classes.get(target):
                continue
            java_path, model = classes[target]
            if model.inherited or prop in model.fields:
                continue
            suffix = prop[:1].upper() + prop[1:]
            if kind == 'resultMap':
                if any(method == 'set' + suffix and len(params) == 1 for method, params in model.methods):
                    continue
            elif ('get' + suffix, ()) in model.methods or ('is' + suffix, ()) in model.methods:
                continue
            column = f'（列 {mapper.columns[key]}）' if mapper.columns.get(key) else ''
            yield (path, *key), (f'{_display(path)}:{line} 的 {kind} {entry} 引用了属性 {prop}{column}，'
                                 f'在 {_display(java_path)} 未找到对应字段或访问方法。')


def _removed_fields(before, after):
    # A missing member matters only when it belonged to this exact type before the edit.
    previous, current = _classes(before), _classes(after)
    removed = {}
    for target, entry in previous.items():
        if not entry or not current.get(target):
            continue
        _, old = entry
        path, new = current[target]
        if new.inherited:
            continue
        methods = {method for method, _ in new.methods}
        for prop in old.fields - new.fields:
            removed[target, prop, 'field'] = path, prop
            suffix = prop[:1].upper() + prop[1:]
            for prefix in ('get', 'set', 'is'):
                if prefix + suffix not in methods:
                    removed[target, prefix + suffix, 'method'] = path, prop
    for path, unit in after.items():
        if not unit:
            continue
        for key, line in unit.accesses.items():
            if key in removed:
                model_path, prop = removed[key]
                yield (f'{_display(path)}:{line} 仍引用 {key[1]}，'
                       f'请核对 {_display(model_path)} 本轮移除的字段 {prop}。')
        for (target, _, _, _), line in unit.properties.items():
            if previous.get(target) and target not in current:
                yield f'{_display(path)}:{line} 仍引用本轮移除或改名的类型 {target}。'
                break


def _bound_properties(links):
    """Join a single typed @Param to its own XML statement, never to a same-named method."""
    for (name, kind, _), (ip, interface, path, mapper) in links.items():
        if kind != 'mapper' or not mapper.nested:
            continue
        lines = {method: line for (method, _), line in interface.methods.items()}
        for method, root, prop in sorted(mapper.nested):
            target = interface.inputs.get(method)
            if not target or interface.parameters.get(method) != {root} or method in interface.annotated:
                continue
            yield (name, method, root, prop), (target, ip, lines[method], path, mapper.methods[method, ()])


def _forward_paths(units, links):
    """Only direct Controller -> one service implementation -> mapper, with the same declared DTO."""
    implementations = {}
    for (interface, kind, _), (_, declaration, path, service) in links.items():
        if kind == 'class':
            implementations[interface] = None if interface in implementations else (declaration, path, service)
    for path, controller in units.items():
        if not controller:
            continue
        for route in controller.routes:
            target = route.body_type
            step = controller.forwards.get(route.handler)
            if not step or not target or controller.inputs.get(route.handler) != target:
                continue
            service_name, method, line = step
            if not implementations.get(service_name):
                continue
            declaration, service_path, service = implementations[service_name]
            if declaration.inputs.get(method) != target or service.inputs.get(method) != target:
                continue
            if method in service.forwards:
                mapper, statement, service_line = service.forwards[method]
                yield (mapper, statement, target), (
                    f'{_display(path)}:{line} → {_display(service_path)}:{service_line} → ')


def _nested_gaps(before, after, old, current):
    previous = dict(_bound_properties(old))
    prior_types, types = _classes(before), _classes(after)
    chains = {}
    for key, trace in _forward_paths(after, current):
        chains[key] = '' if key in chains else trace
    for key, (target, ip, line, path, xml_line) in _bound_properties(current):
        name, method, root, prop = key
        if not types.get(target) or not prior_types.get(target):
            continue
        source, model = types[target]
        prior = prior_types[target][1]
        if model.inherited or prior.inherited or prop in model.fields or prop in model.getters:
            continue
        if key in previous:
            if previous[key][0] != target or (prop not in prior.fields and prop not in prior.getters):
                continue
        elif not before.get(path) or (method, root, prop) in before[path].nested:
            continue
        trace = chains.get((name, method, target), '')
        yield (f'{trace}{_display(ip)}:{line} → {_display(path)}:{xml_line} 的 {method} 引用了 '
               f'{root}.{prop}，请核对 {_display(source)} 中的字段或读取方法。')


def _compare(before, after):
    yield from _transfer_gaps(before, after)
    yield from _removed_fields(before, after)
    existing = dict(_property_gaps(before))
    for key, note in _property_gaps(after):
        if key not in existing:
            yield note
    old, current = _links(before), _links(after)
    yield from _nested_gaps(before, after, old, current)
    for key, link in current.items():
        previous = old.get(key)
        known = dict(_gaps(previous)) if previous else {}
        for signature, note in _gaps(link):
            if signature not in known:
                yield note
        ip, interface, pp, peer = link
        if peer.kind == 'mapper':
            prior_statements = before[pp].methods if before.get(pp) else {}
            declared = {name for name, _ in interface.methods}
            for signature, line in peer.methods.items():
                if signature not in prior_statements and signature[0] not in declared:
                    yield (f'{_display(pp)}:{line} 的新增语句 {signature[0]} '
                           f'在 {_display(ip)} 中没有同名声明，请核对是否独立使用。')
        # A removed interface method can leave an old implementation or XML statement behind.
        if previous:
            for name, params in sorted(previous[1].methods.keys() - interface.methods.keys()):
                signature = (name, () if peer.kind == 'mapper' else params)
                if signature not in previous[3].methods or signature not in peer.methods:
                    continue
                if peer.kind == 'mapper' and (
                        name in previous[1].annotated or any(m == name for m, _ in interface.methods)):
                    continue
                yield (f'{_display(pp)}:{peer.methods[signature]} 仍保留 {name}，'
                       f'请核对 {_display(ip)} 中已移除的接口声明。')
    for key in sorted(old.keys() - current.keys()):
        ip, _, pp, _ = old[key]
        if not (after.get(ip) or after.get(pp)):
            continue
        if any(link[0] == ip and link[2] == pp for link in current.values()):
            continue
        yield (f'{_display(ip)} 与 {_display(pp)} 的原关联已断开，'
               '请核对命名空间、接口实现关系或文件删除。')


class JavaReview(CrossFileReview):
    label = 'Java / MyBatis'
    receipt = 'java_review'
    scope = '静态提示，未编译或执行 SQL'
    hint = '声明或映射已变化，请核对接口、实现类、对象字段及 Mapper XML。'
    parse = staticmethod(_parse)
    contract = staticmethod(_contract)

    def compare(self, before, after, index):
        names = set()
        models = set()
        self.api_models = set()
        for path, old in before.items():
            new = after[path]
            if _contract(old) == _contract(new):
                continue
            for unit in (old, new):
                if unit:
                    names.update(unit.implements if unit.kind == 'class' else {unit.name})
                    names.update(key[0] for key in unit.properties)
                    for key in (*unit.copies, *unit.mappings):
                        names.update(key[:2])
                    if unit.kind == 'class' and _model_shape(old) != _model_shape(new):
                        models.add(unit.name)
                        names.add(unit.name)
            if old and old.kind == 'class' and (
                    not new or old.name != new.name or old.fields - new.fields
                    or any(m.startswith(('get', 'is', 'set')) for m, _ in old.methods.keys() - new.methods.keys())):
                names.add(old.name)
        if not names:
            return
        related = {name.rsplit('.', 1)[-1] for name in names}
        candidates = _search_files(self.workspace, '', self.cancel_cb, extensions={'.java', '.xml'})
        for rel, raw in self.sources(candidates, _MAX_FILES, index=index, related=related):
            try:
                unit = _parse(rel, raw, related)
            except (ValueError, ExpatError, IndexError, KeyError):
                self.partial = True
                continue
            if unit and (unit.name in names or unit.implements & names
                         or models.intersection(unit.inputs.values())
                         or any(key[0] in names for key in unit.properties)
                         or any(key[0] in names for key in unit.accesses)
                         or any(names.intersection(key[:2]) for key in (*unit.copies, *unit.mappings))
                         or unit.routes):
                before[rel] = after[rel] = unit
        # Mapper XML may contain only #{alias.property} with no reference to the DTO name.
        namespaces = {unit.name for unit in after.values() if unit and unit.kind == 'interface'
                      and any(t in models and unit.parameters.get(m) for m, t in unit.inputs.items())}
        if namespaces:
            candidates = _search_files(self.workspace, '', self.cancel_cb, extensions={'.xml'})
            xml_names = {name.rsplit('.', 1)[-1] for name in namespaces}
            for rel, raw in self.sources(candidates, _MAX_FILES, index=index, related=xml_names):
                if rel in before:
                    continue
                try:
                    mapper = _parse(rel, raw, xml_names)
                except (ValueError, ExpatError, IndexError, KeyError):
                    self.partial = True
                    continue
                if mapper and mapper.name in namespaces:
                    before[rel] = after[rel] = mapper
        peers = {name for unit in after.values() if unit for key in (*unit.copies, *unit.mappings)
                 for name in key[:2]}
        for units in (before, after):
            if any(u and u.nested for u in units.values()):
                peers.update(info[0] for _, info in _bound_properties(_links(units)) if info[0] not in models)
        load_models(self, peers, before, after)
        self.api_models = models.intersection(name for unit in after.values() if unit
                                              for route in unit.routes
                                              for name in (route.body_type, route.return_type, route.envelope))
        yield from _compare(before, after)
