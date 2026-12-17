import json
import io
import urllib.error
import os
import tempfile
import unittest
from unittest.mock import patch

from luma.control import alerting, database
from luma.control.alert_notifications import FeishuError, validate_credentials, send_feishu
from luma.control import alert_notifications as notifications
from luma.errors import LumaError


class AlertingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {'LUMA_CONTROL_STATE_DIR': self.temp.name})
        self.env.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.env.stop)

    def channel(self):
        return alerting.save_channel({'name':'飞书','appId':'cli_test1234','appSecret':'private-sign','chatId':'oc_group1234'})

    def rule(self, **kw):
        return alerting.save_rule({'name':'磁盘','metric':'node.disk','threshold':90,'forSeconds':30,**kw},now=1000)

    def state(self, now, value=95):
        return {'clusterId':'test','nodes':{'node-a':{'agent':{'lastSeen':now,'metricsCollectedAt':now,'metrics':{'diskUsedPercent':value}}}}}

    def items(self,resource):
        return alerting.dispatch('GET',resource)['items']

    def memory_state(self, now, value=95):
        return {'clusterId':'test', 'nodes':{
            'manager':{'agent':{'lastSeen':now, 'containerStatsCollectedAt':now, 'containerStats':[
                {'service':'nomad:alloc-tempo', 'nomadAllocId':'alloc-tempo', 'containerId':'tempo',
                 'memoryPercent':value, 'memoryUsageBytes':value * 10, 'memoryLimitBytes':1000},
                {'service':'luma-observe', 'containerId':'collector', 'memoryPercent':5, 'memoryLimitBytes':5000},
            ]}},
            'replica':{'agent':{'lastSeen':now, 'containerStatsCollectedAt':now, 'containerStats':[
                {'service':'luma-observe', 'containerId':'replica', 'memoryPercent':10, 'memoryLimitBytes':2000},
            ]}},
        }, '_memoryAllocationIndex':{'alloc-tempo':{'service':'luma-observe'}}}

    def test_task_rule_scope_persists_and_scope_changes_close_old_incident(self):
        rule = self.rule(metric='app.task_heartbeat_age', target='tasks', forSeconds=0,
                         taskQuery={'service':'tasks-worker'})
        self.assertEqual(self.items('rules')[0]['taskQuery'], {'service':'tasks-worker'})
        for target, config in [('*', {'service':'worker'}), ('tasks', {}), ('tasks', {'service':'bad\nname'})]:
            with self.assertRaises(LumaError):
                self.rule(metric='app.task_heartbeat_age', target=target, taskQuery=config)
        alerting.tick({'_taskAlerts': {rule['id']: 200}}, now=1000)
        self.assertEqual(self.items('incidents')[0]['status'], 'firing')
        alerting.save_rule({**rule, 'taskQuery': {'service':'tasks-scheduler'}}, now=1001)
        self.assertEqual(self.items('incidents')[0]['status'], 'closed')
        self.assertEqual(self.items('rules')[0]['taskQuery']['service'], 'tasks-scheduler')

    def test_task_metric_rules_keep_service_isolation_and_missing_is_not_recovery(self):
        ch = self.channel()
        first = self.rule(metric='app.task_heartbeat_age', target='tasks', threshold=120,
                          forSeconds=0, channelIds=[ch['id']], taskQuery={'service':'worker'})
        second = self.rule(metric='app.task_heartbeat_age', target='tasks', threshold=120,
                           forSeconds=0, taskQuery={'service':'scheduler'})
        alerting.tick({'_taskAlerts': {first['id']: 180, second['id']: 5}}, now=1000)
        self.assertEqual(len(self.items('incidents')), 1)
        self.assertEqual(self.items('incidents')[0]['ruleId'], first['id'])
        delivered = []
        alerting.deliver_pending(now=1000, transport=lambda *args: delivered.append(args))
        card = json.loads(delivered[0][3])['card']
        self.assertIn('180 秒', json.dumps(card, ensure_ascii=False))
        self.assertIn('OTel 服务：worker', json.dumps(card, ensure_ascii=False))
        alerting.tick({'_taskAlerts': {second['id']: 5}}, now=1015)
        self.assertEqual(self.items('incidents')[0]['status'], 'firing')
        self.assertTrue(self.items('incidents')[0]['noData'])
        alerting.tick({'_taskAlerts': {first['id']: 10, second['id']: 5}}, now=1030)
        self.assertEqual(self.items('incidents')[0]['status'], 'resolved')
        self.assertEqual(self.items('incidents')[0]['application'], 'tasks')

    def test_task_heartbeat_can_alert_when_service_series_disappear(self):
        rule = self.rule(metric='app.task_heartbeat_age', target='tasks', threshold=120,
                         forSeconds=30, noData='alert', taskQuery={'service':'worker'})
        for now in (1000, 1015, 1030):
            alerting.tick({'_taskAlerts': {}}, now=now)
        incident = self.items('incidents')[0]
        self.assertEqual((incident['status'], incident['noData']), ('firing', True))
        alerting.tick({'_taskAlerts': {rule['id']: 1}}, now=1045)
        self.assertEqual(self.items('incidents')[0]['status'], 'resolved')

    def test_task_snapshot_deduplicates_queries_and_reads_persisted_rule_scope(self):
        from luma.control.state import save_state
        save_state({'clusterId':'test'})
        first = self.rule(metric='app.task_queue_wait_p95', target='tasks', taskQuery={'service':'worker'})
        second = self.rule(metric='app.task_queue_wait_p95', target='tasks', threshold=600, taskQuery={'service':'worker'})
        with patch('luma.control.observe.instant_values', return_value={'tasks':350}) as query:
            state = alerting.load_evaluation_state(now=1000)
        self.assertEqual(query.call_count, 1)
        self.assertEqual(state['_taskAlerts'], {first['id']:350, second['id']:350})
        self.assertEqual(query.call_args.args[2], 'luma_stack')

    def test_periodic_completion_rule_survives_series_loss_and_requires_observed_recovery(self):
        config = {'service': 'worker', 'framework': 'celery', 'taskName': 'periodic.flush', 'windowSeconds': 120}
        rule = self.rule(metric='app.task_completion_missing', target='tasks', threshold=0,
                         forSeconds=30, noData='alert', taskQuery=config)
        self.assertEqual(self.items('rules')[0]['taskQuery'], config)
        for now, values in [(1000, {rule['id']: 0}), (1015, {rule['id']: 1}), (1030, {}), (1045, {})]:
            alerting.tick({'_taskAlerts': values}, now=now)
        incident = self.items('incidents')[0]
        self.assertEqual((incident['status'], incident['noData']), ('firing', True))
        alerting.tick({'_taskAlerts': {rule['id']: 0}}, now=1060)
        self.assertEqual(self.items('incidents')[0]['status'], 'resolved')
        alerting.save_rule({**rule, 'taskQuery': {**config, 'taskName': 'another.task'}})
        for update in ({'service': ''}, {'taskName': ''}, {'taskName': 'invalid\nname'},
                       {'framework': 'unknown'}, {'windowSeconds': True}, {'windowSeconds': 59},
                       {'windowSeconds': 3601}, {'windowSeconds': 120.5}):
            with self.subTest(update=update), self.assertRaises(LumaError):
                self.rule(metric='app.task_completion_missing', target='tasks', taskQuery={**config, **update})

    def test_task_alert_text_states_capped_queue_wait_and_missing_completion(self):
        self.channel()
        channel = self.items('channels')[0]['id']
        queue = self.rule(metric='app.task_queue_wait_p95', target='tasks', threshold=600, forSeconds=0,
                          taskQuery={'service':'worker'}, channelIds=[channel])
        missing = self.rule(metric='app.task_completion_missing', target='tasks', threshold=0, forSeconds=0,
                            taskQuery={'service':'worker','framework':'taskiq','taskName':'periodic.flush','windowSeconds':120},
                            channelIds=[channel])
        alerting.tick({'_taskAlerts': {queue['id']: 7200, missing['id']: 1}}, now=1000)
        sent=[]
        alerting.deliver_pending(now=1000, transport=lambda *args: sent.append(json.loads(args[3])))
        texts = sorted(item['fallback'] for item in sent)
        self.assertIn('当前值：无完成记录；阈值：120 秒内至少 1 次完成', texts[0] + texts[1])
        self.assertIn('当前值：≥ 7200 秒；阈值：600 秒', texts[0] + texts[1])

    def test_observe_pipeline_alerts_before_first_sample_and_after_query_outage(self):
        rule = self.rule(metric='observe.metrics_age', target='metrics', threshold=120,
                         forSeconds=30, noData='alert')
        for now in (1000, 1015, 1030):
            alerting.tick({}, now=now)
        self.assertEqual((self.items('incidents')[0]['status'], self.items('incidents')[0]['noData']), ('firing', True))
        alerting.tick({'_observeAlerts': {'observe.metrics_age': {'metrics': 10}}}, now=1045)
        self.assertEqual(self.items('incidents')[0]['status'], 'resolved')
        for now in (1060, 1075, 1090):
            alerting.tick({'_observeAlerts': {'observe.metrics_age': {}}}, now=now)
        self.assertEqual(self.items('incidents')[0]['status'], 'firing')
        with self.assertRaises(LumaError):
            alerting.save_rule({**rule, 'target': '*'})

    def test_container_memory_maximum_and_missing_replica_lifecycle(self):
        ch = self.channel()
        self.rule(name='内存预警', metric='app.memory', target='luma-observe', threshold=80,
                  channelIds=[ch['id']])
        for now in (1000, 1015, 1030):
            alerting.tick(self.memory_state(now), now=now)
        incident = self.items('incidents')[0]
        self.assertEqual((incident['status'], incident['value'], incident['application']),
                         ('firing', 95, 'luma-observe'))
        sent = []
        alerting.deliver_pending(now=1030, transport=lambda *args: sent.append(args))
        self.assertIn('95%', sent[0][3])
        self.assertIn('80%', sent[0][3])
        # A fresh heartbeat alone must not make the old hot container sample
        # fresh. The other healthy replica cannot resolve the incident.
        state = self.memory_state(1045, 20)
        state['nodes']['manager']['agent']['containerStatsCollectedAt'] = 900
        alerting.tick(state, now=1045)
        self.assertEqual(self.items('incidents')[0]['status'], 'firing')
        self.assertTrue(self.items('incidents')[0]['noData'])
        alerting.tick(self.memory_state(1060, 20), now=1060)
        self.assertEqual(self.items('incidents')[0]['status'], 'resolved')
        self.assertEqual(len(self.items('incidents')), 1)

    def test_container_memory_invalid_and_partial_samples(self):
        for patch_item in ({'memoryPercent':None}, {'memoryPercent':True}, {'memoryPercent':float('nan')},
                           {'memoryPercent':float('inf')}, {'memoryPercent':-1}, {'memoryLimitBytes':0},
                           {'memoryLimitBytes':False}, {'memoryLimitBytes':10**1000}):
            with self.subTest(sample=patch_item):
                state = self.memory_state(1000, 20)
                state['nodes']['manager']['agent']['containerStats'][0].update(patch_item)
                self.assertIsNone(alerting._observations(state, 'app.memory', 1000, threshold=80)['luma-observe'])
        state = self.memory_state(1000)
        state['nodes']['replica']['agent']['lastSeen'] = 800
        self.assertEqual(alerting._observations(state, 'app.memory', 1000, threshold=80)['luma-observe'], 95)
        state = self.memory_state(1000, 20)
        del state['_memoryAllocationIndex']
        self.assertIsNone(alerting._observations(state, 'app.memory', 1000, threshold=80)['luma-observe'])
        # Agents without the percentage can still report bytes and a limit.
        state = self.memory_state(1000)
        del state['nodes']['manager']['agent']['containerStats'][0]['memoryPercent']
        self.assertEqual(alerting._observations(state, 'app.memory', 1000, threshold=80)['luma-observe'], 95)

    def test_container_memory_snapshot_resolves_raw_nomad_identity_without_observe(self):
        from types import SimpleNamespace
        from luma.control.state import save_state
        self.rule(metric='app.memory', target='luma-observe', threshold=80, forSeconds=0)
        state = self.memory_state(1000)
        del state['_memoryAllocationIndex']
        save_state(state)
        allocations = [{'ID':'alloc-tempo', 'JobID':'luma-observe', 'TaskGroup':'observe',
                        'TaskStates':{'tempo':{}, 'collector':{}}}]
        with patch('luma.control.server.load_config', return_value=SimpleNamespace(defaults={})), \
             patch('luma.control.server.NomadApi.request', return_value=allocations) as nomad, \
             patch('luma.control.observe.instant_values', side_effect=AssertionError('observe dependency')):
            snapshot = alerting.load_evaluation_state(now=1000)
            nomad.assert_called_once_with('GET', '/v1/allocations')
            nomad.side_effect = AssertionError('network inside evaluator')
            alerting.tick(snapshot, now=1000)
        self.assertEqual(self.items('incidents')[0]['value'], 95)
        # Failed identity resolution is missing data, never an apparent recovery.
        with patch('luma.control.server.load_config', side_effect=OSError('unavailable')):
            snapshot = alerting.load_evaluation_state(now=1015)
        alerting.tick(snapshot, now=1015)
        self.assertTrue(self.items('incidents')[0]['noData'])
        self.assertEqual(self.items('incidents')[0]['status'], 'firing')

    def test_dashboard_reads_do_not_wait_for_an_active_writer(self):
        self.rule()
        connect = database.connect

        def impatient_reader():
            conn = connect()
            conn.execute('PRAGMA busy_timeout=50')
            return conn

        with database.transaction() as writer:
            writer.execute("UPDATE alert_rules SET name='uncommitted'")
            with patch('luma.control.database.connect', side_effect=impatient_reader):
                for resource in ('overview', 'presets', 'rules', 'channels', 'incidents', 'deliveries'):
                    with self.subTest(resource=resource):
                        result = alerting.dispatch('GET', resource)
                        if resource == 'rules':
                            self.assertEqual(result['items'][0]['name'], '磁盘')

    def test_duration_dedupe_recovery_and_order(self):
        ch=self.channel(); self.rule(channelIds=[ch['id']])
        alerting.tick(self.state(1000),now=1000)
        alerting.tick(self.state(1015),now=1015)
        self.assertEqual(self.items('incidents')[0]['status'],'pending')
        alerting.tick(self.state(1030),now=1030)
        alerting.tick(self.state(1045),now=1045)
        self.assertEqual(len(self.items('incidents')),1)
        self.assertEqual(len(self.items('deliveries')),1)
        sent=[]
        alerting.deliver_pending(now=1045,transport=lambda *args:sent.append(args))
        alerting.tick(self.state(1060,50),now=1060)
        self.assertEqual(self.items('incidents')[0]['status'],'resolved')
        self.assertEqual(len(self.items('deliveries')),2)
        alerting.deliver_pending(now=1060,transport=lambda *args:sent.append(args))
        self.assertIn('告警触发',sent[0][3]); self.assertIn('告警恢复',sent[1][3])
        firing=json.loads(sent[0][3]); recovered=json.loads(sent[1][3])
        # Default rules are warning severity: never red.
        self.assertEqual(firing['card']['header']['template'],'orange')
        self.assertIn('级别：警告',firing['fallback'])
        self.assertEqual(recovered['card']['header']['template'],'green')

    def test_missing_data_does_not_recover_and_breaks_pending(self):
        self.rule()
        alerting.tick(self.state(1000),now=1000)
        alerting.tick(self.state(1015,None),now=1015)
        alerting.tick(self.state(1030),now=1030)
        self.assertEqual(self.items('incidents')[0]['status'],'pending')
        alerting.tick(self.state(1045),now=1045)
        alerting.tick(self.state(1060),now=1060)
        alerting.tick(self.state(1075,None),now=1075)
        self.assertEqual(self.items('incidents')[0]['status'],'firing')
        self.assertTrue(self.items('incidents')[0]['noData'])

    def test_recovery_cancels_undelivered_firing(self):
        ch=self.channel();self.rule(forSeconds=0,channelIds=[ch['id']])
        alerting.tick(self.state(1000),now=1000)
        with patch('luma.control.alerting.time.time',return_value=1001): alerting.dispatch('POST','silence',{'seconds':60})
        alerting.tick(self.state(1015,20),now=1015)
        sent=[]
        alerting.deliver_pending(now=1070,transport=lambda *a:sent.append(a))
        self.assertFalse(sent)
        self.assertEqual(self.items('deliveries')[0]['status'],'cancelled')

    def test_recovery_during_silence_deferred_if_firing_was_sent(self):
        ch=self.channel();self.rule(forSeconds=0,channelIds=[ch['id']])
        alerting.tick(self.state(1000),now=1000)
        sent=[]
        alerting.deliver_pending(now=1000,transport=lambda *a:sent.append(a))
        with patch('luma.control.alerting.time.time',return_value=1001): alerting.dispatch('POST','silence',{'seconds':60})
        alerting.tick(self.state(1015,20),now=1015)
        alerting.deliver_pending(now=1015,transport=lambda *a:sent.append(a))
        self.assertEqual(len(sent),1)
        alerting.deliver_pending(now=1061,transport=lambda *a:sent.append(a))
        self.assertEqual(len(sent),2)
        self.assertIn('告警恢复',sent[-1][3])

    def test_manager_gap_does_not_count_toward_duration(self):
        self.rule()
        alerting.tick(self.state(1000),now=1000)
        alerting.tick(self.state(1500),now=1500)
        self.assertEqual(self.items('incidents')[0]['status'],'pending')

    def test_nodata_alert_is_explicit_and_can_recover(self):
        self.rule(noData='alert',forSeconds=0)
        alerting.tick(self.state(1000,None),now=1000)
        self.assertTrue(self.items('incidents')[0]['noData'])
        alerting.tick(self.state(1015,50),now=1015)
        self.assertEqual(self.items('incidents')[0]['status'],'resolved')

    def test_silence_expiry_ack_and_reminder(self):
        ch=self.channel(); self.rule(forSeconds=0,repeatSeconds=60,silencedUntil=1050,channelIds=[ch['id']])
        alerting.tick(self.state(1000),now=1000)
        self.assertEqual(self.items('deliveries'),[])
        alerting.tick(self.state(1060),now=1060)
        self.assertEqual(len(self.items('deliveries')),1)
        alerting.deliver_pending(now=1060,transport=lambda *args:None)
        incident=self.items('incidents')[0]
        alerting.dispatch('POST',f"incidents/{incident['id']}/ack")
        alerting.tick(self.state(1200),now=1200)
        self.assertEqual(len(self.items('deliveries')),1)
        alerting.deliver_pending(now=1200,transport=lambda *args:None)
        alerting.tick(self.state(1215,20),now=1215)
        self.assertEqual(len(self.items('deliveries')),2)

    def test_ack_cancels_queued_and_crashed_reminder(self):
        ch=self.channel();self.rule(forSeconds=0,repeatSeconds=60,channelIds=[ch['id']])
        alerting.tick(self.state(1000),now=1000)
        sent=[]
        alerting.deliver_pending(now=1000,transport=lambda *a:sent.append(a))
        alerting.tick(self.state(1060),now=1060)
        incident=self.items('incidents')[0]
        with database.transaction() as conn:
            conn.execute("UPDATE alert_outbox SET status='sending',lease_until=1070,lease_token='dead' WHERE kind='reminder'")
        alerting.dispatch('POST',f"incidents/{incident['id']}/ack")
        alerting.deliver_pending(now=1070,transport=lambda *a:sent.append(a))
        self.assertEqual(len(sent),1)
        self.assertEqual(self.items('deliveries')[0]['status'],'cancelled')

    def test_retry_persists_and_never_records_credentials(self):
        ch=self.channel()
        with patch('luma.control.alerting.time.time',return_value=1000):
            alerting.dispatch('POST',f"channels/{ch['id']}/test")
        def fail(*args): raise ValueError('private-sign '+args[0])
        alerting.deliver_pending(now=1000,transport=fail)
        first=self.items('deliveries')[0]
        self.assertEqual(first['status'],'retry'); self.assertEqual(first['attempts'],1)
        self.assertNotIn('private-sign',json.dumps(first))
        calls=[]
        alerting.deliver_pending(now=1001,transport=lambda *args:calls.append(args))
        self.assertFalse(calls)
        alerting.deliver_pending(now=1015,transport=lambda *args:calls.append(args))
        self.assertEqual(self.items('deliveries')[0]['status'],'sent')
        self.assertEqual(len(calls),1)

    def test_expired_lease_does_not_send_closed_rule_alert(self):
        ch=self.channel();rule=self.rule(forSeconds=0,channelIds=[ch['id']])
        alerting.tick(self.state(1000),now=1000)
        with database.transaction() as conn: conn.execute("UPDATE alert_outbox SET status='sending',attempts=1,lease_until=1060,lease_token='dead'")
        alerting.save_rule({'id':rule['id'],'enabled':False},now=1015)
        sent=[]
        alerting.deliver_pending(now=1060,transport=lambda *a:sent.append(a))
        self.assertFalse(sent)
        self.assertEqual(self.items('deliveries')[0]['status'],'cancelled')

    def test_retention_protects_active_and_pending_revalidates(self):
        ch=self.channel();self.rule(forSeconds=0,channelIds=[ch['id']])
        alerting.tick(self.state(1000),now=1000)
        alerting.deliver_pending(now=1000,transport=lambda *a:None)
        with database.transaction() as conn:
            plan=alerting.retention_plan(conn,cutoff=2000)
            self.assertEqual(plan['incidentIds'],[])
            self.assertEqual(plan['deliveryIds'],[])
        alerting.tick(self.state(1015,10),now=1015)
        with database.transaction() as conn:
            plan=alerting.retention_plan(conn,cutoff=2000)
            self.assertEqual(plan['incidentIds'],[])  # recovery outstanding
        alerting.deliver_pending(now=1015,transport=lambda *a:None)
        with database.transaction() as conn:
            plan=alerting.retention_plan(conn,cutoff=2000)
            self.assertEqual(len(plan['incidentIds']),1)
            conn.execute("UPDATE alert_outbox SET status='retry' WHERE kind='resolved'")
            deleted=alerting.prune(conn,plan)
            self.assertEqual(deleted['incidentsDeleted'],0)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM alert_events').fetchone()[0],3)

    def test_appbot_test_and_rule_send_correct_group_and_retry_uuid(self):
        ch=self.channel();self.rule(forSeconds=0,channelIds=[ch['id']])
        with patch('luma.control.alerting.time.time',return_value=1000): alerting.dispatch('POST',f"channels/{ch['id']}/test")
        alerting.tick(self.state(1000),now=1000)
        calls=[]
        def first_fail(*args):
            calls.append(args)
            raise FeishuError('rate_limited')
        alerting.deliver_pending(now=1000,transport=first_fail,limit=1)
        alerting.deliver_pending(now=1015,transport=lambda *a:calls.append(a))
        self.assertEqual(len(calls),3)
        self.assertTrue(all(a[:3]==('cli_test1234','private-sign','oc_group1234') for a in calls))
        self.assertEqual(calls[0][4],calls[1][4])
        self.assertNotEqual(calls[1][4],calls[2][4])
        self.assertTrue(all(len(a[4])<=50 for a in calls))
        self.assertNotIn('private-sign',json.dumps(self.items('deliveries')))

    def test_permanent_app_permission_failure_stops_retry(self):
        ch=self.channel()
        with patch('luma.control.alerting.time.time',return_value=1000): alerting.dispatch('POST',f"channels/{ch['id']}/test")
        def fail(*args): raise FeishuError('no_permission',retryable=False)
        alerting.deliver_pending(now=1000,transport=fail)
        delivery=self.items('deliveries')[0]
        self.assertEqual(delivery['status'],'failed')
        self.assertEqual(delivery['attempts'],1)
        self.assertIn('im:message:send_as_bot',delivery['lastError'])

    def test_crashed_lease_reclaimed_only_after_expiry(self):
        ch=self.channel()
        with patch('luma.control.alerting.time.time',return_value=1000): alerting.dispatch('POST',f"channels/{ch['id']}/test")
        with database.transaction() as conn: conn.execute("UPDATE alert_outbox SET status='sending',attempts=1,lease_until=1060,lease_token='dead'")
        calls=[]
        alerting.deliver_pending(now=1059,transport=lambda *a:calls.append(a)); self.assertFalse(calls)
        alerting.deliver_pending(now=1060,transport=lambda *a:calls.append(a)); self.assertEqual(len(calls),1)

    def test_secret_write_only_and_preserved_update(self):
        ch=self.channel()
        self.assertNotIn('12345678',json.dumps(ch));self.assertNotIn('private-sign',json.dumps(ch))
        updated=alerting.save_channel({'id':ch['id'],'name':'改名'})
        self.assertTrue(updated['appSecretConfigured'])
        with self.assertRaises(LumaError): alerting.save_channel({'id':ch['id'],'appSecret':''})

    def test_rule_edit_cancels_active_outbox(self):
        ch=self.channel(); rule=self.rule(forSeconds=0,channelIds=[ch['id']])
        alerting.tick(self.state(1000),now=1000)
        alerting.save_rule({'id':rule['id'],'threshold':99},now=1015)
        self.assertEqual(self.items('incidents')[0]['status'],'closed')
        self.assertEqual(self.items('deliveries')[0]['status'],'cancelled')
        self.assertEqual(self.items('rules')[0]['channelIds'],[ch['id']])

    def test_build_group_uses_real_request_and_pending_is_not_recovery(self):
        alerting.save_rule({'name':'构建','metric':'build.failed','threshold':0,'forSeconds':0},now=1000)
        state={'buildRuns':{'a':{'id':'a','request':{'name':'web'},'createdAt':1000,'status':'failed'}}}
        alerting.tick(state,now=1000)
        self.assertEqual(self.items('incidents')[0]['target'],'web')
        state['buildRuns']['b']={'id':'b','request':{'name':'web'},'createdAt':1010,'status':'running'}
        alerting.tick(state,now=1015)
        self.assertEqual(self.items('incidents')[0]['status'],'firing')
        state['buildRuns']['b']['status']='succeeded'
        alerting.tick(state,now=1030)
        self.assertEqual(self.items('incidents')[0]['status'],'resolved')

    def test_close_build_survives_history_cleanup_and_allows_new_failed_build(self):
        ch=self.channel()
        self.rule(metric='build.failed',threshold=0,forSeconds=0,repeatSeconds=60,channelIds=[ch['id']])
        state={'buildRuns':{'old':{'id':'old','projectKey':'luma/.','createdAt':900,'status':'failed'}}}
        alerting.tick(state,now=1000)
        incident=self.items('incidents')[0]
        sent=[]
        alerting.deliver_pending(now=1000,transport=lambda *args:sent.append(args))
        alerting.tick(state,now=1060)
        with patch('luma.control.alerting.time.time',return_value=1061):
            for _ in range(2):
                closed=alerting.dispatch('POST',f"incidents/{incident['id']}/close",{'expectedBuildId':'old'})['incident']
        self.assertEqual(closed['status'],'closed')
        self.assertEqual(closed['buildDetails'],incident['buildDetails'])
        detail=alerting.dispatch('GET',f"incidents/{incident['id']}")
        self.assertEqual([e['kind'] for e in detail['events']].count('manual_closed'),1)
        self.assertEqual(self.items('deliveries')[0]['status'],'cancelled')
        alerting.tick({},now=2000)
        alerting.tick(state,now=2015)
        alerting.deliver_pending(now=2015,transport=lambda *args:sent.append(args))
        self.assertEqual(len(sent),1)
        with database.transaction() as conn:
            result=alerting.prune(conn,alerting.retention_plan(conn,cutoff=3000))
        self.assertEqual(result['incidentsDeleted'],1)
        alerting.tick(state,now=3100)
        self.assertEqual(self.items('incidents'),[])
        state['buildRuns']['new']={'id':'new','projectKey':'luma/.','createdAt':3200,'status':'running'}
        alerting.tick(state,now=3200)
        self.assertEqual(self.items('incidents'),[])
        state['buildRuns']['new']['status']='failed'
        alerting.tick(state,now=3215)
        new=self.items('incidents')[0]
        self.assertNotEqual(new['id'],incident['id'])
        self.assertEqual(new['buildDetails']['buildId'],'new')
        self.assertEqual(new['status'],'firing')

    def test_close_metric_waits_for_recovery_and_rule_changes_reset_dismissal(self):
        rule=self.rule(forSeconds=0,noData='alert')
        alerting.tick(self.state(1000),now=1000)
        incident=self.items('incidents')[0]
        alerting.dispatch('POST',f"incidents/{incident['id']}/ack")
        alerting.dispatch('POST',f"incidents/{incident['id']}/close")
        alerting.tick(self.state(1100),now=1100)
        alerting.tick(self.state(1115,None),now=1115)
        self.assertEqual([r['status'] for r in self.items('incidents')],['closed'])
        alerting.tick(self.state(1130,20),now=1130)
        alerting.tick(self.state(1145),now=1145)
        new=self.items('incidents')[0]
        self.assertNotEqual(new['id'],incident['id'])
        self.assertEqual(new['status'],'firing')
        alerting.dispatch('POST',f"incidents/{new['id']}/close")
        alerting.save_rule({'id':rule['id'],'threshold':92},now=1160)
        alerting.tick(self.state(1160),now=1160)
        self.assertEqual(self.items('incidents')[0]['status'],'firing')

    def test_close_cancels_pending_and_expired_delivery_leases(self):
        ch=self.channel();self.rule(forSeconds=0,channelIds=[ch['id']])
        alerting.tick(self.state(1000),now=1000)
        incident=self.items('incidents')[0]
        with database.transaction() as conn:
            conn.execute("UPDATE alert_outbox SET status='sending',lease_until=1060,lease_token='dead'")
        alerting.dispatch('POST',f"incidents/{incident['id']}/close")
        sent=[]
        alerting.deliver_pending(now=1070,transport=lambda *args:sent.append(args))
        self.assertEqual(sent,[])
        self.assertEqual(self.items('deliveries')[0]['status'],'cancelled')
        self.assertEqual(alerting.dispatch('GET','overview')['counts']['firing'],0)

    def test_close_rejects_stale_build_and_resolved_incident(self):
        self.rule(metric='build.failed',threshold=0,forSeconds=0)
        state={'buildRuns':{'a':{'id':'a','projectKey':'app','createdAt':900,'status':'failed'}}}
        alerting.tick(state,now=1000)
        incident=self.items('incidents')[0]
        state['buildRuns']['b']={'id':'b','projectKey':'app','createdAt':1010,'status':'failed'}
        alerting.tick(state,now=1015)
        # A stale page refers to the old, now closed incident, never the new one.
        alerting.dispatch('POST',f"incidents/{incident['id']}/close",{'expectedBuildId':'a'})
        new=self.items('incidents')[0]
        for action in ('ack','close'):
            with self.assertRaisesRegex(LumaError,'failed build changed'):
                alerting.dispatch('POST',f"incidents/{new['id']}/{action}",{'expectedBuildId':'a'})
        self.assertEqual(self.items('incidents')[0]['status'],'firing')
        state['buildRuns']['b']['status']='succeeded'
        alerting.tick(state,now=1030)
        for action in ('ack','close'):
            with self.assertRaisesRegex(LumaError,'Only active incidents'):
                alerting.dispatch('POST',f"incidents/{new['id']}/{action}")

    def test_new_failed_build_has_its_own_snapshot_acknowledgement_and_notification(self):
        ch=self.channel()
        self.rule(metric='build.failed',threshold=0,forSeconds=0,channelIds=[ch['id']])
        state={'buildRuns':{'a':{'id':'a','projectKey':'app','createdAt':900,'status':'failed'}}}
        alerting.tick(state,now=1000)
        old=self.items('incidents')[0]
        sent=[]
        alerting.deliver_pending(now=1000,transport=lambda *args:sent.append(json.loads(args[3])))
        for _ in range(2):
            alerting.dispatch('POST',f"incidents/{old['id']}/ack",{'expectedBuildId':'a'})
        state['buildRuns']['b']={'id':'b','projectKey':'app','createdAt':1010,'status':'running'}
        alerting.tick(state,now=1015)
        waiting=self.items('incidents')[0]
        self.assertEqual((waiting['id'],waiting['status'],waiting['noData']),(old['id'],'firing',False))
        state['buildRuns']['b']['status']='failed'
        alerting.tick(state,now=1030)
        new,archived=self.items('incidents')
        self.assertEqual(archived['status'],'closed')
        self.assertEqual(archived['buildDetails'],old['buildDetails'])
        self.assertEqual(new['buildDetails']['buildId'],'b')
        self.assertIsNone(new['acknowledgedAt'])
        events=alerting.dispatch('GET',f"incidents/{old['id']}")['events']
        self.assertEqual([e['kind'] for e in events].count('acknowledged'),1)
        self.assertEqual(events[-1]['kind'],'build_superseded')
        alerting.deliver_pending(now=1030,transport=lambda *args:sent.append(json.loads(args[3])))
        self.assertEqual([message['kind'] for message in sent],['firing','firing'])
        state['buildRuns']['b']['status']='succeeded'
        alerting.tick(state,now=1045)
        alerting.deliver_pending(now=1045,transport=lambda *args:sent.append(json.loads(args[3])))
        self.assertEqual(sent[-1]['kind'],'resolved')

    def test_new_failure_does_not_inherit_ack_from_incidents_without_snapshots(self):
        ch=self.channel()
        for target in ('missing','legacy'):
            self.rule(metric='build.failed',target=target,noData='alert',threshold=0,forSeconds=0,channelIds=[ch['id']])
        state={'buildRuns':{'old':{'id':'old','projectKey':'legacy','createdAt':900,'status':'failed'}}}
        alerting.tick(state,now=1000)
        old_ids={item['id'] for item in self.items('incidents')}
        with database.transaction() as conn:
            conn.execute("UPDATE alert_incidents SET build_details='{}'")
        for identifier in old_ids:
            alerting.dispatch('POST',f'incidents/{identifier}/ack')
        for target in ('missing','legacy'):
            state['buildRuns'][target]={'id':target,'projectKey':target,'createdAt':1010,'status':'failed'}
        alerting.tick(state,now=1015)
        incidents=self.items('incidents')
        self.assertEqual(len(incidents),4)
        for incident in incidents:
            if incident['id'] in old_ids:
                self.assertEqual(incident['status'],'closed')
            else:
                self.assertEqual(incident['status'],'firing')
                self.assertIsNone(incident['acknowledgedAt'])
                self.assertEqual(incident['buildDetails']['buildId'],incident['target'])
        sent=[]
        alerting.deliver_pending(now=1015,transport=lambda *args:sent.append(json.loads(args[3])))
        self.assertEqual([message['kind'] for message in sent],['firing','firing'])

    def test_ack_before_firing_suppresses_first_delivery_and_silence_expiry(self):
        ch=self.channel();self.rule(forSeconds=30,channelIds=[ch['id']])
        alerting.tick(self.state(1000),now=1000)
        incident=self.items('incidents')[0]
        alerting.dispatch('POST',f"incidents/{incident['id']}/ack")
        with patch('luma.control.alerting.time.time',return_value=1001):
            alerting.dispatch('POST','silence',{'seconds':60})
        for now in (1015,1030,1045,1061):
            alerting.tick(self.state(now),now=now)
        self.assertEqual(self.items('incidents')[0]['status'],'firing')
        self.assertEqual(self.items('deliveries'),[])
        alerting.tick(self.state(1075,20),now=1075)
        self.assertEqual(self.items('incidents')[0]['status'],'resolved')
        self.assertEqual(self.items('deliveries'),[])

    def test_new_failure_cancels_older_undelivered_notification(self):
        ch=self.channel();self.rule(metric='build.failed',threshold=0,forSeconds=0,channelIds=[ch['id']])
        state={'buildRuns':{'a':{'id':'a','projectKey':'app','createdAt':900,'status':'failed'}}}
        alerting.tick(state,now=1000)
        state['buildRuns']['b']={'id':'b','projectKey':'app','createdAt':1010,'status':'failed'}
        alerting.tick(state,now=1015)
        sent=[]
        alerting.deliver_pending(now=1030,transport=lambda *args:sent.append(json.loads(args[3])))
        self.assertEqual(len(sent),1)
        self.assertEqual(self.items('deliveries')[-1]['status'],'cancelled')
        self.assertEqual(self.items('incidents')[0]['buildDetails']['buildId'],'b')

    def test_canceled_retry_keeps_previous_failure_and_reminders(self):
        ch=self.channel()
        self.rule(metric='build.failed',threshold=0,forSeconds=0,repeatSeconds=60,channelIds=[ch['id']])
        state={'buildRuns':{'a':{'id':'a','projectKey':'app','createdAt':900,'status':'failed'}}}
        alerting.tick(state,now=1000)
        old=self.items('incidents')[0]
        sent=[]
        alerting.deliver_pending(now=1000,transport=lambda *args:sent.append(json.loads(args[3])))
        state['buildRuns']['b']={'id':'b','projectKey':'app','createdAt':1010,'status':'canceled'}
        alerting.tick(state,now=1060)
        alerting.deliver_pending(now=1060,transport=lambda *args:sent.append(json.loads(args[3])))
        current=self.items('incidents')[0]
        self.assertEqual((current['id'],current['status'],current['noData']),(old['id'],'firing',False))
        self.assertEqual(current['buildDetails'],old['buildDetails'])
        self.assertEqual([message['kind'] for message in sent],['firing','reminder'])

    def test_closed_builds_stay_closed_after_rule_toggle_and_history_changes(self):
        rule=self.rule(metric='build.failed',threshold=0,forSeconds=0)
        state={'buildRuns':{'a':{'id':'a','projectKey':'app','createdAt':900,'status':'failed'}}}
        alerting.tick(state,now=1000)
        old=self.items('incidents')[0]
        alerting.dispatch('POST',f"incidents/{old['id']}/close")
        alerting.save_rule({'id':rule['id'],'enabled':False},now=1010)
        alerting.save_rule({'id':rule['id'],'enabled':True},now=1020)
        alerting.tick(state,now=1030)
        self.assertEqual([r['status'] for r in self.items('incidents')],['closed'])
        state['buildRuns']['b']={'id':'b','projectKey':'app','createdAt':1040,'status':'failed'}
        alerting.tick(state,now=1045)
        new=self.items('incidents')[0]
        self.assertEqual(new['status'],'firing')
        alerting.dispatch('POST',f"incidents/{new['id']}/close")
        del state['buildRuns']['b']
        alerting.tick(state,now=1060)
        self.assertEqual([r['status'] for r in self.items('incidents')],['closed','closed'])
        state['buildRuns']['a']['applicationRef']='resolved-app-name'
        alerting.tick(state,now=1075)
        self.assertEqual([r['status'] for r in self.items('incidents')],['closed','closed'])

    def test_observe_p95_preset_uses_hydrated_samples(self):
        alerting.save_rule({'name':'p95','metric':'app.http_p95','target':'*','threshold':1,'forSeconds':0},now=1000)
        state={'clusterId':'t','nodes':{},'buildRuns':{},'_observeAlerts':{'app.http_p95':{'web':1.4}}}
        alerting.tick(state,now=1000)
        incident=self.items('incidents')[0]
        self.assertEqual(incident['target'],'web')
        self.assertEqual(incident['status'],'firing')
        self.assertEqual(incident['value'],1.4)

    def test_global_silence_defers_existing_queue(self):
        ch=self.channel();self.rule(forSeconds=0,channelIds=[ch['id']])
        alerting.tick(self.state(1000),now=1000)
        with patch('luma.control.alerting.time.time',return_value=1001):
            alerting.dispatch('POST','silence',{'seconds':60})
        calls=[]
        alerting.deliver_pending(now=1002,transport=lambda *a:calls.append(a))
        self.assertFalse(calls)
        alerting.deliver_pending(now=1061,transport=lambda *a:calls.append(a))
        self.assertEqual(len(calls),1)

    def test_retry_attempt_budget_persists(self):
        ch=self.channel()
        with patch('luma.control.alerting.time.time',return_value=1000):
            alerting.dispatch('POST',f"channels/{ch['id']}/test")
        calls=[]
        def fail(*args):
            calls.append(args)
            raise ValueError('error')
        now=1000
        for _ in range(12):
            alerting.deliver_pending(now=now,transport=fail)
            now+=4000
        self.assertEqual(len(calls),8)
        self.assertEqual(self.items('deliveries')[0]['status'],'failed')

    def test_sql_snapshot_does_not_load_events_or_all_build_history(self):
        from luma.control.state import save_state
        state=self.state(1000)
        state['buildRuns']={str(i):{'id':str(i),'request':{'name':'web'},'status':'failed' if i<19 else 'succeeded','createdAt':i+1,'events':[{'message':'huge event'}]} for i in range(20)}
        state['agentTasks']={'a':{'createdAt':900,'status':'queued','progress':[{'message':'huge'}]}}
        state['builderTasks']={'x':{'createdAt':900,'status':'queued','progress':[{'message':'huge'}]}}
        save_state(state)
        snapshot=alerting.load_evaluation_state(now=1000)
        self.assertEqual(len(snapshot['buildRuns']),1)
        self.assertNotIn('events',next(iter(snapshot['buildRuns'].values())))
        self.assertEqual(snapshot['_alertQueueAge']['agent'],100)
        self.assertNotIn('builder',snapshot['_alertQueueAge'])
        self.assertEqual(snapshot['nodes']['node-a'],state['nodes']['node-a'])

    def test_build_details_backfill_reminder_and_recovery_keep_failure_snapshot(self):
        from luma.control.state import save_state
        ch = self.channel()
        self.rule(name='构建失败',metric='build.failed',threshold=0,forSeconds=0,repeatSeconds=60,channelIds=[ch['id']])
        run = {'id':'failed-build','projectKey':'traefik/whoami','status':'failed','createdAt':900,'updatedAt':990,
               'buildNode':'arm-3','request':{'manifest':'name: native-probe\nbuild:\n  repo: verification/native\n'},
               'events':[{'name':'Build image','status':'ok','message':'Built and pushed registry.test/probe:v1'},
                         {'name':'Verify registry on worker-b','status':'fail','message':'Cannot interpret system proxy settings','ts':990}]}
        state = {'domain':'luma.test','clusterId':'test','buildRuns':{'failed-build':run}}
        save_state(state)
        alerting.tick(alerting.load_evaluation_state(now=1000),now=1000)
        identifier = self.items('incidents')[0]['id']
        # An active pre-upgrade incident has no snapshot. Enrich it without
        # creating another incident or sending an extra firing notification.
        with database.transaction() as conn:
            conn.execute("UPDATE alert_incidents SET build_details='{}'")
        alerting.tick(alerting.load_evaluation_state(now=1015),now=1015)
        details = self.items('incidents')[0]['buildDetails']
        self.assertEqual(details['service'],'native-probe')
        self.assertEqual(details['image'],'registry.test/probe:v1')
        self.assertEqual(details['imageRepository'],'verification/native')
        self.assertEqual(details['stage'],'Verify registry on worker-b')
        self.assertEqual(details['failedAt'],990)
        self.assertEqual(details['url'],'https://luma.test/dashboard/deployments/build/failed-build')
        sent=[]
        alerting.deliver_pending(now=1015,transport=lambda *a:sent.append(json.loads(a[3])))
        alerting.tick(alerting.load_evaluation_state(now=1060),now=1060)
        alerting.deliver_pending(now=1060,transport=lambda *a:sent.append(json.loads(a[3])))
        self.assertIn('持续提醒',json.dumps(sent[-1],ensure_ascii=False))
        self.assertIn('Cannot interpret system proxy settings',sent[-1]['fallback'])
        self.assertIn(details['url'],json.dumps(sent[-1]['card']))
        state['buildRuns'] = {'success':{'id':'success','projectKey':'traefik/whoami','status':'succeeded','createdAt':1070}}
        save_state(state)
        alerting.tick(alerting.load_evaluation_state(now=1080),now=1080)
        incident = self.items('incidents')[0]
        self.assertEqual(incident['id'],identifier)
        self.assertEqual(incident['status'],'resolved')
        self.assertEqual(incident['buildDetails'],details)
        alerting.deliver_pending(now=1080,transport=lambda *a:sent.append(json.loads(a[3])))
        self.assertIn('后续构建已成功',json.dumps(sent[-1],ensure_ascii=False))

    def test_build_failure_snapshot_uses_durable_compose_context_and_redacts_errors(self):
        from luma.control import build_events, server
        from luma.control.state import save_state
        self.rule(name='构建失败',metric='build.failed',threshold=0,forSeconds=0)
        save_state({'domain':'luma.test','buildRuns':{'build':{'id':'build','projectKey':'example/app','status':'running','createdAt':900}}})
        # Production progress producer preserves service/image metadata even
        # when failure occurs more than 100 log lines after image upload.
        server._deploy_step([], 'Build image', lambda: {'manifest':'name: worker-stack',
            'images':{'api':'registry.test/api:v1','worker':'registry.test/worker:v2'}},
            progress=lambda event: build_events.append_build_run_events('build',[event]))
        build_events.append_build_run_events('build',[{'name':'Deploy','message':'progress'} for _ in range(150)])
        build_events.append_build_run_events('build',[{'name':'Deploy worker','status':'fail',
            'message':'https://user:private@registry.test timeout token=secret-value\n' + 'log\n'*500 + 'ERROR: worker readiness timed out'}])
        alerting.tick(alerting.load_evaluation_state(now=1000),now=1000)
        details = self.items('incidents')[0]['buildDetails']
        self.assertEqual(details['service'],'worker-stack')
        self.assertEqual(details['images']['worker'],'registry.test/worker:v2')
        self.assertEqual(details['stage'],'Deploy worker')
        self.assertIn('ERROR: worker readiness timed out',details['reason'])
        self.assertNotIn('private',json.dumps(details))
        self.assertNotIn('secret-value',json.dumps(details))

    def test_pagination_and_validation(self):
        self.rule(forSeconds=0)
        for now,value in [(1000,95),(1015,10),(1030,95),(1045,10)]: alerting.tick(self.state(now,value),now=now)
        first=alerting.dispatch('GET','incidents',query={'limit':1})
        second=alerting.dispatch('GET','incidents',query={'limit':1,'cursor':first['nextCursor']})
        self.assertNotEqual(first['items'][0]['id'],second['items'][0]['id'])
        with self.assertRaises(LumaError): alerting.dispatch('GET','incidents',query={'cursor':'oops'})
        with self.assertRaises(LumaError): self.rule(threshold=float('nan'))


class FeishuTransportTest(unittest.TestCase):
    def setUp(self):
        notifications._TOKEN_CACHE.clear()

    def send(self, text='test', delivery='stable-delivery-id'):
        return send_feishu('cli_test1234','private-app-secret','oc_group1234',text,delivery)

    def test_credentials_validation(self):
        for app,secret,chat in [('https://evil.test','secret','oc_group1234'),('cli_test1234','secret','https://evil.test'),('cli_test1234','has spaces','oc_group1234'),('cli_test1234','','oc_group1234')]:
            with self.assertRaises(LumaError): validate_credentials(app,secret,chat)

    def test_token_reused_and_message_targets_chat_with_stable_uuid(self):
        calls=[]
        def post(url,body,**kwargs):
            calls.append((url,body,kwargs))
            return {'code':0,'tenant_access_token':'tenant-secret-token','expire':7200} if url==notifications.AUTH_URL else {'code':0}
        with patch.object(notifications,'_post',side_effect=post):
            self.send('hello','same-id');self.send('hello','same-id')
        self.assertEqual(sum(c[0]==notifications.AUTH_URL for c in calls),1)
        sends=[c for c in calls if c[0]==notifications.MESSAGE_URL]
        self.assertEqual(sends[0][1],{'receive_id':'oc_group1234','msg_type':'text','content':'{"text": "hello"}','uuid':'same-id'})
        self.assertEqual(sends[0][2]['token'],'tenant-secret-token')
        self.assertEqual(sends[0][1]['uuid'],sends[1][1]['uuid'])

    def test_alert_envelope_sends_interactive_card(self):
        from luma.control.alert_notifications import alert_outbox_text, feishu_alert_card
        calls=[]
        def post(url,body,**kwargs):
            calls.append((url,body))
            return {'code':0,'tenant_access_token':'tenant-secret-token','expire':7200} if url==notifications.AUTH_URL else {'code':0}
        payload=alert_outbox_text(kind='firing',fallback='Luma 告警触发 · CPU',card=feishu_alert_card(kind='firing',title='CPU持续高占用',cluster='luma-1',target='ppt',severity='warning',value='100',threshold='90',incident_id=3))
        with patch.object(notifications,'_post',side_effect=post):
            send_feishu('cli_test1234','private-app-secret','oc_group1234',payload,'card-id')
        send=[c[1] for c in calls if c[0]==notifications.MESSAGE_URL][0]
        self.assertEqual(send['msg_type'],'interactive')
        card=json.loads(send['content'])
        self.assertEqual(card['header']['template'],'orange')
        self.assertIn('告警触发',card['header']['title']['content'])
        self.assertIn('**级别**\n警告',json.dumps(card,ensure_ascii=False).replace('\\n','\n'))
        recovered=alert_outbox_text(kind='resolved',fallback='Luma 告警恢复 · CPU',card=feishu_alert_card(kind='resolved',title='CPU持续高占用',cluster='luma-1',target='ppt',severity='warning',value='42.9',threshold='90',incident_id=3))
        with patch.object(notifications,'_post',side_effect=post):
            send_feishu('cli_test1234','private-app-secret','oc_group1234',recovered,'card-id-2')
        send=[c[1] for c in calls if c[0]==notifications.MESSAGE_URL][-1]
        self.assertEqual(json.loads(send['content'])['header']['template'],'green')

    def test_alert_card_reserves_red_for_critical(self):
        from luma.control.alert_notifications import feishu_alert_card
        def template(kind, severity):
            return feishu_alert_card(kind=kind,title='t',severity=severity)['header']['template']
        self.assertEqual(template('firing','critical'),'red')
        self.assertEqual(template('reminder','critical'),'orange')
        self.assertEqual(template('firing','warning'),'orange')
        self.assertEqual(template('reminder','warning'),'yellow')
        self.assertEqual(template('resolved','warning'),'green')
        self.assertEqual(template('resolved','critical'),'green')

    def test_token_expiry_and_secret_rotation_reacquire(self):
        with patch.object(notifications,'_post',return_value={'code':0,'tenant_access_token':'tenant-token','expire':100}) as post:
            with patch.object(notifications.time,'monotonic',return_value=1000): self.send()
            with patch.object(notifications.time,'monotonic',return_value=1050): self.send()
            with patch.object(notifications.time,'monotonic',return_value=1100): self.send()
            send_feishu('cli_test1234','rotated-secret','oc_group1234','text','delivery')
        auths=[c for c in post.call_args_list if c.args[0]==notifications.AUTH_URL]
        self.assertEqual(len(auths),3)

    def test_invalid_cached_token_reacquires_once(self):
        calls=[]
        def post(url,body,**kwargs):
            calls.append(url)
            if url==notifications.AUTH_URL: return {'code':0,'tenant_access_token':'token-'+str(len(calls)),'expire':7200}
            if calls.count(notifications.MESSAGE_URL)==1: raise FeishuError('invalid_token')
            return {'code':0}
        with patch.object(notifications,'_post',side_effect=post): self.send()
        self.assertEqual(calls,[notifications.AUTH_URL,notifications.MESSAGE_URL,notifications.AUTH_URL,notifications.MESSAGE_URL])

    def test_error_categories_do_not_echo_provider_secrets(self):
        for body,auth,category,retryable in [
            ({'code':10014,'msg':'private-secret invalid'},True,'invalid_credentials',False),
            ({'code':99991672,'msg':'secret permission denied'},False,'no_permission',False),
            ({'code':230013,'msg':'Bot is not in chat secret'},False,'bot_not_in_chat',False),
            ({'code':99991400,'msg':'secret'},False,'rate_limited',True),
        ]:
            error=notifications._classify(body,auth=auth)
            self.assertEqual(error.category,category)
            self.assertEqual(error.retryable,retryable)
            self.assertNotIn('private-secret',str(error))

    def test_http_400_business_codes_are_classified_and_response_closed(self):
        for code,msg,category in [(99991663,'Invalid access token for authorization secret-token','invalid_token'),(99991400,'rate limited private-secret','rate_limited')]:
            stream=io.BytesIO(json.dumps({'code':code,'msg':msg}).encode())
            error=urllib.error.HTTPError(notifications.MESSAGE_URL,400,'Bad Request',{},stream)
            with patch('urllib.request.build_opener') as build:
                build.return_value.open.side_effect=error
                with self.assertRaises(FeishuError) as result:
                    notifications._post(notifications.MESSAGE_URL,{},token='private-token',deadline=notifications.time.monotonic()+16)
            self.assertEqual(result.exception.category,category)
            self.assertTrue(result.exception.retryable)
            self.assertTrue(stream.closed)
            self.assertNotIn('secret-token',str(result.exception))
            self.assertNotIn('private-secret',str(result.exception))

    def test_http_400_expired_token_reacquires_and_retries_real_transport(self):
        def response(data):
            from unittest.mock import MagicMock
            result=MagicMock()
            result.__enter__.return_value.read.return_value=json.dumps(data).encode()
            return result
        failed_stream=io.BytesIO(b'{"code":99991663,"msg":"Invalid access token for authorization"}')
        failure=urllib.error.HTTPError(notifications.MESSAGE_URL,400,'Bad Request',{},failed_stream)
        with patch('urllib.request.build_opener') as build:
            build.return_value.open.side_effect=[response({'code':0,'tenant_access_token':'old-token','expire':7200}),failure,response({'code':0,'tenant_access_token':'new-token','expire':7200}),response({'code':0})]
            self.send()
        calls=build.return_value.open.call_args_list
        self.assertEqual(len(calls),4)
        self.assertEqual(calls[1].args[0].headers['Authorization'],'Bearer old-token')
        self.assertEqual(calls[3].args[0].headers['Authorization'],'Bearer new-token')
        self.assertTrue(failed_stream.closed)

    def test_http_transport_uses_fixed_url_no_redirect_and_bounded_timeout(self):
        with patch('urllib.request.build_opener') as build:
            build.return_value.open.return_value.__enter__.return_value.read.return_value=b'{"code":0}'
            notifications._post(notifications.MESSAGE_URL,{},token='sensitive-token',deadline=notifications.time.monotonic()+16)
            request=build.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url,notifications.MESSAGE_URL)
            self.assertEqual(request.headers['Authorization'],'Bearer sensitive-token')
            self.assertLessEqual(build.return_value.open.call_args.kwargs['timeout'],8)
            self.assertTrue(any(isinstance(x,notifications._NoRedirect) for x in build.call_args.args))
        with self.assertRaises(FeishuError): notifications._post('https://localhost/',{},deadline=99999999999)

    def test_token_cache_prunes_expired_and_caps_size(self):
        with notifications._TOKEN_LOCK:
            notifications._TOKEN_CACHE.clear()
            now = notifications.time.monotonic()
            notifications._TOKEN_CACHE["expired-key"] = ("old", now - 10)
            for idx in range(notifications._TOKEN_CACHE_MAX_ENTRIES + 5):
                notifications._TOKEN_CACHE[f"live-{idx}"] = (f"tok-{idx}", now + 100 + idx)
            notifications._prune_token_cache(now)
            self.assertNotIn("expired-key", notifications._TOKEN_CACHE)
            self.assertLess(len(notifications._TOKEN_CACHE), notifications._TOKEN_CACHE_MAX_ENTRIES)
            notifications._TOKEN_CACHE.clear()

    def test_alerting_schema_initializes_once_per_database_identity(self):
        from luma.control.state import init_state

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {'LUMA_CONTROL_STATE_DIR': os.path.join(tmp, 'state')}):
                init_state(domain="luma.example.com", cluster_id="luma-test", overwrite=True)
                with alerting._SCHEMA_LOCK:
                    alerting._SCHEMA_INITIALIZED.clear()
                with patch.object(alerting, "_schema", wraps=alerting._schema) as schema_fn:
                    alerting.dispatch("GET", "rules")
                    alerting.dispatch("GET", "rules")
                    alerting.dispatch("GET", "channels")
                self.assertEqual(schema_fn.call_count, 1)


class GenericWebhookAlertingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {'LUMA_CONTROL_STATE_DIR': self.temp.name, 'LUMA_ALLOW_PRIVATE_WEBHOOKS': ''})
        self.env.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.env.stop)

    def test_webhook_url_ssrf_validation_and_private_override(self):
        valid = notifications.validate_webhook_url('https://hooks.example.com/luma')
        self.assertEqual(valid, 'https://hooks.example.com/luma')

        rejected = [
            '',
            'http://hooks.example.com/luma',
            'ftp://hooks.example.com/luma',
            'https://user:pass@hooks.example.com/luma',
            'https://localhost/hook',
            'https://sub.localhost/hook',
            'https://service.local/hook',
            'https://api.internal/hook',
            'https://127.0.0.1/hook',
            'https://[::1]/hook',
            'https://10.0.0.5/hook',
            'https://172.16.0.10/hook',
            'https://192.168.1.10/hook',
            'https://169.254.169.254/latest/meta-data',
            'https://100.64.0.1/hook',
            'https://0.0.0.0/hook',
            # Non-canonical / integer / octal / hex / shorthand IPv4 forms
            'https://2130706433/hook',
            'https://127.1/hook',
            'https://127.0.1/hook',
            'https://0x7f000001/hook',
            'https://0177.0.0.1/hook',
            'https://0/hook',
            # IPv6 mapped, 6to4, Teredo, NAT64, non-global, and zone-scoped literals
            'https://[::ffff:127.0.0.1]/hook',
            'https://[::ffff:10.0.0.1]/hook',
            'https://[2002:7f00:0001::1]/hook',
            'https://[2001:0000:4136:e378:8000:63bf:3fff:fdd2]/hook',
            'https://[64:ff9b::127.0.0.1]/hook',
            'https://[64:ff9b::93.184.216.34]/hook',
            'https://[64:ff9b:1::127.0.0.1]/hook',
            'https://[fe80::1%25eth0]/hook',
            'https://192.0.2.1/hook',
        ]
        for url in rejected:
            with self.subTest(url=url), self.assertRaises(LumaError):
                notifications.validate_webhook_url(url)

        import ipaddress as _ipaddress
        self.assertFalse(notifications._is_disallowed_ip(_ipaddress.ip_address('93.184.216.34')))
        self.assertFalse(notifications._is_disallowed_ip(_ipaddress.ip_address('2606:2800:220:1:248:1893:25c8:1946')))
        for bad_ip in (
            '100.64.0.1',
            '192.0.2.1',
            '::ffff:127.0.0.1',
            '2002:7f00:0001::1',
            '2001:0000:4136:e378:8000:63bf:3fff:fdd2',
            '64:ff9b::127.0.0.1',
            '64:ff9b::93.184.216.34',
            '64:ff9b:1::10.0.0.1',
        ):
            with self.subTest(bad_ip=bad_ip):
                self.assertTrue(notifications._is_disallowed_ip(_ipaddress.ip_address(bad_ip)))

        # DNS resolution to private IP (or split public+private) must be rejected at send time.
        for dns_res in (
            [(2, 1, 6, '', ('10.1.2.3', 443))],
            [(2, 1, 6, '', ('93.184.216.34', 443)), (2, 1, 6, '', ('127.0.0.1', 443))],
            [(10, 1, 6, '', ('64:ff9b::127.0.0.1', 443, 0, 0))],
        ):
            with patch('socket.getaddrinfo', return_value=dns_res):
                with self.assertRaises(notifications.WebhookError) as exc:
                    notifications.send_webhook('https://rebind.example.com/hook', '', '{"kind":"test"}', 'deliv-1')
                self.assertEqual(exc.exception.category, 'invalid_url')
                self.assertFalse(exc.exception.retryable)

        # DNS resolution failure must FAIL CLOSED (never fall through to unchecked urlopen).
        import socket as _socket
        with patch('socket.getaddrinfo', side_effect=_socket.gaierror('temporary failure')), \
             patch('urllib.request.build_opener') as build:
            with self.assertRaises(notifications.WebhookError) as exc:
                notifications.send_webhook('https://dns-fail.example.com/hook', '', '{"kind":"test"}', 'deliv-2')
            self.assertEqual(exc.exception.category, 'unavailable')
            self.assertTrue(exc.exception.retryable)
            build.assert_not_called()

        # Opt-in override allows private HTTPS targets (still rejects http:// and non-canonical numeric hosts).
        with patch.dict(os.environ, {'LUMA_ALLOW_PRIVATE_WEBHOOKS': '1'}):
            self.assertEqual(
                notifications.validate_webhook_url('https://100.64.0.5:8443/hook'),
                'https://100.64.0.5:8443/hook',
            )
            with self.assertRaises(LumaError):
                notifications.validate_webhook_url('http://100.64.0.5:8443/hook')
            with self.assertRaises(LumaError):
                notifications.validate_webhook_url('https://2130706433/hook')

    def test_webhook_pinned_ip_connect_eliminates_dns_rebinding_toctou(self):
        import socket as _socket
        from unittest.mock import MagicMock

        fake_raw_sock = MagicMock()
        fake_tls_sock = MagicMock()
        sent_chunks: list[bytes] = []

        def capture_sendall(data: bytes):
            sent_chunks.append(bytes(data))

        fake_tls_sock.sendall.side_effect = capture_sendall
        fake_tls_sock.makefile.return_value = io.BytesIO(
            b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok'
        )
        fake_ctx = MagicMock()
        fake_ctx.wrap_socket.return_value = fake_tls_sock

        # First DNS query returns public IP; a hypothetical second DNS call would return 127.0.0.1!
        getaddrinfo_calls = []

        def rebinding_getaddrinfo(host, port, *args, **kwargs):
            getaddrinfo_calls.append((host, port))
            if len(getaddrinfo_calls) == 1:
                return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, '', ('93.184.216.34', port))]
            return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, '', ('127.0.0.1', port))]

        with patch('socket.getaddrinfo', side_effect=rebinding_getaddrinfo), \
             patch('socket.socket', return_value=fake_raw_sock) as sock_cls, \
             patch('ssl.create_default_context', return_value=fake_ctx):
            notifications.send_webhook(
                'https://hooks.example.com/alert',
                'top-secret',
                json.dumps({'kind': 'test', 'fallback': 'ping'}),
                'deliv-pin-1',
            )

        # DNS MUST be queried exactly ONCE (no second lookup on connect!).
        self.assertEqual(getaddrinfo_calls, [('hooks.example.com', 443)])
        sock_cls.assert_called_once_with(_socket.AF_INET, _socket.SOCK_STREAM)
        # TCP socket MUST connect directly to the validated IP, never the hostname.
        fake_raw_sock.connect.assert_called_once_with(('93.184.216.34', 443))
        # TLS SNI + certificate verification MUST target the original hostname.
        fake_ctx.wrap_socket.assert_called_once_with(fake_raw_sock, server_hostname='hooks.example.com')
        # HTTP Host header MUST carry the original hostname.
        wire = b''.join(sent_chunks).decode('utf-8', errors='replace')
        self.assertIn('Host: hooks.example.com\r\n', wire)

    def test_webhook_hmac_signature_and_transport_error_classification(self):
        import hashlib
        import hmac
        from unittest.mock import MagicMock

        text = json.dumps({'kind': 'firing', 'fallback': 'disk full', 'event': {'rule': 'disk'}})
        raw, kind = notifications.webhook_body_bytes(text, 'deliv-42')
        self.assertEqual(kind, 'firing')
        expected_sig = 'sha256=' + hmac.new(b'top-secret', raw, hashlib.sha256).hexdigest()
        self.assertEqual(notifications.webhook_signature('top-secret', raw), expected_sig)

        with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 443))]), \
             patch('urllib.request.build_opener') as build:
            resp = MagicMock()
            resp.__enter__.return_value.status = 200
            resp.__enter__.return_value.read.return_value = b'{"ok":true}'
            build.return_value.open.return_value = resp
            notifications.send_webhook('https://hooks.example.com/alert', 'top-secret', text, 'deliv-42')
            req = build.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, 'https://hooks.example.com/alert')
            self.assertEqual(req.data, raw)
            self.assertEqual(req.headers['X-luma-signature-256'], expected_sig)
            self.assertEqual(req.headers['X-luma-delivery'], 'deliv-42')
            self.assertEqual(req.headers['X-luma-event'], 'alert.firing')
            self.assertTrue(any(isinstance(h, notifications._NoRedirect) for h in build.call_args.args))

        # 503 and 429 are retryable; 400 and 302 are non-retryable.
        for code, expected_retryable, expected_category in (
            (429, True, 'rate_limited'),
            (503, True, 'unavailable'),
            (400, False, 'rejected'),
            (302, False, 'rejected'),
        ):
            with self.subTest(code=code):
                err = urllib.error.HTTPError('https://hooks.example.com/alert', code, 'Err', {}, io.BytesIO(b'err'))
                with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('93.184.216.34', 443))]), \
                     patch('urllib.request.build_opener') as build:
                    build.return_value.open.side_effect = err
                    with self.assertRaises(notifications.WebhookError) as raised:
                        notifications.send_webhook('https://hooks.example.com/alert', 'top-secret', text, 'deliv-42')
                self.assertEqual(raised.exception.retryable, expected_retryable)
                self.assertEqual(raised.exception.category, expected_category)
                self.assertNotIn('top-secret', str(raised.exception))

    def test_webhook_channel_crud_test_endpoint_and_outbox_delivery_retry(self):
        # Default type remains feishu when omitted.
        feishu = alerting.save_channel({'name': '飞书默认', 'appId': 'cli_1234', 'appSecret': 'sec', 'chatId': 'oc_1234'})
        self.assertEqual(feishu['type'], 'feishu')

        # Create webhook channel; raw secret must never be returned.
        wh = alerting.save_channel({
            'name': 'Ops Webhook',
            'type': 'webhook',
            'webhookUrl': 'https://hooks.example.com/luma',
            'webhookSecret': 'my-hmac-secret',
        })
        self.assertEqual(wh['type'], 'webhook')
        self.assertEqual(wh['webhookUrl'], 'https://hooks.example.com/luma')
        self.assertTrue(wh['webhookSecretConfigured'])
        self.assertNotIn('webhookSecret', wh)
        self.assertNotIn('my-hmac-secret', json.dumps(wh))

        # Updating without webhookSecret preserves existing secret; empty string clears it.
        wh_updated = alerting.save_channel({
            'id': wh['id'],
            'name': 'Ops Webhook 2',
            'type': 'webhook',
            'webhookUrl': 'https://hooks.example.com/luma-v2',
        })
        self.assertTrue(wh_updated['webhookSecretConfigured'])
        wh_cleared = alerting.save_channel({
            'id': wh['id'],
            'name': 'Ops Webhook 2',
            'type': 'webhook',
            'webhookUrl': 'https://hooks.example.com/luma-v2',
            'webhookSecret': '',
        })
        self.assertFalse(wh_cleared['webhookSecretConfigured'])

        # Restore secret for test & delivery verification.
        alerting.save_channel({
            'id': wh['id'],
            'name': 'Ops Webhook 2',
            'type': 'webhook',
            'webhookUrl': 'https://hooks.example.com/luma-v2',
            'webhookSecret': 'delivery-secret',
        })

        # POST /v1/alerting/channels/{id}/test enqueues a test delivery and delivers via webhook transport.
        res = alerting.dispatch('POST', f"channels/{wh['id']}/test")
        self.assertEqual(res['delivery']['kind'], 'test')
        test_calls = []
        alerting.deliver_pending(webhook_transport=lambda url, sec, txt, duuid: test_calls.append((url, sec, txt, duuid)))
        self.assertEqual(len(test_calls), 1)
        self.assertEqual(test_calls[0][0], 'https://hooks.example.com/luma-v2')
        self.assertEqual(test_calls[0][1], 'delivery-secret')
        self.assertEqual(json.loads(test_calls[0][2])['kind'], 'test')

        # Rule firing enqueues outbox and retries transient 503 then succeeds.
        alerting.save_rule({
            'name': '磁盘告警',
            'metric': 'node.disk',
            'threshold': 90,
            'forSeconds': 0,
            'channelIds': [wh['id']],
        }, now=1000)
        alerting.tick({
            'clusterId': 'test',
            'nodes': {'node-a': {'agent': {'lastSeen': 1000, 'metricsCollectedAt': 1000, 'metrics': {'diskUsedPercent': 96}}}},
        }, now=1000)

        attempts = []
        def flaky_webhook(url, secret, text, delivery_uuid):
            attempts.append((url, secret, text, delivery_uuid))
            if len(attempts) == 1:
                raise notifications.WebhookError('unavailable', retryable=True)

        alerting.deliver_pending(now=1000, webhook_transport=flaky_webhook)
        self.assertEqual(len(attempts), 1)
        deliveries = alerting.dispatch('GET', 'deliveries')['items']
        self.assertEqual(deliveries[0]['status'], 'retry')

        # Advance past first retry backoff (15s) -> succeeds.
        alerting.deliver_pending(now=1020, webhook_transport=flaky_webhook)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[1][0], 'https://hooks.example.com/luma-v2')
        self.assertEqual(attempts[1][1], 'delivery-secret')
        self.assertEqual(json.loads(attempts[1][2])['kind'], 'firing')
        deliveries = alerting.dispatch('GET', 'deliveries')['items']
        self.assertEqual(deliveries[0]['status'], 'sent')

    def test_encrypted_action_token_and_plaintext_rolling_upgrade_fallback(self):
        import base64
        import hashlib
        from pathlib import Path
        from luma import nomad_security, secret_storage
        from luma.control import feishu_callbacks
        from tests.test_secret_storage import VariableStore

        root = Path(self.temp.name)
        fake = VariableStore()
        key = {'schema': 1, 'id': 'cb-key-1', 'key': base64.b64encode(bytes(range(32))).decode()}
        with patch.object(secret_storage, 'KEY_ROOT', root / 'keys'), \
             patch.object(secret_storage, 'KEY_FILE', root / 'keys' / 'control-data.key'), \
             patch.object(secret_storage, '_client', return_value=fake), \
             patch.dict(os.environ, {'LUMA_NOMAD_SECURITY_DIR': str(root / 'runtime'), 'LUMA_SECURITY_AUDIT_FILE': ''}):
            secret_storage._keys.clear()
            self.addCleanup(secret_storage._keys.clear)
            nomad_security.private_write(secret_storage.KEY_FILE, json.dumps(key))
            fake.variables['default', secret_storage.KEY_VARIABLE] = {
                'Namespace': 'default', 'Path': secret_storage.KEY_VARIABLE,
                'Items': {'id': key['id'], 'key': key['key']}, 'ModifyIndex': 1,
            }
            nomad_security.private_write(secret_storage.profile_path(), json.dumps({
                'schema': 1, 'format': secret_storage.FORMAT, 'keyId': key['id'], 'keyVariable': secret_storage.KEY_VARIABLE,
            }))

            ch = alerting.save_channel({
                'name': '飞书回调', 'appId': 'cli_cb1234', 'appSecret': 'sec', 'chatId': 'oc_cb1234',
                'cardActionsEnabled': True,
                'callbackVerificationToken': 'verify-tok',
                'callbackEncryptKey': 'encrypt-key-123',
            })
            alerting.save_rule({
                'name': '磁盘', 'metric': 'node.disk', 'threshold': 90, 'forSeconds': 0, 'channelIds': [ch['id']],
            }, now=2000)
            alerting.tick({
                'clusterId': 'test',
                'nodes': {'node-a': {'agent': {'lastSeen': 2000, 'metricsCollectedAt': 2000, 'metrics': {'diskUsedPercent': 95}}}},
            }, now=2000)
            sent = []
            alerting.deliver_pending(now=2000, transport=lambda *a: sent.append(a))
            card = json.loads(sent[0][3])['card']
            # Extract button token from card.
            button_val = None
            for elem in card['elements']:
                if elem.get('tag') == 'action':
                    button_val = elem['actions'][0]['value']
                    break
            self.assertIsNotNone(button_val)
            raw_token = button_val['token']
            delivery_id = button_val['deliveryId']

            # Stored action_token in SQLite must be encrypted (not plaintext raw_token).
            with database.transaction(immediate=False) as conn:
                stored = conn.execute('SELECT action_token FROM alert_outbox WHERE id=?', (delivery_id,)).fetchone()[0]
                self.assertNotIn(raw_token, stored)
                self.assertTrue(secret_storage.sealed(json.loads(stored)))
                self.assertEqual(feishu_callbacks._decode_action_token(conn, delivery_id, stored), raw_token)

                # Rolling-upgrade fallback: legacy 64-hex plaintext row still decodes cleanly.
                legacy_hex = 'a' * 64
                self.assertEqual(feishu_callbacks._decode_action_token(conn, delivery_id, legacy_hex), legacy_hex)

            # Signed Feishu callback succeeds against the encrypted action_token.
            event_body = json.dumps({
                'schema': '2.0',
                'header': {'event_id': 'evt-enc-1', 'event_type': 'card.action.trigger', 'app_id': 'cli_cb1234', 'token': 'verify-tok'},
                'event': {
                    'host': 'im_message',
                    'operator': {'open_id': 'ou_operator1'},
                    'context': {'open_chat_id': 'oc_cb1234'},
                    'action': {'tag': 'button', 'value': button_val},
                },
            }).encode('utf-8')
            stamp, nonce = '2005', 'nonce-1'
            sig = hashlib.sha256((stamp + nonce + 'encrypt-key-123').encode() + event_body).hexdigest()
            reply = feishu_callbacks.handle(
                'cli_cb1234',
                event_body,
                {'x-lark-request-timestamp': stamp, 'x-lark-request-nonce': nonce, 'x-lark-signature': sig},
                now=2005,
            )
            self.assertEqual(reply['toast']['type'], 'success')
