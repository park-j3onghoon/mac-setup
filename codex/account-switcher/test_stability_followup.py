"""Isolated regressions for local supervisor, launcher, and maintenance resources."""
from contextlib import ExitStack
import ctypes
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import account_launch
import base
import config_check
import daily_update
import runtime
import service
import state
import supervisor
from test_profiles import use_test_subscriptions as setUpModule


class StabilityFollowup(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.home = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.rt = runtime.Runtime({}, home=self.home)

    def replace(self, obj, name, *args, **kwargs):
        return self.stack.enter_context(patch.object(obj, name, *args, **kwargs))

    def config_probe(self, script):
        config = self.home / 'config.toml'
        config.write_text('model="fixture"')
        binary = self.home / 'bin'
        binary.write_text('#!/bin/sh\n' + script + '\n')
        binary.chmod(0o700)
        self.replace(config_check, 'server_binary', return_value=('1', binary))
        self.replace(config_check, 'CONFIG', config)
        self.replace(config_check, 'STAMP', self.home / 'stamp')
        return binary

    def test_probe_diagnostics_accept_non_utf8_config_errors(self):
        self.config_probe("printf '\\377bad option' >&2; exit 1")
        self.assertIn('bad option', config_check.check())

    def test_hook_skips_config_removed_before_private_copy(self):
        self.config_probe('exit 0')
        copy = config_check.shutil.copyfile
        def remove_and_copy(source, target):
            source.unlink()
            return copy(source, target)
        self.replace(config_check.shutil, 'copyfile', remove_and_copy)
        self.assertIsNone(config_check.check())
        self.assertFalse(config_check.STAMP.exists())

    def test_parallel_hooks_report_a_rejected_revision_only_once(self):
        self.config_probe('exit 1')
        entered, release = threading.Event(), threading.Event()
        second_read = threading.Event()
        reader = threading.local()
        original_read = Path.read_text
        def read_stamp(path, *args, **kwargs):
            try:
                return original_read(path, *args, **kwargs)
            finally:
                if path == config_check.STAMP and getattr(reader, 'follower', False):
                    second_read.set()
        self.replace(Path, 'read_text', read_stamp)
        def reject(binary):
            entered.set()
            self.assertTrue(release.wait(3))
            return 'unreadable'
        self.replace(config_check, 'rejection', reject)
        def follower():
            reader.follower = True
            return config_check.check()
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(config_check.check)
            try:
                self.assertTrue(entered.wait(2))
                second = pool.submit(follower)
                self.assertTrue(second_read.wait(2))
            finally:
                release.set()
            results = [first.result(timeout=2), second.result(timeout=2)]
        self.assertEqual(sum(bool(value) for value in results), 1)

    def test_version_reinstall_rechecks_configuration(self):
        binary = self.config_probe('exit 0')
        self.assertIsNone(config_check.check())
        replacement = self.home / 'replacement'
        replacement.write_text('#!/bin/sh\necho incompatible >&2\nexit 1\n')
        replacement.chmod(0o700)
        replacement.replace(binary)
        self.assertIn('incompatible', config_check.check() or '')

    def test_partial_ps_row_does_not_hide_other_terminals(self):
        self.replace(subprocess, 'run', side_effect=[
            subprocess.CompletedProcess([], 0, '10 12', ''),
            subprocess.CompletedProcess([], 0, '10 ?? Z\n12 tty S codex --remote unix:///tmp/test\n', '')])
        terminals = base.remote_terminals()
        self.assertEqual([row[0] for row in terminals], [12])

    def test_request_lock_wait_uses_remaining_budget(self):
        clock = [0.]
        self.replace(base.time, 'monotonic', side_effect=lambda: clock[0])
        self.replace(base.time, 'sleep', side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay))
        with (self.home / 'usage-request.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(base.UsageUnavailable):
                base.request_usage(self.home, deadline=.001)
        self.assertLessEqual(clock[0], .001)

    def test_runtime_home_already_private_avoids_chmod(self):
        config = self.home / 'source' / 'config.toml'
        config.parent.mkdir()
        config.touch()
        home = self.home / 'server'
        runtime.prepare_home(home, self.home / 'shared', config=config)
        chmod = self.replace(os, 'chmod', wraps=os.chmod)
        runtime.prepare_home(home, self.home / 'shared', config=config)
        self.assertEqual(chmod.call_count, 0)

    def test_exited_server_during_drain_is_already_stopped(self):
        self.replace(runtime.socket, 'socket')
        self.replace(runtime, 'peer_process', return_value=(5678, 'fixture'))
        self.replace(os, 'kill', side_effect=ProcessLookupError)
        self.assertIsNone(runtime.drain_shared_server(self.home / 'auto.sock'))

    def test_unchanged_daily_registration_keeps_running_updater(self):
        self.replace(Path, 'home', return_value=self.home)
        run = self.replace(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', ''))
        daily_update.install_service()
        run.reset_mock()
        daily_update.install_service()
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ['print'])

    def test_fresh_usage_reply_already_saved_skips_folder_wait(self):
        self.replace(account_launch, 'request_usage', return_value=2)
        self.replace(account_launch, 'load', return_value={'usage_request_at': 2})
        self.replace(account_launch, 'file_identity', return_value='new')
        watcher = self.replace(account_launch, 'wait_for_save')
        result, answered = account_launch.wait_for_fresh_usage({'usage_request_at': 1})
        self.assertTrue(answered)
        self.assertEqual(result['usage_request_at'], 2)
        self.assertEqual(watcher.call_count, 0)

    def test_private_config_missing_socket_link_is_displaced_at_start(self):
        self.rt.socket.symlink_to(self.home / 'removed')
        self.replace(runtime, 'prepare_home')
        self.replace(runtime, 'raise_file_limit')
        self.replace(runtime, 'preserve_server_package', side_effect=OSError('fixture stop'))
        with self.assertRaisesRegex(OSError, 'fixture stop'):
            self.rt.start()
        self.assertFalse(self.rt.socket.is_symlink())
        self.assertTrue(Path(self.rt.displaced_socket).is_symlink())

    def test_pid_start_reuses_libc_across_queries(self):
        library = self.replace(ctypes, 'CDLL', wraps=ctypes.CDLL)
        values = [base.process_start(os.getpid()) for _ in range(8)]
        self.assertTrue(values[0])
        self.assertEqual(len(set(values)), 1)
        self.assertLessEqual(library.call_count, 1)

    def test_drain_request_holds_registration_lock_until_signal(self):
        registration = self.home / 'service.plist'
        self.replace(service, 'service_plist', return_value=registration)
        self.replace(service, 'job_status', return_value=Mock(returncode=113))
        def drain():
            with registration.with_suffix('.install-lock').open('a') as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return 1234
        self.replace(service, 'drain_shared_server', drain)
        self.assertEqual(service.stop_service(), 1234)

    def test_failed_spawn_attribute_does_not_launch_unowned_child(self):
        import errno
        import normal_priority
        self.replace(os, 'setpriority')
        self.replace(normal_priority.signal, 'signal')
        libc = Mock()
        libc.posix_spawnattr_init.return_value = 0
        libc.posix_spawnattr_setflags.return_value = errno.ENOMEM
        libc.posix_spawn.return_value = 0
        self.replace(ctypes, 'CDLL', return_value=libc)
        with self.assertRaises(OSError) as failed:
            normal_priority.exec_at_normal_priority(['fixture'])
        self.assertEqual(failed.exception.errno, errno.ENOMEM)
        libc.posix_spawn.assert_not_called()
        libc.posix_spawnattr_destroy.assert_called_once()

    def test_subscription_list_missing_on_server_is_probed_only_once(self):
        self.rt.client = Mock()
        missing = runtime.RpcRejected('method not available')
        missing.method_missing = True
        self.rt.client.request.side_effect = missing
        for thread in ('a', 'b', 'c'):
            checks = self.rt.thread_upgrade_checks(self.rt.client, thread, {'status': {'type': 'idle'}})
            self.assertTrue(next(checks))
            self.assertTrue(next(checks))
        self.assertEqual(self.rt.client.request.call_count, 1)
        replacement = Mock()
        replacement.request.return_value = {'data': ['running-job']}
        checks = self.rt.thread_upgrade_checks(replacement, 'd', {'status': {'type': 'idle'}})
        self.assertTrue(next(checks))
        self.assertFalse(next(checks))

    def test_upgrade_rescan_rechecks_previously_busy_thread(self):
        client = Mock()
        self.rt.upgrade_busy = 'yesterday'
        inspected = []
        def reply(method, params):
            if method == 'thread/loaded/list':
                return {'data': ['other', 'yesterday']}
            if method == 'thread/backgroundTerminals/list':
                inspected.append(params['threadId'])
                if inspected.count('yesterday') > 1:
                    return {'data': [{'id': 'started-during-scan'}]}
            if method == 'thread/read':
                return {'thread': {'status': {'type': 'idle'}}}
            if method == 'thread/goal/get':
                return {'goal': None}
            return {'data': []}
        client.request.side_effect = reply
        self.assertFalse(all(self.rt.upgrade_checks(client)))
        self.assertEqual(inspected, ['yesterday', 'other', 'yesterday'])

    def test_unconfirmed_unloaded_followup_is_retried_on_next_scan(self):
        self.rt.followups['unloaded'] = ['turn', 'account', 1]
        self.rt.client = Mock()
        def reply(method, params, **kwargs):
            if method == 'thread/loaded/list':
                return {'data': []}
            raise runtime.RpcRejected('temporarily busy')
        self.rt.client.request.side_effect = reply
        for _ in range(2):
            self.rt.continue_batch(self.rt.client)
        reads = [c for c in self.rt.client.request.call_args_list if c.args[0] == 'thread/read']
        self.assertEqual(len(reads), 2)

    def test_receipt_cleanup_io_failure_preserves_retry(self):
        self.rt.continuation_path = self.home / 'receipts.json'
        self.rt.followups['deleted'] = ['turn', 'account', 1]
        self.rt.store_followups('deleted')
        self.rt.uncertain_continuations['deleted'] = 'turn'
        self.rt.uncertain_periods['deleted'] = 1
        self.rt.store_continuations()
        missing = runtime.RpcRejected('deleted')
        missing.thread_missing = True
        client = Mock()
        client.request.side_effect = [{'data': []}, missing, {'data': []}, missing]
        with patch.object(runtime, 'save', side_effect=OSError('disk busy')), self.assertRaises(OSError):
            self.rt.continue_batch(client)
        self.assertEqual(self.rt.uncertain_periods.get('deleted'), 1)
        self.rt.continue_batch(client)
        self.rt.continue_batch(client)
        self.assertEqual(json.loads(self.rt.continuation_path.read_text()), {})

    def test_deleted_followup_without_uncertain_send_avoids_empty_receipt_write(self):
        self.rt.continuation_path = self.home / 'continuation-receipts.json'
        self.rt.followups['deleted'] = ['turn', 'account', 1]
        self.rt.store_followups('deleted')
        missing = runtime.RpcRejected('deleted')
        missing.thread_missing = True
        client = Mock()
        client.request.side_effect = [{'data': []}, missing]
        self.assertTrue(self.rt.continue_batch(client))
        self.assertFalse(list((self.home / 'continuation-followups').glob('*.json')))
        self.assertFalse(self.rt.continuation_path.exists())

    def test_failed_thread_io_does_not_starve_later_maintenance(self):
        seen = []
        self.rt.client = Mock()
        self.rt.client.request.return_value = {'data': ['damaged', 'next']}
        def inspect(thread, client):
            if thread == 'damaged':
                raise OSError('fixture checkpoint storage unavailable')
            seen.append(thread)
        self.replace(self.rt, 'continue_thread', inspect)
        with self.assertRaises((base.UsageUnavailable, OSError)):
            self.rt.continue_batch(self.rt.client)
        self.assertEqual(seen, ['next'])

    def test_partial_drain_rechecks_threads_that_failed_before_interrupt(self):
        self.rt.client = Mock()
        self.replace(self.rt, 'verify_own_server')
        self.rt.interrupted_turns['first'] = 'old'
        self.rt.drain_errors['second'] = 'TimeoutError'
        def answer(method, params):
            thread = params['threadId']
            if method == 'thread/read':
                return {'thread': {'status': {'type': 'active'}}}
            if method == 'thread/turns/list':
                return {'data': [{'id': 'old' if thread == 'first' else 'other', 'status': 'inProgress'}]}
            return {}
        self.rt.client.request.side_effect = answer
        interrupted = self.rt.interrupt_running_turns()
        self.assertEqual(interrupted, [['second', 'other']])

    def test_ancestry_checks_do_linear_work_for_a_chain(self):
        class Counted(str):
            lookups = 0
            def __hash__(self):
                type(self).lookups += 1
                return super().__hash__()
        keys = [Counted(str(i)) for i in range(160)]
        threads = [(key, {'status': {'type': 'active'}, 'parentThreadId': keys[i-1] if i else None})
                   for i, key in enumerate(keys)]
        self.replace(runtime, 'loaded_threads', return_value=threads)
        self.replace(runtime, 'read_held_threads', return_value={keys[0]})
        self.replace(self.rt, 'verify_own_server')
        self.assertEqual(self.rt.interrupt_detached_turns(), [])
        self.assertLess(Counted.lookups, 20 * len(keys))

    def test_startup_socket_recovery_wait_does_not_rewrite_each_poll(self):
        old = {'runtime_pid': 123, 'runtime_pid_start': 'start', 'socket_recovery': True}
        self.replace(supervisor, 'observe_plans')
        self.replace(supervisor, 'Runtime', return_value=self.rt)
        self.replace(supervisor, 'subscribed_profiles', return_value=['company'])
        self.replace(supervisor, 'process_start', return_value='start')
        clock = [100.]
        self.replace(time, 'time', side_effect=lambda: clock[0])
        stop = Mock()
        stop.wait.side_effect = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
        stop.is_set.side_effect = lambda: clock[0] >= 120
        save = self.replace(supervisor, 'save')
        supervisor.run_runtimes({}, stop, old, Mock())
        self.assertEqual(save.call_count, 1)

    def test_restart_waits_for_live_server_when_socket_became_a_regular_file(self):
        self.rt.socket.parent.mkdir(parents=True, exist_ok=True)
        self.rt.socket.write_text("not a socket")
        old = {'runtime_pid': 123, 'runtime_pid_start': 'start', 'socket_recovery': True}
        self.replace(supervisor, 'observe_plans')
        self.replace(supervisor, 'Runtime', return_value=self.rt)
        self.replace(supervisor, 'subscribed_profiles', return_value=['company'])
        self.replace(supervisor, 'process_start', return_value='start')
        self.replace(supervisor, 'system_awake', return_value=False)
        self.replace(supervisor, 'save')
        self.replace(supervisor, 'drain_lost_runtime')
        start = self.replace(self.rt, 'start', side_effect=AssertionError('duplicate server'))
        stop = threading.Event()
        self.replace(stop, 'wait', side_effect=lambda seconds: stop.set())
        supervisor.run_runtimes({}, stop, old, Mock())
        start.assert_not_called()
        self.assertEqual(old['status'], 'waiting_for_socket')

    def test_missing_window_does_not_replace_newer_direct_observation(self):
        def reading(at, percent):
            window = {'used_percent': percent, 'resets_at': 1000}
            return {'observed_at': at, 'used_percent': percent, 'account_id': 'user',
                    'windows': {'secondary': window} if percent else {}}
        direct = state.record(reading(10, 3), reading(30, 0))
        merged = state.usage_history('user', reading(20, 100), direct)
        self.assertEqual(merged['window_history']['secondary']['used_percent'], 100)
        self.assertEqual(merged['used_percent'], 100)
        reverse = state.usage_history('user', reading(5, 100), direct)
        self.assertEqual(reverse['window_history']['secondary']['used_percent'], 3)

    def test_initial_settings_error_for_huge_threshold_is_actionable(self):
        import profiles
        path = self.home / 'settings.json'
        path.write_text(json.dumps({'threshold': 10 ** 400}))
        with self.assertRaisesRegex(base.UsageUnavailable, 'threshold'):
            profiles.load_settings(path)

    def test_process_dump_decodes_filename_bytes_without_losing_other_rows(self):
        run = subprocess.run
        def ps(command, **kwargs):
            if command[0] == '/usr/bin/pgrep':
                return subprocess.CompletedProcess(command, 0, '12', '')
            return run([sys.executable, '-c', "import os; os.write(1,b'12 tty S codex --remote unix:///tmp/s \\xff')"], **kwargs)
        self.replace(subprocess, 'run', ps)
        self.assertEqual([row[0] for row in base.remote_terminals()], [12])

    def test_quiet_supervisor_folder_watcher_sleeps_until_an_event(self):
        stop = supervisor.Wakeup()
        waits = []
        def control(events, maximum, timeout):
            if maximum:
                waits.append(timeout)
                stop.set()
            return []
        queue = Mock()
        queue.control.side_effect = control
        self.replace(supervisor.select, 'kqueue', return_value=queue)
        supervisor.watch_folder(self.home, stop)
        self.assertEqual(waits, [None])

    def test_checkpoint_scan_does_not_retain_unrelated_directory_entries(self):
        import tracemalloc
        self.rt.continuation_path = self.home / 'continuation-receipts.json'
        folder = self.home / 'continuation-followups'
        folder.mkdir()
        for i in range(1600):
            (folder / ('abandoned-temporary-' + str(i))).touch()
        tracemalloc.start()
        try:
            self.rt.load_continuations()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

        self.assertLess(peak, 180000)

    def test_optional_disabled_job_check_preserves_bootstrap_refusal(self):
        self.replace(service, 'launchctl', side_effect=base.UsageUnavailable('diagnostic timeout'))
        reason = service.refusal(subprocess.CompletedProcess([], 5, '', 'service registration denied'))
        self.assertIn('service registration denied', reason)
        self.assertIn('5', reason)

    def test_bootstrap_existing_valid_plist_keeps_the_file(self):
        registration = self.home / 'service.plist'
        def ctl(command, *args):
            return subprocess.CompletedProcess([], 113 if command == 'print' else 0, '', '')
        self.replace(service, 'launchctl', ctl)
        service.install_registration(registration, False)
        with registration.open('rb') as original:
            service.install_registration(registration, False)
            self.assertEqual(os.fstat(original.fileno()).st_ino, registration.stat().st_ino)

    def test_plain_version_command_does_not_resolve_cmux_filter_path(self):
        import launcher
        self.replace(launcher, 'raise_file_limit')
        self.stack.enter_context(patch.dict(os.environ, {}, clear=True))
        resolve = self.replace(Path, 'resolve', autospec=True, side_effect=Path.resolve)
        execve = self.replace(os, 'execve', side_effect=SystemExit)
        with self.assertRaises(SystemExit):
            launcher.main(['--version'])
        self.assertEqual(execve.call_args.args[1][-1], '--version')
        self.assertEqual(resolve.call_count, 0)

    def test_verifying_drain_does_not_wait_for_unavailable_usage_ack(self):
        self.replace(account_launch, 'request_usage', return_value=2)
        draining = {'usage_request_at': 1, 'upgrade_status': 'verifying_drain'}
        self.replace(account_launch, 'load', return_value=draining)
        self.replace(account_launch, 'file_identity', return_value='id')
        self.replace(account_launch, 'wait_for_save', side_effect=AssertionError('would wait'))
        result, answered = account_launch.wait_for_fresh_usage(draining)
        self.assertFalse(answered)
        self.assertEqual(result, draining)

    def test_failure_summary_reads_only_the_three_diagnostics_it_prints(self):
        class FailureLog(dict):
            reads = 0
            def items(self):
                for item in super().items():
                    self.reads += 1
                    yield item
        failures = FailureLog((str(i), 'sample failure') for i in range(300))
        self.rt.continuation_failures = failures
        self.rt.continuation_started = True
        with self.assertRaisesRegex(base.UsageUnavailable, '300'):
            self.rt.continue_batch(Mock())
        self.assertEqual(failures.reads, 3)

    def test_resource_sample_uses_one_lsof_snapshot_for_the_process_family(self):
        import probe_lifecycle
        self.replace(subprocess, 'check_output', return_value='10 1 parent\n20 10 child\n21 10 helper')
        def listings(command, **kwargs):
            pids = command[command.index('-p') + 1].split(',')
            out = ''.join('p' + pid + '\nf3\ntPIPE\n' for pid in pids)
            return subprocess.CompletedProcess(command, 0, out, '')
        launches = self.replace(subprocess, 'run', side_effect=listings)
        result = probe_lifecycle.sample(10)
        self.assertEqual([result['fds'], *(c['fds'] for c in result['children'])], [1, 1, 1])
        self.assertEqual(launches.call_count, 1)

    def test_os_probe_failure_is_not_reported_as_zero_open_descriptors(self):
        import probe_lifecycle
        self.replace(subprocess, 'check_output', return_value='10 1 parent')
        self.replace(subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '', 'cannot inspect process'))
        with self.assertRaises(subprocess.CalledProcessError):
            probe_lifecycle.sample(10)

    def test_subscription_fixture_spawn_failure_releases_local_model(self):
        import probe_subscriptions as probe
        server = Mock(server_port=1234)
        self.replace(probe.http.server, 'ThreadingHTTPServer', return_value=server)
        self.replace(probe.subprocess, 'Popen', side_effect=OSError('cannot spawn'))
        with self.assertRaisesRegex(OSError, 'cannot spawn'):
            probe.main()
        server.shutdown.assert_called_once()
        server.server_close.assert_called_once()

    def test_subscription_fixture_notices_server_exit_before_socket_exists(self):
        import probe_subscriptions as probe
        self.replace(probe.http.server, 'ThreadingHTTPServer', return_value=Mock(server_port=1234))
        process = Mock()
        process.poll.return_value = 7
        self.replace(subprocess, 'Popen', return_value=process)
        self.replace(time, 'sleep', side_effect=AssertionError('waited after exit'))
        self.stack.enter_context(patch.object(sys, 'argv', ['probe', '--proxy']))
        with self.assertRaisesRegex(RuntimeError, '7'):
            probe.main()

    def test_non_socket_replacement_triggers_existing_recovery(self):
        self.rt.socket_connected = True
        self.rt.socket.write_text('restored plain file')
        self.assertTrue(self.rt.has_lost_socket())

    def test_unpublished_followup_removal_is_retried_after_storage_recovers(self):
        self.rt.continuation_path = self.home / 'receipts.json'
        self.rt.followups['gone'] = ['old', 'user', 1]
        self.rt.store_followups('gone')
        path = self.home / 'continuation-followups' / (self.rt.followup_key('gone') + '.json')
        client = Mock()
        def reply(method, params, **kwargs):
            if method == 'thread/loaded/list':
                return {'data': []}
            missing = runtime.RpcRejected('gone')
            missing.thread_missing = True
            raise missing
        client.request.side_effect = reply
        with patch.object(Path, 'unlink', side_effect=OSError('read-only volume')):
            with self.assertRaises(OSError):
                self.rt.continue_batch(client)
        self.assertTrue(path.exists())
        self.rt.continue_batch(client)
        self.rt.continue_batch(client)
        self.assertFalse(path.exists())

    def test_config_key_in_prompt_stays_with_automatic_sessions(self):
        import profiles
        settings = profiles.Settings({name: self.home / name for name in ('company', 'personal')}, 90, runtime.DEFAULT_POLICY)
        self.replace(account_launch, 'load_settings', return_value=settings)
        self.replace(account_launch, 'launch_automatic', return_value='automatic')
        self.replace(account_launch, 'load', side_effect=AssertionError('looked up a local account'))
        self.stack.enter_context(patch.dict(os.environ, {'CODEX_ACCOUNT': 'auto'}))
        prompt = 'sandbox_workspace_write.writable_roots 에 대해 설명해줘'
        result = account_launch.launch([prompt], [prompt], False)
        self.assertEqual(result, 'automatic')

    def test_previous_quota_sample_does_not_erase_newer_window_history(self):
        def sample(observed, active, historical):
            window = {'used_percent': 5, 'resets_at': 200}
            return {'observed_at': observed, 'used_percent': 5, 'account_id': 'user',
                    'windows': {key: window.copy() for key in active},
                    'window_history': {key: window.copy() for key in historical}}
        supervisor_sample = sample(10, ['primary', 'older'], [])
        direct = sample(20, ['primary'], ['newer'])
        merged = state.usage_history('user', supervisor_sample, direct)
        self.assertEqual(set(merged['window_history']), {'newer', 'older'})

    def test_clock_rollback_does_not_keep_future_inactive_sample(self):
        windows = {'primary': {'used_percent': 100, 'resets_at': 9000}}
        accounts = {'company': {'observed_at': 1001, 'used_percent': 1, 'windows': {}},
                    'personal': {'observed_at': 5000, 'used_percent': 100, 'windows': windows}}
        names = state.accounts_to_read(list(accounts), accounts, {}, 'company', 'company', runtime.DEFAULT_POLICY, 1001)
        self.assertEqual(names, {'company', 'personal'})

    def test_adopted_process_uses_pid_check_when_exit_watcher_cannot_open(self):
        import errno
        self.rt.pid, self.rt.pid_start = 42, 'started'
        self.replace(runtime.select, 'kqueue', side_effect=OSError(errno.EMFILE, 'too many open files'))
        self.replace(runtime, 'process_start', return_value='started')
        self.assertTrue(self.rt.running())

    def test_package_pruning_does_not_remove_another_active_copy(self):
        import shutil
        from concurrent.futures import ThreadPoolExecutor
        root = self.home / 'Caskroom' / 'codex'
        installed = root / 'next/bin/codex'
        installed.parent.mkdir(parents=True)
        installed.write_text('fixture')
        installed.chmod(0o700)
        cached = self.home / 'app-server-packages/old/bin/codex'
        cached.parent.mkdir(parents=True)
        cached.write_text('running')
        copying, resume = threading.Event(), threading.Event()
        def slow_copy(command, **kwargs):
            shutil.copytree(command[-2], command[-1])
            copying.set()
            if not resume.wait(3):
                raise AssertionError('copy was stranded')
        self.replace(subprocess, 'run', slow_copy)
        with ThreadPoolExecutor(max_workers=1) as pool:
            build = pool.submit(runtime.preserve_server_package, installed, self.home)
            try:
                self.assertTrue(copying.wait(2))
                try:
                    runtime.prune_server_packages(cached, self.home)
                except BlockingIOError:
                    pass
            finally:
                resume.set()
            binary = build.result(timeout=3)
        self.assertTrue(binary.is_file())
        self.assertEqual(cached.read_text(), 'running')

    def test_valid_cached_package_survives_source_disappearing_during_stat(self):
        root = self.home / 'Caskroom/codex/1'
        installed = root / 'bin/codex'
        installed.parent.mkdir(parents=True)
        installed.write_text('fixture')
        installed.chmod(0o700)
        asset = root.resolve() / 'optional'
        asset.write_text('already preserved')
        cached = runtime.preserve_server_package(installed, self.home)
        self.assertTrue(cached.is_file())
        is_file = Path.is_file
        def vanishing(path):
            result = is_file(path)
            if path == asset and result:
                asset.unlink()
            return result
        self.replace(Path, 'is_file', vanishing)
        preserved = runtime.preserve_server_package(installed, self.home)
        self.assertEqual(preserved, cached)
        self.assertTrue((cached.parents[1] / 'optional').is_file())

    def test_failed_transport_probe_stops_heap_tracing(self):
        import probe_transport
        import tracemalloc
        class Broken:
            def _read(self, count):
                raise EOFError()
        try:
            with self.assertRaises(EOFError):
                probe_transport.receive(Broken, 10)
            self.assertFalse(tracemalloc.is_tracing())
        finally:
            tracemalloc.stop()
