from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import config_check
from base import save


# 0.173.0 features list가 features.multi_agent_v2 표를 거절할 때와 같은 꼴로, 설정에 표시 문자열이 있으면 거절한다.
FAKE_CODEX = """#!/bin/sh
if grep -q expose_spawn_agent_service_tier "$CODEX_HOME/config.toml"; then
  echo 'Error: failed to load bootstrap configuration' >&2
  echo '    in `features.multi_agent_v2`' >&2
  exit 1
fi
echo hooks stable true
"""


class ConfigCheckTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.runtime = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        for name, value in {'RUNTIME': self.runtime, 'STATE_FILE': self.runtime / 'account-switcher.json',
                            'CONFIG': self.runtime / 'config.toml', 'STAMP': self.runtime / 'config-check.json'}.items():
            stack.enter_context(patch.object(config_check, name, value))
        binary = self.runtime / 'app-server-packages' / '0.173.0' / 'bin' / 'codex'
        binary.parent.mkdir(parents=True)
        binary.write_text(FAKE_CODEX)
        binary.chmod(0o755)
        save({'status': 'ready', 'runtime_version': '0.173.0'}, self.runtime / 'account-switcher.json')
        self.config = self.runtime / 'config.toml'
        self.config.write_text('[features]\nhooks = true\n')

    def test_config_the_shared_server_rejects_is_reported_once(self):
        """공유 서버 버전이 못 읽는 설정은 오류 원문과 함께 한 번 알리고, 같은 파일 상태에서는 다시 알리지 않는다."""
        self.config.write_text('[features]\nmulti_agent_v2.expose_spawn_agent_service_tier = true\n')

        first, second = config_check.check(), config_check.check()

        self.assertIn('공유 Codex 서버 0.173.0', first)
        self.assertIn('in `features.multi_agent_v2`', first)
        self.assertIsNone(second)

    def test_readable_config_is_silent(self):
        self.assertIsNone(config_check.check())

    def test_reverted_config_is_checked_again(self):
        """알린 뒤 되돌리면 새 파일 상태로 다시 검사해 조용하다."""
        self.config.write_text('[features]\nmulti_agent_v2.expose_spawn_agent_service_tier = true\n')
        config_check.check()
        self.config.write_text('[features]\nhooks = true\n# reverted\n')

        self.assertIsNone(config_check.check())

    def test_no_shared_server_is_silent(self):
        (self.runtime / 'account-switcher.json').unlink()
        self.config.write_text('[features]\nmulti_agent_v2.expose_spawn_agent_service_tier = true\n')

        self.assertIsNone(config_check.check())

    def test_hook_prints_a_block_decision(self):
        """훅은 Codex와 Claude Code의 PostToolUse가 받는 {"decision": "block", "reason": …}을 낸다."""
        self.config.write_text('[features]\nmulti_agent_v2.expose_spawn_agent_service_tier = true\n')
        script = f"""
import sys; sys.path.insert(0, {str(Path(config_check.__file__).parent)!r})
from pathlib import Path
import base
base.RUNTIME = Path({str(self.runtime)!r}); base.STATE_FILE = base.RUNTIME / 'account-switcher.json'
import runpy; runpy.run_path({config_check.__file__!r}, run_name='__main__')
"""
        output = subprocess.run([sys.executable, '-c', script], input='{}', capture_output=True, text=True, check=True)

        decision = json.loads(output.stdout)
        self.assertEqual(decision['decision'], 'block')
        self.assertIn('features.multi_agent_v2', decision['reason'])


if __name__ == '__main__':
    unittest.main()
