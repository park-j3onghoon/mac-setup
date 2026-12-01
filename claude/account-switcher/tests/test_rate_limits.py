import contextlib
import io
import tempfile
import unittest
from unittest.mock import patch

from api import ApiError
from helpers import NOW, make_app
from switcher import tick_once


class UsageRateLimitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = make_app(temp.name)
        self.usage = self.app.api.usage
        self.limited = True

        def usage(oauth, now):
            if self.limited:
                raise ApiError('usage', 429, 30)
            return self.usage(oauth, now)

        self.app.api.usage = usage

    def waits(self, now):
        return {email: limits['usage'] - now for email, limits in self.app.state.load('api_backoff').items()}

    def test_consecutive_429s_double_the_wait_up_to_the_longest_poll(self):
        """같은 계정의 사용량 조회가 429로 이어지면 다음 조회까지 120, 240, 480초로 늘리고 540초에서 멈춘다."""
        now, waits = NOW, []
        for _ in range(5):
            self.app.tick(apply=True, now=now)
            waits.append(self.waits(now)[self.app.config['primary']])
            now += waits[-1]

        self.assertEqual(waits, [120, 240, 480, 540, 540])
        self.assertEqual(self.waits(now - 540)[self.app.config['fallback']], 540)

    def test_success_keeps_the_accepted_spacing_until_ten_quiet_minutes_pass(self):
        """429 뒤 성공한 조회는 받아들여진 간격(120초)을 지키고, 429 없이 10분이 지나면 원래 간격으로 돌아온다."""
        self.app.tick(apply=True, now=NOW)
        self.limited = False

        self.app.tick(apply=True, now=NOW + 120)
        spaced = self.waits(NOW + 120)
        self.app.tick(apply=True, now=NOW + 600)

        # Only the account in use is read every poll (12-01 P-004); the quiet one keeps its record until read.
        read = self.app.state.load('runtime')['active']
        self.assertEqual(set(spaced.values()), {120})
        self.assertEqual(self.app.state.load('api_backoff')[read], {'usage': NOW + 240, 'usage_since': NOW + 120})

    def test_a_clock_set_back_does_not_lengthen_the_spacing(self):
        """시계를 되돌리면 그 뒤 429 기록은 쌓인 것으로 보지 않는다. 하루 되돌린 뒤의 429도 첫 429처럼 120초만 기다린다."""
        self.app.tick(apply=True, now=NOW)
        earlier = NOW - 86400 + 200

        self.app.tick(apply=True, now=earlier)

        self.assertEqual(self.waits(earlier)[self.app.config['primary']], 120)

    def test_longer_retry_after_still_wins(self):
        """서버가 정한 Retry-After가 늘린 대기보다 길면 그 시각까지 기다린다."""
        self.app.api.usage = lambda oauth, now: (_ for _ in ()).throw(ApiError('usage', 429, 1800))

        self.app.tick(apply=True, now=NOW)

        self.assertGreaterEqual(min(self.waits(NOW).values()), 1800)

    def test_rate_limited_poll_waits_a_little_longer_at_random(self):
        """429가 난 주기의 다음 대기에는 0~10%의 지터를 더해 서버 제한 구간과 박자가 맞물리지 않게 한다."""
        with patch('switcher.random.uniform', return_value=6.0) as jitter, \
                patch.object(self.app, 'next_delay', return_value=60), \
                contextlib.redirect_stdout(io.StringIO()):
            _, delay, _ = tick_once(self.app, True, None)

        jitter.assert_called_once_with(0, 6.0)
        self.assertEqual(delay, 66)


if __name__ == '__main__':
    unittest.main()
