import json
import queue
import socket
import threading
import time
import unittest
from unittest.mock import patch

from policy import UsageUnavailable
from rpc import Rpc, RpcRejected
from unix_ws import UnixWebSocket, prepare_stream


class Socket:
    """Answers initialize and hands the reader whatever a test queues."""

    def __init__(self, path):
        self.sent = []
        self.incoming = queue.Queue()

    def send(self, data, deadline=None):
        message = json.loads(data)
        self.sent.append(message)
        if message.get("method") == "initialize":
            self.incoming.put(json.dumps({"id": message["id"], "result": {}}).encode())

    def messages(self):
        while True:
            item = self.incoming.get()
            if isinstance(item, Exception):
                raise item
            yield item

    def close(self):
        self.incoming.put(EOFError())


def connect():
    with patch("rpc.UnixWebSocket", Socket):
        client = Rpc(None, None, "/auto.sock")
    return client, client.websocket


class RpcTest(unittest.TestCase):
    def test_observer_receives_small_activity_events_without_turn_diffs(self):
        """유휴 판단에 필요한 작은 상태 알림만 구독하고 큰 턴 diff는 계속 제외한다."""
        received = threading.Event()
        with patch('rpc.UnixWebSocket', Socket):
            client = Rpc(None, None, '/fixture.sock',
                         notification=lambda method, params: received.set())
        self.addCleanup(client.close)
        declined = client.websocket.sent[0]['params']['capabilities']['optOutNotificationMethods']
        self.assertIn('turn/diff/updated', declined)
        self.assertNotIn('thread/status/changed', declined)
        self.assertNotIn('account/updated', declined)
        client.websocket.incoming.put(json.dumps({'method': 'thread/status/changed',
                                                  'params': {'status': {'type': 'active'}}}).encode())
        self.assertTrue(received.wait(1))

    def test_server_request_burst_closes_connection_instead_of_growing_workers(self):
        """처리 중인 서버 요청이 상한을 넘으면 추가 스레드 대신 연결을 닫는다."""
        client, transport = connect()
        self.addCleanup(client.close)
        release = threading.Event()
        entered = threading.Event()
        calls = []

        def handler(params):
            calls.append(params)
            entered.set()
            release.wait(2)
            return {}

        client.handlers = {'fixture/refresh': handler}
        try:
            for request_id in range(9):
                transport.incoming.put(json.dumps({'id': request_id, 'method': 'fixture/refresh'}).encode())
            self.assertTrue(entered.wait(1))
            client.reader.join(timeout=.3)
            closed, count = client.closed, len(calls)
        finally:
            release.set()

        self.assertTrue(closed)
        self.assertLessEqual(count, 8)

    def test_blocked_write_obeys_request_deadline_without_holding_response_lock(self):
        """상대가 읽지 않아도 요청이 제한시간 안에 실패하고 응답 잠금은 점유하지 않는다."""
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        prepare_stream(left)
        left.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        client, original = connect()
        self.addCleanup(client.close)
        self.addCleanup(original.close)
        transport = UnixWebSocket.__new__(UnixWebSocket)
        transport.socket, transport.lock = left, threading.Lock()
        client.websocket = transport
        finished = threading.Event()
        errors = []

        def request():
            try:
                client.request('fixture', {'data': 'x' * (2 << 20)}, timeout=.05)
            except UsageUnavailable as error:
                errors.append(error)
            finally:
                finished.set()

        worker = threading.Thread(target=request, daemon=True)
        worker.start()
        completed = finished.wait(.5)
        acquired = client.lock.acquire(timeout=.05)
        if acquired:
            client.lock.release()
        right.close()
        worker.join(2)

        self.assertTrue(completed)
        self.assertTrue(acquired)
        self.assertEqual(len(errors), 1)

    def test_reader_failure_releases_the_socket_without_owner_cleanup(self):
        """reader가 실패하면 다음 계정 조회를 기다리지 않고 실제 descriptor를 회수한다."""
        left, right = socket.socketpair()
        transport = Socket(None)
        transport.close = left.close
        try:
            with patch("rpc.UnixWebSocket", return_value=transport):
                client = Rpc(None, None, "/fixture.sock")

            transport.incoming.put(OSError("fixture read failure"))
            client.reader.join(timeout=2)

            self.assertEqual(left.fileno(), -1)
        finally:
            left.close()
            right.close()

    def test_requests_fail_at_once_after_the_reader_stops(self):
        """수신이 멈춘 연결은 닫힌 것으로 보고, 다음 요청을 시간 초과까지 기다리지 않고 바로 실패시킨다."""
        client, socket = connect()

        socket.incoming.put(OSError("Oversized Codex socket message"))
        client.reader.join(timeout=5)
        started = time.monotonic()
        with self.assertRaises(UsageUnavailable):
            client.request("thread/loaded/list", timeout=30)

        self.assertTrue(client.closed)
        self.assertLess(time.monotonic() - started, 1)

    def test_server_requests_without_a_handler_are_left_to_other_connections(self):
        """감독 연결은 토큰 갱신 요청에만 답하고 하위 대화의 승인 요청은 TUI가 답하도록 응답하지 않는다."""
        with patch('rpc.UnixWebSocket', Socket):
            client = Rpc(None, None, '/fixture.sock',
                         {'account/chatgptAuthTokens/refresh': lambda params: {'accessToken': 'fixture'}})
        self.addCleanup(client.close)
        transport = client.websocket
        replied = threading.Event()
        send = transport.send

        def record(data, deadline=None):
            send(data, deadline)
            if json.loads(data).get('id') == 'refresh':
                replied.set()

        transport.send = record
        for request_id, method in (('approval', 'item/commandExecution/requestApproval'),
                                   ('refresh', 'account/chatgptAuthTokens/refresh')):
            transport.incoming.put(json.dumps({'id': request_id, 'method': method, 'params': {}}).encode())

        self.assertTrue(replied.wait(1))
        self.assertEqual([message['id'] for message in transport.sent if 'method' not in message], ['refresh'])

    def test_rejection_of_an_unknown_method_is_marked_as_missing(self):
        """서버가 모르는 메서드라고 거절하면 method_missing으로 표시하고 대화 단위 거절은 표시하지 않는다."""
        client, transport = connect()
        self.addCleanup(client.close)
        errors = {'unknown variant': {'code': -32600, 'message': 'Invalid request: unknown variant '
                                      '`thread/queue/list`, expected one of `initialize`'},
                  'method not found': {'code': -32601, 'message': 'Method not found'},
                  'thread rejection': {'code': -32600, 'message': 'thread not found: work'}}
        marks = {}
        for case, error in errors.items():
            def send(data, deadline=None, error=error):
                transport.incoming.put(json.dumps({'id': json.loads(data)['id'], 'error': error}).encode())
            transport.send = send
            try:
                client.request('thread/queue/list', {'threadId': 'work'})
            except RpcRejected as rejected:
                marks[case] = rejected.method_missing

        self.assertEqual(marks, {'unknown variant': True, 'method not found': True, 'thread rejection': False})

    def test_rejection_names_the_server_reason(self):
        """감독 상태와 실행 메시지만 보고 원인을 알도록 거절 오류에 서버의 이유를 붙인다(12-08 설정 오류 사고)."""
        client, transport = connect()
        self.addCleanup(client.close)
        reason = 'failed to load workspace requirements: invalid configuration at /home/config.toml:13:1'
        transport.send = lambda data, deadline=None: transport.incoming.put(
            json.dumps({'id': json.loads(data)['id'], 'error': {'code': -32603, 'message': reason}}).encode())

        with self.assertRaises(RpcRejected) as rejected:
            client.request('account/read', {'refreshToken': False})

        self.assertEqual(str(rejected.exception), f'Codex account/read failed: {reason}')

    def test_budget_shortened_read_timeouts_keep_the_connection(self):
        """정리 예산으로 줄인 제한시간을 두 번 넘겨도 연결을 닫지 않고 기본 제한시간 초과 두 번은 닫는다."""
        client, _ = connect()
        self.addCleanup(client.close)

        with patch('rpc.REQUEST_TIMEOUT', .1):
            for _ in range(2):
                with self.assertRaises(UsageUnavailable):
                    client.request('thread/read', {'threadId': 'slow'}, timeout=.02)
            budget_closed = client.closed
            for _ in range(2):
                with self.assertRaises(UsageUnavailable):
                    client.request('thread/read', {'threadId': 'slow'}, timeout=.1)

        self.assertFalse(budget_closed)
        self.assertTrue(client.closed)

    def test_connection_declines_thread_event_notifications(self):
        """감독 연결은 알림을 읽지 않으므로, 하위 에이전트의 턴 전체 diff 같은 큰 알림을 받지 않겠다고 밝힌다."""
        client, socket = connect()

        declined = socket.sent[0]["params"]["capabilities"]["optOutNotificationMethods"]

        self.assertIn("turn/diff/updated", declined)
        self.assertIn("item/completed", declined)
        client.close()


if __name__ == "__main__":
    unittest.main()
