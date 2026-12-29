import os
import queue
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import idle
import rpc
import unix_ws
from policy import UsageUnavailable
from test_unix_ws import connection
from test_rpc import connect


class FrameResources(unittest.TestCase):
    def test_invalid_sequence_never_waits_for_body(self):
        for header in (b'\x80\x7d', b'\x82\x7d', b'\x09\x7d', b'\x89\x7e\x00\x7e'):
            with self.subTest(header=header), self.assertRaises(OSError):
                next(connection(header).messages())

    def test_deadline_also_covers_buffered_frames(self):
        client = connection()
        client.buffer, client.deadline = b'\x81\x01a', 1
        with self.assertRaises(TimeoutError):
            next(client.messages())

    def test_cancel_before_masking_large_frame(self):
        stop = threading.Event()
        stop.set()
        with patch.object(unix_ws, 'mask_payload', wraps=unix_ws.mask_payload) as mask:
            with self.assertRaises(TimeoutError):
                connection().send(b'x' * 50000, cancel=stop)
            mask.assert_not_called()

    def test_interrupted_upgrade_closes_endpoint(self):
        with patch('unix_ws.socket.socket') as create:
            create.return_value.connect.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                unix_ws.UnixWebSocket('/fixture')
            create.return_value.close.assert_called_once()

    def test_late_owner_check_does_not_extend_upgrade(self):
        stream = Mock()
        stream.recv.return_value = b'upgrade\r\n\r\n'
        with patch('unix_ws.wait_ready', return_value=[stream]), patch(
                'unix_ws.time.monotonic', side_effect=[1, 1, 12]):
            with self.assertRaises(TimeoutError):
                unix_ws.read_handshake(stream, owner_watch=object())


class RpcResources(unittest.TestCase):
    def test_reader_constructor_failure_leaves_no_child(self):
        with patch('rpc.subprocess.Popen') as spawn, patch('rpc.threading.Thread', side_effect=RuntimeError):
            spawn.return_value.poll.return_value = None
            with self.assertRaises(RuntimeError):
                rpc.Rpc('/fixture', '/fixture')
            spawn.assert_not_called()

    def test_interrupted_initialization_closes_socket(self):
        with patch('rpc.UnixWebSocket') as create, patch('rpc.threading.Thread.start', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                rpc.Rpc(None, None, '/fixture')
            create.return_value.close.assert_called_once()

    def test_stdio_line_without_newline_has_limit(self):
        client = rpc.Rpc.__new__(rpc.Rpc)
        client.process, client.reader_wakeup, client.closing = Mock(), socket.socketpair(), threading.Event()
        self.addCleanup(client.close_wakeup)
        client.process.stdout.fileno.return_value = 123
        with patch('rpc.selectors.DefaultSelector'), patch('rpc.os.read', side_effect=[b'1234', b'5678', b'']):
            with patch.object(rpc, 'STDIO_LINE_LIMIT', 7, create=True), self.assertRaises(OSError):
                list(client.stdio_lines())

    def test_broken_message_does_not_kill_reader(self):
        client, stream = connect()
        self.addCleanup(client.close)
        seen = threading.Event()
        client.notification = lambda *args: seen.set()
        for value in (b'null', b'[]', b'{"id":[]}', b'{"method":[],"id":1}', b'[' * 1500 + b']' * 1500):
            stream.incoming.put(value)
        stream.incoming.put(b'{"method":"ready"}')
        self.assertTrue(seen.wait(.4))

    def test_bad_error_becomes_transport_error(self):
        client, _ = connect()
        self.addCleanup(client.close)
        client.send = lambda msg, deadline: client.pending[msg['id']].put({'error': 'failed'})
        with self.assertRaises(UsageUnavailable):
            client.request('read')

    def test_one_delivery_per_request(self):
        client, stream = connect()
        self.addCleanup(client.close)
        seen = threading.Event()
        client.notification = lambda *args: seen.set()
        answer = client.pending[20] = queue.SimpleQueue()
        for _ in range(100):
            stream.incoming.put(b'{"id":20,"result":true}')
        stream.incoming.put(b'{"method":"done"}')
        self.assertTrue(seen.wait(.5))
        self.assertEqual(answer.qsize(), 1)

    def test_worker_creation_failure_returns_global_slot(self):
        client, stream = connect()
        self.addCleanup(client.close)
        client.handlers['work'] = Mock()
        with patch.object(rpc, 'HANDLER_CAPACITY', threading.BoundedSemaphore(1)) as slots:
            with patch('rpc.threading.Thread', side_effect=RuntimeError), patch('threading.excepthook'):
                stream.incoming.put(b'{"method":"work","id":3}')
                client.reader.join(.5)
                self.assertTrue(slots.acquire(blocking=False))

    def test_serialization_error_keeps_stream(self):
        client, _ = connect()
        self.addCleanup(client.close)
        params = {}
        params['loop'] = params
        with self.assertRaises(rpc.RpcNotSent):
            client.request('read', params)
        self.assertFalse(client.closed)

    def test_failure_of_stdin_close_does_not_leak_stdout(self):
        client = rpc.Rpc.__new__(rpc.Rpc)
        client.process, client.cleanup_lock = Mock(), threading.Lock()
        client.process.stdin.closed = client.process.stdout.closed = False
        client.process.stdin.close.side_effect = OSError()
        try:
            client.close_process()
        except OSError:
            pass
        client.process.stdout.close.assert_called_once()

    def test_broken_endpoint_does_not_prevent_closing_the_other(self):
        client = rpc.Rpc.__new__(rpc.Rpc)
        client.reader_wakeup = (Mock(), Mock())
        client.reader_wakeup[0].close.side_effect = OSError()
        second = client.reader_wakeup[1]
        try:
            client.close_wakeup()
        except OSError:
            pass
        second.close.assert_called_once()


class ProxyResources(unittest.TestCase):
    def proxy(self):
        return idle.Proxy(Mock(), Mock(), 10, Path('gate'), plugin_hooks=Mock())

    def test_empty_frames_take_queue_slots_but_shutdown_is_always_allowed(self):
        outgoing = idle.ForwardQueue(1)
        outgoing.max_items = 1
        outgoing.put(('client', b''))
        with self.assertRaises(queue.Full):
            outgoing.put(('client', b''))
        outgoing.put((None, None))

    def test_setup_failure_closes_both_bells_and_selector(self):
        proxy = self.proxy()
        endpoints = (Mock(), Mock())
        with patch('idle.socket.socketpair', return_value=endpoints), patch('idle.selectors.DefaultSelector') as create:
            create.return_value.register.side_effect = OSError()
            with self.assertRaises(OSError):
                proxy.run()
            for endpoint in endpoints:
                endpoint.close.assert_called_once()
            create.return_value.close.assert_called_once()

    def test_close_notifies_only_once(self):
        proxy = self.proxy()
        reply = proxy.pending[1] = queue.SimpleQueue()
        proxy.close()
        proxy.close()
        self.assertEqual(reply.qsize(), 1)

    def test_writer_failure_wakes_main_loop(self):
        proxy = self.proxy()
        proxy.request_maintenance = Mock()
        proxy.client.send.side_effect = OSError()
        outgoing = idle.ForwardQueue(100)
        outgoing.put(('client', b'data'))
        proxy.write_messages(outgoing, proxy.client)
        proxy.request_maintenance.assert_called()

    def test_unusable_status_does_not_abort_startup(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name) / 'codex-idle-old'
            directory.mkdir()
            (directory / 'tui.json').write_text('{"pid":98765432198765432199999}')
            idle.remove_stale_proxies(Path(name))
            self.assertTrue(directory.exists())

    def test_pipe_exhaustion_removes_scratch_directory(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name) / 'p'
            directory.mkdir()
            with patch('tempfile.mkdtemp', return_value=str(directory)), patch('idle.os.pipe', side_effect=OSError):
                with self.assertRaises(OSError):
                    idle.start_proxy('fixture', 10)
            self.assertFalse(directory.exists())

    def test_status_heartbeat_recovers_from_transient_error(self):
        stop = Mock()
        stop.wait.side_effect = [False, False, True]
        with patch('idle.os.utime', side_effect=[OSError(), None]) as touch:
            idle.keep_status_file('fixture', stop)
            self.assertEqual(touch.call_count, 2)

    def test_kqueue_exhaustion_closes_listener_and_ready_fd(self):
        with patch('idle.socket.socket') as create, patch('idle.select.kqueue', side_effect=OSError), patch(
                'idle.os.close') as close:
            with self.assertRaises(OSError):
                idle.serve('fixture', Path('fixture.sock'), 10, 20, 21)
            create.return_value.close.assert_called_once()
            close.assert_called_once_with(21)

    def test_deleted_socket_does_not_leave_its_status(self):
        self.check_endpoint_cleanup('tui.sock')
        self.check_endpoint_cleanup('tui.json')

    def check_endpoint_cleanup(self, removed):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name) / 'p'
            directory.mkdir()
            endpoint = directory / 'tui.sock'
            endpoint.touch()
            with patch('idle.socket.socket'), patch('idle.select.kqueue') as stop, patch(
                    'idle.selectors.DefaultSelector'), patch('idle.PluginHooks'):
                def stopped(*args):
                    (directory / removed).unlink(missing_ok=True)
                    return [1]
                stop.return_value.control.side_effect = [None, [1]]
                with patch('idle.threading.Thread.start', side_effect=lambda: stopped()):
                    idle.serve('fixture', endpoint, 10, 20)
            self.assertFalse(directory.exists())

    def test_bounded_account_switch_hold(self):
        proxy = self.proxy()
        proxy.request_byte_limit = 4
        with patch.object(idle, 'is_switching_accounts', return_value=True):
            proxy.admit_client({'method': 'turn/start'}, b'aaa')
            with self.assertRaises(OSError):
                proxy.admit_client({}, b'bb')
        self.assertEqual(len(proxy.held), 1)

    def test_repeated_loaded_page_skips_parking_incomplete_graph(self):
        from test_idle import Server
        server, pages = Server(), []
        def request(method, params):
            if method == 'thread/loaded/list':
                pages.append(params['cursor'])
                if len(pages) > 2:
                    raise AssertionError('endless page')
                return {'data': ['t'], 'nextCursor': 'same'}
            return server.request(method, params)
        threads = idle.IdleThreads(request, 1)
        threads.track({'thread': {'id': 't', 'ephemeral': False}}, {}, 0)
        threads.park(5)
        self.assertFalse(threads.sleeping)

    def test_cycle_in_wake_ancestry_stops_without_spinning(self):
        proxy = self.proxy()
        class Budget(dict):
            reads = 0
            def __getitem__(self, key):
                self.reads += 1
                if self.reads > 5:
                    raise AssertionError('wake loop')
                return super().__getitem__(key)
        proxy.idle.threads = Budget({'a': {'parent': 'b'}, 'b': {'parent': 'a'}})
        with self.assertRaises(OSError):
            proxy.wake_target('a')

    def test_failed_maintenance_send_releases_the_pending_response(self):
        proxy = self.proxy()
        proxy.upstream.send.side_effect = OSError()
        with self.assertRaises(OSError):
            proxy.begin_request('thread/read', {})
        self.assertFalse(proxy.pending)

    def test_same_discovery_at_capacity_is_not_a_new_thread(self):
        proxy = self.proxy()
        proxy.request_limit = 1
        proxy.discoveries['t'] = None
        proxy.forward_server({'method': 'thread/status/changed', 'params': {'threadId': 't'}}, b'{}')
        self.assertEqual(len(proxy.discoveries), 1)

    def test_unrelated_disconnect_at_capacity_does_not_lose_the_connection(self):
        proxy = self.proxy()
        proxy.request_limit = 1
        proxy.idle.environments['first'].add('active')
        proxy.forward_server({'method': 'thread/environment/disconnected',
                              'params': {'threadId': 'other', 'environmentId': 'x'}}, b'{}')
        self.assertEqual(set(proxy.idle.environments), {'first'})

    def test_archive_drops_unsubscribe_timer_before_next_tick(self):
        proxy = self.proxy()
        proxy.unsubscribe_waiters['old'] = 999999
        proxy.forward_server({'method': 'thread/archived', 'params': {'threadId': 'old'}}, b'{}')
        self.assertFalse(proxy.unsubscribe_waiters)

    def test_dead_candidate_never_enters_read_after_waiting_behind_another(self):
        from test_idle import Server
        server = Server()
        threads = idle.IdleThreads(server.request, 1)
        for key in ('a', 'b'):
            threads.track({'thread': {'id': key, 'ephemeral': False}}, {}, 0)
        steps = threads.inspect(5)
        first, params = next(steps)
        threads.forget('b')
        try:
            while True:
                self.assertNotEqual(params.get('threadId'), 'b')
                first, params = steps.send(server.request(first, params))
        except StopIteration:
            pass
        finally:
            steps.close()

    def test_cancelled_inspection_does_not_reschedule_an_already_forgotten_thread(self):
        threads = self.proxy().idle
        for key in ('a', 'b'):
            threads.track({'thread': {'id': key, 'ephemeral': False}}, {}, 0)
        steps = threads.inspect(15)
        next(steps)
        threads.forget('b')
        steps.close()
        self.assertNotIn('b', threads.scheduled)

    def test_failed_close_still_notifies_waiters_and_closes_upstream(self):
        proxy = self.proxy()
        proxy.client.close.side_effect = OSError()
        reply = proxy.pending[1] = queue.SimpleQueue()
        try:
            proxy.close()
        except OSError:
            pass
        proxy.upstream.close.assert_called_once()
        self.assertFalse(reply.empty())

    def test_only_one_copy_of_an_early_maintenance_reply_is_retained(self):
        proxy = self.proxy()
        request_id = proxy.begin_request('thread/read', {})
        payload = idle.json.dumps({'id': request_id, 'result': {}}).encode()
        for _ in range(100):
            proxy.receive('server', payload)
        self.assertEqual(proxy.pending[request_id].qsize(), 1)

    def test_timed_out_local_request_aborts_when_owner_already_exited(self):
        proxy = self.proxy()
        proxy.close()
        proxy.upstream.send.side_effect = AssertionError('unexpected send')
        with self.assertRaises(UsageUnavailable):
            proxy.request('thread/read', {})
