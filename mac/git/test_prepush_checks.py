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
        self.home = self.root / 'home'  # check worktrees go under its Library/Caches, not the real one
        self.home.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        self.env.update(HOME=str(self.home), GIT_CONFIG_GLOBAL=str(self.root / 'gitconfig'), GIT_CONFIG_NOSYSTEM='1',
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

    def check_worktree(self):
        """repo의 check worktree. 검사가 한 번 돈 뒤에 HOME의 Library/Caches/prepush-checks 아래 하나 있다."""
        worktrees = list((self.home / 'Library/Caches/prepush-checks').iterdir())
        self.assertEqual(len(worktrees), 1, worktrees)
        return worktrees[0]

    def run_checks(self, revision):
        """`prepush-checks run`을 띄우고, 끝나기 전에도 읽을 수 있게 stderr를 받는 파일과 함께 돌려준다."""
        stderr = self.root / f'run-{time.monotonic_ns()}.err'
        with stderr.open('w') as output:
            run = subprocess.Popen([self.tool / 'mac/git/prepush-checks', 'run', revision], cwd=self.repo,
                                   env=self.env, stderr=output)
        return run, stderr

    def wait_until(self, condition, what):
        for _ in range(100):
            if condition():
                return
            time.sleep(0.1)
        self.fail(f'{what} never happened')

    @staticmethod
    def hold_until(release):
        """검사 파일 본문에 넣는 줄: release 파일이 생길 때까지(최대 30초) 기다린다."""
        return f'for i in $(seq 300); do [ -e {release} ] && break; sleep 0.1; done'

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

    def test_two_checks_of_the_same_commit_at_once_both_pass_and_run_the_checks_once(self):
        """두 세션이 같은 커밋을 함께 검사하면 뒤 검사는 앞 검사가 끝나기를 기다렸다가 그 스탬프로 통과한다."""
        started, release = self.root / 'started', self.root / 'release'
        self.write_checks(f'echo run >> {self.record}\ntouch {started}\n{self.hold_until(release)}')
        self.commit('second')

        first, _ = self.run_checks('HEAD')
        self.wait_until(started.exists, 'the first check')
        second, waiting = self.run_checks('HEAD')
        self.wait_until(lambda: 'waiting for another check of this clone' in waiting.read_text(), 'the second wait')
        release.touch()

        self.assertEqual([first.wait(timeout=30), second.wait(timeout=30)], [0, 0], waiting.read_text())
        self.assertEqual(self.records(), ['run'])

    def test_two_checks_of_the_repo_at_once_take_turns_in_its_check_worktree(self):
        """같은 clone의 다른 커밋 검사가 함께 시작되면 하나씩 돈다. 검사 파일은 겹쳐 돌면 실패한다."""
        busy, started, release = self.root / 'busy', self.root / 'started', self.root / 'release'
        self.write_checks(f'mkdir {busy} || exit 7\ntouch {started}\n{self.hold_until(release)}\nrmdir {busy}')
        older = self.commit('second')
        newer = self.commit('third')

        first, _ = self.run_checks(older)
        self.wait_until(started.exists, 'the first check')
        second, waiting = self.run_checks(newer)
        self.wait_until(lambda: 'waiting for another check of this clone' in waiting.read_text(), 'the second wait')
        release.touch()

        self.assertEqual([first.wait(timeout=30), second.wait(timeout=30)], [0, 0], waiting.read_text())

    def test_a_check_that_waited_runs_the_checks_file_as_it_is_when_its_turn_comes(self):
        """같은 커밋을 기다리던 검사는 그동안 검사 파일이 바뀌었으면 앞 검사의 통과로 끝내지 않고 바뀐 검사를 돌린다."""
        started, release = self.root / 'started', self.root / 'release'
        self.write_checks(f'echo old >> {self.record}\ntouch {started}\n{self.hold_until(release)}')
        self.commit('second')

        first, _ = self.run_checks('HEAD')
        self.wait_until(started.exists, 'the first check')
        second, waiting = self.run_checks('HEAD')
        self.wait_until(lambda: 'waiting for another check of this clone' in waiting.read_text(), 'the second wait')
        changed = self.checks.with_name('changed')
        changed.write_text(f'#!/usr/bin/env bash\necho new >> {self.record}\n')
        changed.chmod(0o755)
        changed.replace(self.checks)  # a new file, so the running checks go on reading the old one
        release.touch()

        self.assertEqual([first.wait(timeout=30), second.wait(timeout=30)], [0, 0], waiting.read_text())
        self.assertEqual(self.records(), ['old', 'new'])

    def test_tools_that_look_in_parent_directories_find_no_file_of_the_working_tree(self):
        """check worktree는 작업 트리 밖에 있어, 위 디렉터리를 거슬러 찾는 도구(go.work, node_modules)가 작업 트리에만
        있는 파일을 읽지 않는다. 검사 파일은 위 디렉터리마다 go.work를 찾아 적는다."""
        (self.repo / 'go.work').write_text('go 1.22\n')
        self.write_checks(f'd=$PWD\nwhile [ "$d" != / ]; do d=$(dirname "$d"); [ -e "$d/go.work" ] && echo "$d" >> {self.record}; done\n'
                          'exit 0')
        self.commit('second')

        result = self.push('main')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records(), [])

    def test_a_file_the_checks_left_is_gone_before_the_next_check(self):
        """앞 검사가 check worktree에 남긴 파일(git이 무시하는 파일 포함)은 다음 검사 전에 지워져, 검사는 늘 커밋 그대로를 본다."""
        (self.repo / '.gitignore').write_text('local\n')
        self.git(self.repo, 'add', '.gitignore')
        self.write_checks(f'ls -A >> {self.record}\nmkdir local && touch local/file junk')
        self.commit('second')
        self.push('main')
        self.commit('third')

        result = self.push('main')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records(), ['.git', '.gitignore', 'file'] * 2)

    def test_recreates_the_check_worktree_when_its_directory_was_removed(self):
        """check worktree 디렉터리를 누가 지웠어도 다음 검사가 다시 만든다."""
        self.record_checks()
        self.commit('second')
        self.push('main')
        shutil.rmtree(self.check_worktree())
        pushed = self.commit('third')

        result = self.push('main')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records()[1].split()[1:], [str(self.check_worktree()), pushed])

    def test_recreates_the_check_worktree_when_git_cannot_check_out_there(self):
        """check worktree에서 checkout이 실패하면(예: 강제 종료된 git이 남긴 index.lock) 다시 만들어 검사한다."""
        self.record_checks()
        self.commit('second')
        self.push('main')
        directory = self.check_worktree()
        (Path(self.git(directory, 'rev-parse', '--git-dir').stdout.strip()) / 'index.lock').write_text('')
        pushed = self.commit('third')

        result = self.push('main')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records()[1].split()[1:], [str(directory), pushed])

    def test_refuses_with_what_to_do_when_the_checks_left_a_file_it_cannot_remove(self):
        """앞 검사가 지울 수 없는 파일을 남겼으면 그 check worktree를 쓰기 가능하게 하라고 안내하며 거부한다."""
        self.write_checks('mkdir -p locked && touch locked/file && chmod 555 locked')
        self.commit('second')
        self.push('main')
        directory = self.check_worktree()
        self.addCleanup(lambda: (directory / 'locked').chmod(0o755))
        self.commit('third')

        result = self.push('main')

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'run `chmod -R u+w {directory}` and push again', result.stderr)

    def test_recreates_the_check_worktree_over_the_locked_registration_an_interrupted_creation_left(self):
        """check worktree를 만들던 git이 강제 종료돼 잠긴 등록(locked)만 남아도 다음 검사가 그 자리에 다시 만든다."""
        self.record_checks()
        self.commit('second')
        self.push('main')
        directory = self.check_worktree()
        admin = Path(self.git(directory, 'rev-parse', '--git-dir').stdout.strip())
        shutil.rmtree(directory)
        (admin / 'locked').write_text('initializing\n')
        pushed = self.commit('third')

        result = self.push('main')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records()[1].split()[1:], [str(directory), pushed])

    def test_leaves_the_registration_of_another_worktree_whose_directory_is_missing(self):
        """다른 worktree의 디렉터리가 잠시 없어도(예: 떼어 둔 외장 볼륨) check worktree를 만들며 그 등록을 지우지 않는다."""
        other = self.root / 'other'
        self.git(self.repo, 'worktree', 'add', '-q', '--detach', str(other))
        shutil.rmtree(other)
        self.commit('second')

        result = self.push('main')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'worktree {other}', self.git(self.repo, 'worktree', 'list', '--porcelain').stdout)

    def test_a_file_a_post_checkout_hook_made_is_gone_before_the_first_check(self):
        """repo의 post-checkout 훅이 check worktree를 만들며 남긴 파일(예: 개발용 설정 복사본)도 첫 검사 전에 지운다."""
        hook = self.repo / '.git/hooks/post-checkout'
        hook.parent.mkdir(exist_ok=True)
        hook.write_text('#!/bin/sh\ntouch hooked\n')
        hook.chmod(0o755)
        self.write_checks(f'ls -A >> {self.record}')
        self.commit('second')

        result = self.push('main')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records(), ['.git', 'file'])

    def test_does_not_check_out_in_the_checkout_that_the_check_worktree_path_points_to(self):
        """check worktree 자리가 다른 checkout(예: 작업 트리)을 가리키는 심링크면 그곳을 강제 checkout하거나 지우지 않고
        거부한다."""
        self.commit('second')
        self.push('main')
        directory = self.check_worktree()
        shutil.rmtree(directory)
        directory.symlink_to(self.repo)
        self.commit('third')
        (self.repo / 'file').write_text('uncommitted\n')
        (self.repo / 'untracked').write_text('')

        result = self.push('main')

        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertEqual(((self.repo / 'file').read_text(), (self.repo / 'untracked').exists()), ('uncommitted\n', True))
        self.assertEqual(self.git(self.repo, 'symbolic-ref', 'HEAD').stdout.strip(), 'refs/heads/main')

    def test_two_clones_with_the_same_name_have_a_check_worktree_each(self):
        """이름이 같은 다른 clone은 잠금이 따로라, check worktree도 따로 쓴다."""
        other = self.root / 'other/repo'
        self.git(self.root, 'clone', '-q', str(self.origin), str(other))
        self.git(other, 'remote', 'set-head', 'origin', '--auto')
        self.commit('second')
        self.push('main')
        (other / 'file').write_text('other\n')
        self.git(other, 'commit', '-qam', 'other')

        result = self.git(other, 'push', 'origin', 'HEAD:refs/heads/other', check=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list((self.home / 'Library/Caches/prepush-checks').iterdir())), 2)

    def test_checks_a_pushed_commit_other_than_head_in_the_check_worktree_from_the_merge_base(self):
        """HEAD가 아닌 커밋을 push해도 그 커밋을 꺼낸 repo의 check worktree에서 origin 기본 브랜치와의 merge-base를
        받아 검사하고, 작업 트리의 변경은 보지 않는다."""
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
        self.assertEqual((base, directory, head), (self.first, str(self.check_worktree()), pushed))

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

    def test_a_push_naming_the_git_dir_leaves_the_working_tree_alone_when_the_check_worktree_exists(self):
        """check worktree가 이미 있을 때 `git --git-dir`로 push해도 그 checkout과 정리는 작업 트리에 닿지 않는다."""
        self.commit('second')
        self.push('main')
        self.git(self.repo, 'switch', '-q', '-c', 'feature')
        pushed = self.commit('feature')
        self.git(self.repo, 'switch', '-q', 'main')
        (self.repo / 'file').write_text('uncommitted\n')
        (self.repo / 'untracked').write_text('')
        self.record_checks()

        result = self.git(self.root, f'--git-dir={self.repo}/.git', f'--work-tree={self.repo}', 'push', 'origin',
                          'feature', check=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records()[0].split()[1:], [str(self.check_worktree()), pushed])
        self.assertEqual(((self.repo / 'file').read_text(), (self.repo / 'untracked').exists()), ('uncommitted\n', True))
        self.assertEqual(self.git(self.repo, 'symbolic-ref', 'HEAD').stdout.strip(), 'refs/heads/main')

    def test_leaves_the_index_file_the_push_was_given_alone(self):
        """push가 GIT_INDEX_FILE을 받아도(예: 다른 훅 안에서 부른 push) check worktree를 만들며 그 index를 고치지 않는다."""
        index = self.root / 'index'
        shutil.copy2(self.repo / '.git/index', index)
        self.commit('second')
        before = index.read_bytes()

        result = subprocess.run(['git', 'push', 'origin', 'main'], cwd=self.repo, capture_output=True, text=True,
                                env={**self.env, 'GIT_INDEX_FILE': str(index)})

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(index.read_bytes(), before)

    def test_checks_every_commit_in_the_same_check_worktree_even_when_the_worktree_is_clean_at_it(self):
        """작업 트리가 push하는 커밋에 깨끗이 있어도 clone마다 하나인 고정 경로의 check worktree에서 검사해, 경로가 같아
        빌드 캐시를 다시 쓴다."""
        self.record_checks()
        older = self.commit('second')
        self.push('main')
        newer = self.commit('third')

        result = self.push('main')

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([line.split()[1:] for line in self.records()],
                         [[str(self.check_worktree()), older], [str(self.check_worktree()), newer]])

    def test_a_check_stopped_by_sigterm_or_sighup_ends_what_the_checks_started_and_lets_the_next_check_run(self):
        """세션을 닫거나 실행기가 끝내서 훅이 SIGTERM이나 SIGHUP을 받아도 검사가 띄운 프로세스까지 끝내고, repo의 잠금을
        놓아 다음 검사가 기다리지 않고 돈다."""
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
                with self.assertRaises(ProcessLookupError):
                    os.kill(child, 0)

        self.write_checks('exit 0')
        after, stderr = self.run_checks(pushed)
        self.assertEqual(after.wait(timeout=30), 0)
        self.assertNotIn('waiting', stderr.read_text())

    def test_ends_what_the_checks_left_running_when_they_end(self):
        """검사 파일이 끝나며 백그라운드에 남긴 프로세스도 끝내, 그것이 다음 검사의 check worktree를 건드리지 않는다."""
        started = self.root / 'started'
        self.write_checks(f'sleep 30 &\necho $! > {started}')
        self.commit('second')

        result = self.push('main')

        self.assertEqual(result.returncode, 0, result.stderr)
        child = int(started.read_text())
        self.addCleanup(lambda: subprocess.run(['kill', '-9', str(child)], capture_output=True))
        self.wait_until(lambda: subprocess.run(['kill', '-0', str(child)], capture_output=True).returncode,
                        'the end of what the checks left')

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
        """커밋이 아직 없는 브랜치(unborn HEAD)에서도 다른 브랜치를 push하면 check worktree에서 검사한다."""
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
