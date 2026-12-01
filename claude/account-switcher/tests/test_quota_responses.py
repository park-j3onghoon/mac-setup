from http.client import IncompleteRead
from io import BytesIO
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from api import Anthropic, ApiError, parse_usage, unrecognized_windows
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

    def test_server_backoff_is_a_lower_bound(self):
        api = Anthropic()
        error = HTTPError('fixture', 429, 'retry', {'Retry-After': '7200'}, BytesIO())
        with patch.object(api.opener, 'open', side_effect=error), self.assertRaises(ApiError) as raised:
            api.request('https://api.anthropic.com/fixture')
        self.assertGreaterEqual(raised.exception.retry_after, 7200)

    def test_interrupted_chunked_transfer_is_a_metadata_error(self):
        api = Anthropic()
        response = MagicMock()
        response.__enter__.return_value.read.side_effect = IncompleteRead(b'')
        with patch.object(api.opener, 'open', return_value=response), self.assertRaises(ApiError):
            api.request('https://api.anthropic.com/fixture')

    def test_polling_does_not_slow_as_the_threshold_approaches(self):
        policy = PriorityPolicy(90, 300)
        intervals = [policy.poll_seconds(Usage(1000, (Window('five_hour', p, None),)))
                     for p in (55, 75, 85, 86, 90)]
        self.assertEqual(intervals, sorted(intervals, reverse=True))
