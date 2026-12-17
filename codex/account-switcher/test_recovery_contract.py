import json
import tempfile
import threading
import time
import unittest
from test_profiles import use_test_subscriptions as setUpModule
from pathlib import Path
from unittest.mock import Mock, patch

from idle import Proxy, diff_route, routing
from policy import UsageUnavailable, utilization
from profiles import Profile
from rpc import RpcNotSent
from runtime import Runtime
from state import load, poll_delay, record
from test_idle import NO_SWITCH
from test_rpc import connect


class RecoveryContract(unittest.TestCase):
    def test_switcher_recovers_its_missing_bearer_followup_after_login(self):
        missing_auth = {
            'codexErrorInfo': {'httpConnectionFailed': {'httpStatusCode': 401}},
            'message': 'unexpected status 401 Unauthorized: Missing bearer or basic authentication in header, '
                       'url: https://api.openai.com/v1/responses, request id: fixture',
        }
        turns = [{'id': 'original', 'status': 'failed', 'error': {'codexErrorInfo': 'usageLimitExceeded'}}]
        account = {'accountId': 'personal-id', 'rateLimits': {'primary': {'usedPercent': 5}}}
        server = Mock()
        starts = []

        def request(method, params=None, **kwargs):
            if method == 'thread/read':
                return {'thread': {'status': {'type': 'systemError'}}}
            if method == 'thread/turns/list':
                return {'data': turns[:params['limit']]}
            if method == 'thread/queue/list':
                return {'data': []}
            if method == 'thread/goal/get':
                return {'goal': None}
            if method == 'account/rateLimits/read':
                return account
            self.assertEqual(method, 'turn/start')
            starts.append(params['threadId'])
            turn = {'id': f'followup-{len(starts)}', 'status': 'failed', 'error': missing_auth}
            turns.insert(0, turn)
            return {'turn': turn}

        server.request.side_effect = request
        with tempfile.TemporaryDirectory() as temp:
            profiles = {'personal': Mock(account_id='personal-id')}

            def supervisor():
                runtime = Runtime(profiles, temp)
                runtime.active = 'personal'
                runtime.continuation_path = Path(temp) / 'continuation-receipts.json'
                runtime.load_continuations()
                return runtime

            supervisor().continue_thread('thread', server)
            self.assertEqual(starts, ['thread'])
            runtime = supervisor()
            # Power loss after saving the acknowledgement but before clearing the original send receipt.
            runtime.uncertain_continuations['thread'] = 'original'
            runtime.store_continuations()
            runtime = supervisor()
            account['accountId'] = 'different-id'
            runtime.continue_thread('thread', server)
            account.update(accountId='personal-id', ordinaryUsageAllowed=False)
            runtime.continue_thread('thread', server)
            self.assertEqual(starts, ['thread'])
            account['ordinaryUsageAllowed'] = True

            def login_changed(method, params=None, **kwargs):
                result = request(method, params, **kwargs)
                if method == 'account/rateLimits/read':
                    runtime.activity('account/updated', {})
                return result

            server.request.side_effect = login_changed
            runtime.continue_thread('thread', server)
            self.assertEqual(starts, ['thread'])
            self.assertTrue(runtime.take_limit_failure())
            server.request.side_effect = request
            runtime.continue_thread('thread', server)
            self.assertEqual(starts, ['thread', 'thread'])
            supervisor().continue_thread('thread', server)
            self.assertEqual(starts, ['thread', 'thread'])
            turns[:] = [dict(turns[0], id='user-turn'), turns[-1]]
            runtime = supervisor()
            runtime.uncertain_continuations['thread'] = 'original'
            runtime.store_continuations()
            for _ in range(2):
                supervisor().continue_thread('thread', server)
            self.assertEqual(starts, ['thread', 'thread'])

    def test_missing_bearer_in_foreground_requests_recheck_and_forwards_original_error(self):
        detail = ('unexpected status 401 Unauthorized: Missing bearer or basic authentication in header, '
                  'url: https://api.openai.com/v1/responses')
        for message, code, size, expected in ((detail, 401, 0, True), (detail, 401, 65536, True),
                                              (detail + '-other', 401, 0, False), (detail, 403, 0, False),
                                              ('Invalid API key', 401, 0, False)):
            with self.subTest(message=message, code=code, size=size), tempfile.TemporaryDirectory() as temp:
                turn = {'items': ['x' * size], 'status': 'failed', 'error': {'message': message,
                        'codexErrorInfo': {'httpConnectionFailed': {'httpStatusCode': code}}}}
                params = {'threadId': 'thread', 'turn': turn}
                event = json.dumps({'method': 'turn/completed', 'params': params}, separators=(',', ':')).encode()
                client = Mock()
                proxy = Proxy(client, Mock(), 60, NO_SWITCH)
                with patch('idle.RUNTIME', Path(temp)):
                    proxy.receive('server', event)
                client.send.assert_called_once_with(event)
                self.assertEqual((Path(temp) / 'usage-request.json').exists(), expected)
                runtime = Runtime({}, temp)
                runtime.activity('turn/completed', params)
                self.assertEqual(runtime.take_limit_failure(), expected)

    def test_stale_pct_is_not_used_for_retry_but_known_reset_is(self):
        old = {'company': {'used_percent': 7, 'windows': {'primary': {'resets_at': 105}}}}
        self.assertEqual(poll_delay({}, 'company', now=100, history=old), 6)
        self.assertEqual(poll_delay({}, 'company', now=200, history=old), 60)

    def test_usage_permission_and_missing_window_survive_partial_responses(self):
        before = {'ordinary_usage_allowed': False, 'windows': {'secondary': {'resets_at': 100}}}
        middle = record(before, {'observed_at': 105, 'windows': {}, 'used_percent': 2})
        self.assertEqual(middle['used_percent'], 100)
        after = record(middle, {'observed_at': 110, 'ordinary_usage_allowed': True,
                                'windows': {'secondary': {'resets_at': 200}}, 'used_percent': 3})
        self.assertEqual(after['windows']['secondary']['previous_resets_at'], 100)
        self.assertEqual(after['used_percent'], 3)
        with self.assertRaises(UsageUnavailable):
            utilization({'rateLimits': {'limitId': 'code-review', 'primary': {'usedPercent': 0}}})

    def test_omitted_binding_window_remains_until_reset(self):
        previous = {'windows': {'secondary': {'used_percent': 100, 'resets_at': 110}}}
        fresh = lambda at: {'observed_at': at, 'windows': {}, 'used_percent': 2}
        self.assertEqual(record(previous, fresh(100))['used_percent'], 100)
        self.assertEqual(record(previous, fresh(111))['used_percent'], 2)

    def test_omitted_window_without_a_known_reset_is_not_held(self):
        """초기화 시각을 모르는 창이 응답에서 빠지면 그 사용률을 붙잡지 않는다. 붙잡으면 그 계정은 영영 기준 이상이다."""
        previous = {'windows': {'individual': {'used_percent': 100, 'resets_at': None}}}

        current = record(previous, {'observed_at': 100, 'windows': {}, 'used_percent': 2})

        self.assertEqual(current['used_percent'], 2)

    def test_older_concurrent_allowed_sample_does_not_replace_denial(self):
        previous = {'observed_at': 103, 'ordinary_usage_allowed': False, 'windows': {}, 'used_percent': 100}
        current = {'observed_at': 101, 'ordinary_usage_allowed': True, 'windows': {}, 'used_percent': 2}
        merged = record(previous, current)
        self.assertFalse(merged['ordinary_usage_allowed'])
        self.assertEqual((merged['observed_at'], merged['used_percent']), (103, 100))

    def test_refresh_success_with_expired_token_backs_off(self):
        get = lambda _: {'expires': 0, 'chatgptAccountId': 'one', 'accessToken': 'test'}
        with patch('profiles.credentials', side_effect=get):
            profile = Profile('company', Path('/fixture'))
            profile.client = Mock(closed=False)
            for _ in range(2):
                with self.assertRaises(UsageUnavailable):
                    profile.tokens()
            profile.client.request.assert_called_once()

    def test_non_object_state_is_recoverable(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'state.json'
            path.write_text('null')
            self.assertEqual(load(path), {})

    def test_full_duplex_rpc_cancels_cooperative_handler(self):
        rpc, transport = connect()
        entered, ended = threading.Event(), threading.Event()
        def handler(params, *, cancel):
            entered.set()
            if cancel.wait(2):
                ended.set()
            return {}
        rpc.handlers = {'fixture': handler}
        transport.incoming.put(b'{"id":99,"method":"fixture","params":{}}')
        self.assertTrue(entered.wait(1))
        rpc.close()
        self.assertTrue(ended.is_set())

    def test_partial_send_does_not_become_a_definite_rejection(self):
        rpc, _ = connect()
        self.addCleanup(rpc.close)
        for count in (0, 8):
            with self.subTest(count=count):
                err = ValueError('closed during write')
                err.bytes_written = count
                rpc.closed = False
                with patch.object(rpc.websocket, 'send', side_effect=err), self.assertRaises(UsageUnavailable) as result:
                    rpc.send({'id': 1})
                self.assertEqual(isinstance(result.exception, RpcNotSent), count == 0)

    def test_large_diff_routes_without_decoding_or_modifying_the_payload(self):
        payload = json.dumps({'method': 'turn/diff/updated',
                              'params': {'threadId': 'one', 'diff': 'x"y\\z' * 20000}}).encode()
        proxy = Proxy(Mock(), Mock(), 60, NO_SWITCH)
        with patch('idle.json.loads', side_effect=AssertionError('decoded large diff')), \
                patch.object(proxy, 'forward_server', wraps=proxy.forward_server) as forward:
            proxy.receive('server', payload)
        tag, forwarded = forward.call_args.args
        self.assertEqual(tag['params'], {'threadId': 'one'})
        self.assertIs(forwarded, payload)
        self.assertIs(proxy.client.send.call_args.args[0], payload)
        self.assertIsNone(diff_route(payload[:-1] + b',"id":1}'))

    def test_lockfile_diff_full_of_escaped_quotes_routes_without_walking_it(self):
        """이스케이프 따옴표가 수십만 개인 9 MiB lockfile diff도 본문을 훑지 않고 라우팅한다."""
        diff = '+    "resolved": "https://registry.example/pkg/-/pkg-1.0.0.tgz",\n' * 140000
        for message in ({'method': 'turn/diff/updated', 'params': {'threadId': 'one', 'turnId': 't', 'diff': diff}},
                        {'params': {'diff': diff, 'threadId': 'one'}, 'method': 'turn/diff/updated'}):
            payload = json.dumps(message, separators=(',', ':')).encode()
            with self.subTest(first=next(iter(message))):
                started = time.process_time()
                route = diff_route(payload)
                elapsed = time.process_time() - started

                self.assertEqual(route, {'method': 'turn/diff/updated', 'params': {'threadId': 'one'}})
                self.assertLess(elapsed, .02)

    def test_long_conversation_resume_reply_is_routed_from_its_first_fields(self):
        """긴 대화의 resume 응답은 본문을 해석하지 않고 라우팅해 원문 그대로 전달하고, 그 대화는 보존한다."""
        proxy = Proxy(Mock(), Mock(), 60, NO_SWITCH)
        request = {'id': 7, 'method': 'thread/resume', 'params': {'threadId': 'long'}}
        proxy.forward_client(routing(request, 'client'), json.dumps(request).encode())
        turns = [{'id': f'turn-{n}', 'items': [{'type': 'agentMessage', 'text': 'x' * 2000}]} for n in range(200)]
        payload = json.dumps({'id': 7, 'result': {'thread': {'id': 'long', 'ephemeral': False, 'turns': turns}}},
                             separators=(',', ':')).encode()

        with patch('idle.json.loads', side_effect=AssertionError('decoded a large reply')):
            proxy.receive('server', payload)

        self.assertIs(proxy.client.send.call_args.args[0], payload)
        self.assertTrue(proxy.idle.threads['long']['blocked'])

    def test_large_command_output_event_is_routed_from_its_first_fields(self):
        """큰 명령 출력이 든 item/completed도 앞부분의 method와 threadId만 읽어 라우팅한다."""
        proxy = Proxy(Mock(), Mock(), 60, NO_SWITCH)
        payload = json.dumps({'method': 'item/completed', 'params': {'threadId': 'one', 'turnId': 't', 'item': {
            'type': 'commandExecution', 'aggregatedOutput': 'line\n' * 50000}}}, separators=(',', ':')).encode()

        with patch('idle.json.loads', side_effect=AssertionError('decoded a large event')), \
                patch.object(proxy, 'forward_server', wraps=proxy.forward_server) as forward:
            proxy.receive('server', payload)
        route, forwarded = forward.call_args.args

        self.assertEqual(route, {'method': 'item/completed', 'params': {'threadId': 'one'}})
        self.assertIs(forwarded, payload)
        self.assertIs(proxy.client.send.call_args.args[0], payload)

    def test_explicit_empty_environment_and_late_resume(self):
        proxy = Proxy(Mock(), Mock(), 60, NO_SWITCH)
        def send(side, message):
            getattr(proxy, 'forward_' + side)(routing(message, side), json.dumps(message).encode())
        result = {'thread': {'id': 'one', 'ephemeral': False}}
        send('client', {'id': 1, 'method': 'thread/start', 'params': {'environments': []}})
        send('server', {'id': 1, 'result': result})
        self.assertTrue(proxy.idle.threads['one']['blocked'])
        proxy.idle.sleeping.add('one')
        send('client', {'id': 2, 'method': 'thread/resume', 'params': {'threadId': 'one'}})
        send('server', {'method': 'thread/deleted', 'params': {'threadId': 'one'}})
        send('server', {'id': 2, 'result': result})
        self.assertNotIn('one', proxy.idle.threads)

    def test_receipt_is_written_before_turn_start_and_survives_an_uncertain_send(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = Runtime({}, home=temp)
            runtime.continuation_path = Path(temp) / 'receipts'
            client = Mock()
            def respond(method, params):
                if method == 'thread/read':
                    return {'thread': {'status': {'type': 'idle'}}}
                if method == 'thread/turns/list':
                    return {'data': [{'id': 'failed', 'status': 'failed',
                                      'error': {'codexErrorInfo': 'usageLimitExceeded'}}]}
                if method == 'thread/queue/list':
                    return {'data': []}
                if method == 'thread/goal/get':
                    return {'goal': None}
                self.assertEqual(load(runtime.continuation_path)['one']['turn_id'], 'failed')
                raise UsageUnavailable('reply lost')
            client.request.side_effect = respond
            with self.assertRaises(UsageUnavailable):
                runtime.continue_thread('one', client)
            self.assertEqual(load(runtime.continuation_path)['one']['turn_id'], 'failed')
