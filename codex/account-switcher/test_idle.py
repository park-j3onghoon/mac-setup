import errno
import json
import math
import os
from pathlib import Path
import queue
import select
import selectors
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import base
from idle import RECHECK_SECONDS, WAKE_RETRY_SECONDS, ForwardQueue, IdleThreads, Proxy
from policy import UsageUnavailable
from runtime import Runtime


# 계정 전환과 무관한 시험의 중계기가 보는 전환 표시. 이 경로에는 파일이 생기지 않는다.
NO_SWITCH = Path('/nonexistent') / base.SWITCH_GATE


class Transport:
    def __init__(self):
        self.incoming, self.outgoing = queue.Queue(), queue.Queue()

    def messages(self):
        while True:
            payload = self.incoming.get()
            if payload is None:
                return
            yield payload

    def send(self, payload):
        self.outgoing.put(payload)

    send_now = send

    def close(self):
        self.incoming.put(None)


class Server:
    def __init__(self):
        self.state = "idle"
        self.background = []
        self.goal = None
        self.queue = []
        self.calls = []
        self.loaded = ["thread"]
        self.children = []
        self.turns = [{"id": "turn", "status": "completed"}]

    def request(self, method, params):
        self.calls.append((method, params))
        if method == "thread/loaded/list":
            return {"data": self.loaded}
        if method == "thread/list":
            return {"data": self.children}
        if method == "thread/read":
            return {"thread": {"status": {"type": self.state}, "ephemeral": False,
                               "parentThreadId": "thread" if params["threadId"] == "child" else None}}
        if method == "thread/backgroundTerminals/list":
            return {"data": self.background}
        if method == "thread/goal/get":
            return {"goal": self.goal}
        if method == "thread/queue/list":
            return {"data": self.queue}
        if method == "thread/turns/list":
            return {"data": self.turns}
        if method in ("thread/unsubscribe", "thread/resume"):
            return {}
        raise AssertionError(method)


class IdleTest(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        self.idle = IdleThreads(self.server.request, delay=10)
        self.idle.track({"thread": {"id": "thread", "ephemeral": False, "parentThreadId": None}},
                        {"config": {"shell_environment_policy.set.TAB": "original"}}, now=0)

    def test_idle_connection_unsubscribes_and_resumes_same_thread_before_use(self):
        """터미널 연결은 유지하고 유휴 구독만 해제한 뒤 같은 기록과 환경으로 resume한다."""
        self.idle.park(now=9)
        self.assertFalse(self.idle.sleeping)
        self.idle.park(now=10)
        self.assertEqual(self.idle.sleeping, {"thread"})

        self.idle.wake("thread", now=11)

        self.assertFalse(self.idle.sleeping)
        method, params = self.server.calls[-1]
        self.assertEqual(method, "thread/resume")
        self.assertEqual(params["threadId"], "thread")
        self.assertEqual(params["config"]["shell_environment_policy.set.TAB"], "original")

    def test_idle_batch_reads_loaded_graph_once(self):
        """50개 대화 검사에서 목록과 부모 관계를 공유하고 각 대화 상태를 재검증한다."""
        self.server.loaded = [str(i) for i in range(50)]
        idle = IdleThreads(self.server.request, delay=1)
        for thread_id in self.server.loaded:
            idle.track({'thread': {'id': thread_id, 'ephemeral': False}}, {}, 0)

        idle.park(10)

        self.assertEqual(idle.sleeping, set(self.server.loaded))
        methods = [method for method, _ in self.server.calls]
        self.assertEqual(methods.count('thread/loaded/list'), 1)
        self.assertLessEqual(methods.count('thread/read'), 100)

    def test_activity_moves_cleanup_to_the_actual_deadline(self):
        self.idle.touch('thread', 4)
        self.idle.park(10)
        self.assertFalse(self.idle.sleeping)
        self.idle.park(14)
        self.assertEqual(self.idle.sleeping, {'thread'})

    def test_child_on_later_loaded_page_preserves_parent(self):
        """loaded 목록 다음 페이지의 ephemeral 자식도 parent 회수를 막는다."""
        request = self.server.request
        def paginated(method, params):
            if method == 'thread/loaded/list':
                return {'data': ['child']} if params.get('cursor') else {'data': ['thread'], 'nextCursor': 'next'}
            return request(method, params)
        self.idle.request = paginated

        self.idle.park(20)

        self.assertFalse(self.idle.sleeping)

    def test_work_and_undurable_history_are_never_parked(self):
        """응답·승인 대기·백그라운드 작업·goal·queue·기록 없는 대화는 회수하지 않는다."""
        cases = (("state", "active"), ("background", [{}]), ("goal", {"status": "active"}),
                 ("queue", [{}]), ("turns", []), ("loaded", ["thread", "child"]), ("children", [{}]))
        for field, value in cases:
            with self.subTest(field=field):
                server = Server()
                setattr(server, field, value)
                idle = IdleThreads(server.request, delay=1)
                idle.track({"thread": {"id": "thread", "ephemeral": False, "parentThreadId": None}}, {}, now=0)

                idle.park(now=2)

                self.assertFalse(idle.sleeping)
                self.assertFalse(any(method == "thread/unsubscribe" for method, _ in server.calls))

    def test_unknown_state_and_modified_runtime_permissions_keep_subscription(self):
        """정확히 복원할 수 없는 설정 변경이 있으면 원래 runtime을 유지한다."""
        self.idle.preserve("thread")

        self.idle.park(now=20)

        self.assertFalse(self.idle.sleeping)

    def test_activity_during_idle_checks_prevents_unsubscribe(self):
        """조회 중 입력을 받은 대화는 오래된 idle 검사 결과로 unsubscribe하지 않는다."""
        request = self.server.request
        def receive_input(method, params):
            result = request(method, params)
            if method == 'thread/turns/list':
                self.idle.touch('thread', 21)
            return result
        self.idle.request = receive_input

        self.idle.park(now=20)

        self.assertFalse(self.idle.sleeping)
        self.assertFalse(any(method == 'thread/unsubscribe' for method, _ in self.server.calls))

    def test_inspecting_a_parked_child_cannot_retain_a_new_automatic_subscription(self):
        """다른 연결의 단순 child resume가 붙인 구독도 다음 유휴 검사에서 다시 해제한다."""
        self.server.loaded = ["child"]
        self.idle.track({"thread": {"id": "child", "ephemeral": False, "parentThreadId": "thread"}}, {}, now=0)
        self.idle.park(now=10)

        self.idle.park(now=21)

        releases = [params["threadId"] for method, params in self.server.calls if method == "thread/unsubscribe"]
        self.assertEqual(releases, ["child", "child"])


    def test_busy_thread_is_recognized_before_reading_the_loaded_graph(self):
        """백그라운드 터미널·goal·대기 입력이 있는 대화는 서버 전체 그래프를 읽기 전에 미룬다."""
        for field, value in (("background", [{}]), ("goal", {"status": "active"}), ("queue", [{}])):
            with self.subTest(field=field):
                server = Server()
                setattr(server, field, value)
                idle = IdleThreads(server.request, delay=1)
                idle.track({"thread": {"id": "thread", "ephemeral": False, "parentThreadId": None}}, {}, now=0)

                idle.park(now=2)

                methods = {method for method, _ in server.calls}
                self.assertFalse(methods & {"thread/loaded/list", "thread/list"})
                self.assertFalse(idle.sleeping)

    def test_unloaded_parked_child_is_deferred_after_reading_only_its_state(self):
        """구독을 놓은 하위 대화가 서버에서 내려갔으면 부모 관계를 조회하지 않고 미룬다."""
        self.server.loaded = ["child"]
        self.idle.track({"thread": {"id": "child", "ephemeral": False, "parentThreadId": "thread"}}, {}, now=0)
        self.idle.park(now=10)
        self.server.calls.clear()
        self.server.state = "notLoaded"

        self.idle.park(now=21)

        self.assertEqual([method for method, _ in self.server.calls], ["thread/read"])


class ProxyTest(unittest.TestCase):
    def test_foreground_limit_failure_requests_a_usage_check_and_reaches_the_terminal(self):
        """터미널 턴이 한도 소진으로 끝나면 중계기가 감독에 사용량 재조회를 한 번 요청하고, 15초 안의 같은 실패는
        아직 처리 안 된 요청을 합치며, 실패 알림은 그대로 터미널에 간다."""
        with tempfile.TemporaryDirectory() as directory, patch('idle.RUNTIME', Path(directory)):
            failure = {'method': 'turn/completed', 'params': {'threadId': 'thread', 'turn': {
                'status': 'failed', 'error': {'codexErrorInfo': 'usageLimitExceeded'}}}}
            payload = json.dumps(failure).encode()
            self.proxy.receive('server', payload)
            first = base.read_record(Path(directory) / 'usage-request.json')
            self.proxy.receive('server', payload)

            self.assertGreater(first.get('requested_at', 0), 0)
            self.assertEqual(base.read_record(Path(directory) / 'usage-request.json'), first)
            self.assertEqual(self.client.send.call_args.args[0], payload)

            base.save({'usage_request_at': first['requested_at']}, Path(directory) / 'account-switcher.json')
            self.proxy.receive('server', payload)
            self.assertGreater(base.read_record(Path(directory) / 'usage-request.json')['requested_at'],
                               first['requested_at'])

    def test_failed_idle_check_does_not_delay_other_threads(self):
        """첫 대화 조회 실패 뒤에도 다른 유휴 대화는 다음 점검에서 바로 검사한다."""
        self.proxy.initialized = True
        self.proxy.idle.track({'thread': {'id': 'healthy', 'ephemeral': False}}, {}, 0)
        self.proxy.inspect_idle()
        first = json.loads(self.server.send.call_args.args[0])
        self.assertEqual(first['params']['threadId'], 'thread')
        self.proxy.pending[self.proxy.check_id].put({'error': {'message': 'unavailable'}})
        self.proxy.inspect_idle()
        self.proxy.inspect_idle()
        next_request = json.loads(self.server.send.call_args.args[0])
        self.assertEqual(next_request['params']['threadId'], 'healthy')
        self.assertEqual(self.proxy.idle.threads['healthy']['last_activity'], 0)

    def test_failed_discovery_keeps_the_next_unqueried_thread(self):
        """한 대화 조회가 실패해도 아직 조회하지 않은 다음 대화는 대기 목록에 남긴다."""
        self.proxy.initialized = True
        for thread_id in ('first', 'next'):
            self.send_server({'method': 'thread/status/changed', 'params': {
                'threadId': thread_id, 'status': {'type': 'idle'},
            }})
        self.proxy.inspect_idle()
        self.proxy.pending[self.proxy.check_id].put({'error': {'message': 'unavailable'}})

        self.proxy.inspect_idle()

        self.assertEqual(list(self.proxy.discoveries), ['next', 'first'])
        self.assertGreater(self.proxy.discoveries['first'], 0)
        self.proxy.inspect_idle()
        request = json.loads(self.server.send.call_args.args[0])
        self.assertEqual(request['params'], {'threadId': 'next'})

    def test_deleted_thread_releases_resume_state_and_cancels_discovery(self):
        """삭제 알림은 복원 상태를 없애며 늦은 조회 응답으로 되살리지 않는다."""
        self.proxy.initialized = True
        self.send_server({'method': 'thread/status/changed', 'params': {
            'threadId': 'child', 'status': {'type': 'idle'},
        }})
        self.proxy.inspect_idle()
        request_id = self.proxy.check_id
        self.proxy.idle.track({'thread': {'id': 'child', 'ephemeral': False}}, {}, 0)
        self.proxy.idle.sleeping.add('child')

        self.send_server({'method': 'thread/deleted', 'params': {'threadId': 'child'}})
        self.proxy.receive('server', json.dumps({'id': request_id, 'result': {'thread': {
            'id': 'child', 'ephemeral': False, 'parentThreadId': 'thread',
        }}}).encode())

        self.assertNotIn('child', self.proxy.idle.threads)
        self.assertNotIn('child', self.proxy.idle.sleeping)
        self.assertNotIn('child', self.proxy.discoveries)
        self.assertNotIn(request_id, self.proxy.pending)

    def test_unknown_status_discovery_does_not_block_user_input(self):
        """처음 보는 대화의 조회 응답을 기다리는 동안에도 사용자 입력을 전달한다."""
        self.proxy.initialized = True
        self.proxy.request = Mock(side_effect=AssertionError('blocking discovery'))
        self.send_server({'method': 'thread/status/changed', 'params': {
            'threadId': 'child', 'status': {'type': 'idle'},
        }})
        self.proxy.inspect_idle()
        request = json.loads(self.server.send.call_args.args[0])

        self.send_client({'id': 42, 'method': 'thread/read', 'params': {'threadId': 'thread'}})

        self.assertEqual(json.loads(self.server.send.call_args.args[0])['id'], 42)
        self.proxy.pending[request['id']].put({'result': {'thread': {
            'id': 'child', 'ephemeral': False, 'parentThreadId': 'thread',
        }}})
        self.proxy.inspect_idle()
        self.assertEqual(self.proxy.idle.threads['child']['parent'], 'thread')

    def test_archive_or_delete_confirmation_can_arrive_before_request_response(self):
        for operation, notice in [('archive', 'archived'), ('delete', 'deleted')]:
            self.send_client({'id': 1, 'method': 'thread/' + operation, 'params': {'threadId': 'old'}})
            self.send_server({'method': 'thread/' + notice, 'params': {'threadId': 'old'}})
            self.send_server({'id': 1, 'result': {}})
            self.assertEqual(json.loads(self.client.send.call_args.args[0]), {'id': 1, 'result': {}})
            self.assertFalse(self.proxy.request_sizes)

    def test_deleted_owner_settles_both_directions_and_discards_late_replies(self):
        self.send_client({'id': 1, 'method': 'thread/read', 'params': {'threadId': 'old'}})
        self.send_server({'id': 2, 'method': 'fixture/approval', 'params': {'threadId': 'old'}})
        self.send_server({'method': 'thread/deleted', 'params': {'threadId': 'old'}})
        self.assertEqual(self.proxy.request_bytes, 0)
        self.assertEqual(self.proxy.owner_counts['old'], 0)
        self.client.send.reset_mock()
        self.server.send.reset_mock()
        self.send_server({'id': 1, 'result': {}})
        self.send_client({'id': 2, 'result': {}})
        self.client.send.assert_not_called()
        self.server.send.assert_not_called()

    def test_pending_request_limit_releases_capacity_after_responses(self):
        """양방향 요청이 상한에 닿으면 거절하고 응답 또는 승인 해결 뒤에는 용량을 돌려준다."""
        self.proxy.request_limit = 2
        self.send_client({'id': 1, 'method': 'thread/read', 'params': {}})
        self.send_server({'id': 2, 'method': 'fixture/approval', 'params': {}})

        with self.assertRaises(OSError):
            self.send_client({'id': 3, 'method': 'thread/read', 'params': {}})
        self.send_server({'method': 'serverRequest/resolved', 'params': {'requestId': 2}})
        self.send_client({'id': 3, 'method': 'thread/read', 'params': {}})
        self.send_server({'id': 1, 'result': {}})
        self.send_client({'id': 4, 'method': 'thread/read', 'params': {}})

        self.assertEqual(set(self.proxy.client_requests), {3, 4})

    def test_pending_request_byte_limit_is_independent_of_count(self):
        """소수의 큰 요청도 응답 전 보유량 상한을 넘으면 전달하지 않는다."""
        self.proxy.request_byte_limit = 100
        self.proxy.forward_client({'id': 1, 'method': 'fixture', 'params': {}}, b'x' * 60)

        with self.assertRaises(OSError):
            self.proxy.forward_client({'id': 2, 'method': 'fixture', 'params': {}}, b'x' * 60)

        self.assertEqual(self.server.send.call_count, 1)

    def setUp(self):
        self.client, self.server = Mock(), Mock()
        self.proxy = Proxy(self.client, self.server, 10, NO_SWITCH)
        self.proxy.idle.track({"thread": {"id": "thread", "ephemeral": False}}, {}, now=0)

    def send_client(self, message):
        self.proxy.forward_client(message, json.dumps(message).encode())

    def send_server(self, message):
        self.proxy.forward_server(message, json.dumps(message).encode())

    def test_parked_child_the_server_closed_is_no_longer_tracked(self):
        """구독을 놓은 하위 대화를 서버가 닫으면 추적을 끝내 15분마다 다시 검사하지 않는다."""
        self.proxy.idle.track({'thread': {'id': 'child', 'ephemeral': False, 'parentThreadId': 'thread'}}, {}, 0)
        self.proxy.idle.sleeping.add('child')
        closed = {'method': 'thread/closed', 'params': {'threadId': 'child'}}

        self.proxy.receive('server', json.dumps(closed).encode())

        self.assertNotIn('child', self.proxy.idle.threads)
        self.assertNotIn('child', self.proxy.idle.sleeping)
        self.client.send.assert_not_called()

    def test_another_terminals_sub_agent_is_released_without_reaching_this_terminal(self):
        """다른 터미널 대화의 하위 에이전트는 시작 알림을 받자마자 구독을 놓고 추적하거나 전달하지 않는다."""
        started = {'method': 'thread/started', 'params': {'thread': {
            'id': 'foreign-child', 'ephemeral': False, 'parentThreadId': 'other-terminal'}}}

        self.send_server(started)

        released = json.loads(self.server.send.call_args.args[0])
        self.assertEqual((released['method'], released['params']), ('thread/unsubscribe', {'threadId': 'foreign-child'}))
        self.assertTrue(released['id'].startswith(self.proxy.prefix))
        self.assertNotIn('foreign-child', self.proxy.idle.threads)
        self.client.send.assert_not_called()

    def test_own_sub_agent_is_tracked_and_shown(self):
        """이 터미널 대화의 하위 에이전트는 지금처럼 추적하고 터미널에 전달한다."""
        started = {'method': 'thread/started', 'params': {'thread': {
            'id': 'own-child', 'ephemeral': False, 'parentThreadId': 'thread'}}}

        self.send_server(started)

        self.assertEqual(self.proxy.idle.threads['own-child']['parent'], 'thread')
        self.assertEqual(json.loads(self.client.send.call_args.args[0]), started)
        self.server.send.assert_not_called()

    def test_sub_agent_of_a_thread_this_terminal_is_still_resuming_is_tracked_and_shown(self):
        """재접속 직후처럼 터미널이 다시 여는 대화(thread/resume 응답 전)가 띄운 하위 에이전트는 남의 것으로 보지 않고
        추적해 터미널에 전달한다."""
        self.send_client({'id': 7, 'method': 'thread/resume', 'params': {'threadId': 'reconnected'}})
        self.server.reset_mock()
        started = {'method': 'thread/started', 'params': {'thread': {
            'id': 'child', 'ephemeral': False, 'parentThreadId': 'reconnected'}}}

        self.send_server(started)

        self.assertEqual(self.proxy.idle.threads['child']['parent'], 'reconnected')
        self.assertEqual(json.loads(self.client.send.call_args.args[0]), started)
        self.server.send.assert_not_called()

    def test_discovered_sub_agent_of_a_thread_this_terminal_is_still_resuming_is_tracked(self):
        """처음 보는 하위 에이전트의 상태 알림도 그 부모를 터미널이 아직 다시 여는 중이면 조회 뒤 추적하고 구독을 놓지 않는다."""
        self.proxy.initialized = True
        self.send_client({'id': 7, 'method': 'thread/resume', 'params': {'threadId': 'reconnected'}})
        self.send_server({'method': 'thread/status/changed', 'params': {
            'threadId': 'child', 'status': {'type': 'idle'},
        }})
        self.proxy.inspect_idle()
        request = json.loads(self.server.send.call_args.args[0])
        self.server.reset_mock()

        self.proxy.pending[request['id']].put({'result': {'thread': {
            'id': 'child', 'ephemeral': False, 'parentThreadId': 'reconnected'}}})
        self.proxy.inspect_idle()

        self.assertEqual(self.proxy.idle.threads['child']['parent'], 'reconnected')
        self.assertNotIn('thread/unsubscribe', [json.loads(call.args[0]).get('method')
                                                for call in self.server.send.call_args_list])

    def test_draining_rejection_reaches_terminal_and_reports_its_server_once(self):
        """서버가 drain으로 새 턴을 거절하면 응답은 터미널에 그대로 전달하고, 그 서버를 감독에게 한 번만 알린다."""
        rejection = {"error": {"code": -32600, "message": "Server is draining; retry after reconnecting",
                               "data": {"reason": "serverShuttingDown"}}}

        with (patch("idle.peer_process", return_value=(20, "fixture")), patch("idle.save") as save,
              patch("idle.time.time", return_value=1000)):
            for request_id in (7, 8):
                self.send_client({"id": request_id, "method": "turn/start", "params": {"threadId": "thread"}})
                self.send_server(dict(rejection, id=request_id))

        save.assert_called_once_with({"pid": 20, "pid_start": "fixture", "observed_at": 1000}, base.DRAIN_REPORT)
        self.assertEqual(json.loads(self.client.send.call_args.args[0]), dict(rejection, id=8))

    def test_user_request_is_forwarded_while_idle_query_has_no_reply(self):
        """idle RPC가 응답하지 않아도 사용자 요청은 즉시 전달한다."""
        client, server = Transport(), Transport()
        proxy = Proxy(client, server, 0, NO_SWITCH)
        proxy.initialized = True
        proxy.idle.track({'thread': {'id': 'thread', 'ephemeral': False}}, {}, 0)
        worker = threading.Thread(target=proxy.run, daemon=True)
        worker.start()
        try:
            query = json.loads(server.outgoing.get(timeout=3))
            self.assertEqual(query['method'], 'thread/read')
            payload = b'{"id":42,"method":"thread/read","params":{"threadId":"thread"}}'
            client.incoming.put(payload)

            forwarded = server.outgoing.get(timeout=1)

            self.assertEqual(forwarded, payload)
        finally:
            proxy.close()
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive())

    def test_messages_are_relayed_without_waiting_for_the_main_loop(self):
        """수신 스레드가 해석한 메시지를 주 루프에 넘기지 않고 바로 전달해 메시지마다 스레드 전환이 한 번 줄어든다
        (12-01 점검 P-088). 그래서 주 루프가 다른 일을 하는 동안에도 요청과 응답이 흐른다."""
        client, server = Transport(), Transport()
        proxy = Proxy(client, server, 900, NO_SWITCH)
        busy, finish = threading.Event(), threading.Event()

        real_select = selectors.DefaultSelector.select

        def select_slowly(selector, timeout=None):
            busy.set()
            finish.wait(5)
            return real_select(selector, timeout)

        with patch.object(selectors.DefaultSelector, 'select', select_slowly):
            worker = threading.Thread(target=proxy.run, daemon=True)
            worker.start()
            try:
                self.assertTrue(busy.wait(2))
                request = b'{"id":1,"method":"thread/read","params":{"threadId":"thread"}}'
                reply = b'{"id":1,"result":{}}'

                client.incoming.put(request)
                forwarded = server.outgoing.get(timeout=2)
                server.incoming.put(reply)
                answered = client.outgoing.get(timeout=2)

                self.assertEqual((forwarded, answered), (request, reply))
            finally:
                finish.set()
                proxy.close()
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive())

    def test_descriptor_shortage_while_relaying_keeps_the_connection(self):
        """시스템의 파일 기술자가 잠깐 모자란 동안 주 루프가 깨어도 연결을 끊지 않는다. 깰 때마다 kqueue를 새로 만들면 그
        기다림이 실패해 연결을 닫았다(12-07 3회차 리뷰 M1)."""
        client, server = Transport(), Transport()
        proxy = Proxy(client, server, 900, NO_SWITCH)
        proxy.initialized = True
        short, woke = threading.Event(), threading.Event()
        real_kqueue, inspect_idle = select.kqueue, proxy.inspect_idle

        def kqueue():
            if short.is_set():
                raise OSError(errno.ENFILE, 'Too many open files in system')
            return real_kqueue()

        def inspect_while_short():
            woke.set()
            inspect_idle()

        with patch('select.kqueue', side_effect=kqueue), \
                patch.object(proxy, 'inspect_idle', side_effect=inspect_while_short):
            worker = threading.Thread(target=proxy.run, daemon=True)
            worker.start()
            try:
                self.wait_until(lambda: proxy.planned_maintenance == math.inf)
                client.incoming.put(b'{"id":1,"method":"thread/start","params":{}}')
                server.outgoing.get(timeout=2)
                short.set()
                server.incoming.put(b'{"id":1,"result":{"thread":{"id":"thread","ephemeral":false}}}')
                client.outgoing.get(timeout=2)
                self.assertTrue(woke.wait(2))
                threading.Event().wait(.2)
                short.clear()
                payload = b'{"id":2,"method":"thread/read","params":{"threadId":"thread"}}'
                client.incoming.put(payload)

                self.assertEqual(server.outgoing.get(timeout=2), payload)
            finally:
                proxy.close()
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive())

    def test_main_loop_sleeps_until_its_next_scheduled_check(self):
        """쉬는 터미널의 중계기는 다음 쉼 판정 시각까지 주 루프를 깨우지 않는다(12-01 점검 P-072)."""
        client, server = Transport(), Transport()
        proxy = Proxy(client, server, 900, NO_SWITCH)
        proxy.initialized = True
        proxy.idle.track({'thread': {'id': 'thread', 'ephemeral': False}}, {}, time.monotonic())
        with patch.object(proxy, 'inspect_idle', wraps=proxy.inspect_idle) as inspect:
            worker = threading.Thread(target=proxy.run, daemon=True)
            worker.start()
            try:
                threading.Event().wait(1.3)

                self.assertEqual(inspect.call_count, 0)
            finally:
                proxy.close()
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive())

    def test_idle_check_starts_as_soon_as_the_thread_has_rested(self):
        """대화가 쉼 기준 시간을 채우면 1초 단위 점검을 기다리지 않고 그 시각에 쉼 판정을 시작한다."""
        client, server = Transport(), Transport()
        proxy = Proxy(client, server, .3, NO_SWITCH)
        proxy.initialized = True
        rested = time.monotonic()
        proxy.idle.track({'thread': {'id': 'thread', 'ephemeral': False}}, {}, rested)
        worker = threading.Thread(target=proxy.run, daemon=True)
        worker.start()
        try:
            query = json.loads(server.outgoing.get(timeout=.8))

            self.assertEqual(query['method'], 'thread/read')
            self.assertGreaterEqual(time.monotonic() - rested, .3)
        finally:
            proxy.close()
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive())

    def test_input_held_during_an_unsubscribe_is_sent_once_the_reply_arrives(self):
        """유휴 반환(thread/unsubscribe) 응답을 기다리는 동안 들어온 입력은 응답이 오면 주 루프가 바로 대화를 다시 열어
        보낸다. 정해진 점검이 없어 잠든 주 루프를 그 응답이 깨워야 한다."""
        proxy, client, server, unsubscribe = self.run_until_unsubscribe()
        client.incoming.put(b'{"id":7,"method":"turn/start","params":{"threadId":"thread"}}')
        self.wait_until(lambda: 'thread' in proxy.unsubscribe_waiters)

        server.incoming.put(json.dumps({'id': unsubscribe['id'], 'result': {}}).encode())
        resume = json.loads(server.outgoing.get(timeout=.5))

        self.assertEqual((resume['method'], resume['params']['threadId']), ('thread/resume', 'thread'))

    def test_input_held_during_an_uncertain_unsubscribe_is_sent_once_the_late_reply_arrives(self):
        """30초 안에 답이 없어 결과를 모르는 유휴 반환의 늦은 응답도 잠든 주 루프를 깨워 붙잡은 입력을 보낸다."""
        proxy, client, server, unsubscribe = self.run_until_unsubscribe()
        with proxy.state_lock:
            proxy.check_deadline = 0
        proxy.request_maintenance()
        self.wait_until(lambda: unsubscribe['id'] in proxy.uncertain_unsubscribes)
        client.incoming.put(b'{"id":7,"method":"turn/start","params":{"threadId":"thread"}}')
        self.wait_until(lambda: 'thread' in proxy.unsubscribe_waiters)

        server.incoming.put(json.dumps({'id': unsubscribe['id'], 'result': {}}).encode())
        resume = json.loads(server.outgoing.get(timeout=.5))

        self.assertEqual((resume['method'], resume['params']['threadId']), ('thread/resume', 'thread'))

    def run_until_unsubscribe(self):
        """실제 주 루프로 오래 쉰 대화 하나를 유휴 반환 요청까지 진행하고 그 요청을 돌려준다."""
        client, server = Transport(), Transport()
        proxy = Proxy(client, server, 900, NO_SWITCH)
        proxy.initialized = True
        proxy.idle.track({'thread': {'id': 'thread', 'ephemeral': False}}, {}, time.monotonic() - 900)
        worker = threading.Thread(target=proxy.run, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(proxy.close)
        answers = Server()
        while True:
            request = json.loads(server.outgoing.get(timeout=3))
            if request['method'] == 'thread/unsubscribe':
                return proxy, client, server, request
            result = answers.request(request['method'], request['params'])
            server.incoming.put(json.dumps({'id': request['id'], 'result': result}).encode())

    def wait_until(self, condition):
        deadline = time.monotonic() + 3
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            threading.Event().wait(.01)

    def test_forwarding_parses_each_payload_only_once(self):
        """원문 bytes를 보존하며 전달용 메시지를 한 번만 파싱한다."""
        client, server = Transport(), Transport()
        proxy = Proxy(client, server, 900, NO_SWITCH)
        payload = b'{"method":"fixture","params":{"data":"unchanged"}}'
        with patch('idle.json.loads', wraps=json.loads) as decode:
            worker = threading.Thread(target=proxy.run, daemon=True)
            worker.start()
            try:
                client.incoming.put(payload)

                forwarded = server.outgoing.get(timeout=2)

                self.assertEqual(forwarded, payload)
                self.assertEqual(decode.call_count, 1)
            finally:
                proxy.close()
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive())

    def test_tutor_invocation_sets_model_and_effort_including_active_collaboration_mode(self):
        inputs = [
            [{'type': 'text', 'text': '  $mastery-tutor\n연습'}],
            [{'type': 'text', 'text': '이어서'}, {'type': 'skill', 'name': 'mastery-tutor', 'path': '/fixture/SKILL.md'}],
        ]
        request_id = 41
        for items in inputs:
            for mode in (None, {'mode': 'plan', 'settings': {'model': 'before', 'reasoning_effort': 'max',
                                                             'developer_instructions': 'keep'}}):
                request_id += 1  # 응답을 받지 않은 요청 ID를 다시 쓰면 중계기가 연결을 끊는다.
                with self.subTest(items=items, mode=mode):
                    params = {'threadId': 'thread', 'input': items, 'model': 'before', 'effort': 'max',
                              'collaborationMode': mode, 'summary': 'concise'}
                    message = {'id': request_id, 'method': 'turn/start', 'params': params}
                    self.proxy.receive('client', json.dumps(message).encode())
                    forwarded = self.server.send.call_args.args[0]
                    expected = dict(params, model='gpt-6.2-sol', effort='high')
                    if mode:
                        expected['collaborationMode'] = {'mode': 'plan', 'settings': {
                            'model': 'gpt-6.2-sol', 'reasoning_effort': 'high', 'developer_instructions': 'keep'}}
                    self.assertEqual(json.loads(forwarded), dict(message, params=expected))

    def test_other_prompts_and_manual_model_choices_pass_through_unchanged(self):
        for request_id, item in enumerate(({'type': 'text', 'text': '답은 70%예요.'},
                                           {'type': 'text', 'text': 'explain $mastery-tutor'},
                                           {'type': 'text', 'text': '$mastery-tutor-other'},
                                           {'type': 'skill', 'name': 'other', 'path': '/fixture/SKILL.md'}), 42):
            with self.subTest(item=item):
                raw = json.dumps({'id': request_id, 'method': 'turn/start', 'params': {
                    'threadId': 'other', 'model': 'chosen', 'effort': 'medium', 'input': [item]}}).encode()
                self.proxy.receive('client', raw)
                self.assertEqual(self.server.send.call_args.args[0], raw)
        raw = b'{"id":46,"method":"thread/settings/update","params":{"threadId":"thread","model":"chosen"}}'
        self.proxy.receive('client', raw)
        self.assertEqual(self.server.send.call_args.args[0], raw)

    def test_routing_keeps_resume_configuration_and_blocks_dynamic_tools(self):
        """본문을 queue에서 제외해도 resume 설정과 복원 불가능한 동적 도구 표시는 유지한다."""
        request = {'id': 10, 'method': 'thread/start', 'params': {
            'cwd': '/fixture', 'config': {'permission': 'original'}, 'dynamicTools': [{'name': 'tool'}],
        }}
        response = {'id': 10, 'result': {'thread': {'id': 'new', 'ephemeral': False, 'parentThreadId': None}}}
        for side, message in (('client', request), ('server', response)):
            self.proxy.receive(side, json.dumps(message).encode())

        saved = self.proxy.idle.threads['new']
        self.assertEqual(saved['params']['config'], {'permission': 'original'})
        self.assertEqual(saved['params']['cwd'], '/fixture')
        self.assertTrue(saved['blocked'])

    def reach_unsubscribe(self):
        self.proxy.initialized = True
        server = Server()
        for _ in range(20):
            self.proxy.inspect_idle()
            request = json.loads(self.server.send.call_args.args[0])
            if request['method'] == 'thread/unsubscribe':
                return self.proxy.pending[request['id']]
            self.proxy.pending[request['id']].put({'result': server.request(request['method'], request['params'])})
        self.fail('unsubscribe was not requested')

    def test_input_during_inflight_unsubscribe_waits_for_ack(self):
        reply = self.reach_unsubscribe()
        before = self.server.send.call_count
        self.send_client({'id': 99, 'method': 'turn/start', 'params': {'threadId': 'thread'}})
        self.proxy.inspect_idle()
        self.assertEqual(self.server.send.call_count, before)
        reply.put({'result': {}})
        for _ in range(3):
            self.proxy.inspect_idle()
        self.assertIn('thread', self.proxy.wake_requests)

    def test_late_unsubscribe_success_suppresses_the_park_notification(self):
        self.reach_unsubscribe()
        request_id = self.proxy.check_id
        self.proxy.check_deadline = 0
        self.proxy.inspect_idle()
        payload = b'{"method":"thread/closed","params":{"threadId":"thread"}}'
        self.proxy.receive('server', payload)
        self.proxy.receive('server', json.dumps({'id': request_id, 'result': {}}).encode())
        self.client.send.assert_not_called()
        self.assertIn('thread', self.proxy.idle.sleeping)

    def test_close_before_timeout_is_released_only_after_unsubscribe_rejection(self):
        self.reach_unsubscribe()
        request_id = self.proxy.check_id
        payload = b'{"method":"thread/closed","params":{"threadId":"thread"}}'
        self.proxy.receive('server', payload)
        self.proxy.check_deadline = 0
        self.proxy.inspect_idle()
        self.client.send.assert_not_called()
        self.proxy.receive('server', json.dumps({'id': request_id, 'error': {'message': 'rejected'}}).encode())
        self.assertEqual(self.client.send.call_args.args[0], payload)
        self.assertNotIn('thread', self.proxy.idle.sleeping)

    def test_cold_resume_leaves_persisted_model_and_effort_in_charge(self):
        config = {'model': 'old', 'model_provider': 'old-provider', 'model_reasoning_effort': 'low',
                  'shell_environment_policy.set.TAB': 'original'}
        self.proxy.idle.track({'thread': {'id': 'thread', 'ephemeral': False}}, {
            'model': 'old', 'modelProvider': 'old-provider', 'config': config}, 0)
        self.proxy.idle.sleeping.add('thread')
        self.send_client({'id': 1, 'method': 'turn/start', 'params': {'threadId': 'thread'}})
        self.proxy.inspect_idle()
        request = json.loads(self.server.send.call_args.args[0])
        self.assertEqual(request['params'], {'threadId': 'thread', 'excludeTurns': True,
                                             'config': {'shell_environment_policy.set.TAB': 'original'}})

    def test_only_disabled_goals_are_treated_as_empty(self):
        for detail, expected in [('goals feature is disabled', True), ('storage error', False)]:
            with self.subTest(detail=detail):
                proxy = Proxy(Mock(), Mock(), 1, NO_SWITCH)
                proxy.initialized = True
                proxy.idle.track({'thread': {'id': 'thread', 'ephemeral': False}}, {}, 0)
                server = Server()
                for _ in range(15):
                    proxy.inspect_idle()
                    if not proxy.check_id:
                        break
                    method = proxy.check_method
                    reply = ({'error': {'message': detail}} if method == 'thread/goal/get' else
                             {'result': server.request(method, proxy.check_params)})
                    proxy.pending[proxy.check_id].put(reply)
                self.assertEqual('thread' in proxy.idle.sleeping, expected)

    def test_parked_background_terminals_are_empty_only_for_an_unloaded_thread(self):
        self.proxy.idle.sleeping.add('thread')
        for request_id, detail in [(1, 'thread not found: thread'), (2, 'service unavailable')]:
            self.send_client({'id': request_id, 'method': 'thread/backgroundTerminals/list',
                              'params': {'threadId': 'thread'}})
            self.proxy.receive('server', json.dumps({'id': request_id, 'error': {'message': detail}}).encode())
            reply = json.loads(self.client.send.call_args.args[0])
            if request_id == 1:
                self.assertEqual(reply['result'], {'data': [], 'nextCursor': None})
            else:
                self.assertEqual(reply['error']['message'], detail)
        self.assertFalse(self.proxy.wakeups)

    def test_slow_explicit_resume_forwards_response_and_releases_submission(self):
        self.proxy.idle.sleeping.add('thread')
        with patch('idle.time.monotonic', return_value=1):
            self.send_client({'id': 7, 'method': 'thread/resume', 'params': {'threadId': 'thread'}})
            self.send_client({'id': 8, 'method': 'turn/start', 'params': {'threadId': 'thread'}})
        with patch('idle.time.monotonic', return_value=42):
            self.proxy.inspect_idle()
            self.assertFalse(self.client.send.called)
            self.send_server({'id': 7, 'result': {'thread': {'id': 'thread', 'ephemeral': False}}})
        self.assertEqual(json.loads(self.client.send.call_args.args[0])['id'], 7)
        self.assertEqual(json.loads(self.server.send.call_args.args[0])['id'], 8)

    def test_permanent_resume_error_waits_for_new_input(self):
        self.proxy.idle.sleeping.add('thread')
        self.send_client({'id': 7, 'method': 'turn/start', 'params': {'threadId': 'thread'}})
        self.proxy.advance_wakes(1)
        request_id = self.proxy.wake_requests['thread'][0]
        self.proxy.pending[request_id].put({'error': {'message': 'invalid rollout'}})
        self.proxy.advance_wakes(2)
        self.proxy.advance_wakes(100)
        self.assertEqual(self.server.send.call_count, 1)
        self.assertEqual(json.loads(self.client.send.call_args.args[0])['id'], 7)
        self.assertFalse(self.proxy.wakeups)

    def test_pending_global_read_allows_unrelated_idle_cleanup(self):
        self.send_client({'id': 7, 'method': 'account/read', 'params': {}})
        self.assertIsNotNone(self.reach_unsubscribe())
        self.assertIn(7, self.proxy.client_requests)

    def test_unarchive_reaches_storage_even_after_external_archival(self):
        self.proxy.idle.sleeping.add('thread')
        self.send_server({'method': 'thread/archived', 'params': {'threadId': 'thread'}})
        self.send_client({'id': 10, 'method': 'thread/unarchive', 'params': {'threadId': 'thread'}})
        self.assertFalse(self.proxy.idle.sleeping)
        self.assertEqual(json.loads(self.server.send.call_args.args[0])['method'], 'thread/unarchive')

    def test_external_root_activity_reaches_terminal_and_restores_subscription(self):
        self.proxy.idle.sleeping.add('thread')
        notice = {'method': 'thread/status/changed', 'params': {'threadId': 'thread', 'status': {'type': 'active'}}}
        self.proxy.receive('server', json.dumps(notice).encode())
        self.assertEqual(json.loads(self.client.send.call_args.args[0]), notice)
        self.proxy.inspect_idle()
        self.assertEqual(json.loads(self.server.send.call_args.args[0])['method'], 'thread/resume')

    def test_attachment_read_does_not_resume_parked_thread(self):
        self.proxy.idle.sleeping.add('thread')
        self.send_client({'id': 10, 'method': 'thread/attachment/list', 'params': {'threadId': 'thread'}})
        self.assertEqual(json.loads(self.server.send.call_args.args[0])['method'], 'thread/attachment/list')
        self.assertFalse(self.proxy.wakeups)

    def test_read_marks_and_timeline_reads_neither_wake_nor_extend_a_thread(self):
        """0.172.0 TUI의 읽음 표시와 기록 조회는 회수한 대화를 깨우지 않고 유휴 타이머도 늘리지 않는다."""
        requests = (('thread/readState/update', {'operation': {'type': 'read'}, 'expectedRevision': 'r1'}),
                    ('thread/timeline/list', {}), ('thread/items/read', {'turnId': 't', 'itemIds': []}),
                    ('thread/realtime/list', {}))
        self.proxy.idle.sleeping.add('thread')
        for request_id, (method, params) in enumerate(requests):
            with self.subTest(method=method):
                self.send_client({'id': request_id, 'method': method, 'params': {'threadId': 'thread', **params}})

                self.assertEqual(json.loads(self.server.send.call_args.args[0])['method'], method)
                self.assertFalse(self.proxy.wakeups)
                self.assertEqual(self.proxy.idle.threads['thread']['last_activity'], 0)

    def test_transient_resume_retains_original_input_for_bounded_retry(self):
        self.proxy.idle.sleeping.add('thread')
        self.send_client({'id': 41, 'method':'turn/start', 'params':{'threadId':'thread'}})
        self.proxy.advance_wakes(1)
        request_id = self.proxy.wake_requests['thread'][0]
        self.proxy.pending[request_id].put({'error':{'message':'thread is closing; retry'}})
        self.proxy.advance_wakes(2)
        self.assertEqual(self.proxy.deferred_count, 1)
        self.proxy.advance_wakes(4)
        self.proxy.pending[self.proxy.wake_requests['thread'][0]].put({'result':{}})
        self.proxy.advance_wakes(5)
        out = [json.loads(item.args[0]) for item in self.server.send.call_args_list]
        self.assertEqual([item['method'] for item in out], ['thread/resume','thread/resume','turn/start'])
        self.assertEqual(out[-1]['id'], 41)

    def test_resume_refused_while_the_server_closes_the_thread_backs_off(self):
        """서버가 대화를 닫는 중이라 resume을 거절하면 다시 보내는 간격을 0.1초부터 두 배씩 늘린다."""
        self.proxy.idle.sleeping.add('thread')
        self.send_client({'id': 41, 'method': 'turn/start', 'params': {'threadId': 'thread'}})
        now, delays = 100.0, []
        self.proxy.advance_wakes(now)
        for _ in range(4):
            request_id = self.proxy.wake_requests['thread'][0]
            self.proxy.pending[request_id].put({'error': {'message': 'thread thread is closing; retry'}})
            self.proxy.advance_wakes(now)
            delays.append(round(self.proxy.wakeups['thread'] - now, 6))
            now = self.proxy.wakeups['thread']
            self.proxy.advance_wakes(now)

        self.assertEqual(delays, [.1, .2, .4, .8])

    def test_resume_refused_for_the_whole_retry_window_gives_up_inside_it(self):
        """서버가 대화를 닫는 중이라며 계속 거절하면 두 배 간격의 다음 재시도가 30초 창을 넘기기 전에 멈추고 붙잡은
        turn/start에 오류로 답한다. 이미 지난 기한으로 resume을 보내지 않는다."""
        self.proxy.idle.sleeping.add('thread')
        self.send_client({'id': 41, 'method': 'turn/start', 'params': {'threadId': 'thread'}})
        now, time_left = 100.0, []
        self.proxy.advance_wakes(now)
        while True:
            request_id, deadline = self.proxy.wake_requests['thread']
            time_left.append(deadline - now)
            self.proxy.pending[request_id].put({'error': {'message': 'thread thread is closing; retry'}})
            self.proxy.advance_wakes(now)
            if 'thread' not in self.proxy.wakeups:
                break
            now = self.proxy.wakeups['thread']
            self.proxy.advance_wakes(now)

        self.assertGreater(min(time_left), 0)
        self.assertLess(now, 100.0 + WAKE_RETRY_SECONDS)
        self.assertEqual(json.loads(self.client.send.call_args.args[0])['id'], 41)
        self.assertIn('error', json.loads(self.client.send.call_args.args[0]))

    def test_quiet_terminal_retries_a_scheduled_resume_without_waiting_for_the_next_tick(self):
        """다른 트래픽이 없어도 예약한 resume 재시도를 1초 점검까지 미루지 않는다."""
        client, server = Transport(), Transport()
        proxy = Proxy(client, server, 900, NO_SWITCH)
        proxy.initialized = True
        proxy.idle.track({'thread': {'id': 'thread', 'ephemeral': False}}, {}, 0)
        proxy.idle.preserve('thread')
        proxy.idle.sleeping.add('thread')
        worker = threading.Thread(target=proxy.run, daemon=True)
        worker.start()
        try:
            client.incoming.put(b'{"id":41,"method":"turn/start","params":{"threadId":"thread"}}')
            first = json.loads(server.outgoing.get(timeout=2))
            self.assertEqual(first['method'], 'thread/resume')
            server.incoming.put(json.dumps({'id': first['id'], 'error': {
                'message': 'thread thread is closing; retry'}}).encode())

            started = time.monotonic()
            second = json.loads(server.outgoing.get(timeout=2))

            self.assertEqual(second['method'], 'thread/resume')
            self.assertLess(time.monotonic() - started, .6)
        finally:
            proxy.close()
            worker.join(timeout=3)

    def test_successful_realtime_stop_reopens_idle_cleanup(self):
        for n, method in enumerate(('thread/realtime/start', 'thread/realtime/stop')):
            self.send_client({'id':n,'method':method,'params':{'threadId':'thread'}})
            self.proxy.forward_server({'id':n,'result':{}},b'{}')
            self.assertEqual('thread' in self.proxy.idle.realtime, n == 0)
        self.assertEqual([t for t,_ in self.proxy.idle.candidates(1e12)], ['thread'])
        self.proxy.idle.preserve('thread')
        self.proxy.realtime_changed('thread',False)
        self.assertTrue(self.proxy.idle.threads['thread']['blocked'])

    def test_final_busy_check_reschedules_within_one_second(self):
        server = Server()
        checks = iter([True, False])
        resources = IdleThreads(server.request, 900, lambda:next(checks))
        resources.track({'thread':{'id':'thread','ephemeral':False}},{},0)
        resources.park(900)
        self.assertFalse(resources.sleeping)
        self.assertEqual([t for t,_ in resources.candidates(901)], ['thread'])

    def test_rejected_unsubscribe_does_not_hide_real_thread_closed(self):
        """명시적으로 거절된 회수는 sleeping을 되돌려 진짜 종료 알림을 보존한다."""
        response = self.reach_unsubscribe()
        response.put({'error': {'message': 'rejected'}})

        self.proxy.inspect_idle()

        self.assertNotIn('thread', self.proxy.idle.sleeping)
        payload = b'{"method":"thread/closed","params":{"threadId":"thread"}}'
        self.proxy.receive('server', payload)
        self.assertEqual(self.client.send.call_args.args[0], payload)

    def test_timed_out_unsubscribe_resumes_before_next_input(self):
        """회수 응답이 유실되면 실제 회수 여부를 모르므로 다음 입력 전에 resume한다."""
        self.reach_unsubscribe()
        request_id = self.proxy.check_id
        self.proxy.check_deadline = 0

        self.proxy.inspect_idle()

        self.assertIn('thread', self.proxy.idle.sleeping)
        self.proxy.receive('server', json.dumps({'id': request_id, 'result': {}}).encode())
        self.client.send.assert_not_called()
        self.proxy.idle.request = Mock(return_value={})
        self.send_client({'id': 99, 'method': 'turn/start', 'params': {'threadId': 'thread'}})
        self.proxy.inspect_idle()
        request = json.loads(self.server.send.call_args.args[0])
        self.assertEqual((request['method'], request['params']), ('thread/resume', {
            'threadId': 'thread', 'excludeTurns': True}))
        self.proxy.pending[request['id']].put({'result': {}})
        self.proxy.inspect_idle()
        self.assertEqual(json.loads(self.server.send.call_args.args[0])['id'], 99)

    def test_many_small_notifications_within_the_byte_budget_keep_the_connection(self):
        """TUI가 잠시 못 읽는 동안 작은 알림이 4,096개를 넘게 쌓여도 바이트 예산 안이면 끊지 않는다."""
        outgoing = ForwardQueue(self.proxy.request_byte_limit // 2)
        payload = json.dumps({'method': 'item/agentMessage/delta', 'params': {'threadId': 'thread',
                                                                              'delta': 'x' * 200}}).encode()

        for _ in range(12000):
            outgoing.put_nowait(('client', payload))

        self.assertEqual(outgoing.qsize(), 12000)

    def test_output_is_written_by_the_relaying_thread_while_the_writer_is_idle(self):
        """송신 대기열이 비어 있으면 메시지를 전달하는 스레드가 send_now로 바로 써 송신 스레드를 깨우지 않는다
        (12-01 점검 P-089)."""
        self.proxy.writers['server'] = ForwardQueue(self.proxy.request_byte_limit // 2)
        request = {'id': 1, 'method': 'thread/read', 'params': {'threadId': 'thread'}}

        self.send_client(request)

        self.assertEqual(json.loads(self.server.send_now.call_args.args[0]), request)
        self.assertTrue(self.proxy.writers['server'].empty())

    def test_output_behind_a_message_waiting_for_room_keeps_its_order(self):
        """자리가 없어 송신 스레드에 넘긴 메시지가 남아 있으면 뒤 메시지는 자리가 생겨도 바로 쓰지 않고 그 뒤에 줄을 세운다."""
        self.proxy.writers['server'] = ForwardQueue(self.proxy.request_byte_limit // 2)
        self.server.send_now.side_effect = [BlockingIOError, None]

        for request_id in (1, 2):
            self.send_client({'id': request_id, 'method': 'thread/read', 'params': {'threadId': 'thread'}})

        queued = [json.loads(payload)['id'] for _, payload in self.proxy.writers['server'].queue]
        self.assertEqual(queued, [1, 2])
        self.assertEqual(self.server.send_now.call_count, 1)

    def test_failed_direct_write_closes_both_connections_like_the_writer(self):
        """바로 쓰다 연결이 끊기면 송신 스레드가 실패했을 때처럼 두 연결을 닫는다."""
        self.proxy.writers['server'] = ForwardQueue(self.proxy.request_byte_limit // 2)
        self.server.send_now.side_effect = BrokenPipeError

        self.send_client({'id': 1, 'method': 'thread/read', 'params': {'threadId': 'thread'}})

        self.client.close.assert_called()
        self.server.close.assert_called()

    def test_slow_consumer_disconnects_at_byte_budget_without_blocking_reader(self):
        """터미널이 읽지 않아 송신 대기열이 byte 상한에 닿으면 종료하며 내부 RPC reader를 막지 않는다."""
        outgoing = ForwardQueue(100)
        self.proxy.writers['client'] = outgoing
        self.client.send_now.side_effect = BlockingIOError
        payload = json.dumps({'method': 'fixture', 'params': {'data': 'x' * 35}}).encode()
        self.server.messages.return_value = iter([payload, payload])

        self.proxy.read('server', self.server)

        self.client.close.assert_called()
        self.server.close.assert_called()
        self.assertLessEqual(outgoing.queued_bytes, 100)

    def test_forwarded_bytes_release_queue_budget_and_internal_replies_bypass_it(self):
        """송신 스레드가 꺼낸 payload의 예산을 반환하고 내부 응답은 가득 찬 송신 대기열을 거치지 않는다."""
        outgoing = ForwardQueue(100)
        self.proxy.writers['client'] = outgoing
        self.client.send_now.side_effect = BlockingIOError
        self.proxy.receive('server', b'{"method":"fixture","params":{}}')
        outgoing.get_nowait()
        self.assertEqual(outgoing.queued_bytes, 0)
        response = queue.Queue(maxsize=1)
        self.proxy.pending['internal'] = response
        outgoing.max_bytes = 1

        self.proxy.receive('server', b'{"id":"internal","result":{}}')

        self.assertEqual(response.get_nowait()['result'], {})

    def test_failed_wake_rejects_before_forwarding_user_input(self):
        """resume 실패는 제출 전 거절로 반환하여 TUI가 입력을 composer에 복원하게 한다."""
        self.proxy.idle.sleeping.add("thread")
        self.proxy.idle.request = Mock(side_effect=UsageUnavailable("fixture"))

        self.send_client({"id": 3, "method": "turn/start", "params": {"threadId": "thread"}})

        self.proxy.inspect_idle()
        request = json.loads(self.server.send.call_args.args[0])
        self.assertEqual(request['method'], 'thread/resume')
        self.proxy.pending[request['id']].put({'error': {'message': 'unavailable'}})
        self.proxy.inspect_idle()
        self.assertEqual(self.server.send.call_count, 1)
        self.assertEqual(json.loads(self.client.send.call_args.args[0])["error"]["code"], -32600)

    def test_two_sleeping_roots_resume_independently(self):
        self.proxy.idle.track({'thread': {'id': 'second', 'ephemeral': False}}, {}, 0)
        self.proxy.idle.sleeping.update(('thread', 'second'))
        for key, owner in enumerate(('thread', 'second')):
            self.send_client({'id': key, 'method': 'turn/start', 'params': {'threadId': owner}})
        self.proxy.inspect_idle()
        request_id, _ = self.proxy.wake_requests['second']
        self.proxy.pending[request_id].put({'result': {}})
        self.proxy.inspect_idle()
        ids = [json.loads(call.args[0])['id'] for call in self.server.send.call_args_list]
        self.assertIn(1, ids)
        self.assertNotIn(0, ids)

    def test_switcher_receives_drain_reason_through_routing(self):
        raw = json.dumps({'id': 42, 'error': {'data': {'reason': 'serverShuttingDown'}}}).encode()
        with patch.object(self.proxy, 'report_drain') as report:
            self.proxy.receive('server', raw)
        report.assert_called_once()

    def test_retracking_child_preserves_realtime_and_environment(self):
        self.proxy.idle.realtime.add('thread')
        self.send_server({'method': 'thread/environment/connected', 'params': {'threadId': 'thread'}})
        self.proxy.idle.track({'thread': {'id': 'thread', 'ephemeral': False}}, {}, 1)
        self.assertTrue(self.proxy.idle.environments['thread'])
        self.assertIn('thread', self.proxy.idle.realtime)
        self.send_server({'method': 'thread/environment/disconnected', 'params': {'threadId': 'thread'}})
        self.assertFalse(self.proxy.idle.environments['thread'])

    def test_settings_changed_by_another_connection_keep_current_runtime(self):
        """실제로 변경된 sticky 설정은 이전 start params로 덮어쓰지 않는다."""
        self.send_server({"method": "thread/settings/updated", "params": {"threadId": "thread"}})

        self.assertTrue(self.proxy.idle.threads["thread"]["blocked"])

    def test_resolved_server_request_does_not_keep_connection_busy(self):
        """다른 연결이 해결한 승인도 pending 목록에서 제거한다."""
        self.send_server({"id": 8, "method": "item/commandExecution/requestApproval", "params": {}})

        self.send_server({"method": "serverRequest/resolved", "params": {"requestId": 8}})

        self.assertFalse(self.proxy.server_requests)

    def test_owner_restart_reattaches_sleeping_child_before_unload_grace_expires(self):
        """owner가 다시 실행한 자식은 status 알림에서 실제로 resume하여 후속 background 작업을 보존한다."""
        self.proxy.idle.track({"thread": {"id": "child", "ephemeral": False, "parentThreadId": "thread"}}, {}, now=0)
        self.proxy.idle.sleeping.add("child")
        self.proxy.initialized = True
        self.proxy.idle.request = Mock(side_effect=AssertionError('blocking wake'))

        self.send_server({"method": "thread/status/changed", "params": {
            "threadId": "child", "status": {"type": "active"},
        }})

        self.proxy.inspect_idle()
        request = json.loads(self.server.send.call_args.args[0])
        self.assertEqual(request['method'], 'thread/resume')
        self.assertEqual(request['params'], {'threadId': 'child', 'excludeTurns': True})
        self.send_client({'id': 40, 'method': 'turn/start', 'params': {'threadId': 'child'}})
        self.send_client({'id': 41, 'method': 'thread/read', 'params': {'threadId': 'thread'}})
        self.assertEqual(json.loads(self.server.send.call_args.args[0])['id'], 41)
        self.send_server({'method': 'turn/started', 'params': {'threadId': 'child'}})
        self.send_client({'id': 42, 'method': 'turn/steer', 'params': {'threadId': 'child'}})

        self.proxy.pending[request['id']].put({'result': {}})
        self.proxy.inspect_idle()

        self.assertNotIn("child", self.proxy.idle.sleeping)
        order = [json.loads(call.args[0]).get('id') for call in self.server.send.call_args_list]
        self.assertEqual([key for key in order if key in (40, 42)], [40, 42])

    def test_known_child_wake_keeps_the_live_forwarder_responsive(self):
        """자식 resume 응답이 없어도 실제 전달 루프는 다른 대화의 입력을 전달한다."""
        client, server = Transport(), Transport()
        proxy = Proxy(client, server, 900, NO_SWITCH)
        proxy.initialized = True
        # 마지막 활동을 지금으로 둔다. 0으로 두면 주 루프가 시작하자마자 이 대화의 유휴 검사(thread/read)를 보내
        # resume과 순서를 다툰다(주 루프는 할 일이 생긴 때 바로 깬다).
        proxy.idle.track({'thread': {'id': 'child', 'ephemeral': False,
                                    'parentThreadId': 'parent'}}, {}, time.monotonic())
        proxy.idle.sleeping.add('child')
        worker = threading.Thread(target=proxy.run, daemon=True)
        worker.start()
        try:
            server.incoming.put(json.dumps({'method': 'thread/status/changed', 'params': {
                'threadId': 'child', 'status': {'type': 'active'}}}).encode())
            resume = json.loads(server.outgoing.get(timeout=2))
            self.assertEqual(resume['method'], 'thread/resume')
            payload = b'{"id":42,"method":"turn/start","params":{"threadId":"other"}}'
            client.incoming.put(payload)
            self.assertEqual(server.outgoing.get(timeout=1), payload)
        finally:
            proxy.close()
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive())

    def test_failed_auto_wake_reports_unsent_input_and_retries_only_resume(self):
        """자동 재구독 실패는 보류한 입력에 오류를 돌려주며 입력 자체를 재전송하지 않는다."""
        self.proxy.initialized = True
        self.proxy.idle.track({'thread': {'id': 'child', 'ephemeral': False,
                                        'parentThreadId': 'thread'}}, {}, 0)
        self.proxy.idle.sleeping.add('child')
        self.send_server({'method': 'thread/status/changed', 'params': {
            'threadId': 'child', 'status': {'type': 'active'}}})
        self.proxy.inspect_idle()
        self.send_client({'id': 42, 'method': 'turn/start', 'params': {'threadId': 'child'}})
        request_id, _ = self.proxy.wake_requests['child']
        self.proxy.wake_requests['child'] = (request_id, 0)

        self.proxy.inspect_idle()

        response = json.loads(self.client.send.call_args.args[0])
        self.assertEqual(response['id'], 42)
        self.assertIn('error', response)
        self.assertFalse(self.proxy.deferred)
        self.proxy.wakeups['child'] = 0
        self.proxy.inspect_idle()
        request = json.loads(self.server.send.call_args.args[0])
        self.assertEqual(request['method'], 'thread/resume')
        self.proxy.pending[request['id']].put({'result': {}})
        self.proxy.inspect_idle()
        self.assertNotIn(42, [json.loads(call.args[0]).get('id')
                              for call in self.server.send.call_args_list])

    def test_intentional_unload_never_delivers_tui_exit_notification(self):
        """의도적인 unload의 thread/closed를 TUI에 보내지 않아 입력 초안을 보존한다."""
        self.proxy.idle.sleeping.add("thread")
        self.server.messages.return_value = iter([
            json.dumps({"method": "thread/closed", "params": {"threadId": "thread"}}).encode(),
        ])

        self.proxy.read("server", self.server)

        self.client.send.assert_not_called()


class MaintenanceScheduleTest(unittest.TestCase):
    """주 루프는 1초 점검 없이 maintenance_due()가 정한 시각이나 응답 같은 깨움이 왔을 때만 inspect_idle()을 부른다. 그래서
    inspect_idle()과 advance_wakes()가 시각에 따라 하는 일은 maintenance_due()에도 그 시각이 있어야 일어난다. 가짜 시계로
    주 루프를 흉내 내 할 일마다 그 시각에 일어나는지 본다(12-07 3회차 리뷰 SD1)."""

    def setUp(self):
        self.now = 1000.0
        clock = patch('idle.time.monotonic', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.client, self.server = Mock(), Mock()
        self.proxy = Proxy(self.client, self.server, 10, NO_SWITCH)
        self.proxy.initialized = True

    def requests(self, method):
        sent = [json.loads(call.args[0]) for call in self.server.send.call_args_list]
        return [message for message in sent if message.get('method') == method]

    def run_main_loop(self, until, answer=lambda: False, limit=100):
        """응답을 넣었으면(answer()가 참) 바로, 아니면 maintenance_due()의 시각으로 시계를 옮겨 inspect_idle()을 부른다."""
        for _ in range(limit):
            if until():
                return
            if not answer():
                due = self.proxy.maintenance_due()
                self.assertLess(due, math.inf, 'the main loop would sleep with work left')
                self.now = max(self.now, due)
            self.proxy.inspect_idle()
        self.fail('the main loop did not reach the expected state')

    def test_unanswered_terminal_resume_ends_the_connection_at_its_deadline(self):
        self.proxy.idle.track({'thread': {'id': 'thread', 'ephemeral': False}}, {}, self.now)
        self.proxy.idle.sleeping.add('thread')
        self.proxy.receive('client', b'{"id":5,"method":"thread/resume","params":{"threadId":"thread"}}')

        with self.assertRaisesRegex(OSError, 'No response to the terminal resume request'):
            self.run_main_loop(lambda: False)

        self.assertEqual(self.now, 1120)

    def test_unanswered_idle_check_gives_up_at_its_deadline_and_checks_again_later(self):
        self.proxy.idle.track({'thread': {'id': 'thread', 'ephemeral': False}}, {}, self.now)

        self.run_main_loop(lambda: len(self.requests('thread/read')) == 2)

        self.assertEqual(self.now, 1000 + 10 + 30 + 10)

    def test_input_behind_an_unanswered_unsubscribe_ends_the_connection_at_its_deadline(self):
        self.run_until_unsubscribe()
        self.now += 10
        self.proxy.receive('client', b'{"id":7,"method":"turn/start","params":{"threadId":"thread"}}')

        with self.assertRaisesRegex(OSError, 'Subscription order is unknown'):
            self.run_main_loop(lambda: False)

        self.assertEqual(self.now, 1040)

    def test_wake_held_by_an_unsubscribe_is_sent_a_second_after_the_unsubscribe_ends(self):
        unsubscribe = self.run_until_unsubscribe()
        self.proxy.receive('server', json.dumps({'method': 'thread/status/changed', 'params': {
            'threadId': 'thread', 'status': {'type': 'active'}}}).encode())
        self.proxy.pending[unsubscribe['id']].put({'result': {}})
        self.proxy.inspect_idle()

        self.run_main_loop(lambda: self.requests('thread/resume'))

        self.assertEqual(self.now, 1000 + RECHECK_SECONDS)

    def run_until_unsubscribe(self):
        """오래 쉰 대화 하나를 유휴 반환(thread/unsubscribe) 요청까지 진행하고 그 요청을 돌려준다."""
        self.proxy.idle.track({'thread': {'id': 'thread', 'ephemeral': False}}, {}, self.now - 10)
        answers = Server()

        def answer():
            if (self.proxy.check_id is None or self.proxy.check_method == 'thread/unsubscribe'
                    or self.proxy.pending[self.proxy.check_id].qsize()):
                return False
            result = answers.request(self.proxy.check_method, self.proxy.check_params)
            self.proxy.pending[self.proxy.check_id].put({'result': result})
            return True

        self.run_main_loop(lambda: self.requests('thread/unsubscribe'), answer)
        return self.requests('thread/unsubscribe')[0]

    def test_busy_thread_is_checked_again_a_second_later_even_with_no_rest_time(self):
        """쉼 기준이 0초여도 바쁜 대화는 쉬지 않고 다시 묻지 않는다. 앞 점검을 시작하고 1초 뒤에 다시 본다."""
        self.proxy = Proxy(self.client, self.server, 0, NO_SWITCH)
        self.proxy.initialized = True
        self.proxy.idle.track({'thread': {'id': 'thread', 'ephemeral': False}}, {}, self.now)

        def answer():
            if self.proxy.check_id is None or self.proxy.pending[self.proxy.check_id].qsize():
                return False
            busy = {'thread': {'status': {'type': 'active'}, 'ephemeral': False}}
            self.proxy.pending[self.proxy.check_id].put({'result': busy})
            return True

        self.run_main_loop(lambda: len(self.requests('thread/read')) == 2, answer)

        self.assertEqual(self.now, 1000 + RECHECK_SECONDS)

    def test_unanswered_wake_resume_is_sent_again_after_its_deadline(self):
        self.proxy.idle.track({'thread': {'id': 'thread', 'ephemeral': False}}, {}, self.now)
        self.proxy.idle.preserve('thread')
        self.proxy.idle.sleeping.add('thread')
        self.proxy.receive('client', b'{"id":7,"method":"turn/start","params":{"threadId":"thread"}}')

        self.run_main_loop(lambda: len(self.requests('thread/resume')) == 2)

        self.assertEqual(self.now, 1000 + WAKE_RETRY_SECONDS + 5)

    def test_failed_lookup_of_a_new_thread_is_retried_five_seconds_later(self):
        self.proxy.receive('server', json.dumps({'method': 'thread/status/changed', 'params': {
            'threadId': 'other', 'status': {'type': 'active'}}}).encode())

        def answer():
            if len(self.requests('thread/read')) != 1 or self.proxy.check_id is None:
                return False
            self.proxy.pending[self.proxy.check_id].put({'error': {'message': 'unavailable'}})
            return True

        self.run_main_loop(lambda: len(self.requests('thread/read')) == 2, answer)

        self.assertEqual(self.now, 1005)


class SwitchGateTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.gate = Path(folder.name) / base.SWITCH_GATE
        self.client, self.server = Mock(), Mock()
        self.proxy = Proxy(self.client, self.server, 10, self.gate)

    def mark_switch(self, pid, expires_at):
        base.save({'pid': pid, 'expires_at': expires_at}, self.gate)

    def admit(self, message):
        self.proxy.admit_client(message, json.dumps(message).encode())

    def forwarded(self):
        return [json.loads(call.args[0]) for call in self.server.send.call_args_list]

    def test_new_turn_and_later_messages_wait_for_the_switch_and_keep_their_order(self):
        """감독이 계정을 바꾸는 동안 온 turn/start와 그 뒤 터미널 메시지는 서버로 보내지 않다가 표시가 사라지면 받은 순서대로
        보낸다. 그동안 서버 메시지는 터미널로 간다."""
        self.mark_switch(os.getpid(), time.time() + 10)
        start = {'id': 1, 'method': 'turn/start', 'params': {'threadId': 'thread', 'input': []}}
        read = {'id': 2, 'method': 'thread/read', 'params': {'threadId': 'other'}}
        notice = {'method': 'thread/status/changed', 'params': {'threadId': 'other', 'status': {'type': 'idle'}}}

        self.admit(start)
        self.admit(read)
        self.proxy.forward_server(notice, json.dumps(notice).encode())
        self.proxy.release_held()
        during_switch = self.forwarded()
        self.gate.unlink()
        self.proxy.release_held()

        self.assertEqual(during_switch, [])
        self.assertEqual(json.loads(self.client.send.call_args.args[0]), notice)
        self.assertEqual(self.forwarded(), [start, read])

    def test_an_expired_mark_or_a_gone_supervisor_sends_held_messages(self):
        """표시가 만료됐거나 표시를 쓴 감독 프로세스가 없으면 붙잡은 turn/start를 보낸다."""
        finished = subprocess.Popen(['/usr/bin/true'])
        finished.wait()
        for request_id, (pid, expires_at) in enumerate(((os.getpid(), time.time() - 1),
                                                        (finished.pid, time.time() + 10))):
            with self.subTest(pid=pid):
                self.server.reset_mock()
                self.mark_switch(os.getpid(), time.time() + 10)
                start = {'id': request_id, 'method': 'turn/start', 'params': {'threadId': 'thread', 'input': []}}
                self.admit(start)
                self.mark_switch(pid, expires_at)

                self.proxy.release_held()

                self.assertEqual(self.forwarded(), [start])

    def test_held_messages_go_after_the_longest_hold_even_with_a_live_mark(self):
        """표시가 남아 있고 감독이 살아 있어도 붙잡은 지 SWITCH_HOLD_SECONDS가 지나면 보낸다."""
        self.mark_switch(os.getpid(), time.time() + 60)
        start = {'id': 1, 'method': 'turn/start', 'params': {'threadId': 'thread', 'input': []}}
        self.admit(start)

        with patch('idle.time.monotonic', return_value=time.monotonic() + base.SWITCH_HOLD_SECONDS):
            self.proxy.release_held()

        self.assertEqual(self.forwarded(), [start])

    def test_a_switch_waiting_on_slow_server_requests_holds_new_turns_until_it_ends(self):
        """감독의 전환이 로그인, 사용량 확인, 계정 확인에서 각각 30초 제한까지 기다려도 터미널 중계기는 그동안 새
        turn/start를 붙잡고 있다가 전환이 끝나면 보낸다."""
        supervisor = Runtime({}, home=self.gate.parent)
        start = {'id': 1, 'method': 'turn/start', 'params': {'threadId': 'thread', 'input': []}}

        with supervisor.hold_new_turns():
            self.admit(start)
            with patch('idle.time.time', return_value=time.time() + 90), \
                    patch('idle.time.monotonic', return_value=time.monotonic() + 90):
                self.proxy.release_held()
            during_switch = self.forwarded()
        self.proxy.release_held()

        self.assertEqual(during_switch, [])
        self.assertEqual(self.forwarded(), [start])

    def test_without_a_mark_a_new_turn_goes_to_the_server_at_once(self):
        start = {'id': 1, 'method': 'turn/start', 'params': {'threadId': 'thread', 'input': []}}

        self.admit(start)

        self.assertEqual(self.forwarded(), [start])

    def test_requests_that_start_no_model_work_pass_during_a_switch(self):
        """전환 중이어도 붙잡은 메시지가 없으면 모델 호출을 시작하지 않는 요청은 바로 보낸다."""
        self.mark_switch(os.getpid(), time.time() + 10)
        read = {'id': 2, 'method': 'thread/read', 'params': {'threadId': 'thread'}}

        self.admit(read)

        self.assertEqual(self.forwarded(), [read])


if __name__ == "__main__":
    unittest.main()
