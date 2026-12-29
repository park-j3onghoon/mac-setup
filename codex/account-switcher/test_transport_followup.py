import json
import math
import socket
import tempfile
import threading
import time
import tracemalloc
import unittest
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import idle
import plugin_hooks
import quota_dialogs
import rpc
import unix_ws
from policy import UsageUnavailable
from test_rpc import connect
from test_unix_ws import connection


class TransportFollowup(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.proxy = idle.Proxy(Mock(), Mock(), 5, self.root / "gate")

    def track(self, name="a", parent=None, ephemeral=False):
        self.proxy.idle.track({"thread": {"id": name, "parentThreadId": parent, "ephemeral": ephemeral}}, {}, 0)

    def with_rpc(self):
        client, stream = connect()
        self.addCleanup(client.close)
        return client, stream

    def test_small_reads_do_not_multiply_payload_memory(self):
        channel = connection()
        channel.socket.recv = lambda count: b"x"
        tracemalloc.start()
        try:
            result = channel._read(65536)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(len(result), 65536)
        self.assertLess(peak, 512 * 1024)

    def test_oversized_upgrade_does_not_wait_again(self):
        stream = Mock()
        stream.recv.side_effect = [b"x" * 4096] * 5 + [AssertionError("extra read")]
        with self.assertRaises(OSError):
            unix_ws.read_handshake(stream)

    def test_send_now_respects_expired_budget(self):
        client = connection()
        client.deadline = time.monotonic() - 1
        with patch.object(unix_ws.select, "poll"):
            with self.assertRaises(TimeoutError):
                client.send_now(b"hello")
        self.assertEqual(client.socket.sends, 0)

    def test_congested_write_uses_remaining_budget(self):
        stream = Mock()
        stream.send.side_effect = BlockingIOError()
        with patch.object(unix_ws.time, "monotonic", side_effect=[0, 3, 4]), patch.object(unix_ws, "wait_ready") as wait:
            with self.assertRaises(TimeoutError):
                unix_ws.write_all(stream, (b"some",), 2)
            wait.assert_not_called()

    def test_missing_reply_body_keeps_waiter(self):
        client, stream = self.with_rpc()
        def send(msg, deadline):
            stream.incoming.put(json.dumps({"id": msg["id"]}))
            stream.incoming.put(json.dumps({"id": msg["id"], "result": {"ok": 1}}))
        client.send = send
        self.assertEqual(client.request("test/read", timeout=1), {"ok": 1})

    def test_unsent_deadline_does_not_break_other_calls(self):
        client, stream = self.with_rpc()
        error = TimeoutError()
        error.bytes_written = 0
        with patch.object(stream, "send", side_effect=error):
            with self.assertRaises(rpc.RpcNotSent):
                client.send({"id": 8})
        self.assertFalse(client.closed)
        client.send({"method":"ready"})

    def test_cancelled_setup_does_not_launch_server(self):
        stop = threading.Event()
        stop.set()
        with patch.object(rpc, "UnixWebSocket", side_effect=AssertionError("opened")) as create:
            with self.assertRaises(UsageUnavailable):
                rpc.Rpc(None, None, "test.sock", cancel=stop)
            create.assert_not_called()

    def test_abnormal_worker_exit_returns_permits(self):
        owner = Mock()
        owner.workers = {threading.current_thread()}
        owner.lock = threading.Lock()
        slots, pool = threading.BoundedSemaphore(1), threading.BoundedSemaphore(1)
        slots.acquire()
        pool.acquire()
        with patch.object(rpc, "HANDLER_CAPACITY", pool), self.assertRaises(SystemExit):
            rpc.Rpc.respond(weakref.ref(owner), Mock(side_effect=SystemExit()), threading.Event(), slots, {"id": 1})
        self.assertFalse(owner.workers)
        self.assertTrue(slots.acquire(False) and pool.acquire(False))

    def test_reader_lingers_after_batch_cancel(self):
        client = rpc.Rpc.__new__(rpc.Rpc)
        client.process, client.reader_wakeup, client.closing = Mock(), socket.socketpair(), threading.Event()
        self.addCleanup(client.close_wakeup)
        client.process.stdout.fileno.return_value = 123
        with patch("rpc.selectors.DefaultSelector"), patch("rpc.os.read", side_effect=[b"a\nb\n", b""]):
            rows = client.stdio_lines()
            self.assertEqual(next(rows), b"a")
            client.closing.set()
            self.assertEqual(list(rows), [])

    def test_forget_wakes_no_timer(self):
        self.track()
        self.proxy.idle.forget("a")
        self.assertEqual(self.proxy.idle.next_due(), math.inf)

    def test_preserved_threads_do_not_schedule(self):
        self.track(ephemeral=True)
        self.proxy.idle.touch("a", 1)
        self.assertNotIn("a", self.proxy.idle.scheduled)

    def test_stale_discovery_after_tracking(self):
        self.proxy.discoveries["a"] = None
        self.track()
        self.assertIsNone(next(self.proxy.inspect_threads(0), None))
        self.assertFalse(self.proxy.discoveries)

    def test_cancel_after_foreign_release_does_not_revive_discovery(self):
        p = self.proxy
        p.discoveries["foreign"] = None
        p.checks = p.inspect_threads(0)
        self.assertEqual(next(p.checks)[0], "thread/read")
        p.release_foreign("foreign")
        p.cancel_inspection()
        self.assertNotIn("foreign", p.discoveries)

    def test_failed_deferred_notification(self):
        p = self.proxy
        p.deferred["a"].extend([(b"x", {"method":"note"}), (b"y", {"id":5})])
        p.deferred_count = p.deferred_bytes = 2
        p.flush_deferred("a", failed=True)
        self.assertEqual((p.deferred_bytes, p.deferred_count), (0, 0))
        self.assertEqual(json.loads(p.client.send.call_args.args[0])["id"], 5)

    def test_release_unsubscribed_environment(self):
        p = self.proxy
        p.idle.environments["foreign"].add("env")
        p.forward_server({"method":"thread/started", "params":{"thread":{"id":"foreign","parentThreadId":"elsewhere"}}}, b"{}")
        self.assertFalse(p.idle.environments)

    def test_environment_limit_per_owner(self):
        p = self.proxy
        p.request_limit = 2
        def notify(key):
            p.forward_server({"method":"thread/environment/connected","params":{"threadId":"a","environmentId":key}},b"{}")
        for key in ["x","y","x"]:
            notify(key)
        with self.assertRaises(OSError):
            notify("z")
        self.assertEqual(p.idle.environments["a"], {"x","y"})

    def test_relay_stop_ends_output_workers_even_on_cleanup_error(self):
        p = self.proxy
        stop, wait = object(), Mock()
        wait.select.return_value = [(SimpleNamespace(fileobj=stop), None)]
        threads = [Mock() for i in range(4)]
        with patch.object(idle.threading, "Thread", side_effect=threads), patch.object(p,"cancel_inspection",side_effect=OSError()):
            with self.assertRaises(OSError):
                p.relay(stop, wait, Mock(), [], [])
        for worker in threads:
            worker.join.assert_called_once()

    def test_closed_relay_releases_queue(self):
        p = self.proxy
        stop, wait = object(), Mock()
        def finish(timeout):
            p.writers["server"].put(("server", b"x" * 65536))
            return [(SimpleNamespace(fileobj=stop), None)]
        wait.select.side_effect = finish
        with patch.object(idle.threading, "Thread"):
            p.relay(stop, wait, Mock(), [], [])
        self.assertFalse(p.writers)

    def test_selector_shutdown_keeps_bell_cleanup(self):
        ringing, bell = Mock(), Mock()
        with patch.object(idle.socket, "socketpair", return_value=(ringing,bell)), patch.object(self.proxy,"relay"), \
                patch.object(idle.selectors, "DefaultSelector") as select:
            select.return_value.close.side_effect = OSError()
            with self.assertRaises(OSError):
                self.proxy.run()
        ringing.close.assert_called_once()
        bell.close.assert_called_once()

    def test_repeated_hook_observations_skip_manifest_io(self):
        hooks = plugin_hooks.PluginHooks(self.root)
        declaration = self.root / "hooks" / "hooks.json"
        declaration.parent.mkdir()
        declaration.write_text('{"hooks":{"PreToolUse":[{"hooks":[{"type":"command","command":"ok"},{"type":"command","command":"later"}]}]}}')
        hook = plugin_hooks.HookCompletion("tool","new",declaration,("hooks","hooks.json"),1,None)
        hooks.pending[("thread", "tool", hook.relative_declaration)] = plugin_hooks.HookIssue("old","old",{Path("ok")})
        with patch.object(Path, "read_bytes", wraps=declaration.read_bytes) as read:
            for _ in range(32):
                hooks.notice("thread","next",hook)
            self.assertLessEqual(read.call_count, 1)

    def test_quota_watcher_socket_io(self):
        path = Mock()
        path.stat.side_effect = [OSError("busy"), FileNotFoundError()]
        with patch.object(quota_dialogs, "RUNTIME", self.root), patch.object(quota_dialogs.time, "sleep") as sleep:
            quota_dialogs.watch(path,"4-9")
        sleep.assert_called_once()
        self.assertEqual(path.stat.call_count, 2)

    def test_quota_partial_terminal_tree(self):
        terminal = quota_dialogs.Terminal()
        tree = {"windows":[{},{"workspaces":[{"panes":[{"surfaces":[{"type":"terminal","tty":"x","id":"y"}]}]}]}]}
        with patch.object(terminal,"_run",return_value=Mock(stdout=json.dumps(tree))):
            self.assertEqual(terminal.surfaces(), {"x":"y"})

    def test_no_quota_sweep_after_partial_accounts(self):
        with patch.object(quota_dialogs, "load", return_value={"accounts":{"a":None},"active":"a","status":"ready"}):
            self.assertEqual(quota_dialogs.recover(Mock()), 0)

    def test_pending_request_checks_stopped_proxy(self):
        p = self.proxy
        p.close()
        with self.assertRaises(UsageUnavailable):
            p.begin_request("thread/read", {})
        self.assertEqual(p.pending, {})
