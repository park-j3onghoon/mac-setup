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
CLAUDE_LABEL, CODEX_LABEL = 'local.claude-account-switcher', 'local.codex-account-switcher'
# A launchctl that records its calls and knows only the labels in LAUNCHCTL_INSTALLED, so no test restarts a real service.
FAKE_LAUNCHCTL = '''#!/bin/sh
echo "$*" >> "$LAUNCHCTL_LOG"
[ "$1" != print ] && exit 0
case " $LAUNCHCTL_INSTALLED " in *" ${2##*/} "*) exit 0;; esac
exit 113
'''


class SwitcherVersionHookTests(unittest.TestCase):
    """install-switcher-version.sh로 임시 repo에 건 훅이 실제 `git commit`과 `git merge`에서 막거나 경고하는지 본다."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
                        GIT_AUTHOR_NAME='alice', GIT_AUTHOR_EMAIL='alice@example.com',
                        GIT_COMMITTER_NAME='alice', GIT_COMMITTER_EMAIL='alice@example.com')
        fake = Path(temporary.name) / 'bin'
        fake.mkdir()
        (fake / 'launchctl').write_text(FAKE_LAUNCHCTL)
        (fake / 'launchctl').chmod(0o755)
        self.launchctl_log = Path(temporary.name) / 'launchctl.log'
        self.env.update(PATH=f"{fake}:{self.env['PATH']}", LAUNCHCTL_LOG=str(self.launchctl_log),
                        LAUNCHCTL_INSTALLED=f'{CLAUDE_LABEL} {CODEX_LABEL}')
        self.repo = Path(temporary.name) / 'repo'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        (self.repo / 'mac/git').mkdir(parents=True)
        for name in ('switcher-version', 'install-switcher-version.sh'):
            shutil.copy2(HERE / name, self.repo / 'mac/git' / name)
        self.write_version('1.0.0')
        for path in SERVICE_CODE + ('claude/account-switcher/README.md',
                                    'claude/account-switcher/tests/helpers.py',
                                    'codex/account-switcher/test_runtime.py'):
            self.write(path, 'first\n')
        self.git('add', '.')
        self.git('commit', '-q', '-m', 'first')
        self.install()

    def install(self):
        subprocess.run(['bash', self.repo / 'mac/git/install-switcher-version.sh'], env=self.env, check=True)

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

    def restarted(self):
        """The labels the hooks restarted since the last look."""
        calls = self.launchctl_log.read_text().splitlines() if self.launchctl_log.exists() else []
        self.launchctl_log.unlink(missing_ok=True)
        return sorted(call.rsplit('/', 1)[-1] for call in calls if call.startswith('kickstart -k '))

    def test_installing_twice_leaves_one_hook_per_event_in_this_repo_only(self):
        """설치를 다시 돌려도 이 repo의 config에 훅 설정이 한 벌만 남는다."""
        self.install()

        hooks = self.git('config', '--local', '--get-regexp', r'^hook\.').stdout.splitlines()

        hook = self.repo.resolve() / 'mac/git/switcher-version'
        self.assertEqual(sorted(hooks), [
            f'hook.switcher-version-post-commit.command {hook} post-commit',
            'hook.switcher-version-post-commit.event post-commit',
            f'hook.switcher-version-post-merge.command {hook} post-merge',
            'hook.switcher-version-post-merge.event post-merge',
            f'hook.switcher-version-pre-commit.command {hook} pre-commit',
            'hook.switcher-version-pre-commit.event pre-commit',
            f'hook.switcher-version-pre-merge-commit.command {hook} pre-merge-commit',
            'hook.switcher-version-pre-merge-commit.event pre-merge-commit',
        ])

    def test_installs_the_main_tree_hook_from_a_worktree_and_refuses_while_the_main_tree_lacks_it(self):
        """worktree에서 설치해도 공통 config에 메인 트리의 훅 경로를 적어, 그 worktree를 지워도 훅이 남는다.
        메인 트리에 훅 파일이 아직 없으면(main에 합치기 전) 모든 커밋을 막는 설정을 걸지 않고 거부한다."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        worktree = Path(temporary.name) / 'wt'
        self.git('worktree', 'add', '-q', worktree)
        installer = ['bash', worktree / 'mac/git/install-switcher-version.sh']

        subprocess.run(installer, env=self.env, check=True)
        commands = self.git('config', '--get-regexp', r'^hook\..*\.command$').stdout
        (self.repo / 'mac/git/switcher-version').unlink()
        missing = subprocess.run(installer, env=self.env, capture_output=True, text=True)

        self.assertEqual(commands.count(f'{self.repo.resolve()}/mac/git/switcher-version '), 4, commands)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn('mac/git/switcher-version', missing.stderr)

    def test_refuses_service_code_without_raising_the_version(self):
        """두 전환기의 실행 코드(switchcore는 claude 쪽 실제 경로)를 바꾸고 버전을 그대로 두면 커밋을 막고,
        어긴 제약과 고칠 두 파일, 번호 기준 위치를 알린다."""
        first = self.head()
        for path in SERVICE_CODE:
            with self.subTest(path=path):
                result = self.commit(path)

                self.assertNotEqual(result.returncode, 0)
                self.assertIn(path, result.stderr)
                self.assertEqual(self.head(), first)
                self.git('checkout', 'HEAD', '--', path)
        self.assertIn('SWITCHER_VERSION 1.0.0 does not go above 1.0.0 of HEAD', result.stderr)
        self.assertIn(VERSION_FILE, result.stderr)
        self.assertIn(f'{CHANGELOG}#올리는-때와-번호', result.stderr)

    def test_refuses_moving_service_code_out_of_the_switchers_without_raising_the_version(self):
        """실행 코드를 전환기 폴더 밖으로 옮기면 서비스에서 그 코드가 빠지므로, 이름 바꾸기로 묶어 넘기지 않고 막는다."""
        self.git('mv', 'claude/account-switcher/switcher.py', 'mac/switcher.py')

        result = self.git('commit', '-m', 'move', check=False)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn('claude/account-switcher/switcher.py', result.stderr)

    def test_commits_service_code_with_a_raised_version_and_changelog_entry(self):
        """버전과 CHANGELOG 맨 위 항목을 함께 올리면 커밋된다."""
        self.write_version('1.1.0')

        result = self.commit('claude/account-switcher/switcher.py')

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_commits_readme_tests_or_code_outside_the_switchers_without_a_version(self):
        """README, 테스트(tests 폴더의 도우미와 test_ 파일)나 두 전환기 폴더 밖의 코드만 바꾼 커밋은
        버전을 그대로 두어도 통과한다."""
        results = [self.commit('claude/account-switcher/README.md'),
                   self.commit('claude/account-switcher/tests/helpers.py',
                               'codex/account-switcher/test_runtime.py'),
                   self.commit('mac/git/tool.py')]

        self.assertEqual([result.returncode for result in results], [0, 0, 0],
                         [result.stderr for result in results])

    def test_refuses_a_lower_version_compared_number_by_number(self):
        """버전을 낮추면 CHANGELOG 맨 위가 같은 번호여도 막는다. 1.9.0은 글자로는 1.10.0보다 크지만 낮은 버전이다."""
        self.write_version('1.10.0')
        self.commit('claude/account-switcher/switcher.py')
        self.write_version('1.9.0')

        result = self.commit('claude/account-switcher/switcher.py')

        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SWITCHER_VERSION 1.9.0 does not go above 1.10.0 of HEAD', result.stderr)

    def test_refuses_a_raised_version_whose_changelog_entry_is_missing(self):
        """버전만 올리고 CHANGELOG 맨 위에 그 버전의 항목을 더하지 않으면 막는다."""
        self.write_version('1.0.1', changelog_top='1.0.0')

        result = self.commit('claude/account-switcher/switcher.py')

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'the top entry of {CHANGELOG} is 1.0.0, not 1.0.1', result.stderr)
        self.assertNotIn('does not go above', result.stderr)

    def test_refuses_deleting_the_version_file_but_does_not_check_a_branch_without_it(self):
        """version.py를 지우는 커밋은 막는다. 버전 관리를 들이기 전에 갈라진 브랜치처럼 HEAD에도 index에도
        version.py가 없으면 검사하지 않는다."""
        self.git('rm', '-q', VERSION_FILE)
        deleting = self.git('commit', '-m', 'delete', check=False)
        self.git('commit', '-q', '--no-verify', '-m', 'like a branch from before versioning')

        result = self.commit('claude/account-switcher/switcher.py')

        self.assertNotEqual(deleting.returncode, 0)
        self.assertIn(f'it deletes {VERSION_FILE}', deleting.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_refuses_a_merge_that_brings_other_service_code_under_the_same_version(self):
        """두 브랜치가 서로 다른 실행 코드에 같은 번호 1.0.1을 붙이면 충돌 없이 합쳐지지만(pre-merge-commit),
        합친 코드는 HEAD의 1.0.1과 달라서 막는다."""
        self.git('checkout', '-q', '-b', 'side')
        self.write_version('1.0.1')
        self.commit('codex/account-switcher/supervisor.py')
        self.git('checkout', '-q', 'main')
        self.write_version('1.0.1')
        self.commit('claude/account-switcher/switcher.py')
        main = self.head()

        result = self.git('merge', '--no-edit', 'side', check=False)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SWITCHER_VERSION 1.0.1 does not go above 1.0.1 of HEAD', result.stderr)
        self.assertEqual(self.head(), main)

    def test_refuses_a_merge_commit_that_keeps_the_other_parents_version_for_different_code(self):
        """main(1.1.0)을 side(1.0.1)에 합치며 충돌한 version.py를 main 쪽으로 풀면, side의 코드가 1.1.0이라는
        이름으로 들어가므로 막는다. 두 부모보다 올리면 커밋된다."""
        self.write_version('1.1.0')
        self.commit('claude/account-switcher/switcher.py')
        self.git('checkout', '-q', '-b', 'side', 'HEAD^')
        self.write_version('1.0.1')
        self.commit('codex/account-switcher/supervisor.py')
        self.git('merge', 'main', check=False)
        self.git('checkout', '--theirs', VERSION_FILE, CHANGELOG)
        self.git('add', VERSION_FILE, CHANGELOG)

        refused = self.git('commit', '--no-edit', check=False)
        self.write_version('1.1.1')
        self.git('add', VERSION_FILE, CHANGELOG)
        raised = self.git('commit', '--no-edit', check=False)

        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('SWITCHER_VERSION 1.1.0 does not go above 1.1.0 of MERGE_HEAD', refused.stderr)
        self.assertEqual(raised.returncode, 0, raised.stderr)

    def test_commits_a_merge_whose_service_code_is_the_other_parents_without_a_warning(self):
        """README만 바꾼 side에 main(1.1.0)을 합치고 README 충돌을 풀면, 실행 코드가 main과 같아서 1.1.0 그대로
        커밋되고 경고가 없다."""
        self.write('claude/account-switcher/README.md', 'main\n')
        self.write_version('1.1.0')
        self.commit('claude/account-switcher/switcher.py')
        self.git('checkout', '-q', '-b', 'side', 'HEAD^')
        self.write('claude/account-switcher/README.md', 'side\n')
        self.commit()
        self.git('merge', 'main', check=False)
        self.write('claude/account-switcher/README.md', 'both\n')
        self.git('add', 'claude/account-switcher/README.md')

        result = self.git('commit', '--no-edit', check=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('SWITCHER_VERSION', result.stderr)

    def test_warns_after_a_revert_lowers_the_version(self):
        """git revert는 pre-commit을 거치지 않아 버전을 1.0.1에서 1.0.0으로 낮춘 커밋이 남는다. 어긴
        제약과 새 커밋에서 올리라는 안내를 낸다."""
        self.write_version('1.0.1')
        self.commit('claude/account-switcher/switcher.py')

        result = self.git('revert', '--no-edit', 'HEAD', check=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('SWITCHER_VERSION 1.0.0 does not go above 1.0.1 of HEAD^1', result.stderr)
        self.assertIn('in a new commit', result.stderr)


    def test_restarts_both_services_after_a_commit_of_service_code_in_the_main_tree(self):
        """12-18: 메인 트리에 커밋된 실행 코드는 서비스가 다시 떠야 돈다. 실행 코드 커밋은 두 서비스가 함께 쓰는
        switchcore/version.py를 올리므로 어느 쪽 코드든 둘 다 띄우고, README나 테스트만 바꾼 커밋은 띄우지 않는다."""
        version = iter(range(1, 10))
        both = [CLAUDE_LABEL, CODEX_LABEL]
        for paths, labels in ((['claude/account-switcher/switcher.py'], both),
                              (['codex/account-switcher/supervisor.py'], both),
                              (['claude/account-switcher/README.md', 'codex/account-switcher/test_runtime.py'], [])):
            with self.subTest(paths=paths):
                if labels:
                    self.write_version(f'1.0.{next(version)}')

                result = self.commit(*paths)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.restarted(), labels)
                for label in labels:
                    self.assertIn(f'switcher-version: restarted {label}', result.stderr)

    def test_restarts_after_a_merge_brings_service_code_into_the_main_tree(self):
        """워크트리 브랜치의 커밋은 서비스가 읽는 메인 트리 파일을 바꾸지 않아 띄우지 않고, 그 커밋을 main에 합친
        merge(ff 포함)가 끝나면 띄운다."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        worktree = Path(temporary.name) / 'wt'
        self.git('worktree', 'add', '-q', '-b', 'fix', worktree)
        (worktree / VERSION_FILE).write_text("SWITCHER_VERSION = '1.0.1'\n")
        (worktree / CHANGELOG).write_text('# 기록\n\n### 1.0.1 (2026-12-18)\n\n- 고친 것.\n')
        (worktree / 'codex/account-switcher/supervisor.py').write_text('fixed\n')
        subprocess.run(['git', 'commit', '-qam', 'fix'], cwd=worktree, env=self.env, check=True)
        in_worktree = self.restarted()

        result = self.git('merge', '--ff-only', 'fix')

        self.assertEqual((in_worktree, self.restarted()), ([], [CLAUDE_LABEL, CODEX_LABEL]))
        self.assertIn(f'switcher-version: restarted {CODEX_LABEL}', result.stderr)

    def test_skips_a_service_with_uncommitted_code_or_not_installed(self):
        """그 서비스 폴더에 커밋하지 않은 실행 코드가 있으면 반쯤 쓴 코드를 띄우지 않도록 건너뛰고 다시 띄울 명령을
        알린다. launchctl에 없는 서비스도 건너뛴다."""
        self.write('codex/account-switcher/supervisor.py', 'half written\n')
        self.env['LAUNCHCTL_INSTALLED'] = CODEX_LABEL
        self.write_version('1.0.1')
        self.git('add', VERSION_FILE, CHANGELOG)
        self.write('claude/account-switcher/switchcore/policy.py', 'changed\n')
        self.git('add', 'claude/account-switcher/switchcore/policy.py')

        result = self.git('commit', '-m', 'shared', check=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.restarted(), [])
        self.assertIn(f'switcher-version: not restarting {CODEX_LABEL}', result.stderr)
        self.assertIn('codex/account-switcher/supervisor.py', result.stderr)
        self.assertIn(f'launchctl kickstart -k "gui/$(id -u)/{CODEX_LABEL}"', result.stderr)
        self.assertNotIn(CLAUDE_LABEL, result.stderr)


if __name__ == '__main__':
    unittest.main()
