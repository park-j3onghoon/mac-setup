"""Account, quota and receipt recovery with an isolated home and local RPC fixtures."""
from concurrent.futures import Future
from contextlib import ExitStack, redirect_stderr
import fcntl
import io
import json
import os
import resource
from pathlib import Path
import shutil
import socket
import tempfile
import threading
import unittest
from test_profiles import use_test_subscriptions as setUpModule
from unittest.mock import Mock, patch

import profiles
import rpc
import runtime
import state
import supervisor
from unix_ws import wait_ready, write_all
from policy import UsageUnavailable
from test_rpc import connect
from test_runtime import isolate_supervisor


class RuntimeStabilityTest(unittest.TestCase):
    def setUp(self):
        isolate_supervisor(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.profiles = {name: Mock(account_id=name) for name in ('company', 'personal')}
        for name, profile in self.profiles.items():
            profile.tokens.return_value = {'chatgptAccountId': name}
            profile.usage.return_value = {'used_percent': 1}
        settle = patch('runtime.SWITCH_SETTLE_SECONDS', 0)
        settle.start()
        self.addCleanup(settle.stop)
        self.rt = runtime.Runtime(self.profiles, self.home)
        self.rt.active = 'company'
        self.rt.client = Mock(closed=False)
        self.rt.continuation_path = self.home / 'continuation-receipts.json'
        self.addCleanup(self.rt.close)

    def test_first_binding_survives_restart_and_explicit_reregistration(self):
        available = {'company': 'workspace-A'}
        homes = {name: self.home / name for name in self.profiles}
        def auth(path):
            if path.name not in available:
                raise UsageUnavailable('not signed in')
            return {'chatgptAccountId': available[path.name], 'expires': 1e12}
        with patch.object(profiles, 'credentials', side_effect=auth):
            self.assertEqual(profiles.registered_accounts(homes, self.home), available)
            available['company'] = 'workspace-B'
            pinned = profiles.registered_accounts(homes, self.home)
            profile = profiles.Profile('company', homes['company'], bindings_dir=self.home, account_id=pinned['company'])
            with self.assertRaises(UsageUnavailable):
                profile.tokens()
            profile.register('workspace-B')
            self.assertEqual(profiles.registered_accounts(homes, self.home), available)

    def test_migration_prefers_acknowledged_binding_over_changed_file(self):
        request = {'profile': 'company', 'requested_at': 9, 'account_id': 'registered'}
        state.save(request, self.home / 'profile-registration-company.json')
        prior = {'registration_requests': {'company': 9}}
        with patch.object(profiles, 'credentials', return_value={'chatgptAccountId': 'changed'}):
            self.assertEqual(profiles.registered_accounts({'company': self.home}, self.home, prior),
                             {'company': 'registered'})

    def test_rejected_login_does_not_restart_previous_account(self):
        self.rt.client.request.side_effect = [{'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'}}, rpc.RpcRejected('login refused')]
        with self.assertRaises(rpc.RpcRejected):
            self.rt.select('personal', force=True)
        self.assertEqual(self.rt.active, 'company')
        self.assertEqual(self.rt.client.request.call_count, 2)

    def test_external_account_survives_verification_failure_and_later_retry(self):
        external = {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'external'}}
        self.rt.client.request.side_effect = [{'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'}}, {}, {'accountId': 'external'}, external, external]
        for _ in range(2):
            with self.assertRaises(UsageUnavailable):
                self.rt.select('personal', force=True)
        methods = [c.args[0] for c in self.rt.client.request.call_args_list]
        self.assertEqual(methods.count('account/login/start'), 1)
        self.assertIsNone(self.rt.active)

    def send_after_activity(self, method):
        transport = rpc.Rpc.__new__(rpc.Rpc)
        transport.closed, transport.websocket = False, Mock()
        transport.write_lock = threading.Lock()
        self.rt.activity('turn/started', {'threadId': 'work'})
        try:
            transport.send({'id': 1, 'method': method})
        finally:
            transport.websocket.send.assert_not_called()

    def test_new_activity_at_transport_write_cancels_login(self):
        self.rt.idle_ready = Mock(return_value=True)
        self.rt.client.request.return_value = {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': 'company'},
                                               'data': []}
        self.rt.login = lambda _: self.send_after_activity('account/login/start')
        self.assertFalse(self.rt.select('personal'))
        self.assertEqual(self.rt.active, 'company')

    def test_explicit_server_denial_after_login_is_not_reported_as_ready(self):
        observed = lambda name: {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': name}}
        self.rt.client.request.side_effect = [observed('company'), {}, {'accountId': 'personal',
            'ordinaryUsageAllowed': False}, observed('personal'), observed('personal'), {}, observed('company')]
        with self.assertRaises(UsageUnavailable):
            self.rt.select('personal', force=True)
        self.assertEqual(self.rt.active, 'company')

    def test_new_activity_during_failed_login_suppresses_rollback(self):
        observed = lambda name: {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': name}}
        def reply(method, params=None):
            if method == 'account/read':
                return observed('personal' if self.rt.client.request.call_count > 1 else 'company')
            if method == 'account/rateLimits/read':
                self.rt.activity('turn/started', {'threadId': 'work'})
                return {'accountId': 'personal', 'ordinaryUsageAllowed': False}
            return {}
        self.rt.client.request.side_effect = reply
        with self.assertRaises(UsageUnavailable):
            self.rt.select('personal', force=True)
        self.assertEqual([c.args[0] for c in self.rt.client.request.call_args_list].count('account/login/start'), 1)

    def test_cleanup_failure_preserves_new_server_and_last_known_package(self):
        self.rt.server_binary = self.home / 'server'
        with patch('runtime.prune_server_packages', side_effect=PermissionError), patch.object(self.rt, 'stop') as stop:
            self.rt.finish_package_cleanup()
            stop.assert_not_called()
        self.assertEqual(self.rt.package_cleanup_error, 'PermissionError')
        self.assertIsNotNone(self.rt.server_binary)

    def test_stop_drains_only_the_verified_owner_of_the_shared_socket(self):
        """정지 명령의 drain은 소켓 상대가 확인된 공유 서버에만 SIGHUP을 보내고 서버가 없으면 아무것도 하지 않는다."""
        with tempfile.TemporaryDirectory(dir='/tmp') as directory, socket.socket(socket.AF_UNIX) as listener:
            path = Path(directory) / 'auto.sock'
            self.assertIsNone(runtime.drain_shared_server(path))
            listener.bind(str(path))
            listener.listen(1)
            with patch('runtime.peer_process', return_value=(4321, 'fixture')), patch('runtime.os.kill') as signal:

                drained = runtime.drain_shared_server(path)

        self.assertEqual(drained, 4321)
        signal.assert_called_once_with(4321, runtime.signal.SIGHUP)

    def test_missing_owned_socket_requests_only_one_graceful_drain(self):
        """돌던 감독이 연결했던 공유 소켓 경로가 사라지면 기록한 서버에 drain을 한 번만 보내고, 보냈다는 기록을 신호보다
        먼저 durable로 남겨 감독이 다시 떠도 두 번째 신호(Codex는 실행 중인 턴을 끊는 강제 재시작으로 받는다)를 보내지
        않는다. 서버가 끝나면 새 서버로 바꾼다."""
        self.rt.pid, self.rt.pid_start, self.rt.socket_connected = 12345, 'fixture', True
        self.rt.running = Mock(side_effect=[True, True, False])
        state = {'runtime_pid': 12345, 'runtime_pid_start': 'fixture'}
        saved, signals = [], []
        stop = Mock(**{'is_set.return_value': False})
        with patch.object(runtime, 'process_start', return_value='fixture'), \
                patch.object(supervisor, 'process_start', return_value='fixture'), \
                patch.object(supervisor.os, 'kill', side_effect=lambda *sent: signals.append(
                    (sent, saved[-1] if saved else ({}, False)))), \
                patch.object(supervisor, 'save', side_effect=lambda value, *_, **options: saved.append(
                    (dict(value), options.get('durable', False)))):
            replaced = supervisor.monitor(self.rt, self.profiles, stop, state)

        self.assertTrue(replaced)
        self.assertEqual([sent for sent, _ in signals], [(12345, runtime.signal.SIGHUP)])
        record, durable = signals[0][1]
        self.assertEqual((record.get('socket_recovery'), durable), (True, True))

    def test_supervisor_started_after_the_socket_vanished_drains_the_recorded_server_once(self):
        """감독이 꺼져 있는 사이 공유 소켓 경로가 사라지면 새 터미널은 그 서버에 붙지 못한다. 새 감독도 돌던 감독처럼
        기록한 PID와 시작 시각이 같은 그 서버에 drain을 한 번 보내고 보냈다는 기록을 신호보다 먼저 durable로 남긴다.
        앞선 감독이 이미 보냈으면 다시 보내지 않는다. 서버가 실행 중인 턴을 마치고 끝나면 직전 계정으로 새 서버를 띄운다."""
        for case, recorded, drains in (('drain not sent yet', {}, 1),
                                       ('drain sent by an earlier supervisor', {'socket_recovery': True}, 0)):
            with self.subTest(case):
                alive, saved, signals = [True], [], []
                lost = Mock(home=self.home)
                lost.socket.exists.return_value = False
                replacement = Mock(pid=202, pid_start='new', restore_error=None, displaced_socket=None,
                                   active='personal')
                state = {'runtime_pid': 101, 'runtime_pid_start': 'old', 'last_observed_active': 'personal',
                         **recorded}
                stop = Mock(**{'is_set.return_value': False})
                stop.wait.side_effect = lambda _: alive.__setitem__(0, False)
                with patch.object(supervisor, 'Runtime',
                                  side_effect=lambda *_, **__: lost if alive[0] else replacement), \
                        patch.object(supervisor, 'process_start',
                                     side_effect=lambda pid: 'old' if alive[0] else None), \
                        patch.object(supervisor.os, 'kill', side_effect=lambda *sent: signals.append(
                            (sent, saved[-1] if saved else ({}, False)))), \
                        patch.object(supervisor, 'save', side_effect=lambda value, *_, **options: saved.append(
                            (dict(value), options.get('durable', False)))), \
                        patch.object(supervisor, 'system_awake', return_value=False), \
                        patch.object(supervisor, 'monitor', return_value=False):
                    supervisor.run_runtimes({}, stop, state, profiles.DEFAULT_SETTINGS)

                self.assertEqual([sent for sent, _ in signals], [(101, runtime.signal.SIGHUP)] * drains)
                self.assertTrue(all(record.get('socket_recovery') and durable for _, (record, durable) in signals))
                replacement.start.assert_called_once_with(restore_account='personal')
                self.assertNotIn('socket_recovery', state)

    def test_unloaded_and_deleted_threads_have_distinct_rpc_results(self):
        client, wire = connect()
        self.addCleanup(client.close)
        # 끝난 임시 대화는 「thread not loaded」로 거절된다(12-07 실제 공유 서버에서 17:16의 임시 대화로 확인).
        for text, deleted in [('thread not loaded: work', False), ('thread not found: work', True)]:
            def send(message, deadline=None):
                wire.incoming.put(json.dumps({'id': json.loads(message)['id'], 'error': {'message': text}}))
            wire.send = send
            with self.assertRaises(rpc.RpcRejected) as error:
                client.request('thread/read', {'threadId': 'work', 'includeTurns': False})
            self.assertEqual(error.exception.thread_missing, deleted)
            self.assertEqual(error.exception.thread_unloaded, not deleted)

    def limited_client(self, turn='failed', goal=None, started_at=200):
        client = Mock()
        def request(method, params, **kwargs):
            if method == 'thread/read':
                return {'thread': {'status': {'type': 'idle'}}}
            if method == 'thread/turns/list':
                return {'data': [{'id': turn, 'status': 'failed', 'startedAt': started_at,
                                  'error': {'codexErrorInfo': 'usageLimitExceeded'}}]}
            if method == 'thread/queue/list':
                return {'data': []}
            if method == 'thread/goal/get':
                return {'goal': goal}
            if method == 'turn/start':
                return {'turn': {'id': 'new'}}
            raise AssertionError(method)
        client.request.side_effect = request
        return client

    def test_goal_keeps_failed_turn_paused_only_when_it_changed_after_the_turn_started(self):
        """2026-12-01: 전날 blocked가 된 goal 때문에 사용자가 보낸 턴이 사용 한도로 실패한 대화를 이어 하지 않았다."""
        cases = {
            'paused after the turn started': ({'status': 'paused', 'updatedAt': 300}, 200, False),
            'blocked before the turn started': ({'status': 'blocked', 'updatedAt': 100}, 200, True),
            'turn start unknown': ({'status': 'blocked', 'updatedAt': 100}, None, False),
            'usage limited after the turn started': ({'status': 'usageLimited', 'updatedAt': 300}, 200, True),
            'no goal': (None, 200, True),
        }
        for case, (goal, started_at, continued) in cases.items():
            with self.subTest(case):
                client = self.limited_client(goal=goal, started_at=started_at)

                self.rt.continue_thread(case, client)

                methods = [c.args[0] for c in client.request.call_args_list]
                self.assertEqual('turn/start' in methods, continued)

    def test_missing_queue_list_falls_back_to_the_turn_checks_and_is_reported(self):
        """실험 API인 thread/queue/list가 없어진 서버에서도 최신 턴 확인으로 이어하기를 계속하고 없어진 메서드를 남긴다."""
        client = self.limited_client()
        normal = client.request.side_effect
        def without_queue(method, params, **kwargs):
            if method == 'thread/queue/list':
                missing = rpc.RpcRejected('Codex thread/queue/list failed')
                missing.method_missing = True
                raise missing
            return normal(method, params, **kwargs)
        client.request.side_effect = without_queue

        self.rt.continue_thread('work', client)

        self.assertIn('turn/start', [c.args[0] for c in client.request.call_args_list])
        self.assertEqual(self.rt.missing_methods, {'thread/queue/list'})

    def test_missing_background_terminal_list_falls_back_to_thread_status_in_cleanup(self):
        """실험 API인 thread/backgroundTerminals/list가 없어지면 thread/read 상태로 쉬는 자기 구독을 놓고 없어진 메서드를 남긴다."""
        def answer(method, params=None, **kwargs):
            if method == 'thread/backgroundTerminals/list':
                missing = rpc.RpcRejected('Codex thread/backgroundTerminals/list failed')
                missing.method_missing = True
                raise missing
            return {'thread': {'status': {'type': 'idle'}}, 'goal': None, 'data': []}
        self.rt.client.request.side_effect = answer
        self.rt.scanned_client = self.rt.client
        self.rt.activity('thread/started', {'thread': {'id': 'child'}})

        self.assertTrue(self.rt.release_subscriptions())

        self.assertIn(('thread/unsubscribe', {'threadId': 'child'}),
                      [c.args[:2] for c in self.rt.client.request.call_args_list])
        self.assertEqual(self.rt.missing_methods, {'thread/backgroundTerminals/list'})

    def test_usage_poll_reports_missing_experimental_methods(self):
        self.rt.missing_methods.add('thread/queue/list')
        saved = {}

        self.monitor(saved, [{'company': 2}])

        self.assertEqual(saved['missing_methods'], ['thread/queue/list'])

    def test_goal_that_keeps_a_limited_thread_paused_is_checked_first_and_remembered(self):
        """goal이 이어하기를 막는 한도 실패 대화는 경합 확인 전에 goal로 돌아오고 다음 배치에서는 다시 읽지 않는다."""
        client = self.limited_client(goal={'status': 'paused', 'updatedAt': 300}, started_at=200)

        self.rt.continue_thread('work', client)
        first = [c.args[0] for c in client.request.call_args_list]
        client.request.reset_mock()
        self.rt.continue_thread('work', client)

        self.assertEqual(first, ['thread/read', 'thread/turns/list', 'thread/goal/get'])
        client.request.assert_not_called()

    def test_previous_receipt_stops_same_period_retry_after_restart(self):
        state.save({'work': {'turn_id': 'original', 'period': ['company', 0]}}, self.rt.continuation_path)
        self.rt.load_continuations()
        client = self.limited_client(turn='new')
        self.rt.continue_thread('work', client)
        self.assertNotIn('turn/start', [c.args[0] for c in client.request.call_args_list])
        self.assertEqual(self.rt.followups['work'], ['new', 'company', 0])
        self.rt.quota_periods['company'] = 3
        self.rt.continue_thread('work', client)
        self.assertIn('turn/start', [c.args[0] for c in client.request.call_args_list])

    def test_rejected_continuation_is_not_resent_until_the_quota_period_or_account_changes(self):
        """서버가 거절한 이어하기는 예외로 올리지 않고 같은 실패 턴과 계정과 사용 주기로는 다시 보내지 않는다."""
        client = self.limited_client()
        normal = client.request.side_effect
        def reject(method, params, **kwargs):
            if method == 'turn/start':
                raise rpc.RpcRejected('Codex turn/start failed')
            return normal(method, params, **kwargs)
        client.request.side_effect = reject

        for _ in range(2):
            self.rt.continue_thread('work', client)
        self.rt.quota_periods['company'] = 3
        self.rt.continue_thread('work', client)
        self.rt.active = 'personal'
        self.rt.continue_thread('work', client)

        self.assertEqual([c.args[0] for c in client.request.call_args_list].count('turn/start'), 3)
        self.assertEqual(state.load(self.rt.continuation_path), {})

    def test_unloaded_continuation_records_are_read_again_only_after_the_quota_period_changes(self):
        """언로드된 대화의 이어하기 기록은 사용 주기가 바뀔 때만 다시 읽고 지난 주기의 실패 기록은 지운다."""
        self.rt.followups['followed'] = ['continuation', 'company', 0]
        self.rt.uncertain_continuations['uncertain'] = 'limited'
        client = Mock()
        def request(method, params, **kwargs):
            if method == 'thread/loaded/list':
                return {'data': []}
            if method == 'thread/read':
                return {'thread': {'status': {'type': 'notLoaded'}}}
            turn = 'continuation' if params['threadId'] == 'followed' else 'limited'
            return {'data': [{'id': turn, 'status': 'failed', 'error': {'codexErrorInfo': 'usageLimitExceeded'}}]}
        client.request.side_effect = request
        reads = []
        for periods in ({'company': 0}, {'company': 0}, {'company': 0}, {'company': 50}):
            self.rt.quota_periods = periods
            client.request.reset_mock()

            self.assertTrue(self.rt.continue_batch(client))

            reads.append(sum(call.args[0] != 'thread/loaded/list' for call in client.request.call_args_list))
        self.assertEqual(reads, [3, 0, 0, 3])
        self.assertNotIn('followed', self.rt.followups)
        self.assertEqual(self.rt.uncertain_continuations, {'uncertain': 'limited'})

    def test_incomplete_acceptance_keeps_the_receipt_across_restart(self):
        client = self.limited_client()
        call = client.request.side_effect
        client.request.side_effect = lambda method, params: {} if method == 'turn/start' else call(method, params)
        with self.assertRaises(UsageUnavailable):
            self.rt.continue_thread('work', client)
        self.assertEqual(state.read_checkpoint(self.rt.continuation_path)['work']['turn_id'], 'failed')
        self.rt.load_continuations()
        client.request.reset_mock()
        self.rt.continue_thread('work', client)
        self.assertNotIn('turn/start', [c.args[0] for c in client.request.call_args_list])

    def test_disabled_goal_feature_returns_no_goal_but_other_rejections_propagate(self):
        client, wire = connect()
        self.addCleanup(client.close)
        for message in ['goals feature is disabled', 'unknown error']:
            def send(raw, deadline=None):
                wire.incoming.put(json.dumps({'id': json.loads(raw)['id'], 'error': {'message': message}}))
            wire.send = send
            if message == 'goals feature is disabled':
                self.assertEqual(client.request('thread/goal/get', {'threadId': 'work'}), {'goal': None})
            else:
                with self.assertRaises(rpc.RpcRejected):
                    client.request('thread/goal/get', {'threadId': 'work'})

    def test_new_user_activity_at_transport_write_cancels_continuation(self):
        client = self.limited_client()
        normal = client.request.side_effect
        def race(method, params):
            if method == 'turn/start':
                self.send_after_activity(method)
            return normal(method, params)
        client.request.side_effect = race
        self.rt.continue_thread('work', client)
        self.assertEqual(state.load(self.rt.continuation_path), {})

    def test_receipt_and_directory_are_synced_before_submit(self):
        operations = []
        replace, sync = os.replace, os.fsync
        def write(fd):
            operations.append('fsync')
            sync(fd)
        def rename(src, dst):
            operations.append('rename')
            replace(src, dst)
        with patch.object(state.os, 'fsync', side_effect=write), patch.object(state.os, 'replace', side_effect=rename):
            self.rt.uncertain_continuations['work'] = 'old'
            self.rt.store_continuations()
        self.assertEqual(operations, ['fsync', 'rename', 'fsync'])

    def test_spending_block_only_clears_after_explicit_permission(self):
        def response(flag):
            limits = {'primary': {'usedPercent': 2}}
            if flag is not None:
                limits['spendControlReached'] = flag
            return state.snapshot({'rateLimits': limits})
        blocked = state.record(None, response(True))
        uncertain = state.record(blocked, response(None))
        self.assertEqual(uncertain['used_percent'], 100)
        self.assertEqual(state.record(uncertain, response(False))['used_percent'], 2)

    def test_partial_windows_retain_quota_period_and_reset_schedule(self):
        initial = {'windows': {'secondary': {'last_reset_confirmed_at': 990, 'resets_at': 1005}}}
        partial = state.record(initial, {'used_percent': 2, 'observed_at': 1000, 'windows': {}})
        self.assertEqual(max(w['last_reset_confirmed_at'] for w in state.known_windows(partial)), 990)
        self.assertEqual(state.poll_delay({'company': partial}, 'company', now=1000), 6)

    def test_bad_receipt_blocks_only_auto_continue_until_repaired(self):
        self.rt.continuation_path.write_text('{')
        self.rt.continuation_error = 'read failed'
        with self.assertRaises(UsageUnavailable):
            self.rt.continue_limited()
        self.rt.client.request.assert_not_called()
        state.save({'work': 'older-format'}, self.rt.continuation_path)
        self.rt.continue_batch = Mock(return_value=True)
        self.assertTrue(self.rt.continue_limited())
        self.assertEqual(self.rt.uncertain_continuations, {'work': 'older-format'})

    def test_blocked_goal_allows_idle_upgrade(self):
        self.rt.client.request.side_effect = [{'data': []}, {'data': []}, {'goal': {'status': 'blocked'}}]
        with patch.object(runtime, 'loaded_threads', return_value=[('work', {'status': {'type': 'idle'}})]):
            self.assertTrue(all(self.rt.upgrade_checks(self.rt.client)))

    def test_package_repairs_missing_ancillary_resource(self):
        release = self.home / 'Caskroom/codex/1.0'
        (release / 'bin').mkdir(parents=True)
        for name in ('codex', 'codex-code-mode-host', 'codex-exec-server'):
            executable = release / 'bin' / name
            executable.write_bytes(b'fixture')
            executable.chmod(0o700)
        (release / 'voice').write_bytes(b'voice')
        cached = runtime.preserve_server_package(release / 'bin/codex', self.home).parents[1]
        (cached / 'voice').unlink()
        runtime.preserve_server_package(release / 'bin/codex', self.home)
        self.assertEqual((cached / 'voice').read_bytes(), b'voice')

    def test_package_requires_only_the_executables_its_manifest_declares(self):
        """0.172.0 manifest가 선언한 entrypoint와 execServer만 요구해 선언 없는 보조 실행 파일이 빠져도 보존한다."""
        cases = {'undeclared helper missing': ('codex', 'codex-exec-server'),
                 'declared exec server missing': ('codex', 'codex-code-mode-host')}
        for number, (case, present) in enumerate(cases.items()):
            with self.subTest(case):
                release = self.home / f'Caskroom/codex/{number}.0'
                (release / 'bin').mkdir(parents=True)
                for name in present:
                    (release / 'bin' / name).write_bytes(b'fixture')
                    (release / 'bin' / name).chmod(0o700)
                state.save({'layoutVersion': 1, 'entrypoint': 'bin/codex', 'execServer': 'bin/codex-exec-server'},
                           release / 'codex-package.json')

                if 'codex-exec-server' in present:
                    cached = runtime.preserve_server_package(release / 'bin/codex', self.home)
                    self.assertEqual(cached.read_bytes(), b'fixture')
                else:
                    with self.assertRaisesRegex(UsageUnavailable, 'incomplete executables'):
                        runtime.preserve_server_package(release / 'bin/codex', self.home)

    def test_quiet_discovery_and_slow_subscription_checks_resume_at_next_phase(self):
        clock = [1000.]
        methods = []
        def answer(method, *args, **kwargs):
            methods.append(method)
            clock[0] += .65
            return {'thread': {'status': {'type': 'idle'}}, 'goal': None, 'data': []}
        self.rt.client.request.side_effect = answer
        self.rt.next_subscription_scan = 2000
        self.rt.activity('thread/status/changed', {'threadId': 'work', 'status': {'type': 'idle'}})
        with patch.object(runtime.time, 'monotonic', side_effect=lambda: clock[0]):
            self.assertFalse(self.rt.release_subscriptions())
            self.assertTrue(self.rt.release_subscriptions())
        self.assertEqual(methods.count('thread/read'), 1)
        self.assertEqual(methods.count('thread/unsubscribe'), 1)

    def test_bad_entry_survives_other_threads_receipt_writes(self):
        state.save({'broken': 12, 'good': 'earlier'}, self.rt.continuation_path)
        self.rt.load_continuations()
        self.rt.continue_thread('broken', self.rt.client)
        self.rt.client.request.assert_not_called()
        self.assertEqual(self.rt.uncertain_continuations, {'good': 'earlier'})
        self.rt.store_continuations()
        self.assertEqual(state.load(self.rt.continuation_path)['broken'], 12)

    def test_unsubscribe_retry_precedes_next_periodic_scan(self):
        client = self.rt.client
        client.request.side_effect = [{'data': ['work']}, {'thread': {'status': {'type': 'idle'}}},
                                      {'data': []}, {'goal': None}, {'data': []}, UsageUnavailable('slow')]
        with patch.object(runtime.time, 'monotonic', return_value=1000), self.assertRaises(UsageUnavailable):
            self.rt.release_subscriptions()
        client.request.side_effect = [{'thread': {'status': {'type': 'idle'}}},
                                      {'data': []}, {'goal': None}, {'data': []}, {}]
        with patch.object(runtime.time, 'monotonic', return_value=1006):
            self.assertTrue(self.rt.release_subscriptions())
        self.assertEqual([c.args[0] for c in client.request.call_args_list].count('thread/unsubscribe'), 2)

    def test_page_cursor_is_not_starved_by_new_thread(self):
        self.rt.release_cursor = 'old-page'
        self.rt.new_subscriptions.add('just-created')
        self.rt.client.request.side_effect = [{'data': ['older']}, {'thread': {'status': {'type': 'active'}}}]
        self.assertFalse(self.rt.release_subscriptions())
        self.assertEqual(self.rt.client.request.call_args_list[1].args[1]['threadId'], 'older')

    def test_stdio_accepts_fd_beyond_select_limit(self):
        reader, writer = os.pipe()
        with ExitStack() as stack:
            stack.callback(os.close, writer)
            stack.callback(os.close, reader)
            limits = resource.getrlimit(resource.RLIMIT_NOFILE)
            if limits[1] != resource.RLIM_INFINITY and limits[1] < 1051:
                self.skipTest('hard descriptor limit is below 1051')
            if limits[0] != resource.RLIM_INFINITY and limits[0] < 1051:
                resource.setrlimit(resource.RLIMIT_NOFILE, (1051, limits[1]))
                stack.callback(resource.setrlimit, resource.RLIMIT_NOFILE, limits)
            high = fcntl.fcntl(reader, fcntl.F_DUPFD, 1050)
            stack.callback(os.close, high)
            client = rpc.Rpc.__new__(rpc.Rpc)
            client.reader_wakeup = socket.socketpair()
            stack.callback(client.close_wakeup)
            client.closing, client.process = threading.Event(), Mock()
            client.process.stdout.fileno.return_value = high
            os.write(writer, b'fixture\n')
            source = client.stdio_lines()
            stack.callback(source.close)
            self.assertEqual(next(source), b'fixture')
            os.write(writer, b'x')
            self.assertEqual(wait_ready([high], timeout=.5), [high])
            os.read(high, 1)
            os.dup2(writer, high)
            write_all(high, [b'y'], runtime.time.monotonic() + 1)
            self.assertEqual(os.read(reader, 1), b'y')

    def test_bad_thread_metadata_does_not_strand_other_threads(self):
        client = Mock()
        client.request.return_value = {'data': ['bad', 'good']}
        self.rt.continue_thread = Mock(side_effect=[KeyError('status'), None])
        with self.assertRaises(UsageUnavailable):
            self.rt.continue_batch(client)
        self.assertEqual([c.args[0] for c in self.rt.continue_thread.call_args_list], ['bad', 'good'])

    def test_changing_config_directory_relinks_managed_profiles(self):
        home = self.home / 'runtime'
        for name in ('one', 'two'):
            source = self.home / name
            source.mkdir()
            (source / 'config.toml').touch()
            (source / 'daily.config.toml').write_text(name)
            runtime.prepare_home(home, self.home, config=source / 'config.toml')
            self.assertEqual((home / 'daily.config.toml').read_text(), name)

    def test_only_explicitly_retired_workspace_can_be_handed_off(self):
        self.rt.workspace_handoffs = {'company': {'previous': 'former', 'registered': self.profiles['company'].account_id}}
        def account(value):
            return {'account': {'type': 'chatgpt'}, 'workspaceRouting': {'chatgptAccountId': value}}
        self.rt.client.request.side_effect = [account('former'), account('unrelated')]
        self.rt.observe_account()
        self.assertIsNone(self.rt.active)
        with self.assertRaises(UsageUnavailable):
            self.rt.observe_account()

    def test_missing_company_config_blocks_the_automatic_server(self):
        """새 맥처럼 회사 config.toml이 없으면 끊긴 링크를 만들지 않고 자동 서버 시작을 막는다."""
        home = self.home / 'runtime'

        with self.assertRaisesRegex(UsageUnavailable, 'Company configuration is missing'):
            runtime.prepare_home(home, self.home, config=self.home / 'company/config.toml')

        self.assertFalse((home / 'config.toml').is_symlink())

    def test_links_to_removed_shared_items_are_reported(self):
        """개인 홈을 지우고 로그인만 다시 만들면 끊긴 공유 링크(지침, 스킬)를 이름으로 알린다."""
        shared, company, home = self.home / 'personal', self.home / 'company', self.home / 'runtime'
        for folder in (shared, company, shared / 'skills'):
            folder.mkdir()
        (company / 'config.toml').touch()
        (shared / 'AGENTS.md').touch()
        runtime.prepare_home(home, shared, config=company / 'config.toml')
        shutil.rmtree(shared)
        shared.mkdir()
        (shared / 'auth.json').touch()

        runtime.prepare_home(home, shared, config=company / 'config.toml')

        self.assertEqual(runtime.missing_link_targets(home), ['AGENTS.md', 'skills'])

    def test_usage_poll_records_shared_links_whose_targets_are_missing(self):
        (self.home / 'AGENTS.md').symlink_to(self.home / 'removed')
        saved = {}

        with patch.object(supervisor, 'RUNTIME', self.home):
            self.monitor(saved, [{'company': 2}])

        self.assertEqual(saved['missing_link_targets'], ['AGENTS.md'])

    def test_settings_a_session_saved_are_announced_and_only_the_latest_is_kept(self):
        """자동 세션이 저장해 일반 파일이 된 설정은 되돌리기 전에 알리고 최근 것 하나만 보관한다."""
        fixed, shared = self.home / 'company.toml', self.home / 'runtime'
        fixed.write_text('company')
        shared.mkdir()
        (shared / 'previous-config-older').mkdir()
        (shared / 'previous-config-older' / 'config.toml').write_text('older')
        for saved in ('first', 'second', 'third'):
            (shared / 'config.toml').unlink(missing_ok=True)
            (shared / 'config.toml').write_text(saved)
            notice = io.StringIO()
            with redirect_stderr(notice):
                runtime.prepare_home(shared, self.home, config=fixed)

            self.assertEqual((shared / 'config.toml').readlink(), fixed)
            self.assertIn(str(shared / 'previous-config.toml'), notice.getvalue())
        self.assertEqual((shared / 'previous-config.toml').read_text(), 'third')
        self.assertEqual(list(shared.glob('previous-config-*')), [])

    def monitor(self, saved, batches, request=None, files=None, first_usage=None):
        stop, clock = Mock(), [1000]
        stop.is_set.side_effect = [False] * len(batches) + [True]
        stop.wait.side_effect = lambda _: clock.__setitem__(0, clock[0] + 61)
        self.rt.running = Mock(return_value=True)
        self.rt.release_subscriptions = Mock(return_value=True)
        self.rt.observe_account = Mock()
        self.rt.continue_limited = Mock(return_value=True)
        def choose(name, *, force, reading):
            self.rt.active = name
            return True
        self.rt.select = Mock(side_effect=choose)
        samples = [({n: {'used_percent': pct, 'windows': {}, 'observed_at': 1000}
                     for n, pct in batch.items()}, {}) for batch in batches]
        with (patch.object(supervisor.time, 'time', side_effect=lambda: clock[0]),
              patch.object(supervisor.time, 'monotonic', side_effect=lambda: clock[0]),
              patch.object(supervisor, 'changed_file', side_effect=lambda path: (files or {}).get(path, {})),
              patch.object(supervisor, 'poll_delay', return_value=60),
              patch.object(supervisor, 'preference', return_value=request or {}),
              patch.object(supervisor, 'collect', side_effect=samples) as collect, patch.object(supervisor, 'save')):
            supervisor.monitor(self.rt, self.profiles, stop, saved, first_usage)
        return collect.call_count

    def run_once(self, server, collect=None):
        seen = []
        def first_poll(runtime, profiles_, stop, state, first_usage):
            seen.append((state.get('active'), first_usage.result(timeout=1)))
            return False
        with patch.object(supervisor, 'Runtime', return_value=server), patch.object(supervisor, 'save'), \
                patch.object(supervisor, 'collect', side_effect=collect or (lambda _: ({}, {}))), \
                patch.object(supervisor, 'monitor', side_effect=first_poll):
            supervisor.run_runtimes({}, Mock(**{'is_set.return_value': False}), {}, profiles.DEFAULT_SETTINGS)
        return seen

    def test_adopted_account_is_recorded_before_the_first_usage_poll(self):
        """인계했거나 복원한 계정은 첫 사용량 조회를 기다리지 않고 상태에 기록해 새 터미널이 바로 붙는다."""
        server = Mock(pid=1, pid_start='start', restore_error=None, displaced_socket=None, active='company')

        self.assertEqual([active for active, _ in self.run_once(server)], ['company'])

    def test_first_usage_poll_starts_while_the_shared_server_starts(self):
        """첫 사용량 조회는 공유 서버가 뜨기를 기다리지 않고 함께 시작해 감독의 첫 조회가 그 결과를 쓴다."""
        collecting, overlapped = threading.Event(), []
        def collect(_profiles):
            collecting.set()
            return {'company': 'fixture usage'}, {}
        server = Mock(pid=1, pid_start='start', restore_error=None, displaced_socket=None, active=None)
        server.start.side_effect = lambda **kwargs: overlapped.append(collecting.wait(1))

        polls = self.run_once(server, collect)

        self.assertEqual(overlapped, [True])
        self.assertEqual(polls, [(None, ({'company': 'fixture usage'}, {}))])

    def test_supervisor_started_in_a_dark_wake_does_not_start_the_first_poll_early(self):
        """다크 웨이크에 뜬 감독은 첫 조회(그 안의 선제 토큰 갱신)를 공유 서버 기동과 함께 시작하지 않고 완전히 깬 뒤 조회한다."""
        server = Mock(pid=1, pid_start='start', restore_error=None, displaced_socket=None, active=None)
        handed = []
        with patch.object(supervisor, 'system_awake', return_value=False), \
                patch.object(supervisor, 'Runtime', return_value=server), patch.object(supervisor, 'save'), \
                patch.object(supervisor, 'collect') as collect, \
                patch.object(supervisor, 'monitor', side_effect=lambda *arguments: handed.append(arguments[4])):
            supervisor.run_runtimes({}, Mock(**{'is_set.return_value': False}), {}, profiles.DEFAULT_SETTINGS)

        self.assertEqual(handed, [None])
        collect.assert_not_called()

    def test_first_poll_uses_the_early_usage_unless_a_fresh_poll_was_requested(self):
        """감독의 첫 조회는 미리 받은 사용량을 쓰고 그사이 들어온 직접 조회 요청은 새로 조회해 답한다."""
        early = Future()
        early.set_result(({'company': {'used_percent': 98, 'windows': {}, 'observed_at': 1000},
                           'personal': {'used_percent': 2, 'windows': {}, 'observed_at': 1000}}, {}))
        requested = {supervisor.RUNTIME / 'usage-request.json': {'requested_at': 5}}
        for case, files, collected, active in (('early usage', None, 0, 'personal'),
                                               ('usage requested', requested, 1, 'company')):
            with self.subTest(case):
                saved = {}

                calls = self.monitor(saved, [{'company': 2, 'personal': 2}], files=files, first_usage=early)

                self.assertEqual((calls, saved['active']), (collected, active))

    def test_moved_aside_socket_path_is_recorded_in_the_state(self):
        server = Mock(pid=1, pid_start='start', restore_error=None, displaced_socket='/auto/auto.sock.not-socket-1')
        saved = {}

        with patch.object(supervisor, 'Runtime', return_value=server), patch.object(supervisor, 'save'), \
                patch.object(supervisor, 'monitor', return_value=False):
            supervisor.run_runtimes({}, Mock(**{'is_set.return_value': False}), saved, profiles.DEFAULT_SETTINGS)

        self.assertEqual(saved['displaced_socket'], '/auto/auto.sock.not-socket-1')

    def test_stuck_draining_still_polls_accounts(self):
        saved = {'upgrade_status': 'draining', 'drain_started_at': 850}
        self.rt.interrupt_running_turns = Mock(return_value=[])
        self.monitor(saved, [{'company': 98, 'personal': 2}])
        self.assertEqual(saved['upgrade_status'], 'drain_timeout')
        self.rt.interrupt_running_turns.assert_called_once_with()
        self.assertEqual(saved['active'], 'personal')
        self.assertEqual(saved['restore_account'], 'personal')

    def test_outside_drain_reported_by_relay_ends_with_turn_interrupts_after_grace(self):
        self.rt.pid, self.rt.pid_start = 20, 'fixture'
        self.rt.interrupt_running_turns = Mock(return_value=[['watch', 'turn']])
        report = {'pid': 20, 'pid_start': 'fixture', 'observed_at': 1000}
        saved = {}

        self.monitor(saved, [{'company': 2}] * 3, files={supervisor.DRAIN_REPORT: report})

        self.assertEqual(saved['upgrade_status'], 'drain_timeout')
        self.rt.interrupt_running_turns.assert_called_once_with()
        self.assertEqual(saved['last_drain_interrupt'], {'at': 1122, 'turns': [['watch', 'turn']]})

    def test_supervisor_started_after_a_stop_gives_running_turns_the_full_grace(self):
        """정지 명령의 drain을 중계기가 5분 전에 보고했어도, 그 뒤 다시 켠 감독은 실행 중인 턴을 첫 반복에 끊지 않고
        자기가 drain을 본 때부터 120초를 기다린다."""
        self.rt.pid, self.rt.pid_start = 20, 'fixture'
        self.rt.interrupt_running_turns = Mock(return_value=[['long', 'turn']])
        report = {'pid': 20, 'pid_start': 'fixture', 'observed_at': 1000 - 300}
        saved = {}

        self.monitor(saved, [{'company': 2}] * 2, files={supervisor.DRAIN_REPORT: report})

        self.assertEqual((saved['upgrade_status'], saved['drain_started_at']), ('draining', 1000))
        self.rt.interrupt_running_turns.assert_not_called()

    def test_drain_report_of_an_earlier_process_with_the_same_pid_is_ignored(self):
        self.rt.pid, self.rt.pid_start = 20, 'fixture'
        self.rt.interrupt_running_turns = Mock()
        report = {'pid': 20, 'pid_start': 'earlier process', 'observed_at': 0}
        saved = {}

        self.monitor(saved, [{'company': 2}], files={supervisor.DRAIN_REPORT: report})

        self.assertNotIn('upgrade_status', saved)
        self.rt.interrupt_running_turns.assert_not_called()

    def test_replacement_checkpoint_is_durable_when_exit_is_requested(self):
        installed = self.home / 'Caskroom/codex/2/bin/codex'
        installed.parent.mkdir(parents=True)
        installed.touch()
        self.rt.binary = installed
        self.rt.pid, self.rt.pid_start = 20, 'fixture'
        self.rt.observe_account = Mock()
        self.rt.is_still_idle = Mock(return_value=True)
        saved = {'runtime_version': '1'}
        observed = []
        def signal_sent(*args):
            observed.append(state.read_checkpoint(self.home / state.STATE_FILE.name))
        self.rt.drain_for_upgrade = lambda _: self.rt.finish_upgrade(self.rt.activity_serial)
        with patch.object(runtime, 'peer_process', return_value=(20, 'fixture')), patch.object(os, 'kill', side_effect=signal_sent):
            supervisor.check_upgrade(self.rt, saved)
        self.assertEqual(observed[0]['restore_account'], 'company')
        self.assertEqual(observed[0]['upgrade_status'], 'draining')
        self.assertIs(observed[0]['drain_signal_sent'], False)
        self.assertIs(state.read_checkpoint(self.home / state.STATE_FILE.name)['drain_signal_sent'], True)

    def test_restoration_error_permits_healthy_profile(self):
        self.rt.active = None
        self.rt.restore_account = Mock(side_effect=UsageUnavailable('registration unavailable'))
        self.rt.try_restore_account('company')
        saved = {'preferred': 'company'}
        self.monitor(saved, [{'personal': 5}])
        self.assertEqual(saved['active'], 'personal')

    def test_delayed_quota_recovery_does_not_force_busy_switch(self):
        request = {'preferred': 'personal', 'requested_at': 1, 'immediate': True}
        self.monitor({}, [{'personal': 100, 'company': 2}, {'personal': 2, 'company': 2}], request)
        self.assertEqual([(c.args[0], c.kwargs['force']) for c in self.rt.select.call_args_list],
                         [('company', False), ('personal', False)])

    def test_missing_supervisor_process_start_is_retried(self):
        saved = {'pid': os.getpid(), 'pid_start': None}
        with patch.object(supervisor, 'process_start', side_effect=[None, 'recovered']):
            self.monitor(saved, [{'company': 2}, {'company': 2}])
        self.assertEqual(saved['pid_start'], 'recovered')
