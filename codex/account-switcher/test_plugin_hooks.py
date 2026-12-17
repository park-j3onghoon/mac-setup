import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from test_profiles import use_test_subscriptions as setUpModule
from unittest.mock import Mock, patch

import idle
import account_launch
from plugin_hooks import LAST_HOOK_REPORT


def install_hooks(root, scripts=('scripts/check.py',)):
    declaration = root / 'hooks/hooks.json'
    declaration.parent.mkdir(parents=True, exist_ok=True)
    commands = [{'type': 'command', 'command': 'uv run "${CLAUDE_PLUGIN_ROOT}/' + script + '"'} for script in scripts]
    declaration.write_text(json.dumps({'hooks': {'PreToolUse': [{'hooks': commands}]}}))
    for script in scripts:
        path = root / script
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('raise SystemExit(0)\n')


def hook_notification(root, status, thread='chat', turn='old-turn', **overrides):
    run = {'source': 'plugin', 'eventName': 'preToolUse', 'handlerType': 'command', 'executionMode': 'sync',
           'displayOrder': 2, 'status': status, 'sourcePath': str(root / 'hooks/hooks.json'), 'entries': []}
    if status == 'blocked':
        run['entries'] = [{'kind': 'feedback', 'text':
                           f'error: Failed to spawn: {root}/scripts/check.py\n'
                           '  cause: No such file or directory (os error 2)'}]
    run.update(overrides)
    return {'method': 'hook/completed', 'params': {'threadId': thread, 'turnId': turn, 'run': run}}


class PluginHookTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.cache = self.home / 'plugins' / 'cache'
        self.package = self.cache / 'fixture-market' / 'fixture-plugin'
        self.config = Path('hooks/hooks.json')
        self.old = self.package / '1.0'
        self.current = self.package / '2.0'
        install_hooks(self.current)
        self.client, self.server = Mock(), Mock()
        self.proxy = idle.Proxy(self.client, self.server, 900, self.home / 'switch-gate.json')
        self.proxy.idle.track({'thread': {'id': 'chat', 'ephemeral': False}}, {}, 0)
        self.proxy.idle.track({'thread': {'id': 'second', 'ephemeral': False}}, {}, 0)

    def deliver(self, message, side='server'):
        raw = json.dumps(message).encode()
        self.proxy.receive(side, raw)
        if side == 'server':
            self.assertIn(raw, [call.args[0] for call in self.client.send.call_args_list])
        return raw

    def warnings(self):
        messages = [json.loads(call.args[0]) for call in self.client.send.call_args_list]
        return [message['params'] for message in messages if message.get('method') == 'warning']

    def test_repeated_failure_warns_once_and_next_user_turn_confirms_the_new_hook(self):
        self.deliver({'id': 37, 'method': 'item/commandExecution/requestApproval', 'params': {'threadId': 'chat'}})
        failed = hook_notification(self.old, 'blocked')
        self.deliver(failed)
        self.deliver(failed)

        warnings = self.warnings()
        self.assertEqual([w['threadId'] for w in warnings], ['chat'])
        self.assertIn('fixture-plugin', warnings[0]['message'])
        self.assertIn('1.0', warnings[0]['message'])
        self.server.send.assert_not_called()

        # The user's input and approval answer go upstream exactly as supplied.
        approval = {'id': 37, 'result': {'decision': 'decline'}}
        original_approval = self.deliver(approval, 'client')
        start = {'id': 12, 'method': 'turn/start', 'params': {
            'threadId': 'chat', 'input': [{'type': 'text', 'text': 'continue with my changes'}]}}
        original_start = self.deliver(start, 'client')
        self.assertEqual([call.args[0] for call in self.server.send.call_args_list], [original_approval, original_start])
        self.assertEqual(len(self.warnings()), 1)

        self.deliver(hook_notification(self.current, 'completed', thread='second', turn='other'))
        other_declaration = self.current / 'hooks' / 'second.json'
        other_declaration.write_text('{}')
        self.deliver(hook_notification(self.current, 'completed', turn='new-turn', sourcePath=str(other_declaration)))
        self.assertEqual(len(self.warnings()), 1)
        self.deliver(hook_notification(self.current, 'completed', turn='new-turn'))
        self.deliver(hook_notification(self.current, 'completed', turn='new-turn'))
        warnings = self.warnings()
        self.assertEqual([w['threadId'] for w in warnings], ['chat', 'chat'])
        self.assertIn('2.0', warnings[-1]['message'])
        self.assertEqual(self.server.send.call_count, 2)

    def test_policy_denial_unrelated_missing_file_and_foreign_hooks_only_forward_the_original(self):
        missing_elsewhere = [{'kind': 'feedback', 'text': 'Failed to spawn: /unrelated/file\n'
                              '  cause: No such file or directory (os error 2)'}]
        for event in (hook_notification(self.old, 'blocked', entries=[{'kind': 'feedback', 'text': 'Denied by policy'}]),
                      hook_notification(self.old, 'blocked', entries=missing_elsewhere),
                      hook_notification(self.current, 'blocked'), hook_notification(self.old, 'blocked', source='user'),
                      hook_notification(self.old, 'blocked', eventName='postToolUse'),
                      hook_notification(self.old, 'blocked', executionMode='async'),
                      hook_notification(self.old, 'blocked', thread='foreign'),
                      hook_notification(self.home / 'outside', 'blocked')):
            with self.subTest(event=event):
                self.deliver(event)
        self.assertEqual(self.warnings(), [])
        self.server.send.assert_not_called()

    def test_incomplete_hook_diagnostic_still_delivers_the_notification_and_approval(self):
        self.deliver({'id': 23, 'method': 'item/commandExecution/requestApproval', 'params': {'threadId': 'chat'}})
        for fields in [{'entries': None}, {'entries': [None]}, {'entries': [{'kind': 'error'}]},
                       {'entries': [{'kind': 'feedback', 'text': 123}]}, {'sourcePath': {}}]:
            with self.subTest(fields=fields):
                self.deliver(hook_notification(self.old, 'blocked', **fields))
        self.assertEqual(self.warnings(), [])
        response = self.deliver({'id': 23, 'result': {'decision': 'decline'}}, 'client')
        self.server.send.assert_called_once_with(response)

    def test_another_command_in_the_same_declaration_cannot_confirm_recovery(self):
        install_hooks(self.current, ('scripts/check.py', 'scripts/other.py'))
        self.deliver(hook_notification(self.old, 'blocked', displayOrder=2))
        self.deliver(hook_notification(self.current, 'completed', turn='next', displayOrder=6))
        self.deliver(hook_notification(self.current, 'completed', turn='next', displayOrder=6))
        self.assertEqual(len(self.warnings()), 1)
        self.deliver(hook_notification(self.current, 'completed', turn='later', displayOrder=5))
        self.assertEqual(len(self.warnings()), 1)
        self.deliver(hook_notification(self.current, 'completed', turn='later', displayOrder=6))
        self.assertEqual(len(self.warnings()), 2)

    def test_missing_or_no_longer_configured_script_leaves_recovery_unconfirmed(self):
        self.deliver(hook_notification(self.old, 'blocked'))
        (self.current / 'scripts/check.py').unlink()
        self.deliver(hook_notification(self.current, 'completed', turn='next'))
        self.assertEqual(len(self.warnings()), 1)
        (self.current / 'scripts/check.py').touch()
        install_hooks(self.current, ('scripts/other.py',))
        self.deliver(hook_notification(self.current, 'completed', turn='later'))
        self.assertEqual(len(self.warnings()), 1)

    def test_status_names_the_last_observation_without_storing_hook_output(self):
        def status():
            output = StringIO()
            with patch('account_launch.RUNTIME', self.home), patch('account_launch.load', return_value={
                    'status': 'ready', 'active': 'company'}), patch('service.running', return_value=True), \
                    patch('account_launch.warn_missing_shared_items'), \
                    patch('service.service_plist', return_value=self.home / 'local.codex-account-switcher.plist'), \
                    redirect_stdout(output):
                account_launch.show_status()
            return output.getvalue()

        self.deliver(hook_notification(self.old, 'blocked'))
        missing = status()
        self.assertIn('fixture-plugin@fixture-market 1.0', missing)
        self.assertIn('chat', missing)
        self.assertIn('missing', missing)
        self.assertNotIn('scripts/check.py', (self.home / LAST_HOOK_REPORT).read_text())

        self.deliver(hook_notification(self.current, 'completed', turn='next-turn'))
        recovered = status()
        self.assertIn('fixture-plugin@fixture-market 2.0', recovered)
        self.assertIn('recovered', recovered)

        report = self.home / LAST_HOOK_REPORT
        record = json.loads(report.read_text())
        record['observed_at'] = 10 ** 100
        report.write_text(json.dumps(record))
        self.assertIn('recovered (thread chat, unknown time)', status())

    def test_shell_and_python_report_the_missing_script_in_the_shared_cache(self):
        physical = self.home / 'shared cache'
        self.cache.rename(physical)
        self.cache.symlink_to(physical, target_is_directory=True)
        self.proxy = idle.Proxy(self.client, self.server, 900, self.home / 'switch-gate.json')
        self.proxy.idle.track({'thread': {'id': 'chat', 'ephemeral': False}}, {}, 0)
        self.proxy.idle.track({'thread': {'id': 'second', 'ephemeral': False}}, {}, 0)
        script = self.old.resolve() / 'scripts/check guard.py'
        for thread, text in (('chat', f'/bin/sh: {script}: No such file or directory'),
                             ('second', f"python3: can't open file '{script}': [Errno 2] No such file or directory")):
            self.deliver(hook_notification(self.old, 'failed', thread=thread, entries=[{'kind': 'error', 'text': text}]))
        self.assertEqual([w['threadId'] for w in self.warnings()], ['chat', 'second'])
