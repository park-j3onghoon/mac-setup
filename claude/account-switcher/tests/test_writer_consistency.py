import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import NOW, make_app
from storage import LockBusy, State, SwitcherError


class WriterConsistencyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = make_app(self.root)
        self.primary, self.standby = self.app.accounts

    def test_target_renewed_during_preflight_keeps_its_new_generation(self):
        """사용량 확인 뒤 갱신된 대상 인증을 이전 사본으로 교체하지 않는다."""
        app = self.app
        newer = app.vault.read(self.standby)
        newer['oauth']['refreshToken'] = 'renewed'
        app.api.before_usage = lambda: app.vault.write(self.standby, newer)

        with self.assertRaises(SwitcherError):
            app.switch_to(app.vault.read(self.primary), self.standby, NOW)

        self.assertEqual(app.vault.read(self.standby), newer)
        self.assertEqual(app.vault.active_writes, 0)

    def test_other_state_directory_cannot_capture_during_a_write(self):
        """다른 상태 경로가 같은 기본 로그인의 쓰기 구간에 진입하지 않는다."""
        app = self.app
        other = State(self.root / 'moved')
        with app.writer_operation(), patch.object(app, 'state', other):
            with self.assertRaises(LockBusy):
                app.capture(self.primary)

        self.assertFalse(other.load('roster'))
