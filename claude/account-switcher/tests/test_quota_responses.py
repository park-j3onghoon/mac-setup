from http.client import IncompleteRead
import unittest
from unittest.mock import patch

from api import Anthropic, ApiError, model_family, parse_usage, unrecognized_windows, window_model
from helpers import FakeConnection, FakeResponse
from switchcore.policy import PriorityPolicy
from switchcore.quota import Usage, Window


class MetadataRegressionTests(unittest.TestCase):
    def test_new_session_and_weekly_windows_both_bind_alongside_legacy_windows(self):
        response = {'five_hour': {'utilization': 5}, 'limits': [
            {'kind': 'session', 'percent': 100}, {'kind': 'weekly_all', 'percent': 35}]}
        reading = parse_usage(response, 1000)
        self.assertFalse(PriorityPolicy(90, 60).available(reading, 1000))
        self.assertEqual(len({window.name for window in reading.windows}), 2)

    def test_weekly_only_plan_is_verified_without_a_five_hour_window(self):
        """5시간 한도가 없는 주간 전용 요금제(five_hour가 null)도 주간 창이 있으면 확인된 사용량이다."""
        response = {'five_hour': None, 'seven_day': {'utilization': 44, 'resets_at': 4000},
                    'limits': [{'kind': 'weekly_scoped', 'percent': 0, 'scope': {'model': 'x'}, 'resets_at': 4000}]}

        reading = parse_usage(response, 1000)

        self.assertTrue(PriorityPolicy(90, 60).available(reading, 1000))
        self.assertEqual([w.name for w in reading.windows], ['seven_day', '{"model": "x"}'])

    def test_limits_this_code_does_not_know_yet_still_bind(self):
        """새 seven_day_* 키나 모르는 limits kind도 사용률이 오면 창으로 넣고 locked_reason이면 막힘으로 보며, 그 이름을 따로 알린다."""
        response = {'five_hour': {'utilization': 10}, 'seven_day': {'utilization': 40},
                    'seven_day_newmodel': {'utilization': 100, 'locked_reason': 'quota_locked'},
                    'seven_day_breakdown': {'as_of': '2033-05-18', 'rows': []},
                    'limits': [{'kind': 'monthly_scoped', 'percent': 30, 'locked_reason': 'quota_locked',
                                'scope': {'model': 'x'}}, {'kind': 'future_info', 'percent': None}]}

        reading = parse_usage(response, 1000)

        self.assertFalse(PriorityPolicy(95, 60).available(reading, 1000))
        self.assertEqual(unrecognized_windows(reading),
                         ['seven_day_newmodel', 'monthly_scoped:{"model": "x"}'])

    def test_only_a_limit_on_one_model_names_its_model(self):
        """옛 seven_day_opus와 scope에 모델만 있는 weekly_scoped 한도만 그 모델 이름을 낸다. 전체 한도, surface 한도,
        다른 kind의 한도, 이름을 모르는 seven_day_* 한도와 형식을 모르는 id나 표시 이름은 None이라 기본 모델과
        관계없이 판단에 든다(Fable-Lite는 Fable이 아니다)."""
        response = {'five_hour': {'utilization': 1}, 'seven_day': {'utilization': 2},
                    'seven_day_opus': {'utilization': 3}, 'seven_day_oauth_apps': {'utilization': 4},
                    'seven_day_haiku': {'utilization': 9},
                    'limits': [
                        {'kind': 'weekly_scoped', 'percent': 100,
                         'scope': {'model': {'display_name': 'Fable', 'id': None}, 'surface': None}},
                        {'kind': 'weekly_scoped', 'percent': 5,
                         'scope': {'model': {'display_name': 'Sonnet', 'id': 'claude-sonnet-5-5'}}},
                        {'kind': 'weekly_scoped', 'percent': 10,
                         'scope': {'model': {'display_name': 'Sonnet', 'id': 'claude-3-5-sonnet-20241022'}}},
                        {'kind': 'weekly_scoped', 'percent': 6,
                         'scope': {'model': {'display_name': 'Haiku', 'id': None}, 'surface': 'claude_code'}},
                        {'kind': 'weekly_scoped', 'percent': 7,
                         'scope': {'model': {'display_name': 'Opus 5.5'}}},
                        {'kind': 'weekly_scoped', 'percent': 11,
                         'scope': {'model': {'display_name': 'Fable-Lite', 'id': None}}},
                        {'kind': 'monthly_scoped', 'percent': 8,
                         'scope': {'model': {'display_name': 'Fable'}}}]}

        reading = parse_usage(response, 1000)

        self.assertEqual([window_model(w.name) for w in reading.windows],
                         [None, None, 'opus', None, None, 'fable', 'sonnet', None, None, None, None, None])

    def test_a_model_setting_names_a_model_only_when_it_picks_one(self):
        """기본 모델 설정은 별칭, [1m] 별칭, 모델 ID일 때만 모델 이름이 된다. 계정이나 모드로 모델을 고르는
        default, best, opusplan과 설정이 없을 때는 None이다(Claude Code 2.1.337 별칭 목록)."""
        cases = {'opus': 'opus', 'fable[1m]': 'fable', 'claude-opus-5-5': 'opus', 'default': None,
                 'best': None, 'opusplan': None, None: None}

        self.assertEqual({setting: model_family(setting) for setting in cases}, cases)

    def test_server_backoff_is_a_lower_bound(self):
        api = Anthropic()
        limited = FakeConnection(FakeResponse(429, b'', {'Retry-After': '7200'}))
        with patch.object(api, 'connect', return_value=limited), self.assertRaises(ApiError) as raised:
            api.request('https://api.anthropic.com/fixture')
        self.assertGreaterEqual(raised.exception.retry_after, 7200)

    def test_interrupted_chunked_transfer_is_a_metadata_error(self):
        api = Anthropic()
        interrupted = FakeConnection(FakeResponse(error=IncompleteRead(b'')))
        with patch.object(api, 'connect', return_value=interrupted), self.assertRaises(ApiError):
            api.request('https://api.anthropic.com/fixture')

    def test_polling_does_not_slow_as_the_threshold_approaches(self):
        policy = PriorityPolicy(90, 300)
        intervals = [policy.poll_seconds(Usage(1000, (Window('five_hour', p, None),)))
                     for p in (55, 75, 85, 86, 90)]
        self.assertEqual(intervals, sorted(intervals, reverse=True))
