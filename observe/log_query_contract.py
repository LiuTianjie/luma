# AUTO-GENERATED FROM luma/contracts/log_query_contract.py — DO NOT EDIT
# Run `python scripts/sync-contracts.py --write` to regenerate.
"""Version 1 log search wire format. Observe, not Control, defines the modes."""
from __future__ import annotations

import re

MAX_WINDOW = 86400
MAX_OFFSET = 10000
MAX_RESPONSE = 8 * 1024 * 1024
QUALIFIERS = ('task', 'stream', 'contains', 'exclude')
DEFINITION_KEYS = ('mode', 'field', 'equals', *QUALIFIERS)


def text(value, key, maximum=512):
    if not isinstance(value, str) or len(value) > maximum or any(ord(ch) < 32 for ch in value):
        raise ValueError(f'Invalid log query {key}')
    return value


def application(value):
    if not text(value, 'app').strip() or value == '*':
        raise ValueError('Specify one application ID')
    return value


def definition(value):
    if not isinstance(value, dict) or value.keys() - set(DEFINITION_KEYS):
        raise ValueError('Unknown log filter condition')
    result = {k: text(v, k) for k, v in value.items() if v != ''}
    mode = result.setdefault('mode', 'all')
    if not re.fullmatch('[a-z][a-z0-9-]{0,47}', mode):
        raise ValueError('Invalid log filter mode')
    if result.get('stream', '') not in ('', 'stdout', 'stderr'):
        raise ValueError('stream must be stdout or stderr')
    if ('field' in result) != ('equals' in result):
        raise ValueError('field and equals must be supplied together')
    if 'field' in result and not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.]{0,127}', result['field']):
        raise ValueError('Invalid JSON field path')
    return result
