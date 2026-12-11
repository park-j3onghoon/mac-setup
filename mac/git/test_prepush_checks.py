import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent


class PrepushChecksHookTests(unittest.TestCase):
    """install-prepush-checks.sh로 임시 전역 설정에 건 훅이 실제 `git push`에서 검사를 돌리고 막거나 통과시키는지 본다."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.tool = self.root / 'tool'
        self.origin = self.root / 'repo.git'
        self.repo = self.root / 'repo'
        self.checks = self.tool / 'private/git/prepush-checks/repo'
        self.record = self.root / 'record'
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        self.env.update(GIT_CONFIG_GLOBAL=str(self.root / 'gitconfig'), GIT_CONFIG_NOSYSTEM='1',
                        GIT_AUTHOR_NAME='alice', GIT_AUTHOR_EMAIL='alice@example.com',
                        GIT_COMMITTER_NAME='alice', GIT_COMMITTER_EMAIL='alice@example.com')
        (self.tool / 'mac/git').mkdir(parents=True)
        for name in ('prepush-checks', 'install-prepush-checks.sh'):
            shutil.copy2(HERE / name, self.tool / 'mac/git' / name)
        self.git(self.tool, 'init', '-q', '-b', 'main')
        self.git(self.tool, 'add', '.')
        self.git(self.tool, 'commit', '-q', '-m', 'tool')
        self.install()

        self.git(self.root, 'init', '-q', '--bare', '-b', 'main', str(self.origin))
        self.git(self.root, 'clone', '-q', str(self.origin), str(self.repo))
        self.first = self.commit('first')
        self.git(self.repo, 'push', '-q', 'origin', 'main')
        self.git(self.repo, 'remote', 'set-head', 'origin', '--auto')
        self.write_checks('exit 0')

    def install(self, tool=None):
        subprocess.run(['bash', (tool or self.tool) / 'mac/git/install-prepush-checks.sh'], env=self.env, check=True)

    def git(self, cwd, *args, check=True):
        return subprocess.run(['git', *args], cwd=cwd, env=self.env, capture_output=True, text=True, check=check)

    def push(self, *args):
        return self.git(self.repo, 'push', 'origin', *args, check=False)

    def commit(self, text):
        (self.repo / 'file').write_text(f'{text}\n')
        self.git(self.repo, 'add', 'file')
        self.git(self.repo, 'commit', '-q', '-m', text)
        return self.git(self.repo, 'rev-parse', 'HEAD').stdout.strip()

    def write_checks(self, body):
        self.checks.parent.mkdir(parents=True, exist_ok=True)
        self.checks.write_text(f'#!/usr/bin/env bash\n{body}\n')
        self.checks.chmod(0o755)

    def record_checks(self, exit_code=0):
        """검사 파일이 받은 기준 커밋, 돈 디렉터리와 그 HEAD를 한 줄씩 self.record에 덧붙인다."""
        self.write_checks(f'echo "$1 $(pwd -P) $(git rev-parse HEAD)" >> {self.record}\nexit {exit_code}')

    def records(self):
        return self.record.read_text().splitlines() if self.record.exists() else []

    def remote_sha(self, branch):
        return self.git(self.origin, 'rev-parse', '--verify', '--quiet', branch, check=False).stdout.strip()

    def test_installing_twice_leaves_one_global_pre_push_hook_at_the_main_tree(self):
        """설치를 다시 돌려도 전역 설정에 훅이 한 벌만 남고, worktree에서 설치해도 메인 트리의 훅 경로를 적는다."""
        self.git(self.tool, 'worktree', 'add', '-q', str(self.root / 'tool-worktree'))
        self.install(self.root / 'tool-worktree')

        hooks = self.git(self.root, 'config', '--global', '--get-regexp', r'^hook\.').stdout.splitlines()

        self.assertEqual(sorted(hooks), [
            f'hook.prepush-checks.command {self.tool}/mac/git/prepush-checks pre-push',
            'hook.prepush-checks.event pre-push',
        ])

    def test_install_refuses_and_keeps_the_settings_when_the_main_tree_has_no_hook_file(self):
        """메인 트리에 훅 파일이 없으면(합치기 전) 걸지 않는다. 없는 훅을 걸면 모든 repo의 push가 막힌다."""
        other = self.root / 'other-tool'
        (other / 'mac/git').mkdir(parents=True)
        shutil.copy2(HERE / 'install-prepush-checks.sh', other / 'mac/git')
        self.git(other, 'init', '-q', '-b', 'main')

        result = subprocess.run(['bash', other / 'mac/git/install-prepush-checks.sh'], env=self.env,
                                capture_output=True, text=True)

        self.assertEqual(result.returncode, 1)
        self.assertIn(f'훅 파일이 없다: {other}/mac/git/prepush-checks', result.stderr)
        self.assertEqual(self.git(self.root, 'config', '--global', 'hook.prepush-checks.command').stdout.strip(),
                         f'{self.tool}/mac/git/prepush-checks pre-push')

    def test_refuses_a_push_whose_checks_fail_and_shows_the_exit_code_and_the_last_60_lines(self):
        self.write_checks('for i in $(seq 1 100); do echo "line $i"; done\nexit 3')
        before = self.remote_sha('main')
        self.commit('second')

        result = self.push('main')

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.remote_sha('main'), before)
        self.assertIn('exit code 3', result.stderr)
        self.assertIn('line 41\n', result.stderr)
        self.assertIn('line 100\n', result.stderr)
        self.assertNotIn('line 40\n', result.stderr)
        log = next(line.split('full log: ', 1)[1] for line in result.stderr.splitlines() if 'full log: ' in line)
        self.assertEqual(Path(log).read_text().splitlines()[0], 'line 1')

    def test_run_exits_with_the_exit_code_of_the_checks(self):
        self.write_checks('exit 3')
        self.commit('second')

        result = subprocess.run([self.tool / 'mac/git/prepush-checks', 'run'], cwd=self.repo, env=self.env,
                                capture_output=True, text=True)

        self.assertEqual(result.returncode, 3)

    def test_a_commit_that_passed_is_not_checked_again_until_the_checks_file_changes(self):
        """통과한 커밋은 다른 브랜치로 다시 push해도 검사를 건너뛰고, 검사 파일이 바뀌면 다시 돈다."""
        self.record_checks()
        self.commit('second')

        first = self.push('main')
        again = self.push('main:refs/heads/copy')
        self.record_checks(exit_code=1)
        changed = self.push('main:refs/heads/other')

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertNotEqual(changed.returncode, 0)
        self.assertEqual(len(self.records()), 2)

    def test_a_commit_with_the_same_tree_but_another_history_is_checked_again(self):
        """검사 파일은 기준 커밋부터의 이력도 읽으므로, 통과한 커밋과 트리가 같아도 이력이 다른 커밋은 다시 검사한다."""
        self.record_checks()
        self.commit('second')
        first = self.push('main')
        other = self.git(self.repo, 'commit-tree', 'HEAD^{tree}', '-p', self.first, '-m', 'same tree').stdout.strip()

        result = self.push(f'{other}:refs/heads/other')

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([line.split()[2] for line in self.records()][1:], [other])

    def test_two_checks_of_the_same_commit_at_once_both_pass(self):
        """두 세션이 같은 커밋을 스탬프가 생기기 전에 함께 검사해도 둘 다 통과한다. 검사 파일은 두 검사가 모두
        시작할 때까지 기다려 두 실행이 반드시 겹치게 한다."""
        started = self.root / 'started'
        started.mkdir()
        self.write_checks(f'touch {started}/$$\n'
                          f'for i in $(seq 100); do [ "$(ls {started} | wc -l)" -ge 2 ] && exit 0; sleep 0.1; done\n'
                          'exit 9')
        self.commit('second')

        runs = [subprocess.Popen([self.tool / 'mac/git/prepush-checks', 'run'], cwd=self.repo, env=self.env,
                                 stderr=subprocess.PIPE, text=True) for _ in range(2)]
        results = [(run.wait(), run.stderr.read()) for run in runs]

        self.assertEqual([code for code, _ in results], [0, 0], results)

    def test_refuses_when_the_worktree_changes_while_the_checks_run_in_it(self):
        """작업 트리 그 자리에서 검사하는 동안 그 트리가 바뀌면 검사가 push하는 커밋을 본 것이 아니므로 거부하고,
        스탬프를 남기지 않아 다음 push에서 다시 검사한다."""
        self.write_checks('echo edited > file')
        self.commit('second')
        before = self.remote_sha('main')

        first = self.push('main')
        self.git(self.repo, 'checkout', '--', 'file')
        again = self.push('main')

        self.assertNotEqual(first.returncode, 0)
        self.assertIn('changed while the checks ran', first.stderr)
        self.assertNotEqual(again.returncode, 0)
        self.assertEqual(self.remote_sha('main'), before)

    def test_checks_a_pushed_commit_other_than_head_in_a_temporary_worktree_from_the_merge_base(self):
        """HEAD가 아닌 커밋을 push하면 그 커밋을 꺼낸 임시 worktree에서 origin 기본 브랜치와의 merge-base를 받아
        검사하고, 끝나면 그 worktree를 지운다."""
        self.git(self.repo, 'switch', '-q', '-c', 'feature')
        pushed = self.commit('feature')
        self.git(self.repo, 'switch', '-q', 'main')
        self.commit('main moved')
        self.git(self.repo, 'push', '-q', 'origin', 'main')
        self.record_checks()
        (self.repo / 'file').write_text('uncommitted\n')

        result = self.push(f'{pushed}:refs/heads/feature')

        self.assertEqual(result.returncode, 0, result.stderr)
        base, directory, head = self.records()[0].split()
        self.assertEqual((base, head), (self.first, pushed))
        self.assertNotEqual(directory, str(self.repo))
        self.assertFalse(Path(directory).exists())
        self.assertEqual(len(self.git(self.repo, 'worktree', 'list').stdout.splitlines()), 1)

    def test_git_inside_the_checks_sees_the_checkout_when_the_push_names_the_git_dir(self):
        """`git --git-dir`는 훅에 GIT_DIR를 넘기는데, 검사 안의 git은 그래도 push하는 커밋의 checkout을 본다."""
        self.git(self.repo, 'switch', '-q', '-c', 'feature')
        pushed = self.commit('feature')
        self.git(self.repo, 'switch', '-q', 'main')
        self.record_checks()

        result = self.git(self.root, f'--git-dir={self.repo}/.git', f'--work-tree={self.repo}', 'push', 'origin',
                          'feature', check=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records()[0].split()[2], pushed)

    def test_checks_in_place_when_the_worktree_is_clean_at_the_pushed_commit(self):
        """작업 트리가 push하는 커밋에 변경 없이 있으면 그 자리에서 검사한다(빌드 캐시를 그대로 쓴다)."""
        self.record_checks()
        pushed = self.commit('second')

        result = self.push('main')

        self.assertEqual(result.returncode, 0, result.stderr)
        _, directory, head = self.records()[0].split()
        self.assertEqual((directory, head), (str(self.repo), pushed))

    def test_a_check_stopped_by_sigterm_or_sighup_ends_what_the_checks_started_and_removes_its_worktree(self):
        """세션을 닫거나 실행기가 끝내서 훅이 SIGTERM이나 SIGHUP을 받아도 검사가 띄운 프로세스까지 끝내고 임시 worktree를 지운다."""
        self.git(self.repo, 'switch', '-q', '-c', 'feature')
        pushed = self.commit('feature')
        self.git(self.repo, 'switch', '-q', 'main')
        started = self.root / 'started'
        self.write_checks(f'sleep 30 &\necho $! > {started}\nwait')

        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum.name):
                started.unlink(missing_ok=True)
                run = subprocess.Popen([self.tool / 'mac/git/prepush-checks', 'run', pushed], cwd=self.repo,
                                       env=self.env, stderr=subprocess.DEVNULL)
                for _ in range(100):
                    if started.exists():
                        break
                    time.sleep(0.1)
                time.sleep(0.2)  # the checks write the pid before it is complete
                child = int(started.read_text())
                run.send_signal(signum)

                self.assertEqual(run.wait(timeout=10), 128 + signum)
                self.assertEqual(len(self.git(self.repo, 'worktree', 'list').stdout.splitlines()), 1)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child, 0)

    def test_refuses_with_the_reason_when_the_base_commit_is_unknown(self):
        """기준 커밋을 정할 수 없으면(origin/HEAD가 없거나 기본 브랜치와 공통 조상이 없으면) 이유와 함께 거부한다."""
        self.git(self.repo, 'switch', '-q', '--orphan', 'pages')
        self.commit('pages')
        orphan = self.push('pages')
        self.git(self.repo, 'remote', 'set-head', 'origin', '--delete')
        no_head = self.push('pages')

        self.assertNotEqual(orphan.returncode, 0)
        self.assertIn('has no common ancestor with refs/remotes/origin/main', orphan.stderr)
        self.assertNotEqual(no_head.returncode, 0)
        self.assertIn('origin/HEAD is not set', no_head.stderr)
        self.assertEqual(self.remote_sha('pages'), '')

    def test_refuses_with_what_git_said_when_a_git_command_fails(self):
        result = subprocess.run([self.tool / 'mac/git/prepush-checks', 'run', 'nosuchrev'], cwd=self.repo,
                                env=self.env, capture_output=True, text=True)

        self.assertEqual(result.returncode, 1)
        self.assertIn('git rev-parse nosuchrev^{commit} failed', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_refuses_with_the_reason_when_it_cannot_record_the_result_in_the_git_directory(self):
        """sandbox처럼 .git에 쓸 수 없으면 traceback 대신 이유를 보이고 거부한다."""
        self.commit('second')
        git_dir = self.repo / '.git'
        git_dir.chmod(0o555)
        self.addCleanup(git_dir.chmod, 0o755)

        result = subprocess.run([self.tool / 'mac/git/prepush-checks', 'run'], cwd=self.repo, env=self.env,
                                capture_output=True, text=True)

        self.assertEqual(result.returncode, 1)
        self.assertIn(f'cannot write {git_dir}/prepush-checks', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_checks_a_pushed_branch_from_a_worktree_with_no_commit_yet(self):
        """커밋이 아직 없는 브랜치(unborn HEAD)에서 다른 브랜치를 push하면 임시 worktree에서 검사한다."""
        self.record_checks()
        self.git(self.repo, 'switch', '-q', '-c', 'feature')
        pushed = self.commit('feature')
        self.git(self.repo, 'switch', '-q', '--orphan', 'empty')

        result = self.push('feature')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records()[0].split()[2], pushed)
        self.assertEqual(self.remote_sha('feature'), pushed)

    def test_refuses_when_the_checks_file_is_not_executable(self):
        self.checks.chmod(0o644)
        self.commit('second')

        result = self.push('main')

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'run chmod +x {self.checks}', result.stderr)

    def test_deleting_a_remote_branch_runs_no_checks(self):
        """브랜치 삭제 push는 보낼 커밋이 없어 검사 파일을 보지 않는다(실행 권한이 빠져 있어도 지운다)."""
        self.git(self.repo, 'push', '-q', 'origin', 'main:refs/heads/old')
        self.write_checks('exit 1')
        self.checks.chmod(0o644)

        result = self.push('--delete', 'old')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote_sha('old'), '')

    def test_warns_and_pushes_when_the_repository_has_no_checks_file(self):
        """검사 파일이 없는 repo는 경고만 하고 push한다(단계적 적용 첫 단계)."""
        self.checks.unlink()
        self.commit('second')

        result = self.push('main')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'no checks for repo: {self.checks} is missing', result.stderr)


if __name__ == '__main__':
    unittest.main()
