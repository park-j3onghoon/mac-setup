import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
VERSION_FILE = 'claude/account-switcher/switchcore/version.py'
CHANGELOG = 'claude/account-switcher/switchcore/CHANGELOG.md'
SERVICE_CODE = ('claude/account-switcher/switcher.py', 'claude/account-switcher/prompt_hook.sh',
                'claude/account-switcher/switchcore/policy.py', 'codex/account-switcher/supervisor.py')


class SwitcherVersionHookTests(unittest.TestCase):
    """install-switcher-version.sh로 임시 repo에 건 훅이 실제 `git commit`에서 막고 태그를 다는지 본다."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
                        GIT_AUTHOR_NAME='alice', GIT_AUTHOR_EMAIL='alice@example.com',
                        GIT_COMMITTER_NAME='alice', GIT_COMMITTER_EMAIL='alice@example.com')
        self.git('init', '-q', '-b', 'main')
        (self.repo / 'mac/git').mkdir(parents=True)
        for name in ('switcher-version', 'install-switcher-version.sh'):
            shutil.copy2(HERE / name, self.repo / 'mac/git' / name)
        self.write_version('1.0.0')
        for path in SERVICE_CODE + ('claude/account-switcher/README.md',
                                    'claude/account-switcher/tests/test_switcher.py',
                                    'codex/account-switcher/test_runtime.py'):
            self.write(path, 'first\n')
        switchcore = self.repo / 'codex/account-switcher/switchcore'
        switchcore.symlink_to('../../claude/account-switcher/switchcore')
        self.git('add', '.')
        self.git('commit', '-q', '-m', 'first')
        for _ in range(2):
            subprocess.run(['bash', self.repo / 'mac/git/install-switcher-version.sh'],
                           env=self.env, check=True)

    def git(self, *args, check=True):
        return subprocess.run(['git', *args], cwd=self.repo, env=self.env, capture_output=True, text=True,
                              check=check)

    def write(self, path, text):
        (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / path).write_text(text)

    def write_version(self, version, changelog_top=None):
        self.write(VERSION_FILE, f"SWITCHER_VERSION = '{version}'\n")
        self.write(CHANGELOG, f'# 기록\n\n### {changelog_top or version} (2026-12-10)\n\n- 바꾼 것.\n')

    def commit(self, *paths):
        for path in paths:
            self.write(path, f'{path} changed\n')
        self.git('add', '-A')
        return self.git('commit', '-m', 'change', check=False)

    def head(self):
        return self.git('rev-parse', 'HEAD').stdout.strip()

    def tags(self):
        refs = self.git('for-each-ref', '--format=%(refname:short) %(objectname)', 'refs/tags').stdout
        return dict(line.split() for line in refs.splitlines())

    def test_installing_twice_leaves_one_pre_commit_and_one_post_commit_hook_in_this_repo_only(self):
        """설치를 다시 돌려도 이 repo의 config에 훅 설정이 한 벌만 남는다."""
        hooks = self.git('config', '--local', '--get-regexp', r'^hook\.').stdout.splitlines()

        hook = self.repo.resolve() / 'mac/git/switcher-version'
        self.assertEqual(sorted(hooks), [
            f'hook.switcher-version-post-commit.command {hook} post-commit',
            'hook.switcher-version-post-commit.event post-commit',
            f'hook.switcher-version-pre-commit.command {hook} pre-commit',
            'hook.switcher-version-pre-commit.event pre-commit',
        ])

    def test_refuses_service_code_without_raising_the_version(self):
        """두 전환기의 실행 코드(switchcore는 심링크가 가리키는 실제 경로)를 바꾸고 버전을 그대로 두면 커밋을 막고,
        어긴 제약과 고칠 두 파일, 번호 기준 위치를 알린다."""
        first = self.head()
        for path in SERVICE_CODE:
            with self.subTest(path=path):
                result = self.commit(path)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn(path, result.stderr)
                self.assertIn('SWITCHER_VERSION 1.0.0 does not go above 1.0.0 of HEAD', result.stderr)
                self.assertIn(VERSION_FILE, result.stderr)
                self.assertIn(f'{CHANGELOG}#올리는-때와-번호', result.stderr)
                self.assertEqual(self.head(), first)
                self.git('checkout', 'HEAD', '--', path)

    def test_commits_and_tags_service_code_with_a_raised_version_and_changelog_entry(self):
        """버전과 CHANGELOG 맨 위 항목을 함께 올리면 커밋되고, 그 커밋에 태그가 붙는다."""
        self.write_version('1.1.0')

        result = self.commit('claude/account-switcher/switcher.py')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tags(), {'account-switcher-v1.1.0': self.head()})

    def test_commits_readme_or_tests_alone_without_a_version_or_tag(self):
        """README나 테스트만 바꾼 커밋은 버전을 그대로 두어도 통과하고 태그가 붙지 않는다."""
        results = [self.commit('claude/account-switcher/README.md'),
                   self.commit('claude/account-switcher/tests/test_switcher.py',
                               'codex/account-switcher/test_runtime.py')]

        self.assertEqual([result.returncode for result in results], [0, 0],
                         [result.stderr for result in results])
        self.assertEqual(self.git('rev-list', '--count', 'HEAD').stdout.strip(), '3')
        self.assertEqual(self.tags(), {})

    def test_refuses_a_lower_version(self):
        """버전을 낮추면 CHANGELOG 맨 위가 같은 번호여도 막는다."""
        self.write_version('0.9.0')

        result = self.commit('claude/account-switcher/switcher.py')

        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SWITCHER_VERSION 0.9.0 does not go above 1.0.0 of HEAD', result.stderr)

    def test_refuses_a_raised_version_whose_changelog_entry_is_missing(self):
        """버전만 올리고 CHANGELOG 맨 위에 그 버전의 항목을 더하지 않으면 막는다."""
        self.write_version('1.0.1', changelog_top='1.0.0')

        result = self.commit('claude/account-switcher/switcher.py')

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'the top entry of {CHANGELOG} is 1.0.0, not 1.0.1', result.stderr)
        self.assertNotIn('does not go above', result.stderr)

    def test_leaves_an_existing_tag_and_warns(self):
        """같은 이름의 태그가 이미 있으면(다른 브랜치가 먼저 올림) 옮기지 않고 경고만 한다. 커밋은 남는다."""
        first = self.head()
        self.git('tag', 'account-switcher-v1.0.1')
        self.write_version('1.0.1')

        result = self.commit('claude/account-switcher/switcher.py')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(self.head(), first)
        self.assertEqual(self.tags(), {'account-switcher-v1.0.1': first})
        self.assertIn(f'tag account-switcher-v1.0.1 already points to {first[:7]}', result.stderr)

    def test_does_not_check_a_branch_without_the_version_file(self):
        """버전 관리를 들이기 전에 갈라진 브랜치처럼 index에 version.py가 없으면 검사하지 않는다."""
        self.git('rm', '-q', VERSION_FILE)

        result = self.commit('claude/account-switcher/switcher.py')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tags(), {})


if __name__ == '__main__':
    unittest.main()
