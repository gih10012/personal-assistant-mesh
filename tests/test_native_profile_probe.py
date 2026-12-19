import contextlib
import io
import json
import unittest
from unittest.mock import Mock, call, patch

from assistant_mesh import cli, managed_daemon
from assistant_mesh.codex import CodexError


class NativeProfileProbe(unittest.TestCase):
    def setUp(self):
        self.config = dict(codex=dict(auth_home='/base', workspace='/base-project',
                                      native_transport='managed-unix', native_daemon_role='auto'),
                           codex_accounts=[dict(auth_home='/first'),
                                           dict(auth_home='/second', workspace='/project')])
        self.target = ['--account-index', '1', '--role', 'specialist']

    def invoke(self, module, *args):
        output = io.StringIO()
        with patch('sys.argv', ['mesh', '--config', '/mock', *args]), \
                patch.object(module, 'private_json', return_value=self.config), \
                patch('os.umask'), contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            module.main()
        return json.loads(output.getvalue())

    def test_doctor_respects_pool_and_strict_home(self):
        with patch.object(cli, 'discover_codex_auth', side_effect=ValueError) as discover:
            for options in ([], ['--role', 'leader'], ['--account-index', '0'], ['--account-index', '-1']):
                with self.assertRaises(SystemExit):
                    self.invoke(cli, 'doctor', *options)
            discover.assert_not_called()
            self.assertFalse(self.invoke(cli, 'doctor', *self.target)['codex_auth_found'])
            discover.assert_called_once_with('/second', strict=True)
            self.config = dict(codex=dict(strict_auth_home=True, auth_home='/isolated'))
            self.assertFalse(self.invoke(cli, 'doctor')['codex_auth_found'])
            discover.assert_called_with('/isolated', strict=True)

    def test_profile_selection_and_opt_in_readback(self):
        plugin = dict(id='private@local', name='private', source=dict(type='local', path='/private'),
                      authPolicy='ON_USE', installPolicy='AVAILABLE', installed=True, enabled=True)
        skill = dict(name='private', description='private', path='/private', scope='user',
                     enabled=True, pluginId=plugin['id'])
        for entry, action in ((cli, 'probe-codex'), (managed_daemon, 'probe')):
            with patch('assistant_mesh.codex.Codex') as codex:
                agent = codex.return_value.__enter__.return_value
                agent.managed_instance, agent.managed.role = 'instance', 'specialist'
                agent.account.return_value = dict(authenticated=True, type='chatgpt')
                agent.models.return_value = [dict(id='example-model')]
                self.invoke(entry, action, *self.target)
                codex.assert_called_once_with(dict(auth_home='/second', workspace='/project', strict_auth_home=True,
                                                  native_daemon_role='specialist', native_transport='managed-unix'))
                agent.rpc.assert_not_called()
                agent.rpc.side_effect = [
                    dict(marketplaces=[dict(name='local', plugins=[plugin, dict(plugin, id='other', enabled=False),
                                                                   dict(plugin, id='suggested', installed=False)])]),
                    dict(data=[dict(cwd='/project', skills=[skill, dict(skill, enabled=False)], errors=[])]),
                    dict(config=dict(features=dict(memories=True), memories=dict(use_memories=True,
                                     generate_memories=False), developer_instructions='private'), origins={})]
                result = self.invoke(entry, action, *self.target, '--native-capabilities')
                self.assertNotIn('private', json.dumps(result))
                self.assertEqual(result['native_capabilities'], dict(
                    plugins=dict(status='observed', installed=2, enabled=1),
                    skills=dict(status='observed', total=2, enabled=1, plugin_enabled=1),
                    memories=dict(status='observed', enabled=True, use_memories=True, generate_memories=False)))
                self.assertEqual(agent.rpc.call_args_list, [
                    call('plugin/installed', {'cwds': ['/project']}, timeout=10),
                    call('skills/list', {'cwds': ['/project'], 'forceReload': True}, timeout=10),
                    call('config/read', {'cwd': '/project', 'includeLayers': False}, timeout=10)])

    def test_unknown_is_not_an_empty_catalog_or_a_default(self):
        agent = Mock()
        probe = managed_daemon.native_capabilities
        self.assertTrue(all(x['status'] == 'unknown' for x in probe(agent, {}).values()))
        agent.rpc.assert_not_called()
        agent.rpc.side_effect = [CodexError('private'), dict(data=[dict(cwd='/elsewhere', errors=[], skills=[])]),
                                 dict(config=dict(features=dict(memories=False)))]
        report = probe(agent, dict(workspace='/project'))
        self.assertTrue(all(x['status'] == 'unknown' for x in report.values()))
        self.assertIs(report['memories']['enabled'], False)
        self.assertNotIn('private', json.dumps(report))
        agent.rpc.side_effect = [dict(marketplaces=[], marketplaceLoadErrors=[dict(message='private')]),
                                 dict(data=[dict(cwd='/project', skills=[], errors=[])]), TimeoutError()]
        report = probe(agent, dict(workspace='/project'))
        self.assertEqual(report['plugins'], dict(status='unknown'))
        self.assertEqual(report['skills']['enabled'], 0)
        self.assertEqual(report['memories'], dict(status='unknown'))
