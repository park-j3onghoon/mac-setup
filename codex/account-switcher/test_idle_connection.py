"""실제 Unix WebSocket으로 중계기 단절·재접속·종료를 검증한다."""

import json
import errno
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

from idle import ClientSocket, serve, start_proxy
from runtime import Runtime
from unix_ws import SEND_BUFFER_BYTES, UnixWebSocket, wait_ready


class RelaySocketTest(unittest.TestCase):
    def test_relay_connections_use_the_large_send_buffer(self):
        """중계기가 받은 TUI 연결과 공유 서버 쪽 연결 모두 큰 송신 버퍼로 보낸다."""
        with tempfile.TemporaryDirectory(dir='/tmp') as directory, socket.socket(socket.AF_UNIX) as listener:
            path = Path(directory) / 'server.sock'
            listener.bind(str(path))
            listener.listen(1)
            accepted = []
            acceptor = threading.Thread(target=lambda: accepted.append(ClientSocket(listener.accept()[0])))
            acceptor.start()
            client = UnixWebSocket(path)
            self.addCleanup(client.close)
            acceptor.join(5)
            self.addCleanup(accepted[0].close)

            sizes = [connection.socket.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
                     for connection in (client, accepted[0])]

        self.assertEqual(sizes, [SEND_BUFFER_BYTES] * 2)


class ProxyStartTest(unittest.TestCase):
    def test_proxy_process_returns_memory_freed_after_a_large_message(self):
        """프록시는 큰 메시지를 중계한 뒤 비운 메모리를 붙잡지 않도록 macOS malloc 절약 모드로 시작한다."""
        with patch("subprocess.Popen", side_effect=OSError("not started")) as spawn, \
                patch("idle.remove_stale_proxies"), self.assertRaises(OSError):
            start_proxy(Path("/unused/server.sock"), 900)

        self.assertEqual(spawn.call_args.kwargs["env"]["MallocSpaceEfficient"], "1")

    def test_proxy_process_starts_from_the_cached_bytecode(self):
        """프록시는 idle.py를 스크립트로 컴파일하지 않고, 실행기가 import하며 만든 바이트코드로 모듈을 띄운다. 스크립트로
        띄우면 컴파일에 쓴 메모리가 프록시가 사는 동안 남는다."""
        with patch("subprocess.Popen", side_effect=OSError("not started")) as spawn, \
                patch("idle.remove_stale_proxies"), self.assertRaises(OSError):
            start_proxy(Path("/unused/server.sock"), 900)

        command, options = spawn.call_args.args[0], spawn.call_args.kwargs
        self.assertEqual((command[1:3], options["cwd"]), (["-m", "idle"], Path(__file__).resolve().parent))

    def test_proxy_imports_only_what_relaying_needs(self):
        """자동 터미널마다 떠 있는 프록시는 실행기만 쓰는 subprocess와 tempfile(shutil, random, bz2, lzma를 부른다),
        uuid, dataclasses(inspect를 부른다)를 불러오지 않는다."""
        code = ("import sys, idle; loaded = {'subprocess', 'tempfile', 'shutil', 'random', 'uuid', 'dataclasses', "
                "'inspect'} & set(sys.modules); assert not loaded, sorted(loaded)")
        subprocess.run([sys.executable, '-B', '-c', code], cwd=Path(__file__).parent, check=True)


class ProxyStatusTest(unittest.TestCase):
    def test_long_lived_proxy_keeps_its_status_file_fresh(self):
        """macOS가 사흘 넘게 접근하지 않은 $TMPDIR 파일을 지우므로 오래 연 터미널의 프록시는 상태 파일을 주기적으로 건드린다."""
        with tempfile.TemporaryDirectory(prefix="idle-status-", dir="/tmp") as directory:
            endpoint = Path(directory) / 'tui.sock'
            owner = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE)
            self.addCleanup(owner.wait, 5)
            self.addCleanup(owner.stdin.close)
            with patch('idle.STATUS_TOUCH_SECONDS', .1):
                worker = threading.Thread(target=serve, args=(Path(directory) / 'server.sock', endpoint, 900, owner.pid),
                                          daemon=True)
                worker.start()
                deadline = time.monotonic() + 5
                while not endpoint.with_suffix('.json').exists() and time.monotonic() < deadline:
                    threading.Event().wait(.01)
                written = endpoint.with_suffix('.json').stat().st_mtime_ns
                os.utime(endpoint.with_suffix('.json'), ns=(written - 10**10, written - 10**10))

                threading.Event().wait(.5)
                refreshed = endpoint.with_suffix('.json').stat().st_mtime_ns
                owner.stdin.close()
                worker.join(timeout=5)

            self.assertGreater(refreshed, written - 10**10)


class ProxyUpgradeTest(unittest.TestCase):
    def test_proxy_reports_a_drain_after_homebrew_removes_its_python_library(self):
        """중계기는 며칠씩 살고 그사이 Homebrew 업그레이드가 그 Python의 표준 라이브러리를 지울 수 있다.
        중계기를 시작한 뒤 새 import가 모두 실패해도 drain을 보고한다."""
        child = textwrap.dedent('''
            import os, socket, sys, types
            sys.path.insert(0, sys.argv[1])
            import idle

            class LibraryRemoved:
                def find_spec(self, name, path=None, target=None):
                    raise ModuleNotFoundError(f'No module named {name!r}')

            def serve(*arguments, **options):
                sys.meta_path.insert(0, LibraryRemoved())
                server, _ = socket.socketpair()
                proxy = types.SimpleNamespace(upstream=types.SimpleNamespace(socket=server), drain_reported=False)
                idle.Proxy.report_drain(proxy)
                print(proxy.drain_reported, os.getpid())

            idle.serve = serve
            idle.DRAIN_REPORT = sys.argv[2]
            idle.main(['server.sock', 'tui.sock', '900', str(os.getpid())])
        ''')
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / 'drain.json'

            result = subprocess.run([sys.executable, '-c', child, str(Path(__file__).parent), str(report)],
                                    capture_output=True, text=True, timeout=30)

            self.assertEqual(result.returncode, 0, result.stderr)
            written = json.loads(report.read_text())
            self.assertEqual(result.stdout.split(), ['True', str(written['pid'])])
            self.assertTrue(written['pid_start'])


class ProxySignalTest(unittest.TestCase):
    def test_termination_signals_run_no_python_code_in_the_proxy(self):
        """로그아웃과 재시작이 보내는 SIGTERM과 SIGHUP은 중계기를 바로 끝내지도, Python 처리기를 부르지도 않는다. 끝내는
        일은 serve()의 kqueue가 맡는다. 처리기가 예외를 내면 queue의 Condition.__enter__가 잠금을 잡은 직후를 끊을 수
        있어 그 잠금이 잡힌 채 남고, 중계기가 송신 대기열에 종료 표시를 넣다가 멈춰 소켓 폴더를 지우지 못했다(12-02 확인)."""
        child = textwrap.dedent('''
            import os, signal, sys
            sys.path.insert(0, sys.argv[1])
            import idle

            def serve(*arguments):
                for number in (signal.SIGTERM, signal.SIGHUP):
                    os.kill(os.getpid(), number)
                print(*(signal.getsignal(number) is signal.SIG_IGN for number in (signal.SIGTERM, signal.SIGHUP)))

            idle.serve = serve
            idle.main(['server.sock', 'tui.sock', '900', str(os.getpid())])
        ''')

        result = subprocess.run([sys.executable, '-c', child, str(Path(__file__).parent)],
                                capture_output=True, text=True, timeout=30)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ['True', 'True'])


class ProxyConnectionTest(unittest.TestCase):
    def test_plugin_hook_recovery_follows_the_same_conversation_after_reconnect(self):
        from test_plugin_hooks import hook_notification, install_hooks

        package = self.upstream.parent / 'plugins/cache/fixture-market/fixture-plugin'
        install_hooks(package / '2.0')
        client, server = self.connect()
        thread = {'thread': {'id': 'chat', 'ephemeral': False}}
        self.exchange(client, server, {'id': 1, 'method': 'thread/start', 'params': {}}, thread)
        failed = hook_notification(package / '1.0', 'blocked')
        server.send(json.dumps(failed).encode())
        self.assertEqual(json.loads(next(client.messages())), failed)
        self.assertEqual(json.loads(next(client.messages()))['method'], 'warning')

        closed = {'method': 'thread/closed', 'params': {'threadId': 'chat'}}
        server.send(json.dumps(closed).encode())
        self.assertEqual(json.loads(next(client.messages())), closed)
        server.close()
        self.assert_disconnected(client)
        client, server = self.connect()
        self.exchange(client, server, {'id': 2, 'method': 'thread/resume', 'params': {'threadId': 'chat'}}, thread)
        self.exchange(client, server, {'id': 3, 'method': 'turn/start', 'params': {
            'threadId': 'chat', 'input': [{'type': 'text', 'text': 'continue'}]}}, {'turn': {'id': 'new-turn'}})
        succeeded = hook_notification(package / '2.0', 'completed', turn='new-turn')
        server.send(json.dumps(succeeded).encode())
        self.assertEqual(json.loads(next(client.messages())), succeeded)
        warning = json.loads(next(client.messages()))
        self.assertEqual(warning['params']['threadId'], 'chat')
        self.assertIn('2.0', warning['params']['message'])

    def test_malformed_handshake_rejects_only_that_connection(self):
        """필수 헤더가 빠진 연결 뒤에도 같은 중계기 주소로 정상 연결을 받는다."""
        with socket.socket(socket.AF_UNIX) as invalid:
            invalid.settimeout(3)
            invalid.connect(str(self.endpoint))
            invalid.sendall(b'GET / HTTP/1.1\r\nHost: localhost\r\n\r\n')
            self.assertEqual(invalid.recv(1), b'')

        client, server = self.connect()

        self.exchange(client, server, {'id': 1, 'method': 'initialize', 'params': {}}, {})

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="idle-test-", dir="/tmp")
        self.addCleanup(self.directory.cleanup)
        self.upstream = Path(self.directory.name) / "server.sock"
        self.listen()
        self.owner = subprocess.Popen(
            [sys.executable, "-u", "-c",
             "import os, sys; from idle import start_proxy; "
             "endpoint = start_proxy(sys.argv[1], 900); "
             "os.execv(sys.executable, [sys.executable, '-u', '-c', "
             "'import sys; print(sys.argv[1], flush=True); sys.stdin.read()', str(endpoint)])",
             str(self.upstream)],
            cwd=Path(__file__).parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
            env=dict(os.environ, TMPDIR=self.directory.name),
        )
        self.addCleanup(self.stop_owner)
        self.assertTrue(select.select([self.owner.stdout], [], [], 10)[0], "proxy startup")
        self.endpoint = Path(self.owner.stdout.readline().strip())
        self.assertTrue(self.endpoint.is_socket())

    def listen(self):
        self.listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.listener.close)
        self.listener.bind(str(self.upstream))
        self.listener.listen(1)
        self.listener.settimeout(3)

    def stop_owner(self):
        try:
            proxy = json.loads(self.endpoint.with_suffix('.json').read_text())['pid']
        except (AttributeError, OSError, ValueError, KeyError):
            proxy = None
        if self.owner.poll() is None:
            self.owner.stdin.close()
            self.owner.wait(timeout=5)
        self.owner.stdout.close()
        self.owner.stderr.close()
        # The proxy follows its owner out and removes its own folder; let it finish before the test removes TMPDIR.
        deadline = time.monotonic() + 5
        while proxy and time.monotonic() < deadline:
            try:
                os.kill(proxy, 0)
            except ProcessLookupError:
                break
            time.sleep(.02)

    def connect(self):
        client = UnixWebSocket(self.endpoint)
        self.addCleanup(client.close)
        client.socket.settimeout(3)
        server = ClientSocket(self.listener.accept()[0])
        self.addCleanup(server.close)
        server.socket.settimeout(3)
        return client, server

    def exchange(self, client, server, request, result):
        client.send(json.dumps(request).encode())
        received = json.loads(next(server.messages()))
        self.assertEqual(received, request)
        response = {"id": request["id"], "result": result}
        server.send(json.dumps(response).encode())
        self.assertEqual(json.loads(next(client.messages())), response)

    def assert_disconnected(self, connection):
        with self.assertRaises(EOFError):
            next(connection.messages())

    def assert_endpoint_removed(self):
        deadline = time.monotonic() + 5
        while self.endpoint.parent.exists() and time.monotonic() < deadline:
            threading.Event().wait(.02)
        self.assertFalse(self.endpoint.exists(), "proxy outlived its terminal")
        self.assertFalse(self.endpoint.parent.exists())

    def test_server_restart_resumes_without_replaying_uncertain_submission(self):
        """서버 단절·접속 실패 뒤 같은 주소로 복구하고 전달한 입력을 재전송하지 않는다."""
        client, server = self.connect()
        self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})
        submitted = {"id": 2, "method": "turn/start", "params": {
            "threadId": "saved-thread", "input": [{"type": "text", "text": "already sent"}],
        }}
        client.send(json.dumps(submitted).encode())
        self.assertEqual(json.loads(next(server.messages())), submitted)
        server.close()
        self.listener.close()
        self.upstream.unlink()
        self.assert_disconnected(client)

        unavailable = UnixWebSocket(self.endpoint)
        self.addCleanup(unavailable.close)
        unavailable.socket.settimeout(3)
        self.assert_disconnected(unavailable)
        self.listen()
        client, server = self.connect()

        # A fresh initialize must be the first message, even when the old request had no reply.
        self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})
        self.exchange(client, server, {"id": 2, "method": "thread/resume", "params": {
            "threadId": "saved-thread", "config": {"shell_environment_policy.set.TAB": "same"},
        }}, {"thread": {"id": "saved-thread", "ephemeral": False, "parentThreadId": None}})
        self.exchange(client, server, {"id": 3, "method": "turn/start", "params": {
            "threadId": "saved-thread", "input": [{"type": "text", "text": "new input"}],
        }}, {"turn": {"id": "new-turn"}})

    def test_status_file_names_the_conversation_the_terminal_opened_last(self):
        """다른 도구가 cmux 탭과 Codex 대화를 이을 수 있게 터미널이 마지막으로 연 대화 ID를 상태 파일에 적는다.
        터미널이 연 하위 대화와 일회용 대화는 다시 열 대상이 아니라 적지 않는다."""
        client, server = self.connect()
        self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})
        self.exchange(client, server, {"id": 2, "method": "thread/start", "params": {"cwd": "/fixture"}},
                      {"thread": {"id": "first", "ephemeral": False, "parentThreadId": None}})
        opened_first = json.loads(self.endpoint.with_suffix('.json').read_text()).get('thread_id')

        self.exchange(client, server, {"id": 3, "method": "thread/start", "params": {}},
                      {"thread": {"id": "helper", "ephemeral": False, "parentThreadId": "first"}})
        self.exchange(client, server, {"id": 4, "method": "thread/start", "params": {}},
                      {"thread": {"id": "scratch", "ephemeral": True, "parentThreadId": None}})
        after_others = json.loads(self.endpoint.with_suffix('.json').read_text()).get('thread_id')
        self.exchange(client, server, {"id": 5, "method": "thread/resume", "params": {"threadId": "second"}},
                      {"thread": {"id": "second", "ephemeral": False, "parentThreadId": None}})
        resumed = json.loads(self.endpoint.with_suffix('.json').read_text()).get('thread_id')

        self.assertEqual((opened_first, after_others, resumed), ("first", "first", "second"))

    def test_status_file_lists_the_conversations_the_relay_holds_and_rewrites_only_when_they_change(self):
        """감독이 터미널 없는 턴을 가릴 수 있게 중계기는 지금 붙잡은 대화(터미널이 연 대화와 그 하위 대화)를 상태 파일에
        적고 터미널이 놓은 대화는 뺀다. 아무 대화도 붙잡지 않았을 때도 빈 목록을 적어 목록을 알리지 않는 옛 중계기와
        구별되게 한다. 목록이 그대로인 일(이미 붙잡은 하위 대화를 다시 열기)에는 파일을 다시 쓰지 않는다."""
        status = self.endpoint.with_suffix('.json')

        def held():
            return json.loads(status.read_text())['held_threads']

        client, server = self.connect()
        self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})
        before = held()
        self.exchange(client, server, {"id": 2, "method": "thread/start", "params": {}},
                      {"thread": {"id": "root", "ephemeral": False, "parentThreadId": None}})
        started = {"method": "thread/started", "params": {"thread": {
            "id": "helper", "ephemeral": False, "parentThreadId": "root"}}}
        server.send(json.dumps(started).encode())
        self.assertEqual(json.loads(next(client.messages())), started)
        with_helper = held()
        written = status.stat()
        self.exchange(client, server, {"id": 3, "method": "thread/resume", "params": {"threadId": "helper"}},
                      {"thread": {"id": "helper", "ephemeral": False, "parentThreadId": "root"}})
        reopened = status.stat()
        self.exchange(client, server, {"id": 4, "method": "thread/unsubscribe", "params": {"threadId": "helper"}}, {})
        released = held()

        self.assertEqual((before, with_helper, released), ([], ["helper", "root"], ["root"]))
        self.assertEqual((reopened.st_ino, reopened.st_mtime_ns), (written.st_ino, written.st_mtime_ns))

    def test_status_file_lists_a_conversation_the_terminal_is_reopening_before_the_server_answers(self):
        """터미널이 다시 여는 대화(thread/resume 응답 전)도 붙잡은 대화다. 그사이 감독이 그 대화의 실행 중인 턴을 터미널
        없는 턴으로 보고 멈추지 않게 한다. 서버가 거절하면 목록에서 뺀다."""
        status = self.endpoint.with_suffix('.json')
        client, server = self.connect()
        self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})
        resume = {"id": 2, "method": "thread/resume", "params": {"threadId": "busy"}}
        client.send(json.dumps(resume).encode())
        self.assertEqual(json.loads(next(server.messages())), resume)
        reopening = json.loads(status.read_text())['held_threads']
        refusal = {"id": 2, "error": {"code": -32600, "message": "no rollout found for thread id busy"}}
        server.send(json.dumps(refusal).encode())
        self.assertEqual(json.loads(next(client.messages())), refusal)
        refused = json.loads(status.read_text())['held_threads']

        self.assertEqual((reopening, refused), (["busy"], []))

    def test_status_file_lists_the_review_thread_the_terminal_started(self):
        """터미널이 시작한 리뷰를 서버가 다른 대화(reviewThreadId)에서 돌리면 그 대화도 이 터미널이 붙잡은 대화다."""
        client, server = self.connect()
        self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})
        self.exchange(client, server, {"id": 2, "method": "thread/start", "params": {}},
                      {"thread": {"id": "chat", "ephemeral": False, "parentThreadId": None}})
        self.exchange(client, server, {"id": 3, "method": "review/start", "params": {
            "threadId": "chat", "target": {"type": "uncommittedChanges"}}},
                      {"turn": {"id": "review-turn"}, "reviewThreadId": "review"})

        held = json.loads(self.endpoint.with_suffix('.json').read_text())['held_threads']

        self.assertEqual(held, ["chat", "review"])

    def test_status_file_keeps_the_held_conversations_while_the_relay_reconnects(self):
        """서버 연결이 끊겨 다시 붙는 동안에도 터미널은 대화를 놓지 않았다. 그사이 목록을 비우면 그 대화에서 아직 도는
        턴이 터미널 없는 턴으로 보인다."""
        client, server = self.connect()
        self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})
        self.exchange(client, server, {"id": 2, "method": "thread/start", "params": {}},
                      {"thread": {"id": "root", "ephemeral": False, "parentThreadId": None}})
        server.close()
        self.assert_disconnected(client)
        client, server = self.connect()
        self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})

        held = json.loads(self.endpoint.with_suffix('.json').read_text())['held_threads']

        self.assertEqual(held, ["root"])

    def test_a_turn_sent_while_the_supervisor_switches_accounts_reaches_the_server_after_the_switch(self):
        """공유 서버 폴더의 감독이 계정을 바꾸는 동안 터미널이 보낸 turn/start는 서버에 가지 않다가 전환이 끝나면 간다."""
        client, server = self.connect()
        self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})
        submitted = {"id": 2, "method": "turn/start", "params": {"threadId": "saved-thread", "input": []}}
        supervisor = Runtime({}, home=self.upstream.parent)

        with supervisor.hold_new_turns():
            client.send(json.dumps(submitted).encode())
            during_switch = wait_ready([server.socket], timeout=.5)
        after_switch = json.loads(next(server.messages()))

        self.assertEqual(during_switch, [])
        self.assertEqual(after_switch, submitted)

    def test_mixed_traffic_keeps_each_direction_in_order_across_a_switch(self):
        """중계기는 작은 메시지를 받은 스레드에서 바로 쓰고 큰 메시지와 자리를 기다리는 메시지 뒤의 메시지는 송신 스레드로
        쓴다(12-01 점검 P-088, P-089). 두 길이 섞이고 계정 전환 표시가 켜졌다 꺼져도 방향마다 받은 순서를 지키고,
        전환 중 turn/start부터의 터미널 메시지는 표시가 사라진 뒤에 서버에 간다. 그동안 서버 메시지는 계속 흐른다."""
        client, server = self.connect()
        self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})
        sizes = [40, 1900, 2100, 70000, 300, 16000, 10, 5000, 1200, 150000]
        supervisor = Runtime({}, home=self.upstream.parent)
        at_server, at_terminal = [], []
        last_before_turn, first_held, all_arrived = threading.Event(), threading.Event(), threading.Event()

        def message(method, number):
            return json.dumps({"method": method, "params": {
                "threadId": "saved-thread", "n": number, "pad": "x" * sizes[number % len(sizes)]}}).encode()

        def collect_at_server():
            for payload in server.messages():
                at_server.append(json.loads(payload)["params"]["n"])
                if at_server[-1] == 69:
                    last_before_turn.set()
                if at_server[-1] == 70:
                    first_held.set()
                if len(at_server) == 150:
                    all_arrived.set()
                    return

        def collect_at_terminal():
            for payload in client.messages():
                at_terminal.append(json.loads(payload)["params"]["n"])
                if len(at_terminal) == 200:
                    return

        def stream_from_server():
            for number in range(200):
                server.send(message("item/completed" if sizes[number % len(sizes)] > 65536 else
                                    "item/agentMessage/delta", number))

        workers = [threading.Thread(target=target, daemon=True)
                   for target in (collect_at_server, collect_at_terminal, stream_from_server)]
        for worker in workers:
            worker.start()
        for number in range(60):
            client.send(message("fixture/notify", number))
        with supervisor.hold_new_turns():
            for number in range(60, 90):
                client.send(message("turn/start" if number == 70 else "fixture/notify", number))
            passed = last_before_turn.wait(5)
            held = not first_held.wait(.5)
        for number in range(90, 150):
            client.send(message("fixture/notify", number))
        self.assertTrue(all_arrived.wait(10))
        for worker in workers:
            worker.join(10)

        self.assertTrue(passed)
        self.assertTrue(held)
        self.assertEqual(at_server, list(range(150)))
        self.assertEqual(at_terminal, list(range(200)))

    def test_client_reconnects_repeatedly_and_owner_exit_removes_endpoint(self):
        """터미널의 반복 재접속을 받되 터미널 종료 후에는 중계 주소를 회수한다."""
        status = json.loads(self.endpoint.with_suffix('.json').read_text())
        self.assertEqual(status['owner_pid'], self.owner.pid)
        self.assertGreater(status['pid'], 1)
        self.assertEqual(len(status['source_revision']), 64)
        for _ in range(3):
            client, server = self.connect()
            self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})

            client.close()

            self.assert_disconnected(server)
        self.stop_owner()

        self.assert_endpoint_removed()

    def test_owner_exit_before_first_connection_removes_endpoint(self):
        """Codex 실행 자체가 실패해 첫 접속이 없어도 고아 중계기를 남기지 않는다."""
        self.stop_owner()

        self.assert_endpoint_removed()

    def test_owner_exit_removes_endpoint_without_waiting_for_a_periodic_check(self):
        """터미널이 끝나면 정기 점검을 기다리지 않고 바로 중계 주소를 회수한다."""
        client, server = self.connect()
        self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})
        client.close()
        self.assert_disconnected(server)
        self.owner.stdin.close()
        self.owner.wait(timeout=5)
        ended = time.monotonic()

        self.assert_endpoint_removed()

        self.assertLess(time.monotonic() - ended, .5)

    def test_terminated_proxy_removes_its_socket_folder(self):
        """로그아웃이나 재시작의 SIGTERM으로 끝나도 프록시가 소켓 폴더와 상태 파일을 지운다."""
        proxy = json.loads(self.endpoint.with_suffix('.json').read_text())['pid']

        os.kill(proxy, signal.SIGTERM)

        self.assert_endpoint_removed()

    def test_hung_up_proxy_removes_its_socket_folder(self):
        """로그아웃이 보내는 SIGHUP으로 끝나도 프록시가 소켓 폴더와 상태 파일을 지운다."""
        proxy = json.loads(self.endpoint.with_suffix('.json').read_text())['pid']

        os.kill(proxy, signal.SIGHUP)

        self.assert_endpoint_removed()

    def test_terminated_proxy_with_a_connected_terminal_closes_it_and_removes_its_socket_folder(self):
        """터미널이 붙어 있는 동안 SIGTERM을 받아도 중계를 끝내고 터미널 연결을 닫은 뒤 소켓 폴더와 상태 파일을 지운다."""
        client, server = self.connect()
        self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})
        proxy = json.loads(self.endpoint.with_suffix('.json').read_text())['pid']

        os.kill(proxy, signal.SIGTERM)

        self.assert_endpoint_removed()
        self.assert_disconnected(client)

    def test_new_proxy_removes_folders_left_by_proxies_that_no_longer_run(self):
        """새 프록시를 띄울 때 기록한 프록시 PID가 없는 codex-idle 폴더만 지운다."""
        ended = subprocess.Popen([sys.executable, '-c', 'pass'])
        ended.wait()
        base = Path(self.directory.name)
        folders = {}
        for name, status in (('ended', {'pid': ended.pid}), ('live', {'pid': os.getpid()}), ('unknown', None)):
            folder = base / f'codex-idle-{name}'
            folder.mkdir()
            (folder / 'tui.sock').touch()
            if status:
                (folder / 'tui.json').write_text(json.dumps(status))
            folders[name] = folder
        with subprocess.Popen(
            [sys.executable, '-u', '-c', 'from idle import start_proxy; import sys; '
             'print(start_proxy(sys.argv[1],900),flush=True); sys.stdin.read()', str(self.upstream)],
            cwd=Path(__file__).parent, env=dict(os.environ, TMPDIR=str(base)),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as owner:
            self.assertTrue(select.select([owner.stdout], [], [], 10)[0])
            owner.stdout.readline()
            owner.stdin.close()
            owner.wait(timeout=5)

        self.assertFalse(folders['ended'].exists())
        self.assertTrue(folders['live'].exists())
        self.assertTrue(folders['unknown'].exists())

    def test_owner_exit_with_half_finished_upgrade_removes_endpoint(self):
        with socket.socket(socket.AF_UNIX) as partial:
            partial.connect(str(self.endpoint))
            partial.sendall(b'GET / HTTP/1.1\r\n')
            self.stop_owner()
            self.assert_endpoint_removed()

    def test_owner_exit_while_upstream_upgrade_is_pending(self):
        client = UnixWebSocket(self.endpoint)
        self.addCleanup(client.close)
        with self.listener.accept()[0] as waiting:
            self.assertTrue(waiting.recv(4096).startswith(b'GET '))
            self.stop_owner()
            self.assert_endpoint_removed()

    def test_failed_replacement_preserves_original_listener_and_status(self):
        original = self.endpoint.with_suffix('.json').read_bytes()
        attempt = subprocess.run([sys.executable, str(Path(__file__).with_name('idle.py')),
                                  str(self.upstream), str(self.endpoint), '900', str(self.owner.pid)],
                                 capture_output=True, timeout=5)
        self.assertNotEqual(attempt.returncode, 0)
        self.assertEqual(self.endpoint.with_suffix('.json').read_bytes(), original)
        client, server = self.connect()
        self.exchange(client, server, {'id': 7, 'method': 'initialize', 'params': {}}, {})

    def test_long_tmpdir_uses_short_private_socket(self):
        long_directory = Path(self.directory.name) / ('x' * 100)
        long_directory.mkdir()
        with subprocess.Popen(
            [sys.executable, '-u', '-c', 'from idle import start_proxy; import sys; '
             'print(start_proxy(sys.argv[1],900),flush=True); sys.stdin.read()', str(self.upstream)],
            cwd=Path(__file__).parent, env=dict(os.environ, TMPDIR=str(long_directory)),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as owner:
            self.assertTrue(select.select([owner.stdout], [], [], 10)[0])
            endpoint = Path(owner.stdout.readline().strip())
            self.assertTrue(endpoint.is_socket())
            self.assertLess(len(os.fsencode(endpoint)), 104)
            self.assertEqual(endpoint.parent.stat().st_mode & 0o777, 0o700)
            owner.stdin.close()
            owner.wait(timeout=5)

    def test_descriptor_shortage_while_waiting_keeps_the_proxy_listening(self):
        """시스템의 파일 기술자나 커널 메모리가 잠깐 모자라 accept가 실패해도 연결을 기다리는 프록시는 끝나지 않고, 부족이
        끝나면 터미널이 다시 붙는다. 기다릴 때마다 kqueue를 새로 만들면 그 기다림이 실패해 프록시가 끝나고 소켓 폴더가
        사라졌다(12-07 3회차 리뷰 M1)."""
        endpoint = Path(self.directory.name) / 'shortage' / 'tui.sock'
        endpoint.parent.mkdir()
        short = threading.Event()
        real_kqueue, real_accept = select.kqueue, socket.socket.accept

        def kqueue():
            if short.is_set():
                raise OSError(errno.ENFILE, 'Too many open files in system')
            return real_kqueue()

        def accept(listener):
            if short.is_set():
                raise OSError(errno.ENFILE, 'Too many open files in system')
            return real_accept(listener)

        with patch('select.kqueue', side_effect=kqueue), patch.object(socket.socket, 'accept', accept):
            worker = threading.Thread(target=serve, args=(self.upstream, endpoint, 900, self.owner.pid), daemon=True)
            worker.start()
            deadline = time.monotonic() + 5
            while not endpoint.with_suffix('.json').exists() and time.monotonic() < deadline:
                threading.Event().wait(.01)
            short.set()
            with socket.socket(socket.AF_UNIX) as early:
                early.settimeout(3)
                early.connect(str(endpoint))
                threading.Event().wait(.5)
                short.clear()
                early.sendall(b'GET / HTTP/1.1\r\nHost: localhost\r\n\r\n')
                self.assertEqual(early.recv(1), b'')
            client = UnixWebSocket(endpoint)
            self.addCleanup(client.close)
            client.socket.settimeout(3)
            server = ClientSocket(self.listener.accept()[0])
            self.addCleanup(server.close)
            server.socket.settimeout(3)

            self.exchange(client, server, {"id": 1, "method": "initialize", "params": {}}, {})

        self.assertTrue(worker.is_alive())
        self.stop_owner()
        worker.join(timeout=5)

    def test_replacement_follows_existing_terminal_instead_of_its_spawner(self):
        """별도 프로세스에서 띄운 교체용 proxy도 지정한 terminal의 생존 기간을 따른다."""
        directory = Path(self.directory.name) / 'replacement'
        directory.mkdir()
        endpoint = directory / 'tui.sock'
        replacement = subprocess.Popen([sys.executable, str(Path(__file__).with_name('idle.py')),
                                       str(self.upstream), str(endpoint), '900', str(self.owner.pid)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 3
            while not endpoint.exists() and replacement.poll() is None and time.monotonic() < deadline:
                threading.Event().wait(.01)
            self.assertTrue(endpoint.exists(), 'replacement rejected an existing owner')
            client = UnixWebSocket(endpoint)
            self.addCleanup(client.close)
            client.socket.settimeout(3)
            server = ClientSocket(self.listener.accept()[0])
            self.addCleanup(server.close)
            self.exchange(client, server, {'id': 1, 'method': 'initialize', 'params': {}}, {})
            status = json.loads(endpoint.with_suffix('.json').read_text())
            self.assertTrue(status['connected'])
            self.assertEqual(status['connections'], 1)
            self.stop_owner()

            replacement.wait(timeout=4)

            self.assertFalse(endpoint.exists())
            self.assert_disconnected(client)
        finally:
            if replacement.poll() is None:
                replacement.terminate()
                replacement.wait(timeout=3)
            replacement.stderr.close()

    def test_forwarding_preserves_original_json_bytes_in_both_directions(self):
        """계정·유휴 정책이 내용을 바꾸지 않는 요청과 응답은 원문 그대로 전달한다."""
        client, server = self.connect()
        request = b'{ "id": 7, "method": "fixture/echo", "params": {"text": "\\uac00"} }'
        response = b'{ "id": 7, "result": {"text": "\\uac00"} }'

        client.send(request)
        received_request = next(server.messages())
        server.send(response)
        received_response = next(client.messages())

        self.assertEqual(received_request, request)
        self.assertEqual(received_response, response)


if __name__ == "__main__":
    unittest.main()
