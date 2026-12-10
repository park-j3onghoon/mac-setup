import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from refresh import SelfRestart
from storage import State, write_json
import plugin_recovery as recovery
import refresh_hook


class PluginRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / 'config'
        self.state = State(self.root / 'state')
        self.package = self.config / 'plugins/cache/fixture-market/fixture-plugin'
        self.old, self.new = self.package / '1.0', self.package / '2.0'
        self.script = Path('scripts/check.py')
        (self.new / self.script).parent.mkdir(parents=True)
        (self.new / self.script).touch()
        write_json(self.config / 'plugins/installed_plugins.json', {'version': 2, 'plugins': {
            'fixture-plugin@fixture-market': [{'scope': 'user', 'installPath': str(self.new), 'version': '2.0'}]}})
        self.sid, self.prompt = 'fixture-session', 'fixture-prompt'
        self.history = self.root / (self.sid + '.jsonl')
        self.registration = {'sessionId': self.sid, 'pid': 71, 'procStart': 'fixture-start', 'kind': 'interactive',
                             'status': 'idle', 'startedAt': 1, 'cwd': str(self.root)}
        self.begin(self.prompt)

    def append(self, record):
        with self.history.open('a') as f:
            print(json.dumps(dict(sessionId=self.sid, isSidechain=False, **record)), file=f)

    def begin(self, prompt):
        self.append({'type': 'user', 'uuid': prompt, 'promptId': prompt, 'turnPromptId': prompt,
                     'message': {'role': 'user', 'content': 'fixture text'}})

    def missing_root(self):
        text = f'Failed to run: Plugin directory does not exist: {self.old} (fixture-plugin@fixture-market — run /plugin to reinstall)'
        return {'type': 'attachment', 'uuid': 'failure', 'attachment': {
            'type': 'hook_non_blocking_error', 'hookName': 'PreToolUse:Bash', 'hookEvent': 'PreToolUse',
            'stderr': text, 'exitCode': 1}}

    def helper(self):
        """The session's helper with the real look before its input over a stubbed session, screen and terminal."""
        restart = Mock(state=self.state, session_id=self.sid, pane='pane', config_home=self.config)
        restart.send_when_ready.side_effect = lambda due, send: SelfRestart.send_when_ready(restart, due, send)
        restart.foreground_allows_input.side_effect = lambda: SelfRestart.foreground_allows_input(restart)
        return restart

    def failure(self):
        return recovery.current_failure(self.history, self.prompt, self.registration, self.config)

    def test_real_missing_plugin_directory_needs_a_replacement_and_the_current_prompt(self):
        self.append(self.missing_root())
        record = self.failure()
        self.assertEqual((record['plugin'], record['before'], record['after']), ('fixture-plugin@fixture-market', '1.0', '2.0'))
        self.old.mkdir()
        self.assertIsNone(self.failure())
        self.old.rmdir()
        self.begin('next-prompt')
        self.assertIsNone(recovery.current_failure(self.history, 'next-prompt', self.registration, self.config))
        self.new.rename(self.package / 'elsewhere')
        self.assertIsNone(self.failure())

    def test_only_a_hook_rejection_with_a_missing_versioned_script_counts(self):
        self.old.mkdir()
        body = (f'PreToolUse:Bash hook error: [uv run "{self.old / self.script}"]: error: Failed to spawn: {self.old / self.script}\n'
                '  cause: No such file or directory (os error 2)\n\nThis hook comes from the fixture-plugin@fixture-market plugin.')
        row = {'type': 'user', 'uuid': 'failure', 'promptId': self.prompt, 'toolUseResult': 'Error: ' + body,
               'message': {'content': [{'type': 'tool_result', 'is_error': True, 'content': body}]}}
        self.append(row)
        self.assertIsNone(self.failure())
        row['permissionDecision'] = {'source':'hook', 'decision':'reject', 'reasonCode':'hook:PreToolUse'}
        self.append(row)
        self.assertEqual(self.failure()['before'], '1.0')
        (self.old / self.script).parent.mkdir()
        (self.old / self.script).touch()
        self.assertIsNone(self.failure())

    def test_native_command_runs_once_when_idle_and_requires_its_own_success_receipt(self):
        self.append(self.missing_root())
        incident = self.failure()
        self.assertEqual(recovery.schedule(self.state, self.registration, 'pane', incident), (True, True))
        restart = self.helper()
        restart.transcript_path.return_value = self.history
        restart.session.return_value = self.registration
        restart.ready.side_effect = [False, False, True]
        restart.input_empty.return_value = True
        self.assertTrue(recovery.install_binding(self.config))
        os.utime(self.config / 'keybindings.json', (1, 1))

        def send(pane, keys):
            self.assertEqual(pane, 'pane')
            self.assertEqual(keys, recovery.COMMAND_KEYS)
            self.assertNotIn('\r', keys)
            marker = self.new / '.in_use/71'
            marker.parent.mkdir()
            marker.touch()
            self.append({'type': 'user', 'uuid': 'invocation', 'message': {'content': '<command-name>/reload-plugins</command-name>'}})
            self.append({'type': 'system', 'subtype':'local_command', 'parentUuid':'invocation',
                         'commandRun':{'command':'reload-plugins','args':''},
                         'content':'<local-command-stdout>Reloaded: 1 plugin</local-command-stdout>'})
        restart.terminal.type_keys.side_effect = send

        def wait(check, timeout):
            for _ in range(4):
                if result := check():
                    return result
            self.fail('recovery did not complete')
        restart.wait.side_effect = wait
        with patch('refresh.process_state', return_value=('+', 'claude')):
            recovery.reload_session(restart)
            recovery.reload_session(restart)
        self.assertEqual(restart.terminal.type_keys.call_count, 1)
        self.assertEqual(self.state.load(recovery.REPORT)['status'], 'reloaded')
        self.assertEqual(recovery.schedule(self.state, self.registration, 'pane', incident), (False, False))

    def test_declined_reload_or_a_partial_reload_is_never_confirmed(self):
        self.append({'type':'user','uuid':'run','message':{'content':'<command-name>/reload-plugins</command-name>'}})
        self.append({'type':'system','subtype':'local_command','parentUuid':'another',
                     'commandRun':{'command':'reload-plugins','args':''},'content':'<local-command-stdout>Reloaded: 1</local-command-stdout>'})
        self.assertIsNone(recovery.command_result(self.history, 0))
        self.append({'type':'system','subtype':'local_command','parentUuid':'run',
                     'commandRun':{'command':'reload-plugins','args':''},
                     'content':'<local-command-stdout>Reloaded: 1 installed but not applied</local-command-stdout>'})
        self.assertEqual(recovery.command_result(self.history, 0), 'unconfirmed')

    def test_existing_shortcuts_are_preserved_and_conflicts_or_malformed_files_refuse_input(self):
        path = self.config / 'keybindings.json'
        original = {'bindings': [{'context': 'Chat', 'bindings': {'ctrl+g': 'chat:externalEditor'}}]}
        write_json(path, original)
        self.assertTrue(recovery.install_binding(self.config))
        self.assertEqual(json.loads(path.read_bytes())['bindings'][0], original['bindings'][0])
        once = path.read_bytes()
        self.assertTrue(recovery.install_binding(self.config))
        self.assertEqual(path.read_bytes(), once)
        write_json(path, {'bindings': [{'context': 'Confirmation', 'bindings': {'Control+Q': 'confirm:yes'}}]})
        conflict = path.read_bytes()
        self.assertFalse(recovery.install_binding(self.config))
        self.assertFalse(recovery.binding(self.config))
        self.assertEqual(path.read_bytes(), conflict)
        path.write_text('invalid')
        self.assertFalse(recovery.install_binding(self.config))
        self.assertEqual(path.read_text(), 'invalid')

    def test_lost_terminal_reply_never_submits_again(self):
        self.append(self.missing_root())
        recovery.schedule(self.state, self.registration, 'pane', self.failure())
        recovery.install_binding(self.config)
        os.utime(self.config / 'keybindings.json', (1, 1))
        restart = self.helper()
        restart.session.return_value = self.registration
        restart.transcript_path.return_value = self.history
        restart.wait.side_effect = lambda check, timeout: check()
        restart.terminal.type_keys.side_effect = OSError('lost reply')
        with patch('refresh.process_state', return_value=('+', 'claude')):
            recovery.reload_session(restart)
            recovery.reload_session(restart)
        restart.terminal.type_keys.assert_called_once_with('pane', '\x11')
        self.assertEqual(self.state.load(recovery.REPORT)['status'], 'unconfirmed')
        same_version = dict(self.failure(), relative_file='scripts/another.py')
        self.assertEqual(recovery.schedule(self.state, self.registration, 'pane', same_version), (False, False))

    def test_a_reload_types_nothing_while_the_session_does_not_hold_its_terminal(self):
        """Claude Code가 멈춰(Ctrl-Z) 셸이 터미널 앞에 있으면 다시 읽기 키를 넣지 않는다. 키가 셸에 들어가기 때문이다."""
        self.append(self.missing_root())
        recovery.schedule(self.state, self.registration, 'pane', self.failure())
        recovery.install_binding(self.config)
        os.utime(self.config / 'keybindings.json', (1, 1))
        restart = self.helper()
        restart.session.return_value = self.registration
        restart.transcript_path.return_value = self.history
        restart.input_empty.return_value = True
        restart.wait.side_effect = lambda check, timeout: check()
        with patch('refresh.process_state', return_value=('T', 'claude')):
            recovery.reload_session(restart)
        restart.terminal.type_keys.assert_not_called()

    def test_submitted_incident_resumes_verification_without_another_key(self):
        self.append(self.missing_root())
        recovery.schedule(self.state, self.registration, 'pane', self.failure())
        name = recovery.record_name(self.sid, 'pane')
        record = self.state.load(name)
        recovery.save_status(self.state, name, dict(record, offset=self.history.stat().st_size, previous_pin=None),
                             'submitted')
        self.assertEqual(recovery.schedule(self.state, self.registration, 'pane', None), (True, False))
        restart = self.helper()
        restart.session.return_value = self.registration
        restart.transcript_path.return_value = self.history
        restart.wait.side_effect = lambda check, timeout: check()
        recovery.reload_session(restart)
        restart.terminal.type_keys.assert_not_called()
        self.assertEqual(self.state.load(recovery.REPORT)['status'], 'unconfirmed')

    def test_fixing_a_conflicting_binding_requeues_an_unsent_incident(self):
        self.append(self.missing_root())
        failure = self.failure()
        recovery.schedule(self.state, self.registration, 'pane', failure)
        name = recovery.record_name(self.sid, 'pane')
        recovery.save_status(self.state, name, self.state.load(name), 'binding_unavailable')
        self.assertEqual(recovery.schedule(self.state, self.registration, 'pane', failure, self.config), (False, False))
        recovery.install_binding(self.config)
        self.assertEqual(recovery.schedule(self.state, self.registration, 'pane', None, self.config), (True, False))

    def test_python_and_shell_missing_script_diagnostics_use_the_versioned_path(self):
        path = self.old / self.script
        for error in (f"python: can't open file '{path}': [Errno 2] No such file or directory",
                      f'/bin/sh: {path}: No such file or directory'):
            record = self.missing_root()
            record['attachment'].update(stderr=error, command='"${CLAUDE_PLUGIN_ROOT}/scripts/check.py"')
            self.append(record)
            self.assertEqual(self.failure()['relative_file'], 'scripts/check.py')

    def test_stop_hook_only_schedules_for_the_interactive_parent_that_reported_the_failure(self):
        self.append(self.missing_root())
        payload = {'session_id': self.sid, 'prompt_id': self.prompt, 'hook_event_name':'Stop',
                   'transcript_path':str(self.history), 'background_tasks':[]}
        terminal = Mock()
        terminal.pane_in.return_value = 'pane'
        with patch.dict('os.environ', {}, clear=True), patch('refresh_hook.Path.home', return_value=self.root), \
                patch('refresh_hook.pick', return_value=lambda:terminal), patch('refresh_hook.start_watcher_if_due'), \
                patch('refresh_hook.parent_registration', return_value=self.registration) as owner, \
                patch('refresh_hook.transcript_hint', return_value=self.history), \
                patch('refresh_hook.last_turn_entry', return_value={}), patch('refresh_hook.launch') as launch, \
                patch('builtins.print') as notify:
            # The real hook resolves its cache relative to ~/.claude.
            (self.root / '.claude').symlink_to(self.config, target_is_directory=True)
            refresh_hook.start_helpers(payload, self.state)
            self.assertEqual(launch.call_args.args[0], ['--reload-plugin', self.sid, 'pane'])
            self.assertIn('/reload-plugins', notify.call_args.args[0])
            launch.reset_mock()
            owner.return_value = None
            refresh_hook.start_helpers(payload, self.state)
            launch.assert_not_called()
