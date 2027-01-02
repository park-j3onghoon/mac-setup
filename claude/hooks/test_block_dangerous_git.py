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
            "bash -c 'git push --no-verify origin main'",
            "bash -c 'git push --no-verify'",
            'git push "--no-verify"',
            'git push origin main --no-verify;true',
            'git push --no-verify|cat',
            '(git push --no-verify)',
            'git push --no-verif origin main',
            'bash -c "git -c core.hooksPath=/dev/null push"',
            'git -c include.path=/tmp/hooks-off.gitconfig push',
            '/usr/bin/git push origin main',
            'xcrun git push',
            "git -c 'hook.prepush-checks.command=echo skipped' push origin main",
            'git -c "core.hooksPath=/tmp/no hooks" push',
            'GIT_CONFIG_SYSTEM=/tmp/off.gitconfig git push',
            'XDG_CONFIG_HOME=/tmp/cfg git push',
            'PATH=/usr/bin:/bin git push',
            'env -i PATH="$PATH" git push',
            'env -u HOME git push origin main',
            'env --unset=HOME git push',
            'unset HOME; git push',
        ]:
            with self.subTest(command=command):
                self.assertIn('push 전 검사', decision(command) or '')

    def test_allows_pushes_and_other_commands_that_keep_the_hooks(self):
        for command in [
            'git push',
            'git -C /tmp/repo push -u origin teddy/branch',
            'git push origin abc123:refs/heads/main',
            'git config --global --get-regexp ^hook\\.',
            'git config --get hook.prepush-checks.command',
            'git config hook.prepush-checks.command',
            'git config --global --list',
            'git config user.name alice',
            '/opt/homebrew/bin/git push origin main',
            'echo HOME=/tmp',
            'HOME=/tmp ./push-docs.sh',
            'GOPATH=/tmp/go git push origin main',
            'env GIT_TRACE=1 git push -u origin main',
            'git push --follow-tags origin main',
        ]:
            with self.subTest(command=command):
                self.assertIsNone(decision(command))

    def test_denies_a_long_command_whose_push_skips_the_hooks(self):
        """64KB를 넘는 명령(긴 heredoc이 붙은 push)도 앞쪽의 우회 push를 막는다."""
        command = 'git push --no-verify origin main\n' + 'x' * 100000

        self.assertIn('push 전 검사', decision(command) or '')

    def test_denies_git_config_that_stores_settings_turning_the_hooks_off(self):
        for command in [
            'git config hook.prepush-checks.command true',
            'git config --global hook.prepush-checks.enabled false',
            'git config --local core.hooksPath /dev/null',
            'git config --global --unset-all hook.prepush-checks.command',
            'git config set --global hook.pre-push.enabled false',
            'git config --global --remove-section hook.prepush-checks',
            'git -C /tmp/repo config include.path /tmp/hooks-off.gitconfig',
            'git config hook.prepush-checks.event "" && git push',
        ]:
            with self.subTest(command=command):
                self.assertIn('훅 설정', decision(command) or '')


class ChangePurposeTests(unittest.TestCase):
    def test_brief_commit_denial_keeps_review_and_merge_instructions(self):
        gate = 'python3 -I -B ~/.claude/skills/app-develop/gate.py'
        reason = decision('git commit')

        self.assertIsNotNone(reason)
        self.assertLess(len(reason), 263)
        for detail in ['한 목적', '~/.claude/lib/pr-rules.md', '작업 분리', 'gate.py start', 'inspect',
                       f'{gate} commit <계획 경로>', '원격 기본 브랜치', '충돌', 'git add', f'{gate} merge-commit']:
            self.assertIn(detail, reason)

    def test_agent_must_commit_the_reviewed_change(self):
        for command in [
            'git commit --no-verify -m wip',
            'git -c user.name=alice commit -m x',
            'cd repo && git add -- a && git commit --only -- a',
            '/usr/bin/git -C "/tmp/other repo" commit -m "message"',
            'GIT_INDEX_FILE=/tmp/file git commit -m test',
            'git status\ngit commit',
            'bash -c "git commit -m message"',
            'git commit --no-edit --amend',
            'git commit --no-edit -m wip',
            'git commit --no-edit -- a',
            'git commit -a --no-edit',
            'git -c core.hooksPath=/dev/null commit --no-edit',
            'git commit --no-edit && git commit -m wip',
        ]:
            with self.subTest(command=command):
                self.assertIn("gate.py commit", decision(command) or "")

    def test_inspection_and_reviewed_commit_are_allowed(self):
        for command in [
            'git log --grep="git commit"',
            'git commit-tree --help',
            'git show --format=%s HEAD',
            'git status && python3 -I -B ~/.claude/skills/app-develop/gate.py commit /tmp/plan.md',
            'echo "git commit -m example"',
            'python3 -I -B ~/.claude/skills/app-develop/gate.py merge-commit',
            'git merge origin/main',
            'git merge --abort',
            'git commit --no-edit',
            'git -C "/tmp/other repo" commit --no-edit',
            'cd repo && git commit --no-edit; git log -1',
        ]:
            with self.subTest(command=command):
                self.assertIsNone(decision(command))

    def test_agent_finishes_a_merge_only_through_the_gate(self):
        for command in [
            'git merge --continue',
            'GIT_EDITOR=true git merge --continue',
            'git -C /tmp/repo merge --continue',
            'bash -c "git merge --continue"',
        ]:
            with self.subTest(command=command):
                self.assertIn("gate.py merge-commit", decision(command) or "")


class ForcePushTests(unittest.TestCase):
    def test_denies_force_pushes(self):
        for command in [
            'git push --force',
            'git push -f origin main',
            'git push -fu origin main',
            'git push -uf origin main',
            'git push --force-with-lease origin main',
            'git push origin +main',
            'git push origin "+HEAD:refs/heads/main"',
            'git push origin +abc123:main',
            'git push --mirror origin',
        ]:
            with self.subTest(command=command):
                self.assertIn('force push', decision(command) or '')

    def test_allows_pushes_that_do_not_force(self):
        for command in [
            'git push -u origin teddy/fix-flag',
            'git push origin feature-fix',
            'git push --follow-tags origin main',
            'git push origin main && echo +1',
        ]:
            with self.subTest(command=command):
                self.assertIsNone(decision(command))


if __name__ == '__main__':
    unittest.main()
