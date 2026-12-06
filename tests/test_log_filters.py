"""Exercise the public management boundary and cursor behavior across filter edits."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from starlette.testclient import TestClient

from luma.cli import main
from luma.control import observe_log_reader, server
from luma.control.state import save_state
from observe.log_reader import catalog


class SavedLogFiltersTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'LUMA_CONTROL_STATE_DIR': tmp.name})
        env.start()
        self.addCleanup(env.stop)
        save_state({'clusterId': 'filters-test', 'deployToken': 'admin-test'})
        self.api = TestClient(server.create_app())
        self.addCleanup(self.api.close)
        self.auth = {'Authorization': 'Bearer admin-test'}

    def test_preview_edit_pin_conflict_and_restore_are_scoped_to_one_app(self):
        path = '/v1/logs/filters'
        base = {'app': 'orders', 'name': 'incident'}
        a = {'mode': 'failed', 'task': 'worker'}
        b = {'mode': 'problems', 'field': 'attributes.task.queue', 'equals': 'priority'}
        def post(action, **params):
            return self.api.post(path + '/' + action, json={**base, **params}, headers=self.auth)
        def search(**params):
            return self.api.get('/v1/logs/query', params={'app': 'orders', **params}, headers=self.auth)
        with patch.object(observe_log_reader, 'modes', return_value=catalog()) as modes, \
                patch.object(observe_log_reader, 'rows', return_value=[{'_msg': 'sample'}] * 2) as read:
            self.assertEqual(self.api.get(path, params={'app': 'orders'}).status_code, 401)
            self.assertEqual(self.api.post(path+'/save', json={**base, 'definition': a, 'expectedRevision': 0}).status_code, 401)
            modes.assert_not_called()
            self.assertEqual(search(**a).status_code, 200)
            self.assertEqual(self.api.get(path, params={'app':'orders'}, headers=self.auth).json()['items'], [])
            r1 = post('save', definition=a, expectedRevision=0).json()['revision']
            first = search(filter='incident', limit=1).json()
            self.assertEqual(first['query']['filterRevision'], r1)
            r2 = post('save', definition=b, expectedRevision=r1).json()['revision']
            self.assertEqual(post('save', definition=a, expectedRevision=r1).status_code, 409)
            self.assertEqual(search(cursor=first['page']['nextCursor']).json()['query']['filterRevision'], r1)
            self.assertEqual(read.call_args.args[1], a)
            self.assertEqual(search(filter='incident').json()['query']['filterRevision'], r2)
            self.assertEqual(read.call_args.args[1], b)
            self.assertEqual(search(app='other', filter='incident').status_code, 400)
            self.assertEqual(search(app='other', cursor=first['page']['nextCursor']).status_code, 400)
            restored = post('rollback', revision=r1, expectedRevision=r2).json()
            self.assertEqual(restored['definition'], a)
            self.assertGreater(restored['revision'], r2)
            self.assertTrue(post('delete', expectedRevision=restored['revision']).json()['deleted'])
            post('save', definition=b, expectedRevision=0).raise_for_status()
            self.assertEqual(search(cursor=first['page']['nextCursor']).status_code, 400)

    def test_cli_mode_is_not_hardcoded_in_control_or_client(self):
        client = Mock()
        client.request.return_value = {'name':'review', 'revision':1}
        with patch('luma.cli.apps._control_context', return_value=('https://control.test','key',False,None)), \
                patch('luma.cli.apps.common.ControlClient', return_value=client), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(['--no-env','app','log-filter','save','orders','review','--mode','later-mode',
                                   '--expected-revision','0','--format','json']), 0)
            self.assertTrue(json.loads(output.getvalue())['ok'])
        client.request.assert_called_once_with('POST', '/v1/logs/filters/save', {
            'app':'orders','name':'review','definition':{'mode':'later-mode'},'expectedRevision':0})
        # A newly installed Observe image can add a mode without a new Control enum.
        with patch.object(observe_log_reader, 'modes', return_value={'modes':[{'id':'later-mode'}]}):
            self.api.post('/v1/logs/filters/save', json=client.request.call_args.args[2], headers=self.auth).raise_for_status()
