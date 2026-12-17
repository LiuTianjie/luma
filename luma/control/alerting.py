"""Single-Manager persistent alert evaluation and leased notification outbox.

The evaluator consumes persisted samples; it never probes Nomad or sends while
holding a SQLite transaction. Delivery is at-least-once: a crash after the bot
accepts a message but before our commit can duplicate that delivery.
"""
from __future__ import annotations

import json
import hashlib
import math
import secrets
import threading
import time
from typing import Any, Callable

from ..errors import LumaError
from ..log_alert_rules import MAX_RULES, normalize as normalize_log_rule
from . import alert_source_silences, container_alerts, database, task_alerts
from .alert_notifications import (
    FeishuError,
    WebhookError,
    alert_outbox_text,
    feishu_alert_card,
    send_feishu,
    send_webhook,
    severity_label,
    validate_credentials,
    validate_webhook_secret,
    validate_webhook_url,
)
from .build_alert_details import build_details, detail_rows
from . import log_alert_details

PRESETS = [
    dict(metric='app.memory', name='服务容器内存接近上限', description='服务内各容器的 Docker 内存使用率最大值；来自 Agent，无需 observe', threshold=80, forSeconds=120, unit='percent'),
    dict(metric='app.log_matches', name='服务日志匹配', description='指定应用/服务的匹配日志条数；由 observe 统计', threshold=4, forSeconds=0, unit='count', requiresCapability='observe.alerts'),
    dict(metric='node.offline', name='节点失联', description='Agent 心跳距今超过阈值；不是 Nomad 调度状态', threshold=120, forSeconds=60, unit='seconds'),
    dict(metric='node.cpu', name='CPU 持续高占用', description='新鲜的 Linux 主机 CPU 样本', threshold=90, forSeconds=300, unit='percent'),
    dict(metric='node.memory', name='内存持续高占用', description='主机内存使用率', threshold=85, forSeconds=300, unit='percent'),
    dict(metric='node.disk', name='磁盘空间紧张', description='Agent 所采样文件系统使用率', threshold=90, forSeconds=300, unit='percent'),
    dict(metric='node.inode', name='inode 空间紧张', description='Agent 所采样文件系统 inode 使用率', threshold=90, forSeconds=300, unit='percent'),
    dict(metric='task.queue_age', name='任务排队过久', description='按 agent/builder/build 分组的最老排队任务等待秒数', threshold=600, forSeconds=60, unit='seconds'),
    dict(metric='build.failed', name='最新构建失败', description='新构建失败触发独立告警；后续成功恢复，也可手动关闭', threshold=0, forSeconds=0, unit='count', requiresCapability='builder.runs'),
    dict(metric='app.http_p95', name='应用 p95 延迟', description='Traefik 入口 p95，来自 luma-observe', threshold=1, forSeconds=300, unit='seconds', requiresCapability='observe.alerts'),
    dict(metric='app.http_5xx_ratio', name='应用 5xx 占比', description='公开 HTTP 5xx / 总请求，来自 luma-observe', threshold=0.05, forSeconds=300, unit='ratio', requiresCapability='observe.alerts'),
    dict(metric='app.nomad_not_running', name='应用无运行实例', description='应运行的应用持续没有运行实例，来自 luma-observe', threshold=0, forSeconds=300, unit='count', requiresCapability='observe.alerts'),
    dict(metric='app.nomad_failed', name='应用失败 alloc', description='Nomad 仍想跑但失败的 alloc 数，来自 luma-observe', threshold=0, forSeconds=120, unit='count', requiresCapability='observe.alerts'),
    dict(metric='observe.metrics_age', name='观测指标链路中断', description='Collector 自监控样本距今；覆盖采集、指标写入及查询链路，缺失表示观测不可用', threshold=120, forSeconds=180, unit='seconds', requiresCapability='observe.alerts'),
]
PRESETS += task_alerts.PRESETS
METRICS = {p['metric'] for p in PRESETS}
OBSERVE_ALERTS = {
    'app.http_p95': ('luma_app:http_duration_seconds:p95', 'app'),
    'app.http_5xx_ratio': ('luma_app:http_errors:rate5m / clamp_min(luma_app:http_requests:rate5m, 0.001)', 'app'),
    'app.nomad_not_running': ('max by (app) ((luma_observe_job_running == bool 0) * luma_observe_job_active)', 'app'),
    'app.nomad_failed': ('sum by (app) (luma_observe_job_failed)', 'app'),
    'observe.metrics_age': ('label_replace(clamp_min(time()-max(timestamp(otelcol_process_uptime_seconds_total)),0),"app","metrics","","")', 'app'),
}


_SCHEMA_LOCK = threading.Lock()
_SCHEMA_INITIALIZED: set[tuple[str, int, int]] = set()


def _db_identity() -> tuple[str, int, int] | None:
    path = database.database_path().resolve()
    try:
        st = path.stat()
    except OSError:
        return None
    return (str(path), st.st_dev, st.st_ino)


def _ensure_schema() -> None:
    ident = _db_identity()
    if ident is not None:
        with _SCHEMA_LOCK:
            if ident in _SCHEMA_INITIALIZED:
                return
    with database.transaction(immediate=True, owner='alerting.schema') as conn:
        _schema(conn)
    ident = _db_identity()
    if ident is not None:
        with _SCHEMA_LOCK:
            if len(_SCHEMA_INITIALIZED) >= 256:
                _SCHEMA_INITIALIZED.clear()
            _SCHEMA_INITIALIZED.add(ident)


def _schema(conn):
    statements = [
        '''CREATE TABLE IF NOT EXISTS alert_rules(id TEXT PRIMARY KEY,name TEXT NOT NULL,metric TEXT NOT NULL,target TEXT NOT NULL,threshold REAL NOT NULL,for_seconds INTEGER NOT NULL,severity TEXT NOT NULL,enabled INTEGER NOT NULL,repeat_seconds INTEGER NOT NULL,no_data TEXT NOT NULL,silenced_until REAL NOT NULL,created_at REAL NOT NULL,updated_at REAL NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS alert_channels(id TEXT PRIMARY KEY,name TEXT NOT NULL,type TEXT NOT NULL,app_id TEXT NOT NULL,app_secret TEXT NOT NULL,chat_id TEXT NOT NULL,enabled INTEGER NOT NULL,created_at REAL NOT NULL,updated_at REAL NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS alert_rule_channels(rule_id TEXT NOT NULL REFERENCES alert_rules(id) ON DELETE CASCADE,channel_id TEXT NOT NULL REFERENCES alert_channels(id) ON DELETE CASCADE,PRIMARY KEY(rule_id,channel_id))''',
        '''CREATE TABLE IF NOT EXISTS alert_incidents(id INTEGER PRIMARY KEY AUTOINCREMENT,rule_id TEXT NOT NULL,rule_name TEXT NOT NULL,target TEXT NOT NULL,metric TEXT NOT NULL,severity TEXT NOT NULL,status TEXT NOT NULL,value REAL,no_data INTEGER NOT NULL DEFAULT 0,started_at REAL NOT NULL,fired_at REAL,resolved_at REAL,updated_at REAL NOT NULL,acknowledged_at REAL,last_notified_at REAL)''',
        "CREATE UNIQUE INDEX IF NOT EXISTS alert_active_target ON alert_incidents(rule_id,target) WHERE status IN ('pending','firing')",
        'CREATE INDEX IF NOT EXISTS alert_incidents_status ON alert_incidents(status,id DESC)',
        '''CREATE TABLE IF NOT EXISTS alert_dismissals(rule_id TEXT NOT NULL,target TEXT NOT NULL,build_id TEXT NOT NULL,PRIMARY KEY(rule_id,target,build_id))''',
        '''CREATE TABLE IF NOT EXISTS alert_events(id INTEGER PRIMARY KEY AUTOINCREMENT,incident_id INTEGER NOT NULL REFERENCES alert_incidents(id) ON DELETE CASCADE,kind TEXT NOT NULL,at REAL NOT NULL,detail TEXT NOT NULL)''',
        '''CREATE TABLE IF NOT EXISTS alert_outbox(id INTEGER PRIMARY KEY AUTOINCREMENT,channel_id TEXT NOT NULL,incident_id INTEGER,kind TEXT NOT NULL,text TEXT NOT NULL,status TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,next_attempt_at REAL NOT NULL,lease_until REAL,lease_token TEXT,last_error TEXT,created_at REAL NOT NULL,sent_at REAL)''',
        'CREATE INDEX IF NOT EXISTS alert_outbox_due ON alert_outbox(status,next_attempt_at,lease_until)',
        'CREATE TABLE IF NOT EXISTS alert_settings(key TEXT PRIMARY KEY,value TEXT NOT NULL)',
    ]
    for sql in statements:
        conn.execute(sql)
    alert_source_silences.schema(conn)
    conn.execute('''CREATE TABLE IF NOT EXISTS alert_feishu_callbacks(
        app_id TEXT PRIMARY KEY, verification_token TEXT NOT NULL, encrypt_key TEXT NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS alert_card_actions(
        app_id TEXT NOT NULL,event_id TEXT NOT NULL,delivery_id INTEGER NOT NULL REFERENCES alert_outbox(id) ON DELETE CASCADE,
        source_key TEXT NOT NULL,until_at REAL NOT NULL,PRIMARY KEY(app_id,event_id))''')
    conn.execute('CREATE INDEX IF NOT EXISTS alert_card_actions_delivery ON alert_card_actions(delivery_id)')
    columns={r[1] for r in conn.execute('PRAGMA table_info(alert_channels)')}
    for name in ('app_id','app_secret','chat_id','webhook_url','webhook_secret'):
        if name not in columns:
            conn.execute(f"ALTER TABLE alert_channels ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
    if 'log_query' not in {r[1] for r in conn.execute('PRAGMA table_info(alert_rules)')}:
        conn.execute("ALTER TABLE alert_rules ADD COLUMN log_query TEXT NOT NULL DEFAULT '{}'")
    if 'task_query' not in {r[1] for r in conn.execute('PRAGMA table_info(alert_rules)')}:
        conn.execute("ALTER TABLE alert_rules ADD COLUMN task_query TEXT NOT NULL DEFAULT '{}'")
    incident_columns = {r[1] for r in conn.execute('PRAGMA table_info(alert_incidents)')}
    if 'notification_sources' not in incident_columns:
        conn.execute("ALTER TABLE alert_incidents ADD COLUMN notification_sources TEXT NOT NULL DEFAULT '[]'")
    if 'action_token' not in {r[1] for r in conn.execute('PRAGMA table_info(alert_outbox)')}:
        conn.execute("ALTER TABLE alert_outbox ADD COLUMN action_token TEXT NOT NULL DEFAULT ''")
    if 'log_details' not in incident_columns:
        conn.execute("ALTER TABLE alert_incidents ADD COLUMN log_details TEXT NOT NULL DEFAULT '{}'")
    if 'application' not in incident_columns:
        conn.execute("ALTER TABLE alert_incidents ADD COLUMN application TEXT NOT NULL DEFAULT ''")
        conn.execute("UPDATE alert_incidents SET application=target WHERE metric LIKE 'app.%'")
        if 'build_details' in incident_columns:
            conn.execute("UPDATE alert_incidents SET application=COALESCE(json_extract(build_details,'$.service'),'') WHERE metric='build.failed'")
    conn.execute('CREATE INDEX IF NOT EXISTS alert_incidents_app_status ON alert_incidents(application,status,id DESC)')
    conn.execute('CREATE INDEX IF NOT EXISTS alert_incidents_app ON alert_incidents(application,id DESC)')
    if 'build_details' not in {r[1] for r in conn.execute('PRAGMA table_info(alert_incidents)')}:
        conn.execute("ALTER TABLE alert_incidents ADD COLUMN build_details TEXT NOT NULL DEFAULT '{}'")


def _id(prefix):
    return prefix + secrets.token_hex(8)


def _now(now):
    return time.time() if now is None else float(now)


def _num(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else None
    except (ValueError, TypeError):
        return None


def _bounded(value, name, low, high):
    result = _num(value)
    if result is None or not low <= result <= high:
        raise LumaError(f'{name} must be between {low} and {high}')
    return result


def _text(value, name, limit=200):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise LumaError(f'{name} must be non-empty text up to {limit} characters')
    return value.strip()


def _rule(conn, row):
    return dict(taskQuery=json.loads(row['task_query']), logQuery=json.loads(row['log_query']), id=row['id'], name=row['name'], metric=row['metric'], target=row['target'], threshold=row['threshold'],
                forSeconds=row['for_seconds'], severity=row['severity'], enabled=bool(row['enabled']),
                repeatSeconds=row['repeat_seconds'], noData=row['no_data'], silencedUntil=row['silenced_until'],
                channelIds=[r[0] for r in conn.execute('SELECT channel_id FROM alert_rule_channels WHERE rule_id=? ORDER BY channel_id', (row['id'],))])


def _channel(conn, row):
    if row['type'] == 'webhook':
        return dict(
            id=row['id'],
            name=row['name'],
            type='webhook',
            enabled=bool(row['enabled']),
            webhookUrl=row['webhook_url'],
            webhookSecretConfigured=bool(row['webhook_secret']),
        )
    callback = conn.execute('SELECT app_id FROM alert_feishu_callbacks WHERE app_id=?', (row['app_id'],)).fetchone()
    return dict(id=row['id'], name=row['name'], type=row['type'], enabled=bool(row['enabled']),
                appId=row['app_id'],chatId=row['chat_id'],appSecretConfigured=bool(row['app_secret']),
                cardActionsEnabled=bool(callback), callbackPath='/v1/alerting/feishu/callback/' + row['app_id'])


def _incident(row, *, summary=False):
    mapping = {'rule_id':'ruleId','rule_name':'ruleName','no_data':'noData','started_at':'startedAt','fired_at':'firedAt','resolved_at':'resolvedAt','updated_at':'updatedAt','acknowledged_at':'acknowledgedAt','last_notified_at':'lastNotifiedAt'}
    result = {mapping.get(k,k): (bool(v) if k == 'no_data' else v) for k,v in dict(row).items() if k not in ('build_details', 'log_details', 'notification_sources')}
    result['buildDetails'] = json.loads(row['build_details'])
    details = json.loads(row['log_details'])
    if details and not summary:
        from ..log_alert_rules import bounded_samples
        details = {**details, 'samples': bounded_samples(details.get('samples'))}
    if summary and details:
        details = {**details, 'summary': next(iter(details.get('samples', [])), {}).get('_msg', '')}
        details.pop('samples', None)
    result['logDetails'] = details
    return result


def _delivery(row):
    mapping = {'channel_id':'channelId','incident_id':'incidentId','next_attempt_at':'nextAttemptAt','last_error':'lastError','created_at':'createdAt','sent_at':'sentAt'}
    return {mapping.get(k,k):v for k,v in dict(row).items() if k not in {'text','lease_until','lease_token','action_token'}}


def _event(conn, incident, kind, now, detail=''):
    conn.execute('INSERT INTO alert_events(incident_id,kind,at,detail) VALUES(?,?,?,?)',(incident,kind,now,detail))


def _setting(conn, key, default='0'):
    row = conn.execute('SELECT value FROM alert_settings WHERE key=?',(key,)).fetchone()
    return row[0] if row else default


def save_rule(body, *, now=None):
    now = _now(now)
    _ensure_schema()
    with database.transaction(immediate=True) as conn:
        identifier = _text(body['id'],'id',128) if body.get('id') is not None else _id('rule_')
        existing = conn.execute('SELECT * FROM alert_rules WHERE id=?',(identifier,)).fetchone()
        data = {**(_rule(conn,existing) if existing else dict(enabled=True,target='*',repeatSeconds=3600,noData='keep',silencedUntil=0,channelIds=[],severity='warning',forSeconds=300)),**body}
        name = _text(data.get('name'),'name')
        metric = data.get('metric')
        if metric not in METRICS:
            raise LumaError('unsupported alert metric')
        if data.get('severity') not in ('warning','critical') or data.get('noData') not in ('keep','alert'):
            raise LumaError('invalid severity or noData policy')
        if not isinstance(data.get('enabled'), bool):
            raise LumaError('enabled must be a boolean')
        target = _text(data.get('target'),'target',300)
        if metric == 'observe.metrics_age' and target != 'metrics':
            raise LumaError('Observe metrics rules require the fixed target metrics')
        log_query = {}
        if metric == 'app.log_matches':
            try:
                log_query = normalize_log_rule(target, data.get('logQuery'))
            except ValueError as exc:
                raise LumaError(str(exc)) from exc
            count = conn.execute("SELECT count(*) FROM alert_rules WHERE metric='app.log_matches' AND id!=?", (identifier,)).fetchone()[0]
            if count >= MAX_RULES:
                raise LumaError('At most 20 log alert rules are supported')
        data['logQuery'] = log_query
        task_query = {}
        if metric in task_alerts.METRICS:
            try:
                task_query = task_alerts.normalize(metric, target, data.get('taskQuery', {}))
            except ValueError as exc:
                raise LumaError(str(exc)) from exc
            placeholders = ','.join('?' for _ in task_alerts.METRICS)
            count = conn.execute(f"SELECT count(*) FROM alert_rules WHERE metric IN ({placeholders}) AND id!=?", (*sorted(task_alerts.METRICS), identifier)).fetchone()[0]
            if count >= task_alerts.MAX_RULES:
                raise LumaError('At most 20 task metric alert rules are supported')
        data['taskQuery'] = task_query
        threshold = _bounded(data.get('threshold'),'threshold',0,31536000)
        duration = int(_bounded(data.get('forSeconds'),'forSeconds',0,86400))
        repeat = int(_bounded(data.get('repeatSeconds'),'repeatSeconds',60,604800))
        silence = _bounded(data.get('silencedUntil'),'silencedUntil',0,now+604800)
        channels = data.get('channelIds')
        if not isinstance(channels,list) or len(channels)>20 or any(not isinstance(c,str) for c in channels):
            raise LumaError('channelIds must be a list of channel IDs')
        for channel in channels:
            if not conn.execute('SELECT 1 FROM alert_channels WHERE id=?',(channel,)).fetchone():
                raise LumaError('notification channel not found')
        if existing and any(data.get(k) != _rule(conn,existing).get(k) for k in ('metric','target','threshold','forSeconds','noData','enabled','logQuery','taskQuery')):
            _close_rule(conn,identifier,now,'rule_changed')
        conn.execute('INSERT OR REPLACE INTO alert_rules(id,name,metric,target,threshold,for_seconds,severity,enabled,repeat_seconds,no_data,silenced_until,created_at,updated_at,log_query,task_query) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (identifier,name,metric,target,threshold,duration,data['severity'],int(data['enabled']),repeat,data['noData'],silence,existing['created_at'] if existing else now,now,json.dumps(log_query),json.dumps(task_query)))
        conn.execute('DELETE FROM alert_rule_channels WHERE rule_id=?',(identifier,))
        conn.executemany('INSERT INTO alert_rule_channels VALUES(?,?)',[(identifier,c) for c in set(channels)])
        return _rule(conn,conn.execute('SELECT * FROM alert_rules WHERE id=?',(identifier,)).fetchone())


def save_channel(body, *, now=None):
    now = _now(now)
    _ensure_schema()
    with database.transaction(immediate=True) as conn:
        identifier = _text(body['id'],'id',128) if body.get('id') is not None else _id('channel_')
        old = conn.execute('SELECT * FROM alert_channels WHERE id=?',(identifier,)).fetchone()
        name = _text(body.get('name',old['name'] if old else None),'name')
        channel_type = body.get('type', old['type'] if old else 'feishu')
        if channel_type not in ('feishu', 'webhook'):
            raise LumaError('only Feishu and webhook notification channels are supported')
        if old and 'type' in body and channel_type != old['type']:
            raise LumaError('notification channel type cannot be changed after creation')
        enabled = body.get('enabled',bool(old['enabled']) if old else True)
        if not isinstance(enabled,bool):
            raise LumaError('enabled must be a boolean')
        legacy={r[1] for r in conn.execute('PRAGMA table_info(alert_channels)')}
        if channel_type == 'webhook':
            webhook_url = validate_webhook_url(body.get('webhookUrl', old['webhook_url'] if old else ''))
            if 'webhookSecret' in body:
                webhook_secret = validate_webhook_secret(body['webhookSecret'])
            else:
                webhook_secret = (
                    database.decode_secret(conn, old['webhook_secret'], 'alert_channels', identifier, 'webhook_secret')
                    if old and old['webhook_secret']
                    else ''
                )
            encoded_webhook_secret = (
                database.encode_secret(conn, webhook_secret, 'alert_channels', identifier, 'webhook_secret')
                if webhook_secret
                else ''
            )
            columns=['id','name','type','app_id','app_secret','chat_id','webhook_url','webhook_secret','enabled','created_at','updated_at']
            values=[identifier,name,'webhook','','','',webhook_url,encoded_webhook_secret,int(enabled),old['created_at'] if old else now,now]
            if 'webhook' in legacy:
                columns.extend(['webhook','secret']);values.extend(['',''])
            updates='name=excluded.name,app_id=excluded.app_id,app_secret=excluded.app_secret,chat_id=excluded.chat_id,webhook_url=excluded.webhook_url,webhook_secret=excluded.webhook_secret,enabled=excluded.enabled,updated_at=excluded.updated_at'
            if 'webhook' in legacy: updates+=",webhook='',secret=''"
            conn.execute('INSERT INTO alert_channels('+','.join(columns)+') VALUES('+','.join('?' for _ in values)+') ON CONFLICT(id) DO UPDATE SET '+updates,values)
            return _channel(conn, conn.execute('SELECT * FROM alert_channels WHERE id=?',(identifier,)).fetchone())
        app_id = body.get('appId',old['app_id'] if old else '')
        app_secret = body.get('appSecret',database.decode_secret(conn, old['app_secret'], 'alert_channels', identifier, 'app_secret') if old else '')
        chat_id = body.get('chatId',old['chat_id'] if old else '')
        validate_credentials(app_id,app_secret,chat_id)
        columns=['id','name','type','app_id','app_secret','chat_id','webhook_url','webhook_secret','enabled','created_at','updated_at']
        values=[identifier,name,'feishu',app_id,database.encode_secret(conn, app_secret, 'alert_channels', identifier, 'app_secret'),chat_id,'','',int(enabled),old['created_at'] if old else now,now]
        if 'webhook' in legacy:
            columns.extend(['webhook','secret']);values.extend(['',''])
        updates='name=excluded.name,app_id=excluded.app_id,app_secret=excluded.app_secret,chat_id=excluded.chat_id,webhook_url=excluded.webhook_url,webhook_secret=excluded.webhook_secret,enabled=excluded.enabled,updated_at=excluded.updated_at'
        if 'webhook' in legacy: updates+=",webhook='',secret=''"
        conn.execute('INSERT INTO alert_channels('+','.join(columns)+') VALUES('+','.join('?' for _ in values)+') ON CONFLICT(id) DO UPDATE SET '+updates,values)
        if 'cardActionsEnabled' in body:
            from .feishu_callbacks import save_config
            save_config(conn, app_id, body)
        if old and old['app_id'] != app_id:
            conn.execute('DELETE FROM alert_feishu_callbacks WHERE app_id=? AND NOT EXISTS(SELECT 1 FROM alert_channels WHERE app_id=?)', (old['app_id'], old['app_id']))
        return _channel(conn, conn.execute('SELECT * FROM alert_channels WHERE id=?',(identifier,)).fetchone())


def _cancel_fault_notifications(conn, identifier, reason):
    conn.execute("UPDATE alert_outbox SET status='cancelled',last_error=? WHERE incident_id=? AND kind IN ('firing','reminder') AND status IN ('pending','retry')",(reason,identifier))


def _close_incident(conn, row, now, reason, detail=''):
    conn.execute("UPDATE alert_incidents SET status='closed',resolved_at=?,updated_at=? WHERE id=?",(now,now,row['id']))
    _cancel_fault_notifications(conn,row['id'],'Incident closed')
    _event(conn,row['id'],reason,now,detail)


def _close_rule(conn,identifier,now,reason):
    conn.execute('DELETE FROM alert_source_silences WHERE rule_id=?', (identifier,))
    # New metric conditions can be evaluated afresh. A manually dismissed build
    # stays dismissed when a rule is edited or temporarily disabled.
    if reason == 'rule_deleted':
        conn.execute('DELETE FROM alert_dismissals WHERE rule_id=?',(identifier,))
    else:
        conn.execute("DELETE FROM alert_dismissals WHERE rule_id=? AND build_id=''",(identifier,))
    for row in conn.execute("SELECT id FROM alert_incidents WHERE rule_id=? AND status IN ('pending','firing')",(identifier,)).fetchall():
        _close_incident(conn,row,now,reason,'Rule changed or removed; closure is not evidence of metric recovery')


def _enqueue(conn,channel,incident,kind,text,now):
    return conn.execute("INSERT INTO alert_outbox(channel_id,incident_id,kind,text,status,next_attempt_at,created_at) VALUES(?,?,?,?,'pending',?,?)",(channel,incident,kind,text,now,now)).lastrowid


def _notify(conn,rule,incident,kind,now,cluster):
    if kind in ('firing','reminder') and incident['acknowledged_at'] is not None:
        return False
    silence = max(float(_setting(conn,'silenced_until')),rule['silenced_until'])
    if now < silence and kind != 'resolved':
        _event(conn,incident['id'],'notification_silenced',now,kind)
        return False
    channels = conn.execute('SELECT c.id FROM alert_channels c JOIN alert_rule_channels rc ON rc.channel_id=c.id WHERE rc.rule_id=? AND c.enabled=1',(rule['id'],)).fetchall()
    if not channels:
        return False
    view = alert_source_silences.notification_view(conn, rule, incident, now) if kind != 'resolved' else None
    if kind != 'resolved' and view is None:
        return False
    label = {'firing':'告警触发','resolved':'告警恢复','reminder':'告警持续'}[kind]
    value = '无新鲜数据' if incident['no_data'] else f"{incident['value']:g}"
    threshold = f"{rule['threshold']:g}"
    if rule['metric'] == 'app.memory':
        value += '' if incident['no_data'] else '%'
        threshold += '%'
    elif rule['metric'] == 'app.task_completion_missing':
        # The query is boolean (1 = no completion in the window), not a count.
        window = json.loads(rule['task_query']).get('windowSeconds', 300)
        if not incident['no_data']:
            value = '无完成记录' if incident['value'] > 0 else '有完成记录'
        threshold = f'{window} 秒内至少 1 次完成'
    elif rule['metric'] in ('app.task_heartbeat_age', 'app.task_queue_wait_p95', 'observe.metrics_age'):
        # Queue wait P95 beyond the SDK's top finite bucket reports that bound.
        capped = rule['metric'] == 'app.task_queue_wait_p95' and not incident['no_data'] and incident['value'] >= task_alerts.QUEUE_WAIT_TOP_BUCKET
        value = ('≥ ' if capped else '') + value + ('' if incident['no_data'] else ' 秒')
        threshold += ' 秒'
    if view and view['details'] and not incident['no_data']:
        value = f"{view['details']['matchCount']:g}"
    fallback = f"Luma {label} · {rule['name']}\n集群：{cluster}\n对象：{incident['target']}\n级别：{severity_label(rule['severity'])}\n当前值：{value}；阈值：{threshold}\n事件编号：{incident['id']}\n请在 Dashboard → 可观测 → 告警中心查看。"
    details = json.loads(incident['build_details'])
    if details:
        value = '无新鲜数据' if incident['no_data'] else ('已恢复' if kind == 'resolved' else '失败')
        fallback += '\n' + '\n'.join(f'{name}：{value}' for name,value in detail_rows(details))
        fallback += '\n' + (details.get('url') or f"luma build logs {details['buildId']}")
    log_details = view['details'] if view else json.loads(incident['log_details'])
    if log_details:
        fallback += '\n' + '\n'.join(f'{name}：{value}' for name,value in log_alert_details.detail_rows(log_details))
        fallback += '\n' + log_details.get('incidentUrl', '')
    event_payload: dict[str, Any] = {
        'incidentId': incident['id'],
        'ruleId': rule['id'],
        'ruleName': rule['name'],
        'metric': rule['metric'],
        'target': incident['target'],
        'severity': rule['severity'],
        'value': value,
        'threshold': threshold,
        'cluster': cluster,
        'kind': kind,
        'noData': bool(incident['no_data']),
    }
    if details:
        event_payload['buildDetails'] = details
    if log_details:
        event_payload['logDetails'] = log_details
    text = alert_outbox_text(
        kind=kind,
        fallback=fallback,
        card=feishu_alert_card(
            kind=kind,
            title=rule['name'],
            cluster=cluster,
            target=incident['target'],
            severity=rule['severity'],
            value=value,
            threshold=threshold,
            incident_id=incident['id'],
            build_details=details,
            log_details=log_details,
            task_details=({**json.loads(rule['task_query']), 'description': next(p['description'] for p in task_alerts.PRESETS if p['metric'] == rule['metric'])} if rule['metric'] in task_alerts.METRICS else None),
        ),
        event=event_payload,
    )
    for channel in channels:
        if kind == 'resolved' and not conn.execute("SELECT 1 FROM alert_outbox WHERE incident_id=? AND channel_id=? AND kind IN ('firing','reminder') AND status IN ('sent','sending')",(incident['id'],channel['id'])).fetchone():
            continue
        delivery = _enqueue(conn,channel['id'],incident['id'],kind,text,now)
        if view:
            payload = json.loads(text)
            payload['sources'] = view['sources']
            from .feishu_callbacks import attach_actions
            payload = attach_actions(conn, channel['id'], delivery, payload)
            conn.execute('UPDATE alert_outbox SET text=? WHERE id=?', (json.dumps(payload, ensure_ascii=False), delivery))
        if now < silence:
            conn.execute('UPDATE alert_outbox SET next_attempt_at=? WHERE id=?',(silence,delivery))
    conn.execute('UPDATE alert_incidents SET last_notified_at=? WHERE id=?',(now,incident['id']))
    if view:
        conn.execute('UPDATE alert_incidents SET notification_sources=? WHERE id=?', (json.dumps(view['keys']), incident['id']))
    return True


def _latest_builds(state):
    latest = {}
    for identifier,item in (state.get('buildRuns') or {}).items():
        if not isinstance(item,dict): continue
        request = item.get('request') if isinstance(item.get('request'),dict) else {}
        target = str(item.get('applicationRef') or item.get('slug') or request.get('name') or request.get('application') or item.get('projectKey') or item.get('app') or item.get('name') or item.get('service') or item.get('id') or '')
        order = (_num(item.get('createdAt')) or 0, str(identifier))
        if target and (target not in latest or order > latest[target][0]):
            latest[target] = (order,{**item,'id':item.get('id') or identifier})
    return {target:item for target,(_,item) in latest.items()}


def _capture_build_details(conn, row, run, domain):
    previous = json.loads(row['build_details'])
    # Timestamps have second precision; final failure metadata can arrive in
    # the same second as the first failing progress event.
    revision = hashlib.sha256(json.dumps([run.get(k) for k in ('updatedAt','completedAt','message','buildContext')],sort_keys=True).encode()).hexdigest()
    if previous.get('buildId') == run['id'] and previous.get('sourceRevision') == revision:
        return
    events = run.get('events')
    if not isinstance(events,list):
        # Read a bounded tail only when the failing build changes, not all logs
        # on every evaluation. The snapshot survives history retention.
        events = [database.decode_payload(conn, r[1], 'control_events', 'buildRuns', run['id'], 'events', r[0]) for r in conn.execute("SELECT position,payload FROM control_events WHERE kind='buildRuns' AND entity_id=? AND stream='events' ORDER BY position DESC LIMIT 100",(run['id'],))][::-1]
    details = build_details(run, events[-100:], domain)
    if previous.get('buildId') == run['id']:
        details = {**previous, **details}
    details['sourceRevision'] = revision
    conn.execute('UPDATE alert_incidents SET build_details=?,application=? WHERE id=?',(json.dumps(details,ensure_ascii=False),details.get('service', ''),row['id']))


def _observations(state,metric,now, *, threshold=float('inf')):
    result = {}
    if metric == 'app.memory':
        return container_alerts.observations(state, now, threshold)
    elif metric.startswith('node.'):
        keys = {'node.cpu':'cpuPercent','node.memory':'memoryUsedPercent','node.disk':'diskUsedPercent','node.inode':'inodesUsedPercent'}
        for target,node in (state.get('nodes') or {}).items():
            if not isinstance(node,dict): continue
            agent = node.get('agent') or {}
            seen = _num(agent.get('lastSeen'))
            if metric == 'node.offline':
                result[target] = max(0,now-seen) if seen else None
            else:
                sampled = _num(agent.get('metricsCollectedAt',seen))
                fresh = seen and sampled and 0<=now-seen<=120 and 0<=now-sampled<=120
                result[target] = _num((agent.get('metrics') or {}).get(keys[metric])) if fresh else None
                if metric == 'node.cpu' and agent.get('os') == 'darwin': result[target] = None
    elif metric == 'task.queue_age':
        if '_alertQueueAge' in state:
            return state['_alertQueueAge']
        for collection,kind in [('agentTasks','agent'),('buildRuns','build')]:
            records = (state.get(collection) or {}).values()
            times = [_num(x.get('createdAt')) for x in records if isinstance(x,dict) and x.get('status')=='queued']
            valid = [t for t in times if t and t<=now]
            result[kind] = now-min(valid) if valid else (None if times else 0)
    elif metric == 'build.failed':
        for target,item in _latest_builds(state).items():
            result[target] = 1 if item.get('status') in ('failed','error') else (0 if item.get('status') in ('succeeded','success','completed') else None)
    elif metric in OBSERVE_ALERTS:
        return dict((state.get('_observeAlerts') or {}).get(metric) or {})
    return result


def tick(state: dict[str,Any], *, now=None, services=None):
    """Evaluate once; no network. Call every 15 seconds independently of browser state."""
    now = _now(now)
    _ensure_schema()
    with database.transaction(immediate=True) as conn:
        conn.execute('DELETE FROM alert_source_silences WHERE until_at<?', (now - 86400,))
        previous = float(_setting(conn,'last_evaluated_at'))
        rules = conn.execute('SELECT * FROM alert_rules WHERE enabled=1').fetchall()
        for rule in rules:
            builds = _latest_builds(state) if rule['metric']=='build.failed' else {}
            log_sample = (state.get('_logAlerts') or {}).get(rule['id'])
            if rule['metric'] in task_alerts.METRICS:
                observations = {rule['target']: _num((state.get('_taskAlerts') or {}).get(rule['id']))}
            elif rule['metric'] == 'app.log_matches':
                observations = {rule['target']: _num(log_sample.get('value') if isinstance(log_sample, dict) else log_sample)}
            else:
                observations = _observations(state,rule['metric'],now,threshold=rule['threshold'])
            if rule['target'] != '*': observations = {rule['target']:observations.get(rule['target'])}
            active = {r['target']:r for r in conn.execute("SELECT * FROM alert_incidents WHERE rule_id=? AND status IN ('pending','firing')",(rule['id'],))}
            dismissals = {(r['target'],r['build_id']) for r in conn.execute('SELECT target,build_id FROM alert_dismissals WHERE rule_id=?',(rule['id'],))}
            dismissed_builds = {build_id for _,build_id in dismissals if build_id}
            # Missing targets cannot be silently reported recovered.
            observations.update({target:None for target in active if target not in observations})
            for target,value in observations.items():
                row = active.get(target)
                no_data = value is None
                build = builds.get(target)
                build_id = build['id'] if build else ''
                # Display metadata may change after a failed build; its ID is stable.
                if build_id and build_id in dismissed_builds:
                    continue
                if (target,build_id) in dismissals:
                    # Build dismissals belong to an attempt, even after rule edits
                    # or history cleanup. Metric dismissals end on observed recovery.
                    if rule['metric']=='build.failed' or no_data or value > rule['threshold']:
                        continue
                    conn.execute("DELETE FROM alert_dismissals WHERE rule_id=? AND target=? AND build_id=''",(rule['id'],target))
                if build and no_data:
                    # A retry in progress waits for its outcome. Canceling it
                    # leaves the previous failure active, with its reminder policy.
                    if build.get('status')=='canceled' and row and json.loads(row['build_details']).get('buildId'):
                        build, value, no_data = None, 1, False
                    else:
                        continue
                if no_data and rule['no_data']=='keep':
                    if row:
                        # Missing samples break the continuous pending duration, but retain firing state.
                        conn.execute('UPDATE alert_incidents SET no_data=1,updated_at=?,started_at=CASE WHEN status=\'pending\' THEN ? ELSE started_at END WHERE id=?',(now,now,row['id']))
                    continue
                breached = no_data or value > rule['threshold']
                if breached:
                    if row and build and build.get('status') in ('failed','error'):
                        previous_build = json.loads(row['build_details']).get('buildId')
                        # Backfill old snapshots in place, but do not carry a
                        # no-data or older attempt's acknowledgement into a new failure.
                        new_attempt = previous_build or row['no_data'] or (_num(build.get('createdAt')) or 0) > row['started_at']
                        if previous_build != build_id and new_attempt:
                            _close_incident(conn,row,now,'build_superseded',build_id)
                            row = None
                    if row is None:
                        identifier = conn.execute("INSERT INTO alert_incidents(rule_id,rule_name,target,metric,severity,status,value,no_data,started_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?,?,?)",(rule['id'],rule['name'],target,rule['metric'],rule['severity'],value,int(no_data),now,now)).lastrowid
                        _event(conn,identifier,'pending',now)
                    else:
                        identifier = row['id']
                        # A Manager pause cannot count as continuously observed threshold breach.
                        restart = (previous and now-previous>60) or (row['no_data'] and rule['no_data']=='keep')
                        start = now if row['status']=='pending' and restart else row['started_at']
                        conn.execute('UPDATE alert_incidents SET value=?,no_data=?,updated_at=?,started_at=? WHERE id=?',(value,int(no_data),now,start,identifier))
                    current = conn.execute('SELECT * FROM alert_incidents WHERE id=?',(identifier,)).fetchone()
                    if target in builds and builds[target].get('status') in ('failed','error'):
                        _capture_build_details(conn,current,builds[target],state.get('domain',''))
                        current = conn.execute('SELECT * FROM alert_incidents WHERE id=?',(identifier,)).fetchone()
                    if rule['metric'].startswith('app.'):
                        if current['application'] != target:
                            conn.execute('UPDATE alert_incidents SET application=? WHERE id=?', (target, identifier))
                        if rule['metric']=='app.log_matches' and isinstance(log_sample, dict) and not no_data:
                            stored = json.loads(current['log_details'])
                            if log_sample.get('sampledAt') and stored.get('sampledAt') != log_sample['sampledAt']:
                                details = log_alert_details.snapshot({'target':target,'logQuery':json.loads(rule['log_query'])}, log_sample)
                                details.update(log_alert_details.links(details, identifier, state.get('domain', '')))
                                conn.execute('UPDATE alert_incidents SET log_details=? WHERE id=?', (json.dumps(details,ensure_ascii=False), identifier))
                        current = conn.execute('SELECT * FROM alert_incidents WHERE id=?',(identifier,)).fetchone()
                    if current['status']=='pending' and now-current['started_at']>=rule['for_seconds']:
                        conn.execute("UPDATE alert_incidents SET status='firing',fired_at=? WHERE id=?",(now,identifier))
                        _event(conn,identifier,'firing',now)
                        _notify(conn,rule,current,'firing',now,str(state.get('clusterId') or ''))
                    elif current['status']=='firing' and not current['acknowledged_at']:
                        # Silence expiry sends an active alert even if initial firing was suppressed.
                        kind = alert_source_silences.notification_kind(conn,rule,current,now)
                        if kind and now>=max(float(_setting(conn,'silenced_until')),rule['silenced_until']):
                            _notify(conn,rule,current,kind,now,str(state.get('clusterId') or ''))
                elif row:
                    conn.execute("UPDATE alert_incidents SET status='resolved',value=?,no_data=0,resolved_at=?,updated_at=? WHERE id=?",(value,now,now,row['id']))
                    _event(conn,row['id'],'resolved',now)
                    # Do not emit an obsolete firing after recovery, e.g. an outage during maintenance.
                    _cancel_fault_notifications(conn,row['id'],'Incident recovered before delivery')
                    if row['status']=='firing' and row['last_notified_at'] is not None:
                        current = conn.execute('SELECT * FROM alert_incidents WHERE id=?',(row['id'],)).fetchone()
                        _notify(conn,rule,current,'resolved',now,str(state.get('clusterId') or ''))
        conn.execute("INSERT INTO alert_settings VALUES('last_evaluated_at',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(now),))
    return {'evaluatedAt':now,'rules':len(rules)}


def deliver_pending(*, now=None, transport: Callable = send_feishu, webhook_transport: Callable = send_webhook, limit=10):
    """Claim durable leases, send outside transaction, retry up to eight attempts."""
    now = _now(now)
    _ensure_schema()
    count = 0
    for _ in range(min(max(int(limit),0),100)):
        lease = secrets.token_hex(16)
        with database.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM alert_outbox WHERE ((status IN ('pending','retry') AND next_attempt_at<=?) OR (status='sending' AND lease_until<=?)) ORDER BY id LIMIT 1",(now,now)).fetchone()
            if not row: break
            if row['attempts']>=8:
                conn.execute("UPDATE alert_outbox SET status='failed',last_error='Delivery attempts exhausted after interrupted sends',lease_until=NULL,lease_token=NULL WHERE id=?",(row['id'],))
                continue
            if row['kind'] in ('firing','reminder'):
                current = conn.execute('SELECT i.status,i.acknowledged_at,r.enabled FROM alert_incidents i LEFT JOIN alert_rules r ON r.id=i.rule_id WHERE i.id=?',(row['incident_id'],)).fetchone()
                if not current or current['status']!='firing' or not current['enabled'] or current['acknowledged_at'] is not None:
                    conn.execute("UPDATE alert_outbox SET status='cancelled',last_error='Incident no longer firing or rule disabled',lease_until=NULL,lease_token=NULL WHERE id=?",(row['id'],))
                    continue
                if alert_source_silences.delivery_is_silenced(conn, row, now):
                    conn.execute("UPDATE alert_outbox SET status='cancelled',last_error='Alert source silenced',lease_until=NULL,lease_token=NULL WHERE id=?", (row['id'],))
                    conn.execute("UPDATE alert_incidents SET notification_sources='[]' WHERE id=?", (row['incident_id'],))
                    continue
            channel = conn.execute('SELECT * FROM alert_channels WHERE id=?',(row['channel_id'],)).fetchone()
            if not channel or not channel['enabled']:
                conn.execute("UPDATE alert_outbox SET status='cancelled',last_error='Channel unavailable or disabled' WHERE id=?",(row['id'],))
                continue
            if row['kind'] != 'test':
                silence = float(_setting(conn,'silenced_until'))
                incident = conn.execute('SELECT rule_id FROM alert_incidents WHERE id=?',(row['incident_id'],)).fetchone()
                rule = conn.execute('SELECT silenced_until FROM alert_rules WHERE id=?',(incident['rule_id'],)).fetchone() if incident else None
                silence = max(silence,rule[0] if rule else 0)
                if silence > now:
                    conn.execute("UPDATE alert_outbox SET status='retry',next_attempt_at=?,lease_until=NULL,lease_token=NULL WHERE id=?",(silence,row['id']))
                    continue
            # Keep order within an incident/channel across a retry, especially firing -> recovery.
            earlier = conn.execute("SELECT 1 FROM alert_outbox WHERE id<? AND channel_id=? AND incident_id IS ? AND status IN ('pending','retry','sending')",(row['id'],row['channel_id'],row['incident_id'])).fetchone()
            if earlier:
                conn.execute('UPDATE alert_outbox SET next_attempt_at=? WHERE id=?',(now+15,row['id']))
                continue
            conn.execute("UPDATE alert_outbox SET status='sending',attempts=attempts+1,lease_until=?,lease_token=? WHERE id=?",(now+60,lease,row['id']))
            channel_type = channel['type']
            text = row['text']
            if channel_type == 'webhook':
                webhook_url = channel['webhook_url']
                webhook_secret = (
                    database.decode_secret(conn, channel['webhook_secret'], 'alert_channels', channel['id'], 'webhook_secret')
                    if channel['webhook_secret']
                    else ''
                )
                app_id = app_secret = chat_id = ''
            else:
                app_id, app_secret, chat_id = (
                    channel['app_id'],
                    database.decode_secret(conn, channel['app_secret'], 'alert_channels', channel['id'], 'app_secret'),
                    channel['chat_id'],
                )
                webhook_url = webhook_secret = ''
            namespace=_setting(conn,'notification_namespace','')
            if not namespace:
                namespace=secrets.token_hex(16)
                conn.execute("INSERT INTO alert_settings VALUES('notification_namespace',?)",(namespace,))
            delivery_uuid=hashlib.sha256(f"{namespace}:{row['id']}".encode()).hexdigest()[:40]
        error = None
        retryable = True
        try:
            if channel_type == 'webhook':
                webhook_transport(webhook_url, webhook_secret, text, delivery_uuid)
            else:
                transport(app_id,app_secret,chat_id,text,delivery_uuid)
        except (FeishuError, WebhookError) as exc:
            error,retryable = str(exc),exc.retryable
        except Exception:
            # Even HTTP/server errors can contain echoed secrets. Persist a fixed diagnostic only.
            if channel_type == 'webhook':
                error = 'Notification failed; check webhook URL, TLS certificate, network, and endpoint status'
            else:
                error = 'Notification failed; check Feishu application credentials, group access, network, and rate limits'
        with database.transaction(immediate=True) as conn:
            claimed = conn.execute('SELECT * FROM alert_outbox WHERE id=? AND lease_token=?',(row['id'],lease)).fetchone()
            if not claimed: continue
            status = ('failed' if claimed['attempts']>=8 or not retryable else 'retry') if error else 'sent'
            if error and claimed['kind'] in ('firing','reminder'):
                current = conn.execute('SELECT status,acknowledged_at FROM alert_incidents WHERE id=?',(claimed['incident_id'],)).fetchone()
                if not current or current['status'] in ('resolved','closed') or current['acknowledged_at'] is not None:
                    status,error = 'cancelled','Incident closed while notification was in flight'
            conn.execute('UPDATE alert_outbox SET status=?,last_error=?,next_attempt_at=?,sent_at=?,lease_until=NULL,lease_token=NULL WHERE id=? AND lease_token=?',
                         (status,error,now+min(3600,15*2**min(claimed['attempts']-1,8)),None if error else now,row['id'],lease))
        count += 1
    return {'processed':count}


def load_evaluation_state(*, now=None):
    """Read current samples and SQL summaries without materializing historical event bodies."""
    now = _now(now)
    with database.transaction(immediate=False) as conn:
        database.ensure_initialized(conn)
        row = conn.execute("SELECT payload FROM control_config WHERE key='clusterId'").fetchone()
        result = {'clusterId':database.decode_payload(conn, row[0], 'control_config', 'clusterId') if row else '', 'nodes':{}, 'buildRuns':{}, '_alertQueueAge':{}}
        row = conn.execute("SELECT payload FROM control_config WHERE key='domain'").fetchone()
        result['domain'] = database.decode_payload(conn, row[0], 'control_config', 'domain') if row else ''
        for row in conn.execute("SELECT id,payload FROM control_entities WHERE kind='nodes'"):
            result['nodes'][row['id']] = database.decode_payload(conn, row['payload'], 'control_entities', 'nodes', row['id'])
        for collection,kind in [('agentTasks','agent'),('buildRuns','build')]:
            row = conn.execute("SELECT COUNT(*) n,MIN(CASE WHEN created_at>0 AND created_at<=? THEN created_at END) oldest FROM control_entities WHERE kind=? AND status='queued'",(now,collection)).fetchone()
            result['_alertQueueAge'][kind] = now-row['oldest'] if row['oldest'] is not None else (None if row['n'] else 0)
        # Window query returns one small summary per application. Detailed events remain separate.
        rows = conn.execute("""SELECT id,payload FROM (SELECT id,payload,ROW_NUMBER() OVER (PARTITION BY CASE WHEN app='' THEN id ELSE app END ORDER BY created_at DESC,id DESC) rank FROM control_entities WHERE kind='buildRuns') WHERE rank=1""")
        for row in rows:
            result['buildRuns'][row['id']] = database.decode_payload(conn, row['payload'], 'control_entities', 'buildRuns', row['id'])
        table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='alert_rules'").fetchone()
        result['_observeMetrics'] = {str(item[0]) for item in conn.execute("SELECT DISTINCT metric FROM alert_rules WHERE enabled=1")} if table else set()
        if 'app.memory' in result['_observeMetrics']:
            for row in conn.execute("SELECT key,payload FROM control_config WHERE key IN ('nomadAddr','nomadToken')"):
                result[row['key']] = database.decode_payload(conn, row['payload'], 'control_config', row['key'])
        log_columns = {r[1] for r in conn.execute('PRAGMA table_info(alert_rules)')} if table else set()
        log_rules = [dict(id=r['id'], target=r['target'], logQuery=json.loads(r['log_query']))
                     for r in conn.execute("SELECT id,target,log_query FROM alert_rules WHERE enabled=1 AND metric='app.log_matches' LIMIT 20")] if 'log_query' in log_columns else []
        placeholders = ','.join('?' for _ in task_alerts.METRICS)
        task_rules = [dict(id=r['id'], metric=r['metric'], target=r['target'], taskQuery=json.loads(r['task_query']))
                      for r in conn.execute(f"SELECT id,metric,target,task_query FROM alert_rules WHERE enabled=1 AND metric IN ({placeholders}) LIMIT 20", tuple(sorted(task_alerts.METRICS)))] if 'task_query' in log_columns else []
    from .log_alerts import samples
    result['_logAlerts'] = samples(log_rules, now)
    if 'app.memory' in result['_observeMetrics']:
        container_alerts.hydrate(result)
    result['_taskAlerts'] = task_alerts.hydrate(result, task_rules)
    _hydrate_observe_alerts(result)
    return result


def _hydrate_observe_alerts(state: dict[str, Any]) -> None:
    """Fill instant observe samples outside the SQLite transaction. Fail open."""
    wanted = set(state.get('_observeMetrics') or ()) & set(OBSERVE_ALERTS)
    alerts: dict[str, dict[str, float]] = {}
    if wanted:
        from .observe import instant_values
        for metric in wanted:
            expr, label = OBSERVE_ALERTS[metric]
            alerts[metric] = instant_values(state, expr, label)
    state['_observeAlerts'] = alerts


def retention_plan(conn, *, cutoff):
    """Read-only plan; caller initializes schema before entering its snapshot."""
    cutoff = _bounded(cutoff,'cutoff',0,253402300799)
    deliveries = conn.execute("""SELECT id,length(text) size FROM alert_outbox o
        WHERE created_at<? AND status IN ('sent','failed','cancelled')
        AND (incident_id IS NULL OR NOT EXISTS(SELECT 1 FROM alert_incidents i WHERE i.id=o.incident_id AND i.status IN ('pending','firing')))
        ORDER BY id LIMIT 1001""",(cutoff,)).fetchall()
    incidents = conn.execute("""SELECT id FROM alert_incidents i WHERE status IN ('resolved','closed') AND resolved_at<?
        AND NOT EXISTS(SELECT 1 FROM alert_outbox o WHERE o.incident_id=i.id AND (o.status NOT IN ('sent','failed','cancelled') OR o.created_at>=?))
        ORDER BY id LIMIT 1001""",(cutoff,cutoff)).fetchall()
    identifiers=[r['id'] for r in incidents[:1000]]
    events_count=0
    if identifiers:
        events_count=conn.execute('SELECT COUNT(*) FROM alert_events WHERE incident_id IN ('+','.join('?' for _ in identifiers)+')',identifiers).fetchone()[0]
    return dict(cutoff=cutoff,incidentIds=identifiers,deliveryIds=[r['id'] for r in deliveries[:1000]],eventsCount=events_count,
                estimatedBytes=sum(r['size'] or 0 for r in deliveries[:1000]),hasMore=len(deliveries)>1000 or len(incidents)>1000)


def prune(conn, plan):
    """Revalidate every reviewed ID; never delete active incidents or outstanding notifications."""
    _schema(conn)
    cutoff=_bounded(plan.get('cutoff'),'cutoff',0,253402300799)
    delivery_ids=plan.get('deliveryIds',[])
    incident_ids=plan.get('incidentIds',[])
    if not isinstance(delivery_ids,list) or not isinstance(incident_ids,list) or max(len(delivery_ids),len(incident_ids))>1000:
        raise LumaError('invalid alert retention plan')
    deliveries=incidents=0
    for identifier in delivery_ids:
        deliveries+=conn.execute("""DELETE FROM alert_outbox WHERE id=? AND created_at<? AND status IN ('sent','failed','cancelled')
            AND (incident_id IS NULL OR NOT EXISTS(SELECT 1 FROM alert_incidents i WHERE i.id=alert_outbox.incident_id AND i.status IN ('pending','firing')))""",(identifier,cutoff)).rowcount
    for identifier in incident_ids:
        incidents+=conn.execute("""DELETE FROM alert_incidents WHERE id=? AND status IN ('resolved','closed') AND resolved_at<?
            AND NOT EXISTS(SELECT 1 FROM alert_outbox o WHERE o.incident_id=alert_incidents.id)""",(identifier,cutoff)).rowcount
    return {'incidentsDeleted':incidents,'deliveriesDeleted':deliveries}


def dispatch(method: str, resource: str, body=None, query=None):
    """Authenticated server adapter: resource excludes /v1/alerting/."""
    body,query = body or {},query or {}
    application = query.get('app', '')
    if application:
        application = _text(application, 'app', 300)
    parts = resource.strip('/').split('/')
    name = parts[0]
    identifier = parts[1] if len(parts)>1 else None
    now = time.time()
    if method=='POST' and name=='log-preview':
        from .log_alerts import preview
        return preview(body)
    if method=='POST' and name=='rules' and not identifier: return save_rule(body)
    if method=='POST' and name=='channels' and not identifier: return save_channel(body)
    # Initialize schema once per DB inside an immediate write transaction so
    # subsequent dashboard GETs only read SQLite and never trigger DDL lock upgrades.
    _ensure_schema()
    with database.transaction(immediate=method != 'GET') as conn:
        if method=='GET' and name=='applications':
            rows = conn.execute("SELECT application AS app FROM alert_incidents WHERE application!='' UNION SELECT target AS app FROM alert_rules WHERE metric LIKE 'app.%' AND target!='*' ORDER BY app LIMIT 1000")
            return {'items':[r['app'] for r in rows]}
        if method=='GET' and name=='presets': return {'items':PRESETS}
        if method=='GET' and name=='source-silences':
            return {'items': alert_source_silences.list_silences(conn, now, application=application)}
        if method=='POST' and resource=='source-silences/remove':
            return alert_source_silences.remove(conn, body, now, application=application)
        if method=='GET' and name=='overview':
            counts = {s:0 for s in ('pending','firing','resolved','closed')}
            counts.update({r['status']:r['n'] for r in conn.execute('SELECT status,COUNT(*) n FROM alert_incidents' + (' WHERE application=?' if application else '') + ' GROUP BY status', (application,) if application else ())})
            window = {}
            if 'since' in query or 'until' in query:
                since = _bounded(query.get('since'), 'since', 1, 2**40)
                until = _bounded(query.get('until'), 'until', 1, 2**40)
                if not 0 < until-since <= 72*3600:
                    raise LumaError('Alert window must be between 1 second and 72 hours')
                scope = ' AND application=?' if application else ''
                args = (until, since, application) if application else (until, since)
                # An incident active during this window remains visible after recovery.
                row = conn.execute('SELECT count(*) AS fired, sum(CASE WHEN resolved_at IS NOT NULL THEN 1 ELSE 0 END) AS resolved FROM alert_incidents WHERE fired_at IS NOT NULL AND fired_at<=? AND (resolved_at IS NULL OR resolved_at>=?)' + scope, args).fetchone()
                window = dict(since=since, until=until, fired=row['fired'], resolved=row['resolved'] or 0, scope='application')
            return dict(window=window,counts=counts,lastEvaluatedAt=float(_setting(conn,'last_evaluated_at')) or None,silencedUntil=float(_setting(conn,'silenced_until')),enabledRules=conn.execute("SELECT COUNT(*) FROM alert_rules WHERE enabled=1" + (" AND (metric LIKE 'app.%' OR metric='build.failed') AND target IN (?, '*')" if application else ''), (application,) if application else ()).fetchone()[0],channels=conn.execute('SELECT COUNT(*) FROM alert_channels WHERE enabled=1').fetchone()[0])
        if method=='POST' and name=='silence':
            seconds = _bounded(body.get('seconds'),'seconds',0,604800)
            until = now+seconds if seconds else 0
            conn.execute("INSERT INTO alert_settings VALUES('silenced_until',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(str(until),))
            return {'silencedUntil':until}
        if name in ('rules','channels') and method=='GET':
            scope = " WHERE (metric LIKE 'app.%' OR metric='build.failed') AND target IN (?, '*')" if name=='rules' and application else ''
            return {'items':[(_rule(conn,r) if name=='rules' else _channel(conn,r)) for r in conn.execute('SELECT * FROM alert_'+name+scope+' ORDER BY created_at DESC', (application,) if scope else ())]}
        if method=='DELETE' and name in ('rules','channels') and identifier:
            if name=='rules': _close_rule(conn,identifier,now,'rule_deleted')
            changed = conn.execute('DELETE FROM alert_'+name+' WHERE id=?',(identifier,)).rowcount
            if not changed: raise LumaError('alert item not found')
            if name=='channels':
                conn.execute('DELETE FROM alert_feishu_callbacks WHERE NOT EXISTS(SELECT 1 FROM alert_channels WHERE alert_channels.app_id=alert_feishu_callbacks.app_id)')
            return {'deleted':True}
        if method=='POST' and name=='channels' and identifier and parts[-1]=='test':
            channel = conn.execute('SELECT * FROM alert_channels WHERE id=?',(identifier,)).fetchone()
            if not channel or not channel['enabled']: raise LumaError('enabled notification channel not found')
            last = conn.execute("SELECT created_at FROM alert_outbox WHERE channel_id=? AND kind='test' ORDER BY id DESC LIMIT 1",(identifier,)).fetchone()
            if last and now-last[0]<30: raise LumaError('wait 30 seconds between channel tests')
            if channel['type'] == 'webhook':
                test_text = alert_outbox_text(
                    kind='test',
                    fallback='Luma 通知测试：Webhook 告警渠道连接验证。',
                    card=feishu_alert_card(kind='test', title='Webhook 告警渠道连接验证'),
                    event={'kind': 'test', 'title': 'Webhook 告警渠道连接验证', 'channelId': identifier},
                )
            else:
                test_text = alert_outbox_text(
                    kind='test',
                    fallback='Luma 通知测试：飞书告警渠道连接验证。',
                    card=feishu_alert_card(kind='test', title='飞书告警渠道连接验证'),
                )
            delivery = _enqueue(
                conn,
                identifier,
                None,
                'test',
                test_text,
                now,
            )
            return {'delivery':_delivery(conn.execute('SELECT * FROM alert_outbox WHERE id=?',(delivery,)).fetchone())}
        if name=='incidents' and identifier:
            row = conn.execute('SELECT * FROM alert_incidents WHERE id=?',(identifier,)).fetchone()
            if not row or (application and row['application'] != application): raise LumaError('alert incident not found')
            if method=='POST' and parts[-1]=='silence-source':
                rule = conn.execute('SELECT * FROM alert_rules WHERE id=?', (row['rule_id'],)).fetchone()
                if not rule:
                    raise LumaError('alert rule not found')
                return {'silence': alert_source_silences.silence(conn, rule, row, body.get('sourceKey'), body.get('seconds'), now)}
            if method=='POST' and parts[-1] in ('ack','close'):
                action = parts[-1]
                if action=='close' and row['status']=='closed':
                    return {'incident':_incident(row)}
                if row['status'] not in ('pending','firing'):
                    raise LumaError('Only active incidents can be acknowledged or closed')
                build_id = str(json.loads(row['build_details']).get('buildId') or '')
                if 'expectedBuildId' in body and body['expectedBuildId'] != build_id:
                    raise LumaError('The failed build changed; refresh the incident before acting on it')
                if action=='close':
                    conn.execute('INSERT OR IGNORE INTO alert_dismissals VALUES(?,?,?)',(row['rule_id'],row['target'],build_id))
                    _close_incident(conn,row,now,'manual_closed')
                elif row['acknowledged_at'] is None:
                    conn.execute('UPDATE alert_incidents SET acknowledged_at=? WHERE id=?',(now,identifier))
                    _cancel_fault_notifications(conn,row['id'],'Incident acknowledged')
                    _event(conn,row['id'],'acknowledged',now)
                return {'incident':_incident(conn.execute('SELECT * FROM alert_incidents WHERE id=?',(identifier,)).fetchone())}
            if method=='GET':
                rule = conn.execute('SELECT * FROM alert_rules WHERE id=?', (row['rule_id'],)).fetchone()
                return {'incident':_incident(row),
                        'sources': alert_source_silences.incident_sources(rule, row) if rule else [],
                        'sourceSilences': {r['source_key']: r['until_at'] for r in conn.execute(
                            'SELECT source_key,until_at FROM alert_source_silences WHERE rule_id=? AND target=? AND until_at>?',
                            (row['rule_id'], row['target'], now))},
                        'events':[dict(r) for r in conn.execute('SELECT id,kind,at,detail FROM alert_events WHERE incident_id=? ORDER BY id',(identifier,))]}
        if method=='GET' and name in ('incidents','deliveries'):
            limit = int(_bounded(query.get('limit',50),'limit',1,200))
            try:
                cursor = int(query.get('cursor',9223372036854775807))
            except (TypeError,ValueError):
                raise LumaError('invalid cursor') from None
            if not 1<=cursor<=9223372036854775807: raise LumaError('invalid cursor')
            table = 'alert_incidents' if name=='incidents' else 'alert_outbox'
            where,args = 'id<?',[cursor]
            if application and name=='incidents':
                where+=' AND application=?';args.append(application)
            if query.get('status'):
                where+=' AND status=?';args.append(str(query['status']))
            rows = conn.execute(f'SELECT * FROM {table} WHERE {where} ORDER BY id DESC LIMIT ?',(*args,limit+1)).fetchall()
            return {'items':[(_incident(r, summary=True) if name=='incidents' else _delivery(r)) for r in rows[:limit]],'nextCursor':str(rows[limit-1]['id']) if len(rows)>limit else None}
    raise LumaError('unknown alerting endpoint')
