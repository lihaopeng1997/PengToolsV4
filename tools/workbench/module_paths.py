"""Resolve explicit TS/JS path mappings without opening any file named by a mapping."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat

from .sandbox import _is_sensitive_credential_file, validate_path

_MAX_CONFIG = 128 * 1024
_CONFIG_NAMES = ('tsconfig.json', 'jsconfig.json')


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


class PathAliases:
    """One review's nearest-config lookup. Do not assume framework defaults or baseUrl-only imports."""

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
        for name in _CONFIG_NAMES:
            rel = os.path.join(directory, name)
            try:
                version, raw = _config(self.review.workspace, rel)
                evidence = self.review.evidence
                if evidence is not None and evidence.configs.setdefault(rel, version) != version:
                    evidence.complete = False
                if raw is None:
                    continue
                self.scopes[directory] = _rules(raw, directory)
            except (OSError, ValueError, RecursionError):
                if self.review.evidence is not None:
                    self.review.evidence.complete = False
            return self.scopes[directory]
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
