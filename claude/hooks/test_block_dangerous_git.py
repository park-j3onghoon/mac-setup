import json
from pathlib import Path
import subprocess
import unittest

HOOK = Path(__file__).resolve().parent / 'block-dangerous-git.sh'


def decision(command):
    """Claude Code와 Codex가 Bash 명령 전에 넘기는 입력으로 훅을 돌려 거부 사유를 돌려준다. 통과면 None."""
    result = subprocess.run(['bash', HOOK], input=json.dumps({'tool_input': {'command': command}}),
                            capture_output=True, text=True, check=True)
    if not result.stdout:
        return None
    return json.loads(result.stdout)['hookSpecificOutput']['permissionDecisionReason']


class PushHookBypassTests(unittest.TestCase):
    def test_denies_pushes_that_skip_the_pre_push_hooks(self):
        for command in [
            'git push --no-verify',
            'git push origin main --no-verify',
            'git -C /tmp/repo push --no-verify origin HEAD',
            'git -c core.hooksPath=/dev/null push',
            'git -c core.hookspath=/dev/null -C /tmp/repo push origin main',
            "git -c 'hook.prepush-checks.command=true' push",
            'git -c hook.prepush-checks.event= push origin main',
            'git --config-env=core.hooksPath=EMPTY push',
            'GIT_CONFIG_GLOBAL=/dev/null git push',
            'GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git push',
            "GIT_CONFIG_PARAMETERS=\"'core.hookspath'='/dev/null'\" git push",
            'HOME=/tmp git push origin main',
            'cd /tmp/repo && env GIT_CONFIG_GLOBAL=/dev/null git push',
        ]:
            with self.subTest(command=command):
                self.assertIn('push 전 검사', decision(command) or '')

    def test_allows_pushes_and_other_commands_that_keep_the_hooks(self):
        for command in [
            'git push',
            'git -C /tmp/repo push -u origin teddy/branch',
            'git push origin abc123:refs/heads/main',
            'git commit --no-verify -m wip',
            'git -c user.name=alice commit -m x',
            'git config --global --get-regexp ^hook\\.',
            'echo HOME=/tmp',
            "git commit -m 'git push --no-verify is denied now'",
        ]:
            with self.subTest(command=command):
                self.assertIsNone(decision(command))


if __name__ == '__main__':
    unittest.main()
