"""Application-scoped saved log searches. Immutable revisions, no alert side effects."""
from __future__ import annotations

import re
import time

from .. import log_query_contract as wire
from ..errors import LumaError
from . import database, observe_log_reader

TABLE = 'log_filter_versions'
KEEP = 10
MAX_NAMES = 32


class LogFilterConflict(LumaError):
    pass


def name(value):
    if not isinstance(value, str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', value):
        raise LumaError('Use a log filter name of 1–64 letters, numbers, dots, underscores or hyphens')
    return value


def _exists(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone()


def _record(conn, row):
    return {'name': row['name'], 'revision': row['revision'], 'createdAt': row['created_at'],
            'definition': database.decode_payload(conn, row['payload'], TABLE, row['app'], row['name'], row['revision'])}


def lookup(app, key, revision=None):
    with database.transaction(immediate=False) as conn:
        row = None
        if _exists(conn):
            sql = 'SELECT * FROM log_filter_versions WHERE app=? AND name=?'
            row = conn.execute(sql + (' ORDER BY revision DESC LIMIT 1' if revision is None else ' AND revision=?'),
                               (app, key) if revision is None else (app, key, revision)).fetchone()
        if not row:
            raise LumaError('Log filter or pinned revision not found in this app; start a new search')
        return _record(conn, row)


def listing(app, key):
    with database.transaction(immediate=False) as conn:
        if not _exists(conn):
            return {'items': []}
        if key:
            rows = conn.execute('SELECT * FROM log_filter_versions WHERE app=? AND name=? ORDER BY revision DESC', (app, key))
        else:
            rows = conn.execute('SELECT * FROM log_filter_versions WHERE app=? AND revision IN '
                                '(SELECT MAX(revision) FROM log_filter_versions WHERE app=? GROUP BY name) ORDER BY name',
                                (app, app))
        return {'items': [_record(conn, row) for row in rows]}


def dispatch(method, action, params):
    try:
        app = wire.application(params.get('app'))
    except ValueError as exc:
        raise LumaError(str(exc)) from exc
    if method == 'GET' and action in ('', '/modes'):
        if params.keys() - ({'app', 'name'} if not action else {'app'}):
            raise LumaError('Unknown log filter parameter')
        return observe_log_reader.modes() if action else listing(app, name(params['name']) if 'name' in params else None)
    fields = {'/save': {'definition'}, '/rollback': {'revision'}, '/delete': set()}
    if method != 'POST' or action not in fields or set(params) != {'app', 'name', 'expectedRevision'} | fields[action]:
        raise LumaError('Invalid log filter operation')
    key = name(params['name'])
    expected = params['expectedRevision']
    if type(expected) is not int or not 0 <= expected < 2**63:
        raise LumaError('expectedRevision is required (0 to create)')
    if action != '/delete':
        if action == '/rollback':
            rev = params['revision']
            if type(rev) is not int or not 0 < rev < 2**63:
                raise LumaError('Invalid source revision')
            spec = lookup(app, key, rev)['definition']
        else:
            try:
                spec = wire.definition(params['definition'])
            except ValueError as exc:
                raise LumaError(str(exc)) from exc
        # No network read while holding the SQLite writer lock.
        if spec['mode'] not in {r['id'] for r in observe_log_reader.modes()['modes']}:
            raise LumaError('Unsupported mode on this Observe installation')
    with database.transaction(owner='logs.filter-edit') as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS log_filter_versions ('
                     'revision INTEGER PRIMARY KEY AUTOINCREMENT, app TEXT NOT NULL, name TEXT NOT NULL, '
                     'created_at INTEGER NOT NULL, payload TEXT NOT NULL)')
        conn.execute('CREATE INDEX IF NOT EXISTS log_filter_history ON log_filter_versions(app,name,revision)')
        latest = conn.execute('SELECT * FROM log_filter_versions WHERE app=? AND name=? ORDER BY revision DESC LIMIT 1',
                              (app, key)).fetchone()
        if (latest['revision'] if latest else 0) != expected:
            raise LogFilterConflict('Log filter changed; reload it before editing')
        if action == '/delete':
            if not latest:
                raise LumaError('No such log filter in this application')
            conn.execute('DELETE FROM log_filter_versions WHERE app=? AND name=?', (app, key))
            return {'deleted': True}
        if not latest and conn.execute('SELECT count(DISTINCT name) FROM log_filter_versions WHERE app=?',
                                       (app,)).fetchone()[0] >= MAX_NAMES:
            raise LumaError(f'At most {MAX_NAMES} saved log filters per app')
        if latest and _record(conn, latest)['definition'] == spec:
            return _record(conn, latest)
        now = int(time.time())
        rev = conn.execute("INSERT INTO log_filter_versions(app,name,created_at,payload) VALUES (?,?,?,'')",
                           (app, key, now)).lastrowid
        conn.execute('UPDATE log_filter_versions SET payload=? WHERE revision=?',
                     (database.encode_payload(conn, spec, TABLE, app, key, rev), rev))
        conn.execute('DELETE FROM log_filter_versions WHERE app=? AND name=? AND revision NOT IN '
                     '(SELECT revision FROM log_filter_versions WHERE app=? AND name=? ORDER BY revision DESC LIMIT ?)',
                     (app, key, app, key, KEEP))
        return {'name': key, 'revision': rev, 'createdAt': now, 'definition': spec}
